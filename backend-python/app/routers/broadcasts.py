import json
import asyncio
from typing import Optional, List, Dict, Any, Union
from fastapi import APIRouter, HTTPException, Depends, Query, Request
from pydantic import BaseModel

from app.core.database import db
from app.middleware.auth import get_current_user, require_permission
from app.middleware.tenant import get_tenant_context, get_optional_tenant_context
from app.services.whatsapp_service import normalize_phone
from app.services.message_sender import (
    resolve_account,
    insert_pending_row,
    dispatch_send_task
)
from app.queue.send_queue import enqueue_or_dispatch_send
from app.services.template_components import build_template_components, resolve_template_text
from app.routers.media_library import sync_media_to_account

router = APIRouter(prefix="/api/broadcasts", tags=["Broadcasts"])

async def load_contact_context(numbers: List[str], org_id: Optional[str] = None) -> Dict[str, dict]:
    cleaned = list({normalize_phone(n) for n in numbers if normalize_phone(n)})
    if not cleaned:
        return {}
    params: List[Any] = [cleaned]
    where_org = ""
    if org_id:
        params.append(org_id)
        where_org = f"AND org_id = ${len(params)}::uuid"
    rows = await db.fetch(
        f"""
        SELECT regexp_replace(contact_number, '\\D', '', 'g') AS num, name, custom_fields, tags
        FROM coexistence.contacts
        WHERE regexp_replace(contact_number, '\\D', '', 'g') = ANY($1::text[])
          {where_org}
        """,
        *params
    )
    return {r["num"]: dict(r) for r in rows}

async def get_broadcast_with_logs(broadcast_id: int, org_id: Optional[str] = None) -> Optional[dict]:
    where = "WHERE b.id = $1"
    params = [broadcast_id]
    if org_id:
        params.append(org_id)
        where += f" AND b.org_id = ${len(params)}::uuid"

    b_rows = await db.fetch(
        f"""
        SELECT b.*, t.name AS template_name,
               (SELECT COUNT(*) FROM coexistence.broadcast_logs WHERE broadcast_id = b.id) AS log_count,
               (SELECT MAX(sent_at) FROM coexistence.broadcast_logs WHERE broadcast_id = b.id) AS last_activity
        FROM coexistence.broadcasts b
        LEFT JOIN coexistence.message_templates t ON t.id = b.template_id
        {where}
        """,
        *params
    )
    if not b_rows:
        return None
    b = dict(b_rows[0])

    logs_rows = await db.fetch(
        "SELECT * FROM coexistence.broadcast_logs WHERE broadcast_id = $1 ORDER BY sent_at DESC LIMIT 100",
        broadcast_id
    )

    agg = await db.fetchrow(
        """
        SELECT COUNT(*)::int AS recipient_count,
               MAX(sent_at) AS sent_at,
               CASE
                 WHEN COUNT(*) FILTER (WHERE status = 'PENDING') > 0 THEN 'SENDING'
                 WHEN COUNT(*) FILTER (WHERE status = 'failed') > 0 AND COUNT(*) FILTER (WHERE status IN ('sent','delivered','read')) = 0 THEN 'FAILED'
                 WHEN COUNT(*) FILTER (WHERE status = 'failed') > 0 THEN 'PARTIAL'
                 WHEN COUNT(*) FILTER (WHERE status IN ('sent','delivered','read')) > 0 THEN 'SENT'
                 ELSE 'UNKNOWN'
               END AS status,
               ARRAY_AGG(DISTINCT error_message) FILTER (WHERE error_message IS NOT NULL) AS errors
        FROM coexistence.broadcast_logs
        WHERE broadcast_id = $1 AND action = 'BROADCAST'
        """,
        broadcast_id
    )

    rollup = await db.fetchrow(
        """
        SELECT
            COUNT(*)::int AS total,
            COUNT(*) FILTER (WHERE bl.status = 'PENDING')::int AS pending,
            COUNT(*) FILTER (WHERE bl.status = 'failed')::int AS failed,
            COUNT(*) FILTER (WHERE ch.status IN ('sent','delivered','read'))::int AS sent,
            COUNT(*) FILTER (WHERE ch.status IN ('delivered','read'))::int AS delivered,
            COUNT(*) FILTER (WHERE ch.status = 'read')::int AS read
        FROM coexistence.broadcast_logs bl
        LEFT JOIN coexistence.chat_history ch ON ch.message_id = bl.wa_message_id
        WHERE bl.broadcast_id = $1 AND bl.action = 'BROADCAST'
        """,
        broadcast_id
    )

    logs = []
    if agg and agg["recipient_count"] > 0:
        errs = agg.get("errors") or []
        logs.append({
            "id": f"broadcast-{broadcast_id}",
            "action": "BROADCAST",
            "sent_to": f"{agg['recipient_count']} contact{'s' if agg['recipient_count'] != 1 else ''}",
            "status": agg["status"],
            "sent_at": agg["sent_at"].isoformat() if agg.get("sent_at") else None,
            "wa_message_id": None,
            "error_message": "; ".join(errs) if errs else None,
            "_recipientCount": agg["recipient_count"]
        })

    for lr in logs_rows:
        if lr["action"] == "TEST":
            d = dict(lr)
            if d.get("sent_at"):
                d["sent_at"] = d["sent_at"].isoformat()
            logs.append(d)

    b["logs"] = logs
    b["statusRollup"] = dict(rollup) if rollup else {}
    if b.get("created_at"):
        b["created_at"] = b["created_at"].isoformat()
    if b.get("updated_at"):
        b["updated_at"] = b["updated_at"].isoformat()
    if b.get("last_activity"):
        b["last_activity"] = b["last_activity"].isoformat()

    return b

