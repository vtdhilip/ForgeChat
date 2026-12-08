import asyncio
import logging
import os
import signal
from typing import Awaitable, Callable, Optional

from app.core.database import db
from app.core.events import bus
from app.integrations import meta_client
from app.queue.send_queue import close_redis_client, get_redis_client
from app.routers.templates import map_meta_status
from app.services.whatsapp_service import get_account_with_token

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("app.scheduler")


async def run_once(
    redis_client,
    name: str,
    ttl_seconds: int,
    fn: Callable[[], Awaitable[None]],
) -> bool:
    """Execute fn only if this scheduler instance acquires the Redis NX EX lock."""
    lock_key = f"lock:scheduler:{name}"
    acquired = await redis_client.set(lock_key, str(os.getpid()), nx=True, ex=ttl_seconds)
    if not acquired:
        logger.debug("[scheduler] Lock '%s' held by another instance; skipping tick", name)
        return False
    await fn()
    return True


async def reconcile_message_statuses(window_days: int = 2) -> int:
    """Monotonically upgrade outbound chat_history ticks from stored webhook_events."""
    rows = await db.fetch(
        """
        WITH receipts AS (
          SELECT s->>'id' AS message_id,
                 bool_or(s->>'status' IN ('read','played')) AS has_read,
                 bool_or(s->>'status' = 'delivered')        AS has_delivered,
                 bool_or(s->>'status' = 'failed')           AS has_failed,
                 bool_or(s->>'status' = 'sent')             AS has_sent
          FROM coexistence.webhook_events we,
               jsonb_array_elements(we.payload->'entry') e,
               jsonb_array_elements(e->'changes') ch,
               jsonb_array_elements(ch->'value'->'statuses') s
          WHERE we.payload_kind = 'statuses'
            AND we.received_at > NOW() - ($1 || ' days')::interval
          GROUP BY s->>'id'
        ),
        best AS (
          SELECT message_id,
                 CASE WHEN has_read THEN 'read' WHEN has_delivered THEN 'delivered'
                      WHEN has_failed THEN 'failed' WHEN has_sent THEN 'sent' END AS best_status
          FROM receipts
        )
        UPDATE coexistence.chat_history ch
           SET status = b.best_status
          FROM best b
         WHERE ch.message_id = b.message_id
           AND ch.direction = 'outgoing'
           AND b.best_status IS NOT NULL
           AND ch.timestamp > NOW() - ($1 || ' days')::interval
           AND (CASE b.best_status WHEN 'read' THEN 3 WHEN 'delivered' THEN 2 WHEN 'failed' THEN 2 WHEN 'sent' THEN 1 ELSE 0 END)
             > (CASE ch.status      WHEN 'sending' THEN 0 WHEN 'sent' THEN 1 WHEN 'delivered' THEN 2 WHEN 'read' THEN 3 WHEN 'played' THEN 3 WHEN 'failed' THEN 2 ELSE 0 END)
        RETURNING ch.wa_number, ch.contact_number, ch.message_id, ch.status
        """,
        str(window_days),
    )
    for r in rows:
        await bus.emit(
            "message-status",
            {
                "waNumber": r["wa_number"],
                "contactNumber": r["contact_number"],
                "messageId": r["message_id"],
                "status": r["status"],
            },
        )
    if rows:
        logger.info("[status-reconcile] Upgraded %d message status tick(s)", len(rows))
    return len(rows)


async def sweep_stale_executions() -> int:
    """Expire timed-out paused flows and reap orphaned running executions."""
    expired_res = await db.execute(
        """
        UPDATE coexistence.automation_executions
           SET status = 'error',
               error_message = 'Paused execution expired (no reply within timeout)',
               completed_at = NOW()
         WHERE status = 'paused' AND expires_at < NOW()
        """
    )
    orphan_res = await db.execute(
        """
        UPDATE coexistence.automation_executions
           SET status = 'error',
               error_message = 'Execution interrupted (no completion within 15 minutes)',
               completed_at = NOW()
         WHERE status = 'running' AND started_at < NOW() - INTERVAL '15 minutes'
        """
    )
    total = 0
    for res in (expired_res, orphan_res):
        if res and " " in res:
            try:
                total += int(res.rsplit(" ", 1)[1])
            except ValueError:
                pass
    if total:
        logger.info("[sweeper] Cleaned up %d stale automation execution(s)", total)
    return total


