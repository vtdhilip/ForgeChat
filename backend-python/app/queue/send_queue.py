import asyncio
import json
import logging
import socket
import time
from typing import Any, Dict, Optional

import httpx
from redis import asyncio as aioredis
from redis.exceptions import RedisError, ResponseError

from app.core.config import settings
from app.integrations.meta_client import MetaAPIError
from app.services.message_sender import (
    dispatch_send_task,
    mark_failed,
    mark_origin_status,
    resolve_account,
)

logger = logging.getLogger(__name__)

_redis_client: Optional[aioredis.Redis] = None


def get_redis_client() -> aioredis.Redis:
    """Return the shared async Redis client initialized from REDIS_URL."""
    global _redis_client
    if _redis_client is None:
        _redis_client = aioredis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=10,
        )
    return _redis_client


async def close_redis_client() -> None:
    """Close the shared async Redis client cleanly on shutdown."""
    global _redis_client
    if _redis_client is not None:
        try:
            await _redis_client.aclose()
        finally:
            _redis_client = None


def is_retryable_error(err: Exception) -> bool:
    """Classify whether a send failure is transient and safe to retry."""
    if isinstance(err, (httpx.TimeoutException, httpx.TransportError, TimeoutError, ConnectionError, OSError)):
        return True
    if isinstance(err, MetaAPIError):
        return err.status_code == 429 or err.status_code >= 500
    return False


async def enqueue_send_task(
    kind: str,
    account_id: int,
    to: str,
    local_message_id: Optional[str] = None,
    payload: Optional[dict] = None,
    origin_ref: Optional[dict] = None,
    attempt: int = 1,
    redis_client: Optional[aioredis.Redis] = None,
) -> str:
    """Push an outbound send job to the durable Redis Stream (without secrets)."""
    client = redis_client or get_redis_client()
    job = {
        "kind": kind,
        "account_id": account_id,
        "to": to,
        "local_message_id": local_message_id,
        "payload": payload or {},
        "origin_ref": origin_ref,
        "attempt": attempt,
        "enqueued_at": int(time.time()),
    }
    entry_id = await client.xadd(
        settings.SEND_QUEUE_STREAM,
        {"job": json.dumps(job)},
        maxlen=50000,
        approximate=True,
    )
    return entry_id


async def enqueue_or_dispatch_send(
    kind: str,
    account: Dict[str, Any],
    to: str,
    local_message_id: Optional[str] = None,
    payload: Optional[dict] = None,
    origin_ref: Optional[dict] = None,
    dispatch_fn: Optional[Any] = None,
) -> Optional[str]:
    """Enqueue to Redis when SEND_QUEUE_ENABLED=true, else dispatch inline in background."""
    runner = dispatch_fn or dispatch_send_task
    if not settings.SEND_QUEUE_ENABLED:
        asyncio.create_task(
            runner(
                kind=kind,
                account=account,
                to=to,
                local_message_id=local_message_id,
                payload=payload,
                origin_ref=origin_ref,
            )
        )
        return None

    try:
        return await enqueue_send_task(
            kind=kind,
            account_id=account["id"],
            to=to,
            local_message_id=local_message_id,
            payload=payload,
            origin_ref=origin_ref,
        )
    except RedisError as err:
        logger.error("[sendQueue] Redis enqueue failed, falling back to inline send: %s", err)
        asyncio.create_task(
            runner(
                kind=kind,
                account=account,
                to=to,
                local_message_id=local_message_id,
                payload=payload,
                origin_ref=origin_ref,
            )
        )
        return None


class SendRateLimiter:
    """Simple async sliding-window rate limiter capping outbound Meta calls/sec."""

    def __init__(self, max_per_second: int):
        self.max_per_second = max(1, max_per_second)
        self._window_start = time.monotonic()
        self._count = 0

    async def acquire(self) -> None:
        now = time.monotonic()
        elapsed = now - self._window_start
        if elapsed >= 1.0:
            self._window_start = now
            self._count = 0
        if self._count >= self.max_per_second:
            await asyncio.sleep(max(0.0, 1.0 - elapsed))
            self._window_start = time.monotonic()
            self._count = 0
        self._count += 1


async def _record_permanent_failure(
    client: aioredis.Redis,
    job: Dict[str, Any],
    error_message: str,
) -> None:
    """Persist terminal failure state to Postgres and mirror metadata to the DLQ stream."""
    local_id = job.get("local_message_id")
    origin_ref = job.get("origin_ref")
    if local_id:
        await mark_failed(local_id, error_message)
    await mark_origin_status(origin_ref, "failed", error_message=error_message)

    dlq_entry = {
        "kind": job.get("kind"),
        "account_id": job.get("account_id"),
        "to": job.get("to"),
        "local_message_id": local_id,
        "origin_ref": origin_ref,
        "attempt": job.get("attempt", 1),
        "error": error_message[:500],
        "failed_at": int(time.time()),
    }
    try:
        await client.xadd(
            settings.SEND_QUEUE_DLQ,
            {"job": json.dumps(dlq_entry)},
            maxlen=5000,
            approximate=True,
        )
    except RedisError as dlq_err:
        logger.warning("[sendQueue] Failed writing DLQ entry: %s", dlq_err)