class BroadcastCreate(BaseModel):
    from_number: str
    recipient_numbers: List[Any]
    template_id: Optional[int] = None
    status: Optional[str] = "DRAFT"
    test_number: Optional[str] = None
    name: Optional[str] = None
    variable_mapping: Optional[Dict[str, Any]] = None
    message_type: Optional[str] = "template"
    body: Optional[str] = None
    url: Optional[str] = None
    media_library_id: Optional[int] = None
    caption: Optional[str] = None

class BroadcastUpdate(BaseModel):
    from_number: Optional[str] = None
    recipient_numbers: Optional[List[Any]] = None
    template_id: Optional[int] = None
    test_number: Optional[str] = None
    name: Optional[str] = None
    variable_mapping: Optional[Dict[str, Any]] = None
    message_type: Optional[str] = None
    body: Optional[str] = None
    url: Optional[str] = None
    media_library_id: Optional[int] = None
    caption: Optional[str] = None

class BroadcastTestRequest(BaseModel):
    test_number: str

@router.get("")
async def list_broadcasts(
    status: Optional[str] = None,
    tenant_ctx: dict = Depends(get_optional_tenant_context)
):
    org_id = tenant_ctx.get("org_id")
    if not org_id:
        return []
    params = [org_id]
    status_filter = ""
    if status and status != "all":
        params.append(status)
        status_filter = f"WHERE display_status = ${len(params)}"

    query = f"""
      WITH base AS (
         SELECT b.*, t.name AS template_name,
                (SELECT COUNT(*) FROM coexistence.broadcast_logs WHERE broadcast_id = b.id) AS log_count,
                (SELECT MAX(sent_at) FROM coexistence.broadcast_logs WHERE broadcast_id = b.id) AS last_activity,
                (
                  SELECT
                    CASE
                      WHEN b.status = 'DRAFT' THEN 'DRAFT'
                      WHEN b.status = 'SENDING' THEN 'SENDING'
                      WHEN COUNT(*) FILTER (WHERE bl.status = 'PENDING') > 0 THEN 'SENDING'
                      WHEN COUNT(*) FILTER (WHERE bl.status = 'failed') > 0
                       AND COUNT(*) FILTER (WHERE bl.status IN ('sent','delivered','read')) = 0 THEN 'FAILED'
                      WHEN COUNT(*) FILTER (WHERE bl.status = 'failed') > 0 THEN 'PARTIAL'
                      WHEN COUNT(*) FILTER (WHERE bl.status IN ('sent','delivered','read')) > 0 THEN 'SENT'
                      ELSE b.status
                    END
                  FROM coexistence.broadcast_logs bl
                  WHERE bl.broadcast_id = b.id AND bl.action = 'BROADCAST'
                ) AS display_status
         FROM coexistence.broadcasts b
         LEFT JOIN coexistence.message_templates t ON t.id = b.template_id
         WHERE b.org_id = $1::uuid
       )
       SELECT * FROM base
       {status_filter}
       ORDER BY created_at DESC
    """
    rows = await db.fetch(query, *params)
    out = []
    for r in rows:
        d = dict(r)
        d["status"] = d.get("display_status") or d.get("status")
        if d.get("created_at"):
            d["created_at"] = d["created_at"].isoformat()
        if d.get("updated_at"):
            d["updated_at"] = d["updated_at"].isoformat()
        if d.get("last_activity"):
            d["last_activity"] = d["last_activity"].isoformat()
        out.append(d)
    return out