async def sync_pending_templates() -> int:
    """Poll Meta for SUBMITTED templates; skips Meta completely if 0 are pending."""
    pending = await db.fetchval(
        "SELECT COUNT(*)::int FROM coexistence.message_templates WHERE status = 'SUBMITTED'"
    )
    if not pending:
        return 0

    accounts = await db.fetch(
        """
        SELECT DISTINCT whatsapp_account_id
          FROM coexistence.message_templates
         WHERE status = 'SUBMITTED' AND whatsapp_account_id IS NOT NULL
        """
    )
    updated = 0
    for row in accounts:
        acc = await get_account_with_token(row["whatsapp_account_id"])
        if not acc or not acc.get("wabaId") or not acc.get("accessToken"):
            continue
        try:
            remote_list = await meta_client.fetch_templates_from_meta(acc["accessToken"], acc["wabaId"])
        except Exception as err:
            logger.warning("[template-sync] Account %s fetch failed: %s", acc["id"], err)
            continue

        by_id = {str(t.get("id")): t for t in remote_list if t.get("id")}
        by_name_lang = {(t.get("name"), t.get("language")): t for t in remote_list}
        local_rows = await db.fetch(
            """
            SELECT id, name, language, meta_template_id, status, org_id
              FROM coexistence.message_templates
             WHERE whatsapp_account_id = $1 AND status = 'SUBMITTED'
            """,
            acc["id"],
        )
        for local in local_rows:
            match = by_id.get(str(local.get("meta_template_id") or "")) or by_name_lang.get(
                (local["name"], local["language"])
            )
            if not match:
                continue
            new_status = map_meta_status(match.get("status"))
            if new_status != local["status"]:
                await db.execute(
                    """
                    UPDATE coexistence.message_templates
                       SET status = $1,
                           meta_template_id = COALESCE(NULLIF($2, ''), meta_template_id),
                           rejection_reason = $3,
                           last_synced_at = NOW(),
                           updated_at = NOW()
                     WHERE id = $4
                    """,
                    new_status,
                    str(match.get("id") or ""),
                    match.get("rejected_reason"),
                    local["id"],
                )
                updated += 1
                await bus.emit(
                    "template-status",
                    {
                        "templateId": local["id"],
                        "name": local["name"],
                        "language": local["language"],
                        "status": new_status,
                        "orgId": str(local["org_id"]) if local.get("org_id") else None,
                    },
                )
    if updated:
        logger.info("[template-sync] Updated %d pending template(s)", updated)
    return updated


async def _periodic_loop(
    stop_event: asyncio.Event,
    redis_client,
    name: str,
    interval_seconds: int,
    ttl_seconds: int,
    fn: Callable[[], Awaitable[None]],
    initial_delay: int = 10,
) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=initial_delay)
        return
    except asyncio.TimeoutError:
        pass

    while not stop_event.is_set():
        try:
            await run_once(redis_client, name, ttl_seconds, fn)
        except Exception as err:
            logger.error("[scheduler] Job '%s' failed: %s", name, err)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("[Synaptic Chat] Starting singleton scheduler...")
    await db.connect()
    redis_client = get_redis_client()
    try:
        await asyncio.gather(
            _periodic_loop(stop_event, redis_client, "status_reconcile", 60, 55, reconcile_message_statuses, initial_delay=5),
            _periodic_loop(stop_event, redis_client, "stale_executions", 1800, 1740, sweep_stale_executions, initial_delay=15),
            _periodic_loop(stop_event, redis_client, "template_sync", 600, 540, sync_pending_templates, initial_delay=30),
        )
    finally:
        logger.info("[Synaptic Chat] Shutting down singleton scheduler...")
        await bus.stop_listener()
        await close_redis_client()
        await db.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