async def process_send_job(
    entry_id: str,
    fields: Dict[str, Any],
    redis_client: Optional[aioredis.Redis] = None,
    rate_limiter: Optional[SendRateLimiter] = None,
) -> str:
    """Execute one Redis Stream send job with retry/backoff and DLQ handling."""
    client = redis_client or get_redis_client()
    raw_job = fields.get("job")
    try:
        job = json.loads(raw_job) if isinstance(raw_job, str) else {}
    except json.JSONDecodeError as err:
        logger.error("[sendQueue] Dropping malformed job %s: %s", entry_id, err)
        await client.xack(settings.SEND_QUEUE_STREAM, settings.SEND_QUEUE_GROUP, entry_id)
        return "dropped"

    attempt = int(job.get("attempt") or 1)
    account_id = job.get("account_id")
    kind = job.get("kind", "")
    to = job.get("to", "")
    local_id = job.get("local_message_id")
    payload = job.get("payload") or {}
    origin_ref = job.get("origin_ref")

    account, err = await resolve_account(account_id=account_id)
    if err or not account:
        reason = err or f"WhatsApp account id={account_id} unavailable"
        logger.error("[sendQueue] Permanent account error for %s: %s", entry_id, reason)
        await _record_permanent_failure(client, job, reason)
        await client.xack(settings.SEND_QUEUE_STREAM, settings.SEND_QUEUE_GROUP, entry_id)
        return "failed"

    if rate_limiter:
        await rate_limiter.acquire()

    try:
        await dispatch_send_task(
            kind=kind,
            account=account,
            to=to,
            local_message_id=local_id,
            payload=payload,
            origin_ref=origin_ref,
            raise_on_error=True,
            mark_failed_on_error=False,
        )
        await client.xack(settings.SEND_QUEUE_STREAM, settings.SEND_QUEUE_GROUP, entry_id)
        return "sent"
    except Exception as send_err:
        if is_retryable_error(send_err) and attempt < settings.SEND_QUEUE_MAX_ATTEMPTS:
            backoff_s = min(16, 2 ** (attempt - 1))
            logger.warning(
                "[sendQueue] Transient error on %s (attempt %d/%d), retrying in %ds: %s",
                entry_id, attempt, settings.SEND_QUEUE_MAX_ATTEMPTS, backoff_s, send_err,
            )
            await asyncio.sleep(backoff_s)
            await enqueue_send_task(
                kind=kind,
                account_id=account_id,
                to=to,
                local_message_id=local_id,
                payload=payload,
                origin_ref=origin_ref,
                attempt=attempt + 1,
                redis_client=client,
            )
            await client.xack(settings.SEND_QUEUE_STREAM, settings.SEND_QUEUE_GROUP, entry_id)
            return "retried"

        logger.error(
            "[sendQueue] Terminal failure on %s (attempt %d/%d): %s",
            entry_id, attempt, settings.SEND_QUEUE_MAX_ATTEMPTS, send_err,
        )
        await _record_permanent_failure(client, job, str(send_err))
        await client.xack(settings.SEND_QUEUE_STREAM, settings.SEND_QUEUE_GROUP, entry_id)
        return "failed"


class SendWorker:
    """Durable Redis Streams consumer for outbound WhatsApp messages."""

    def __init__(self, stop_event: Optional[asyncio.Event] = None, consumer_name: Optional[str] = None):
        self.stop_event = stop_event or asyncio.Event()
        self.consumer_name = consumer_name or f"{socket.gethostname()}-{int(time.time())}"
        self.rate_limiter = SendRateLimiter(settings.SEND_RATE_MAX)
        self.redis = get_redis_client()

    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(
                name=settings.SEND_QUEUE_STREAM,
                groupname=settings.SEND_QUEUE_GROUP,
                id="0",
                mkstream=True,
            )
            logger.info(
                "[sendWorker] Created consumer group '%s' on stream '%s'",
                settings.SEND_QUEUE_GROUP, settings.SEND_QUEUE_STREAM,
            )
        except ResponseError as err:
            if "BUSYGROUP" not in str(err):
                raise

    async def reclaim_stale_pending(self) -> None:
        """Reclaim pending entries left unacknowledged by crashed workers."""
        try:
            res = await self.redis.xautoclaim(
                name=settings.SEND_QUEUE_STREAM,
                groupname=settings.SEND_QUEUE_GROUP,
                consumername=self.consumer_name,
                min_idle_time=settings.SEND_QUEUE_RECLAIM_IDLE_MS,
                start_id="0-0",
                count=10,
            )
            entries = res[1] if isinstance(res, (list, tuple)) and len(res) > 1 else []
            for entry_id, fields in entries:
                if self.stop_event.is_set():
                    break
                await process_send_job(entry_id, fields, self.redis, self.rate_limiter)
        except RedisError as err:
            logger.warning("[sendWorker] XAUTOCLAIM failed: %s", err)

    async def run_forever(self) -> None:
        await self.ensure_group()
        logger.info(
            "[sendWorker] Listening as '%s' on '%s' (group='%s', max_attempts=%d, rate=%d/s)",
            self.consumer_name,
            settings.SEND_QUEUE_STREAM,
            settings.SEND_QUEUE_GROUP,
            settings.SEND_QUEUE_MAX_ATTEMPTS,
            settings.SEND_RATE_MAX,
        )

        # Immediately recover any pending jobs that predate this worker's boot
        await self.reclaim_stale_pending()
        last_reclaim = time.monotonic()

        while not self.stop_event.is_set():
            try:
                if time.monotonic() - last_reclaim >= 30.0:
                    await self.reclaim_stale_pending()
                    last_reclaim = time.monotonic()

                response = await self.redis.xreadgroup(
                    groupname=settings.SEND_QUEUE_GROUP,
                    consumername=self.consumer_name,
                    streams={settings.SEND_QUEUE_STREAM: ">"},
                    count=10,
                    block=2000,
                )
                if not response:
                    continue

                for _stream_name, entries in response:
                    for entry_id, fields in entries:
                        if self.stop_event.is_set():
                            break
                        await process_send_job(entry_id, fields, self.redis, self.rate_limiter)
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.error("[sendWorker] Loop error: %s", err)
                await asyncio.sleep(2)