@router.get("/{broadcast_id}")
async def get_broadcast(
    broadcast_id: int,
    tenant_ctx: dict = Depends(get_tenant_context)
):
    data = await get_broadcast_with_logs(broadcast_id, tenant_ctx["org_id"])
    if not data:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    return data

@router.post("", status_code=201)
async def create_broadcast(
    payload: BroadcastCreate,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("bulk-message"))
):
    if not payload.from_number or not payload.recipient_numbers:
        raise HTTPException(status_code=400, detail="from_number and recipient_numbers required")
    if len(payload.recipient_numbers) > 5000:
        raise HTTPException(status_code=400, detail="Too many recipients (max 5000 per broadcast)")

    msg_type = payload.message_type or "template"
    if msg_type == "template" and not payload.template_id:
        raise HTTPException(status_code=400, detail="template_id required for template broadcasts")

    org_id = tenant_ctx["org_id"]
    clean_from = "".join(filter(str.isdigit, payload.from_number))
    wa_check = await db.fetchrow(
        "SELECT id FROM coexistence.whatsapp_accounts WHERE regexp_replace(display_phone_number, '\\D', '', 'g') = $1 AND org_id = $2::uuid",
        clean_from, org_id
    )
    if not wa_check:
        raise HTTPException(status_code=403, detail="From WhatsApp number does not belong to your organization")

    if payload.template_id:
        tpl_check = await db.fetchrow(
            "SELECT id FROM coexistence.message_templates WHERE id = $1 AND org_id = $2::uuid",
            payload.template_id, org_id
        )
        if not tpl_check:
            raise HTTPException(status_code=403, detail="Template does not belong to your organization")

    if payload.media_library_id:
        med_check = await db.fetchrow(
            "SELECT id FROM coexistence.media_library WHERE id = $1 AND org_id = $2::uuid AND deleted_at IS NULL",
            payload.media_library_id, org_id
        )
        if not med_check:
            raise HTTPException(status_code=403, detail="Media does not belong to your organization")

    async with db.pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO coexistence.broadcasts
                 (from_number, recipient_numbers, template_id, status, test_number, name,
                  variable_mapping, message_type, body, url, media_library_id, caption, org_id, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::uuid, NOW())
                RETURNING *
                """,
                payload.from_number, json.dumps(payload.recipient_numbers),
                payload.template_id, payload.status or "DRAFT",
                payload.test_number, payload.name,
                json.dumps(payload.variable_mapping or {}),
                msg_type, payload.body, payload.url,
                payload.media_library_id, payload.caption,
                org_id
            )
            broadcast = dict(row)
            if payload.test_number:
                await conn.execute(
                    """
                    INSERT INTO coexistence.broadcast_logs (broadcast_id, action, sent_to, status)
                    VALUES ($1, 'TEST', $2, 'PENDING')
                    """,
                    broadcast["id"], payload.test_number
                )

    if broadcast.get("created_at"):
        broadcast["created_at"] = broadcast["created_at"].isoformat()
    if broadcast.get("updated_at"):
        broadcast["updated_at"] = broadcast["updated_at"].isoformat()
    return broadcast

@router.put("/{broadcast_id}")
async def update_broadcast(
    broadcast_id: int,
    payload: BroadcastUpdate,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("bulk-message"))
):
    org_id = tenant_ctx["org_id"]
    ex = await db.fetchrow("SELECT status FROM coexistence.broadcasts WHERE id = $1 AND org_id = $2::uuid", broadcast_id, org_id)
    if not ex:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    if ex["status"] != "DRAFT":
        raise HTTPException(status_code=403, detail="Only DRAFT broadcasts can be edited")

    if payload.from_number:
        clean_from = "".join(filter(str.isdigit, payload.from_number))
        wa_check = await db.fetchrow(
            "SELECT id FROM coexistence.whatsapp_accounts WHERE regexp_replace(display_phone_number, '\\D', '', 'g') = $1 AND org_id = $2::uuid",
            clean_from, org_id
        )
        if not wa_check:
            raise HTTPException(status_code=403, detail="From WhatsApp number does not belong to your organization")

    if payload.template_id:
        tpl_check = await db.fetchrow(
            "SELECT id FROM coexistence.message_templates WHERE id = $1 AND org_id = $2::uuid",
            payload.template_id, org_id
        )
        if not tpl_check:
            raise HTTPException(status_code=403, detail="Template does not belong to your organization")

    if payload.media_library_id:
        med_check = await db.fetchrow(
            "SELECT id FROM coexistence.media_library WHERE id = $1 AND org_id = $2::uuid AND deleted_at IS NULL",
            payload.media_library_id, org_id
        )
        if not med_check:
            raise HTTPException(status_code=403, detail="Media does not belong to your organization")

    row = await db.fetchrow(
        """
        UPDATE coexistence.broadcasts SET
          from_number = COALESCE($1, from_number),
          recipient_numbers = COALESCE($2, recipient_numbers),
          template_id = COALESCE($3, template_id),
          test_number = COALESCE($4, test_number),
          name = COALESCE($5, name),
          variable_mapping = COALESCE($6, variable_mapping),
          message_type = COALESCE($7, message_type),
          body = COALESCE($8, body),
          url = COALESCE($9, url),
          media_library_id = COALESCE($10, media_library_id),
          caption = COALESCE($11, caption),
          updated_at = NOW()
        WHERE id = $12 AND org_id = $13::uuid
        RETURNING *
        """,
        payload.from_number,
        json.dumps(payload.recipient_numbers) if payload.recipient_numbers is not None else None,
        payload.template_id,
        payload.test_number,
        payload.name,
        json.dumps(payload.variable_mapping) if payload.variable_mapping is not None else None,
        payload.message_type,
        payload.body,
        payload.url,
        payload.media_library_id,
        payload.caption,
        broadcast_id,
        org_id
    )
    if not row:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    d = dict(row)
    if d.get("created_at"):
        d["created_at"] = d["created_at"].isoformat()
    if d.get("updated_at"):
        d["updated_at"] = d["updated_at"].isoformat()
    return d

@router.delete("/{broadcast_id}")
async def delete_broadcast(
    broadcast_id: int,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("bulk-message"))
):
    org_id = tenant_ctx["org_id"]
    res = await db.execute("DELETE FROM coexistence.broadcasts WHERE id = $1 AND org_id = $2::uuid", broadcast_id, org_id)
    if res.endswith(" 0"):
        raise HTTPException(status_code=404, detail="Broadcast not found")
    return {"ok": True}

def _parse_json(v: Any, default: Any) -> Any:
    if isinstance(v, (dict, list)):
        return v
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            if isinstance(parsed, type(default)):
                return parsed
        except Exception:
            pass
    return default


def _build_broadcast_template(b: dict) -> Optional[dict]:
    if (b.get("message_type") or "template") != "template":
        return None
    return {
        "id": b["t_id"],
        "name": b["t_name"],
        "language": b["t_language"],
        "body": b["t_body"],
        "header_type": b["t_header_type"],
        "header_text": b["t_header_text"],
        "footer": b["t_footer"],
        "buttons": _parse_json(b.get("t_buttons"), []),
        "samples": _parse_json(b.get("t_samples"), {}),
        "header_media_library_id": b.get("t_header_media_library_id"),
    }


async def _fetch_broadcast_with_template(broadcast_id: int, org_id: Optional[str]) -> Optional[dict]:
    query = """
      SELECT b.*, t.id AS t_id, t.name AS t_name, t.language AS t_language, t.body AS t_body,
             t.header_type AS t_header_type, t.header_text AS t_header_text, t.footer AS t_footer,
             t.buttons AS t_buttons, t.samples AS t_samples,
             t.header_media_library_id AS t_header_media_library_id
      FROM coexistence.broadcasts b
      LEFT JOIN coexistence.message_templates t ON t.id = b.template_id AND t.org_id = b.org_id
      WHERE b.id = $1 AND b.org_id = $2::uuid
    """
    row = await db.fetchrow(query, broadcast_id, org_id)
    return dict(row) if row else None


async def _resolve_broadcast_media(b: dict, template: Optional[dict], acc: dict, org_id: Optional[str]) -> Optional[str]:
    msg_type = b.get("message_type") or "template"
    tpl_ht = str(template.get("header_type") or "").upper() if template else ""
    needs_header_media = msg_type == "template" and tpl_ht in ("IMAGE", "VIDEO", "DOCUMENT")
    media_source_id = b.get("media_library_id") or (template.get("header_media_library_id") if needs_header_media and template else None)
    if (msg_type in ("image", "video", "audio", "document") or needs_header_media) and media_source_id:
        try:
            sync = await sync_media_to_account(media_source_id, acc["id"], org_id=org_id)
            return sync.get("metaMediaId")
        except Exception as e:
            print(f"[broadcasts] Media sync failed: {e}")
    return None


async def _dispatch_broadcast_recipient(
    *,
    b: dict,
    template: Optional[dict],
    variable_mapping: dict,
    acc: dict,
    recipient: dict,
    log_id: int,
    resolved_media_id: Optional[str],
    await_send: bool = False,
):
    msg_type = b.get("message_type") or "template"
    clean_contact = normalize_phone(recipient.get("contact_number"))

    if msg_type == "template":
        components = build_template_components(
            template=template,
            values=variable_mapping,
            header_media_id=resolved_media_id,
            recipient=recipient,
        )
        resolved_body = resolve_template_text(
            template["body"], variable_mapping, template.get("samples") or {}, recipient
        )
        local_id = await insert_pending_row(
            account=acc,
            to_number=recipient["contact_number"],
            message_type="template",
            message_body=resolved_body or f"Template: {template['name']}",
            template_meta={
                "header_type": template.get("header_type") or "NONE",
                "header_text": template.get("header_text"),
                "header_media_library_id": b.get("media_library_id") or template.get("header_media_library_id"),
                "footer": template.get("footer"),
                "buttons": template.get("buttons") or [],
            },
        )
        send_kwargs = dict(
            kind="template",
            account=acc,
            to=clean_contact,
            local_message_id=local_id,
            payload={
                "name": template["name"],
                "languageCode": template.get("language") or "en",
                "components": components,
            },
            origin_ref={"kind": "broadcast_log", "id": log_id},
        )
    elif msg_type in ("text", "link"):
        raw_text = (b.get("url") if msg_type == "link" else b.get("body")) or ""
        body = (
            raw_text.replace("{{contact.name}}", recipient.get("name") or "")
            .replace("{{contact.number}}", recipient.get("contact_number") or "")
        )
        local_id = await insert_pending_row(
            account=acc,
            to_number=recipient["contact_number"],
            message_type="text",
            message_body=body,
        )
        payload = {"body": body, "previewUrl": True} if msg_type == "link" else {"body": body}
        send_kwargs = dict(
            kind="text",
            account=acc,
            to=clean_contact,
            local_message_id=local_id,
            payload=payload,
            origin_ref={"kind": "broadcast_log", "id": log_id},
        )
    elif msg_type in ("image", "video", "audio", "document"):
        caption = (
            (b.get("caption") or "")
            .replace("{{contact.name}}", recipient.get("name") or "")
            .replace("{{contact.number}}", recipient.get("contact_number") or "")
        )
        local_id = await insert_pending_row(
            account=acc,
            to_number=recipient["contact_number"],
            message_type=msg_type,
            message_body=caption or f"{msg_type} message",
        )
        send_kwargs = dict(
            kind="media",
            account=acc,
            to=clean_contact,
            local_message_id=local_id,
            payload={
                "type": msg_type,
                "mediaId": resolved_media_id,
                "link": None if resolved_media_id else b.get("url"),
                "caption": caption or None,
            },
            origin_ref={"kind": "broadcast_log", "id": log_id},
        )
    else:
        raise ValueError(f"Unsupported broadcast message_type: {msg_type}")

    if await_send:
        await dispatch_send_task(**send_kwargs)
    else:
        await enqueue_or_dispatch_send(**send_kwargs)


@router.post("/{broadcast_id}/send")
async def send_broadcast(
    broadcast_id: int,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("bulk-message"))
):
    org_id = tenant_ctx["org_id"]
    b = await _fetch_broadcast_with_template(broadcast_id, org_id)
    if not b:
        raise HTTPException(status_code=404, detail="Broadcast not found")

    acc, err = await resolve_account(from_phone_number=b["from_number"], org_id=org_id)
    if err or not acc:
        raise HTTPException(status_code=400, detail=err or "Account not found")

    recipients = _parse_json(b.get("recipient_numbers"), [])
    if not recipients:
        raise HTTPException(status_code=400, detail="No recipients selected")

    template = _build_broadcast_template(b)
    variable_mapping = _parse_json(b.get("variable_mapping"), {})

    contact_ctx = await load_contact_context(
        [r if isinstance(r, str) else r.get("contact_number") for r in recipients],
        org_id=org_id
    )
    resolved_media_id = await _resolve_broadcast_media(b, template, acc, org_id)

    await db.execute("UPDATE coexistence.broadcasts SET status = 'SENDING', updated_at = NOW() WHERE id = $1", broadcast_id)

    enqueued = 0
    for r in recipients:
        base = {"contact_number": r, "name": ""} if isinstance(r, str) else r
        clean_contact = normalize_phone(base.get("contact_number"))
        ctx = contact_ctx.get(clean_contact, {})
        recipient = {
            **base,
            "name": base.get("name") or ctx.get("name") or "",
            "custom_fields": ctx.get("custom_fields") or base.get("custom_fields") or {},
            "tags": ctx.get("tags") if isinstance(ctx.get("tags"), list) else base.get("tags") or []
        }

        log_id = await db.fetchval(
            """
            INSERT INTO coexistence.broadcast_logs (broadcast_id, action, sent_to, status)
            VALUES ($1, 'BROADCAST', $2, 'PENDING') RETURNING id
            """,
            broadcast_id, recipient["contact_number"]
        )

        try:
            await _dispatch_broadcast_recipient(
                b=b,
                template=template,
                variable_mapping=variable_mapping,
                acc=acc,
                recipient=recipient,
                log_id=log_id,
                resolved_media_id=resolved_media_id,
            )
            enqueued += 1
        except Exception as job_err:
            await db.execute(
                "UPDATE coexistence.broadcast_logs SET status = 'failed', error_message = $1 WHERE id = $2",
                str(job_err)[:500], log_id
            )

    await db.execute("UPDATE coexistence.broadcasts SET status = 'SENT', updated_at = NOW() WHERE id = $1 AND org_id = $2::uuid", broadcast_id, org_id)
    data = await get_broadcast_with_logs(broadcast_id, org_id)
    return {**data, "enqueued": enqueued}


@router.post("/{broadcast_id}/test")
async def test_broadcast(
    broadcast_id: int,
    payload: BroadcastTestRequest,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("bulk-message"))
):
    test_number = (payload.test_number or "").strip()
    if not test_number:
        raise HTTPException(status_code=400, detail="test_number required")

    org_id = tenant_ctx["org_id"]
    b = await _fetch_broadcast_with_template(broadcast_id, org_id)
    if not b:
        raise HTTPException(status_code=404, detail="Broadcast not found")

    acc, err = await resolve_account(from_phone_number=b["from_number"], org_id=org_id)
    if err or not acc:
        raise HTTPException(status_code=400, detail=err or "Account not found")

    template = _build_broadcast_template(b)
    variable_mapping = _parse_json(b.get("variable_mapping"), {})
    resolved_media_id = await _resolve_broadcast_media(b, template, acc, org_id)

    log_id = await db.fetchval(
        """
        INSERT INTO coexistence.broadcast_logs (broadcast_id, action, sent_to, status)
        VALUES ($1, 'TEST', $2, 'PENDING') RETURNING id
        """,
        broadcast_id, test_number
    )

    try:
        await _dispatch_broadcast_recipient(
            b=b,
            template=template,
            variable_mapping=variable_mapping,
            acc=acc,
            recipient={"contact_number": test_number, "name": "Test"},
            log_id=log_id,
            resolved_media_id=resolved_media_id,
            await_send=True,
        )
    except Exception as job_err:
        await db.execute(
            "UPDATE coexistence.broadcast_logs SET status = 'failed', error_message = $1 WHERE id = $2",
            str(job_err)[:500], log_id
        )

    await db.execute(
        "UPDATE coexistence.broadcasts SET test_number = $1, updated_at = NOW() WHERE id = $2 AND org_id = $3::uuid",
        test_number, broadcast_id, org_id
    )
    return await get_broadcast_with_logs(broadcast_id, org_id)
