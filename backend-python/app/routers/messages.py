import os
import io
import re
import csv
import time
import json
import asyncio
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Union, Tuple
from fastapi import APIRouter, HTTPException, Depends, Query, UploadFile, File, Form, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.core.config import settings
from app.core.database import db
from app.util import storage
from app.middleware.auth import (
    get_current_user,
    is_admin_user,
    is_tenant_admin,
    assert_wa_access,
    assert_contact_access
)
from app.middleware.tenant import get_tenant_context, get_optional_tenant_context
from app.services.whatsapp_service import normalize_phone
from app.services.message_sender import (
    resolve_account,
    insert_pending_row,
    seconds_since_last_incoming,
)
from app.queue.send_queue import enqueue_or_dispatch_send

router = APIRouter(prefix="/api", tags=["Messages & Contacts"])

DEFAULT_DATA_WINDOW = "INTERVAL '30 days'"
SERVICE_WINDOW_SECONDS = 24 * 3600
MEDIA_DIR = os.getenv("MEDIA_DIR", "/app/media")

def time_range_to_interval(r: Optional[str]) -> Optional[str]:
    mapping = {
        "6h": "INTERVAL '6 hours'",
        "24h": "INTERVAL '24 hours'",
        "7d": "INTERVAL '7 days'",
        "14d": "INTERVAL '14 days'",
        "30d": "INTERVAL '30 days'",
    }
    return mapping.get(r)

def sanitize_context_id(msg_id: Optional[str]) -> Optional[str]:
    if not msg_id or not isinstance(msg_id, str):
        return None
    if msg_id.startswith("local-") or msg_id.startswith("tmp-"):
        return None
    return msg_id

async def persist_outbound_media(
    account_digits: str,
    message_id: str,
    file_bytes: bytes,
    ext: str,
    mime_type: str = "application/octet-stream",
) -> Tuple[str, int]:
    now = datetime.now(timezone.utc)
    ym = f"{now.year}{now.month:02d}"
    acc = account_digits or "unknown"
    clean_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(message_id))[:200]
    filename = f"{clean_id}.{ext or 'bin'}"

    if settings.OBJECT_STORAGE_ENABLED:
        object_key = f"chat-media/{acc}/{ym}/{filename}"
        await storage.ensure_bucket()
        await storage.put_object(object_key, file_bytes, mime_type)
        return f"s3://{object_key}", len(file_bytes)

    dir_path = os.path.join(MEDIA_DIR, acc, ym)
    os.makedirs(dir_path, exist_ok=True)
    abs_path = os.path.join(dir_path, filename)
    with open(abs_path, "wb") as f:
        f.write(file_bytes)
    return abs_path, len(file_bytes)

# --- Schemas ---

class ContactSaveRequest(BaseModel):
    waNumber: str
    contactNumber: str
    name: Optional[str] = None
    tags: Optional[List[Union[Dict[str, Any], str]]] = None
    customFields: Optional[Dict[str, Any]] = None
    assignedUserId: Optional[Any] = None

class ChangeNumberRequest(BaseModel):
    waNumber: str
    oldNumber: str
    newNumber: str

class MarkReadRequest(BaseModel):
    waNumber: str
    contactNumber: str

class SendMessageRequest(BaseModel):
    fromNumber: str
    toNumber: str
    text: str
    contextMessageId: Optional[str] = None

class ReactMessageRequest(BaseModel):
    fromNumber: str
    toNumber: str
    messageId: str
    emoji: Optional[str] = ""

class StarMessageRequest(BaseModel):
    waNumber: str
    contactNumber: str
    messageId: str
    starred: bool

# --- Endpoints ---

@router.get("/numbers")
async def get_numbers(tenant_ctx: dict = Depends(get_optional_tenant_context)):
    user = tenant_ctx["user"]
    org_id = tenant_ctx.get("org_id")
    if not org_id:
        return []
    is_admin = is_tenant_admin(user, tenant_ctx)
    params: List[Any] = [org_id]
    extra_filter = ""
    if not is_admin:
        params.append(user["id"])
        extra_filter = f"AND regexp_replace(wa.display_phone_number, '[^0-9]', '', 'g') IN (SELECT DISTINCT wa_number FROM coexistence.contacts WHERE assigned_user_id = ${len(params)})"

    query = f"""
      SELECT
        regexp_replace(wa.display_phone_number, '[^0-9]', '', 'g') AS wa_number,
        wa.display_name AS account_name,
        MAX(ch.timestamp) AS last_message_time,
        COUNT(ch.id)::int AS message_count
      FROM coexistence.whatsapp_accounts wa
      LEFT JOIN coexistence.chat_history ch
        ON ch.wa_number = regexp_replace(wa.display_phone_number, '[^0-9]', '', 'g')
       AND ch.timestamp >= NOW() - {DEFAULT_DATA_WINDOW}
       AND ch.org_id = $1::uuid
      WHERE wa.org_id = $1::uuid
        AND wa.is_active = true
        AND wa.display_phone_number IS NOT NULL
        {extra_filter}
      GROUP BY regexp_replace(wa.display_phone_number, '[^0-9]', '', 'g'), wa.display_name
      ORDER BY last_message_time DESC NULLS LAST, wa_number ASC
    """
    rows = await db.fetch(query, *params)

    # Unread chats
    unread_params: List[Any] = [org_id]
    unread_join = ""
    unread_assign = ""
    if not is_admin:
        unread_params.append(user["id"])
        unread_join = "JOIN coexistence.contacts c ON c.wa_number = ch.wa_number AND c.contact_number = ch.contact_number"
        unread_assign = f"AND c.assigned_user_id = ${len(unread_params)}"

    unread_query = f"""
      SELECT ch.wa_number, COUNT(DISTINCT ch.contact_number) AS unread_chats
      FROM coexistence.chat_history ch
      LEFT JOIN coexistence.conversation_reads cr
        ON cr.wa_number = ch.wa_number AND cr.contact_number = ch.contact_number
      {unread_join}
      WHERE ch.direction = 'incoming'
        AND ch.org_id = $1::uuid
        AND ch.timestamp >= NOW() - {DEFAULT_DATA_WINDOW}
        AND ch.timestamp > COALESCE(cr.last_read_at, 'epoch'::timestamptz)
        {unread_assign}
      GROUP BY ch.wa_number
    """
    unread_rows = await db.fetch(unread_query, *unread_params)
    unread_map = {r["wa_number"]: int(r["unread_chats"]) for r in unread_rows}

    wa_numbers = [r["wa_number"] for r in rows]
    name_map = {}
    team_map = {}
    if wa_numbers:
        norm_wa = [normalize_phone(w) for w in wa_numbers]
        name_rows = await db.fetch(
            """
            SELECT wa_number, COALESCE(name, profile_name) AS name
            FROM coexistence.contacts
            WHERE contact_number = wa_number AND wa_number = ANY($1::text[])
            """,
            wa_numbers
        )
        for r in name_rows:
            name_map[r["wa_number"]] = r["name"]

        team_rows = await db.fetch(
            """
            SELECT name, profile_picture_url,
                   regexp_replace(phone_number, '[^0-9]', '', 'g') AS norm
            FROM coexistence.team_members
            WHERE regexp_replace(phone_number, '[^0-9]', '', 'g') = ANY($1::text[])
              AND org_id = $2::uuid
            """,
            norm_wa,
            org_id
        )
        for r in team_rows:
            if r["norm"] not in team_map:
                team_map[r["norm"]] = dict(r)

    result = []
    for r in rows:
        norm = normalize_phone(r["wa_number"])
        tm = team_map.get(norm)
        result.append({
            "wa_number": r["wa_number"],
            "last_message_time": r["last_message_time"].isoformat() if r["last_message_time"] else None,
            "message_count": int(r["message_count"]),
            "display_name": (tm.get("name") if tm else None) or name_map.get(r["wa_number"]) or r.get("account_name"),
            "profile_picture_url": tm.get("profile_picture_url") if tm else None,
            "unread_chats": unread_map.get(r["wa_number"], 0)
        })
    return result

@router.get("/contacts")
async def get_contacts(
    waNumber: str = Query(...),
    timeRange: Optional[str] = "24h",
    tenant_ctx: dict = Depends(get_tenant_context),
):
    user = tenant_ctx["user"]
    await assert_wa_access(user, waNumber, tenant_ctx)
    interval = time_range_to_interval(timeRange)
    time_filter = f"AND timestamp >= NOW() - {interval}" if interval else f"AND timestamp >= NOW() - {DEFAULT_DATA_WINDOW}"

    params = [waNumber]
    join_kind = "LEFT JOIN"
    assign_filter = ""
    if not is_tenant_admin(user, tenant_ctx):
        join_kind = "INNER JOIN"
        params.append(user["id"])
        assign_filter = f"AND c.assigned_user_id = ${len(params)}"

    query = f"""
      SELECT
        ch.contact_number,
        MAX(ch.timestamp) AS last_message_time,
        COUNT(*) AS message_count,
        COUNT(*) FILTER (
          WHERE ch.direction = 'incoming'
            AND ch.timestamp > COALESCE(cr.last_read_at, 'epoch'::timestamptz)
        ) AS unread_count,
        (SELECT CASE
                  WHEN NULLIF(ch2.message_body, '') IS NOT NULL THEN ch2.message_body
                  WHEN ch2.message_type IN ('audio','voice') THEN '🎵 Audio'
                  WHEN ch2.message_type = 'image'   THEN '📷 Photo'
                  WHEN ch2.message_type = 'video'   THEN '🎥 Video'
                  WHEN ch2.message_type = 'document' THEN '📄 Document'
                  WHEN ch2.message_type = 'location' THEN '📍 Location'
                  WHEN ch2.message_type = 'contacts' THEN '👤 Contact'
                  WHEN ch2.message_type = 'sticker'  THEN 'Sticker'
                  WHEN ch2.message_type = 'template' THEN 'Template message'
                  WHEN ch2.message_type = 'interactive' THEN 'Interactive message'
                  WHEN ch2.message_type IN ('unsupported','unknown') THEN 'Unsupported message'
                  ELSE NULL
                END
         FROM coexistence.chat_history ch2
         WHERE ch2.wa_number = $1 AND ch2.contact_number = ch.contact_number
           AND ch2.message_type NOT IN ('reaction','status')
         ORDER BY ch2.timestamp DESC LIMIT 1) AS last_message,
        COALESCE(c.name, c.profile_name) AS name,
        c.tags,
        c.assigned_user_id,
        u.display_name AS assigned_user_name,
        u.role        AS assigned_user_role
      FROM coexistence.chat_history ch
      {join_kind} coexistence.contacts c
        ON c.wa_number = ch.wa_number AND c.contact_number = ch.contact_number
      LEFT JOIN coexistence.forgecrm_users u ON u.id = c.assigned_user_id
      LEFT JOIN coexistence.conversation_reads cr
        ON cr.wa_number = ch.wa_number AND cr.contact_number = ch.contact_number
      WHERE ch.wa_number = $1 {time_filter} {assign_filter}
      GROUP BY ch.contact_number, c.name, c.profile_name, c.tags, c.assigned_user_id, u.display_name, u.role, cr.last_read_at
      ORDER BY last_message_time DESC
    """
    rows = await db.fetch(query, *params)
    out = []
    for r in rows:
        tags = r["tags"] if r["tags"] is not None else []
        if isinstance(tags, str):
            try:
                tags = json.loads(tags)
            except Exception:
                tags = []
        out.append({
            "contact_number": r["contact_number"],
            "last_message_time": r["last_message_time"].isoformat() if r["last_message_time"] else None,
            "message_count": int(r["message_count"]),
            "unread_count": int(r["unread_count"]),
            "last_message": r["last_message"],
            "name": r["name"],
            "tags": tags,
            "assigned_user_id": r["assigned_user_id"],
            "assigned_user_name": r["assigned_user_name"],
            "assigned_user_role": r["assigned_user_role"]
        })
    return out

@router.post("/contacts/save")
async def save_contact(payload: ContactSaveRequest, tenant_ctx: dict = Depends(get_tenant_context)):
    user = tenant_ctx["user"]
    wa_number = payload.waNumber.strip()
    contact_number = payload.contactNumber.strip()
    if not wa_number or not contact_number:
        raise HTTPException(status_code=400, detail="waNumber and contactNumber required")

    if payload.name and len(payload.name) > 255:
        raise HTTPException(status_code=400, detail="Name too long (max 255 characters)")

    await assert_wa_access(user, wa_number, tenant_ctx)
    is_admin = is_tenant_admin(user, tenant_ctx)
    if not is_admin:
        await assert_contact_access(user, wa_number, contact_number, tenant_ctx)

    clean_name = payload.name.strip() if payload.name and payload.name.strip() else None
    tags_val = payload.tags if payload.tags is not None else None
    cf_val = payload.customFields if payload.customFields is not None else None

    set_assign = False
    assign_val = None
    if not is_admin:
        set_assign = True
        assign_val = user["id"]
    elif payload.assignedUserId is not None:
        set_assign = True
        assign_val = int(payload.assignedUserId) if str(payload.assignedUserId).strip() else None

    org_id = tenant_ctx.get("org_id")
    await db.execute(
        """
        INSERT INTO coexistence.contacts
          (wa_number, contact_number, name, tags, custom_fields, assigned_user_id, org_id, updated_at)
        VALUES ($1, $2, $3, COALESCE($4::jsonb, '[]'::jsonb), COALESCE($5::jsonb, '{}'::jsonb), $6, $8::uuid, NOW())
        ON CONFLICT (wa_number, contact_number)
        DO UPDATE SET
          name = COALESCE(EXCLUDED.name, coexistence.contacts.name),
          tags = COALESCE($4::jsonb, coexistence.contacts.tags),
          custom_fields = COALESCE($5::jsonb, coexistence.contacts.custom_fields),
          assigned_user_id = CASE WHEN $7::boolean THEN $6 ELSE coexistence.contacts.assigned_user_id END,
          org_id = COALESCE(coexistence.contacts.org_id, EXCLUDED.org_id),
          updated_at = NOW()
        """,
        wa_number, contact_number, clean_name, tags_val, cf_val, assign_val, set_assign, org_id
    )
    return {"ok": True}

@router.get("/contacts/import/template")
async def get_import_template():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Name", "Phone Number"])
    writer.writerow(["John Doe", "919876543210"])
    csv_bytes = output.getvalue().encode("utf-8")
    return Response(
        content=csv_bytes,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="contacts-import-template.csv"'}
    )

@router.post("/contacts/import")
async def import_contacts(
    waNumber: str = Form(...),
    file: UploadFile = File(...),
    tagId: Optional[str] = Form(None),
    assignedUserId: Optional[str] = Form(None),
    tenant_ctx: dict = Depends(get_tenant_context),
):
    user = tenant_ctx["user"]
    clean_wa = normalize_phone(waNumber)
    if not clean_wa:
        raise HTTPException(status_code=400, detail="waNumber required")

    await assert_wa_access(user, clean_wa, tenant_ctx)
    is_admin = is_tenant_admin(user, tenant_ctx)
    org_id = tenant_ctx.get("org_id")

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="The sheet has no data rows.")

    rows = []
    fname = (file.filename or "").lower()
    if fname.endswith(".csv"):
        text = contents.decode("utf-8", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        for r in reader:
            rows.append(r)
    else:
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
            sheet = wb.active
            headers = None
            for row in sheet.iter_rows(values_only=True):
                if not headers:
                    headers = [str(c or "").strip() for c in row]
                    continue
                row_dict = {}
                for h, val in zip(headers, row):
                    if h:
                        row_dict[h] = str(val or "").strip()
                if any(row_dict.values()):
                    rows.append(row_dict)
        except Exception:
            raise HTTPException(status_code=400, detail="Could not read the file. Upload a valid .csv or .xlsx sheet.")

    if not rows:
        raise HTTPException(status_code=400, detail="The sheet has no data rows.")

    imported = 0
    updated = 0
    skipped = []
    seen = set()

    selected_tag = None
    if tagId and str(tagId).strip():
        tag_row = await db.fetchrow(
            "SELECT id, name, color FROM coexistence.tags WHERE id = $1 AND org_id = $2::uuid",
            str(tagId).strip(),
            tenant_ctx["org_id"]
        )
        if tag_row:
            selected_tag = {"id": tag_row["id"], "name": tag_row["name"], "color": tag_row["color"]}

    target_assigned_user = None
    admin_set_assign = False
    if not is_admin:
        target_assigned_user = user["id"]
    elif assignedUserId is not None and str(assignedUserId).strip():
        try:
            parsed_uid = int(assignedUserId)
            org_id = tenant_ctx.get("org_id")
            if org_id:
                user_exists = await db.fetchrow(
                    """
                    SELECT u.id FROM coexistence.forgecrm_users u
                    JOIN coexistence.organization_members om ON om.user_id = u.id
                    WHERE u.id = $1 AND om.org_id = $2::uuid AND u.is_active = TRUE
                    """,
                    parsed_uid, org_id
                )
            else:
                user_exists = await db.fetchrow(
                    "SELECT id FROM coexistence.forgecrm_users WHERE id = $1 AND is_active = TRUE",
                    parsed_uid
                )
            if user_exists:
                target_assigned_user = parsed_uid
                admin_set_assign = True
        except (ValueError, TypeError):
            pass

    full_name_aliases = {"name", "fullname", "contactname", "customername", "contact", "clientname", "leadname"}
    first_name_aliases = {"firstname", "first", "fname"}
    phone_aliases = {"phone", "phonenumber", "phoneno", "mobile", "mobilenumber", "mobileno", "whatsapp", "whatsappnumber", "contactnumber", "number", "msisdn"}
    tag_aliases = {"tag", "tags", "label", "labels"}

    all_tags = await db.fetch("SELECT id, name, color FROM coexistence.tags WHERE org_id = $1::uuid", tenant_ctx["org_id"])
    tag_by_name = {t["name"].lower().strip(): {"id": t["id"], "name": t["name"], "color": t["color"]} for t in all_tags}

    for idx, r in enumerate(rows):
        row_num = idx + 2
        name = ""
        has_full_name = False
        phone = ""
        row_tags = [dict(selected_tag)] if selected_tag else []
        row_custom_fields = {}

        for k, v in r.items():
            if not k:
                continue
            norm_k = re.sub(r"[^a-z0-9]", "", str(k).lower())
            if norm_k in full_name_aliases:
                val = str(v or "").strip()
                if val:
                    name = val
                    has_full_name = True
            elif norm_k in first_name_aliases:
                val = str(v or "").strip()
                if val:
                    if not has_full_name:
                        name = val
                    row_custom_fields[str(k).strip()] = val
            elif norm_k in phone_aliases:
                val = normalize_phone(v)
                if val:
                    phone = val
            elif norm_k in tag_aliases:
                tag_str = str(v or "").strip()
                if tag_str:
                    parts = [p.strip().lower() for p in tag_str.split(",") if p.strip()]
                    for part in parts:
                        t_obj = tag_by_name.get(part)
                        if t_obj and not any(t["id"] == t_obj["id"] for t in row_tags):
                            row_tags.append(t_obj)
            else:
                val_str = str(v or "").strip()
                if val_str:
                    row_custom_fields[str(k).strip()] = val_str

        if not phone:
            skipped.append({"row": row_num, "reason": "Missing phone number"})
            continue
        if len(phone) < 7:
            skipped.append({"row": row_num, "reason": f"Invalid phone {phone}"})
            continue
        if not name:
            skipped.append({"row": row_num, "reason": "Missing name"})
            continue
        if phone in seen:
            skipped.append({"row": row_num, "reason": "Duplicate phone in sheet"})
            continue
        seen.add(phone)

        res = await db.fetchrow(
            """
            INSERT INTO coexistence.contacts (wa_number, contact_number, name, tags, custom_fields, assigned_user_id, org_id, updated_at)
            VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6, $8::uuid, NOW())
            ON CONFLICT (wa_number, contact_number)
            DO UPDATE SET
              name = COALESCE(EXCLUDED.name, coexistence.contacts.name),
              tags = CASE
                WHEN jsonb_array_length($4::jsonb) = 0 THEN coexistence.contacts.tags
                ELSE (
                  SELECT COALESCE(jsonb_agg(elem), '[]'::jsonb)
                  FROM (
                    SELECT DISTINCT ON (COALESCE(elem->>'id', elem->>'name', elem::text)) elem
                    FROM jsonb_array_elements(COALESCE(coexistence.contacts.tags, '[]'::jsonb) || $4::jsonb) AS elem
                    ORDER BY COALESCE(elem->>'id', elem->>'name', elem::text)
                  ) s
                )
              END,
              custom_fields = COALESCE(coexistence.contacts.custom_fields, '{}'::jsonb) || $5::jsonb,
              assigned_user_id = CASE
                WHEN $7::boolean THEN $6
                ELSE COALESCE(coexistence.contacts.assigned_user_id, $6)
              END,
              org_id = COALESCE(coexistence.contacts.org_id, EXCLUDED.org_id),
              updated_at = NOW()
            RETURNING (xmax = 0) AS inserted
            """,
            clean_wa, phone, name, row_tags, row_custom_fields, target_assigned_user, admin_set_assign, org_id
        )

        if res and res.get("inserted"):
            imported += 1
        else:
            updated += 1

    return {"ok": True, "imported": imported, "updated": updated, "skipped": skipped, "total": len(rows)}

@router.post("/contacts/change-number")
async def change_number(payload: ChangeNumberRequest, tenant_ctx: dict = Depends(get_tenant_context)):
    user = tenant_ctx["user"]
    wa_number = normalize_phone(payload.waNumber)
    old_number = normalize_phone(payload.oldNumber)
    new_number = normalize_phone(payload.newNumber)

    if not wa_number or not old_number or not new_number:
        raise HTTPException(status_code=400, detail="waNumber, oldNumber and newNumber required")
    if len(new_number) < 7:
        raise HTTPException(status_code=400, detail="Enter a valid phone number (digits only, at least 7 digits)")

    await assert_contact_access(user, wa_number, old_number, tenant_ctx)

    if new_number == old_number:
        return {"ok": True, "contactNumber": new_number, "unchanged": True}

    async with db.pool.acquire() as conn:
        async with conn.transaction():
            src = await conn.fetchval(
                "SELECT 1 FROM coexistence.contacts WHERE wa_number = $1 AND contact_number = $2",
                wa_number, old_number
            )
            if not src:
                raise HTTPException(status_code=404, detail="Contact not found")

            clash = await conn.fetchval(
                "SELECT 1 FROM coexistence.contacts WHERE wa_number = $1 AND contact_number = $2",
                wa_number, new_number
            )
            if clash:
                raise HTTPException(status_code=409, detail="A contact with that number already exists for this WhatsApp number")

            await conn.execute("UPDATE coexistence.contacts SET contact_number = $3, updated_at = NOW() WHERE wa_number = $1 AND contact_number = $2", wa_number, old_number, new_number)
            await conn.execute("UPDATE coexistence.chat_history SET contact_number = $3 WHERE wa_number = $1 AND contact_number = $2", wa_number, old_number, new_number)
            await conn.execute("UPDATE coexistence.conversation_reads SET contact_number = $3 WHERE wa_number = $1 AND contact_number = $2", wa_number, old_number, new_number)
            await conn.execute("UPDATE coexistence.message_reactions SET contact_number = $3 WHERE wa_number = $1 AND contact_number = $2", wa_number, old_number, new_number)
            await conn.execute("UPDATE coexistence.automation_executions SET contact_number = $3 WHERE wa_number = $1 AND contact_number = $2", wa_number, old_number, new_number)
            await conn.execute("UPDATE coexistence.deals SET contact_number = $3 WHERE contact_wa_number = $1 AND contact_number = $2", wa_number, old_number, new_number)

    return {"ok": True, "contactNumber": new_number}

@router.delete("/contact")
async def delete_contact(
    waNumber: str = Query(...),
    contactNumber: str = Query(...),
    tenant_ctx: dict = Depends(get_tenant_context),
):
    await assert_contact_access(tenant_ctx["user"], waNumber, contactNumber, tenant_ctx)
    result = await db.execute(
        "DELETE FROM coexistence.contacts WHERE wa_number = $1 AND contact_number = $2",
        waNumber, contactNumber
    )
    return {"ok": True}

@router.get("/saved-contacts")
async def get_saved_contacts(waNumber: str = Query(...), tenant_ctx: dict = Depends(get_tenant_context)):
    user = tenant_ctx["user"]
    await assert_wa_access(user, waNumber, tenant_ctx)
    params = [waNumber]
    assign_filter = ""
    if not is_tenant_admin(user, tenant_ctx):
        params.append(user["id"])
        assign_filter = f"AND c.assigned_user_id = ${len(params)}"

    query = f"""
      SELECT c.contact_number, COALESCE(c.name, c.profile_name) AS name, c.tags, c.custom_fields, c.created_at, c.updated_at,
             c.assigned_user_id, u.display_name AS assigned_user_name, u.role AS assigned_user_role
      FROM coexistence.contacts c
      LEFT JOIN coexistence.forgecrm_users u ON u.id = c.assigned_user_id
      WHERE c.wa_number = $1 AND COALESCE(c.name, c.profile_name) IS NOT NULL AND COALESCE(c.name, c.profile_name) <> '' {assign_filter}
      ORDER BY COALESCE(c.name, c.profile_name) ASC
    """
    rows = await db.fetch(query, *params)
    out = []
    for r in rows:
        tags = r["tags"] if r["tags"] is not None else []
        if isinstance(tags, str):
            try:
                tags = json.loads(tags)
            except Exception:
                tags = []
        out.append({
            "contact_number": r["contact_number"],
            "name": r["name"],
            "tags": tags,
            "custom_fields": r["custom_fields"],
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
            "assigned_user_id": r["assigned_user_id"],
            "assigned_user_name": r["assigned_user_name"],
            "assigned_user_role": r["assigned_user_role"]
        })
    return out

@router.get("/contact")
async def get_single_contact(
    waNumber: str = Query(...),
    contactNumber: str = Query(...),
    tenant_ctx: dict = Depends(get_tenant_context),
):
    await assert_contact_access(tenant_ctx["user"], waNumber, contactNumber, tenant_ctx)
    row = await db.fetchrow(
        """
        SELECT c.contact_number, COALESCE(c.name, c.profile_name) AS name, c.tags, c.custom_fields, c.created_at, c.updated_at,
               c.assigned_user_id,
               u.display_name AS assigned_user_name,
               u.role AS assigned_user_role
        FROM coexistence.contacts c
        LEFT JOIN coexistence.forgecrm_users u ON u.id = c.assigned_user_id
        WHERE c.wa_number = $1 AND c.contact_number = $2
        LIMIT 1
        """,
        waNumber, contactNumber
    )
    if not row:
        return {"contact_number": contactNumber, "name": None, "tags": []}

    d = dict(row)
    tags = d.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except Exception:
            tags = []
    d["tags"] = tags
    if d.get("created_at"):
        d["created_at"] = d["created_at"].isoformat()
    if d.get("updated_at"):
        d["updated_at"] = d["updated_at"].isoformat()
    return d

@router.post("/messages/mark-read")
async def mark_read(payload: MarkReadRequest, tenant_ctx: dict = Depends(get_tenant_context)):
    await assert_contact_access(tenant_ctx["user"], payload.waNumber, payload.contactNumber, tenant_ctx)
    org_id = tenant_ctx["org_id"]
    await db.execute(
        """
        INSERT INTO coexistence.conversation_reads (wa_number, contact_number, last_read_at, org_id)
        VALUES ($1, $2, NOW(), $3::uuid)
        ON CONFLICT (wa_number, contact_number)
        DO UPDATE SET last_read_at = NOW(), org_id = COALESCE(coexistence.conversation_reads.org_id, EXCLUDED.org_id)
        """,
        payload.waNumber, payload.contactNumber, org_id
    )
    return {"ok": True}

@router.get("/messages")
async def get_messages(
    waNumber: str = Query(...),
    contactNumber: str = Query(...),
    page: int = Query(1),
    limit: int = Query(50),
    search: Optional[str] = "",
    direction: Optional[str] = "all",
    tenant_ctx: dict = Depends(get_tenant_context),
):
    await assert_contact_access(tenant_ctx["user"], waNumber, contactNumber, tenant_ctx)
    page_num = max(1, page)
    limit_num = min(200, max(1, limit))
    offset = (page_num - 1) * limit_num

    params = [waNumber, contactNumber]
    conditions = [
        "wa_number = $1",
        "contact_number = $2",
        f"timestamp >= NOW() - {DEFAULT_DATA_WINDOW}",
        "message_type <> 'status'"
    ]

    trimmed_search = (search or "").strip()[:200]
    if trimmed_search:
        params.append(f"%{trimmed_search}%")
        conditions.append(f"COALESCE(message_body, '') ILIKE ${len(params)}")

    if direction == "incoming":
        params.append("incoming")
        conditions.append(f"direction = ${len(params)}")
    elif direction == "outgoing":
        params.append("outgoing")
        conditions.append(f"direction = ${len(params)}")

    where_clause = " AND ".join(conditions)
    total = await db.fetchval(f"SELECT COUNT(*)::int FROM coexistence.chat_history WHERE {where_clause}", *params)

    params.extend([limit_num, offset])
    query = f"""
      SELECT * FROM coexistence.chat_history
      WHERE {where_clause}
      ORDER BY timestamp DESC
      LIMIT ${len(params) - 1} OFFSET ${len(params)}
    """
    rows = await db.fetch(query, *params)

    ids = [r["message_id"] for r in rows if r["message_id"]]
    rx_map = {}
    if ids:
        rx_rows = await db.fetch(
            "SELECT target_message_id, direction, emoji FROM coexistence.message_reactions WHERE target_message_id = ANY($1::text[])",
            ids
        )
        for rx in rx_rows:
            rx_map.setdefault(rx["target_message_id"], []).append({
                "emoji": rx["emoji"],
                "direction": rx["direction"]
            })

    shaped = []
    for r in rows:
        d = dict(r)
        d.pop("raw_payload", None)
        d["reactions"] = rx_map.get(d.get("message_id"), [])
        if d.get("timestamp"):
            d["timestamp"] = d["timestamp"].isoformat()
        if d.get("media_downloaded_at"):
            d["media_downloaded_at"] = d["media_downloaded_at"].isoformat()
        shaped.append(d)

    shaped.reverse()
    return {
        "messages": shaped,
        "total": total or 0,
        "page": page_num,
        "totalPages": (total + limit_num - 1) // limit_num if total else 0
    }

@router.get("/contact-names")
async def get_contact_names(waNumber: str = Query(...), tenant_ctx: dict = Depends(get_tenant_context)):
    user = tenant_ctx["user"]
    await assert_wa_access(user, waNumber, tenant_ctx)
    params = [waNumber]
    assign_filter = ""
    if not is_tenant_admin(user, tenant_ctx):
        params.append(user["id"])
        assign_filter = f"AND assigned_user_id = ${len(params)}"

    rows = await db.fetch(
        f"SELECT contact_number, COALESCE(name, profile_name) AS name FROM coexistence.contacts WHERE wa_number = $1 {assign_filter}",
        *params
    )
    return {r["contact_number"]: r["name"] for r in rows}

@router.get("/messages/window-status")
async def get_window_status(
    waNumber: str = Query(...),
    contactNumber: str = Query(...),
    tenant_ctx: dict = Depends(get_tenant_context),
):
    await assert_contact_access(tenant_ctx["user"], waNumber, contactNumber, tenant_ctx)
    acc, err = await resolve_account(from_phone_number=waNumber, org_id=tenant_ctx["org_id"])
    if err or not acc:
        return {"canSendFreeForm": False, "reason": err, "windowSeconds": SERVICE_WINDOW_SECONDS}

    secs = await seconds_since_last_incoming(acc["phoneNumberId"], contactNumber)
    return {
        "canSendFreeForm": secs is not None and secs <= SERVICE_WINDOW_SECONDS,
        "lastIncomingSecondsAgo": secs,
        "windowSeconds": SERVICE_WINDOW_SECONDS,
        "accountId": acc["id"],
        "accountName": acc["displayName"]
    }

@router.post("/messages/react")
async def react_message(payload: ReactMessageRequest, tenant_ctx: dict = Depends(get_tenant_context)):
    user = tenant_ctx["user"]
    from_num = payload.fromNumber.strip()
    to_num = payload.toNumber.strip()
    msg_id = payload.messageId.strip()
    emoji = (payload.emoji or "").strip()

    await assert_contact_access(user, from_num, to_num, tenant_ctx)
    acc, err = await resolve_account(from_phone_number=from_num, org_id=tenant_ctx["org_id"])
    if err or not acc:
        raise HTTPException(status_code=409, detail=err or "Account not found")

    secs = await seconds_since_last_incoming(acc["phoneNumberId"], to_num)
    if secs is None or secs > SERVICE_WINDOW_SECONDS:
        raise HTTPException(status_code=409, detail="Outside 24-hour customer service window.")

    clean_wa = normalize_phone(from_num)
    clean_to = normalize_phone(to_num)

    if emoji:
        await db.execute(
            """
            INSERT INTO coexistence.message_reactions
              (wa_number, contact_number, target_message_id, direction, emoji, updated_at)
            VALUES ($1, $2, $3, 'outgoing', $4, NOW())
            ON CONFLICT (target_message_id, direction)
            DO UPDATE SET emoji = EXCLUDED.emoji, updated_at = NOW()
            """,
            clean_wa, clean_to, msg_id, emoji
        )
    else:
        await db.execute(
            """
            DELETE FROM coexistence.message_reactions
            WHERE target_message_id = $1 AND direction = 'outgoing'
              AND wa_number = $2 AND contact_number = $3
            """,
            msg_id, clean_wa, clean_to
        )

    await enqueue_or_dispatch_send(
        kind="reaction",
        account=acc,
        to=clean_to,
        payload={"messageId": msg_id, "emoji": emoji}
    )

    return {"ok": True, "messageId": msg_id, "emoji": emoji, "direction": "outgoing"}

@router.post("/messages/star")
async def star_message(payload: StarMessageRequest, tenant_ctx: dict = Depends(get_tenant_context)):
    await assert_contact_access(tenant_ctx["user"], payload.waNumber, payload.contactNumber, tenant_ctx)
    clean_wa = normalize_phone(payload.waNumber)
    clean_to = normalize_phone(payload.contactNumber)

    res = await db.execute(
        """
        UPDATE coexistence.chat_history SET starred = $1
        WHERE message_id = $2 AND wa_number = $3 AND contact_number = $4
        """,
        bool(payload.starred), payload.messageId, clean_wa, clean_to
    )
    if res.endswith(" 0"):
        raise HTTPException(status_code=404, detail="Message not found")
    return {"ok": True, "messageId": payload.messageId, "starred": bool(payload.starred)}

@router.post("/messages/send", status_code=202)
async def send_message(payload: SendMessageRequest, tenant_ctx: dict = Depends(get_tenant_context)):
    user = tenant_ctx["user"]
    from_num = payload.fromNumber.strip()
    to_num = payload.toNumber.strip()
    text = payload.text.strip()

    if not from_num or not to_num or not text:
        raise HTTPException(status_code=400, detail="fromNumber, toNumber, text required")
    if len(text) > 4096:
        raise HTTPException(status_code=400, detail="Message too long (max 4096 characters)")

    await assert_contact_access(user, from_num, to_num, tenant_ctx)
    acc, err = await resolve_account(from_phone_number=from_num, org_id=tenant_ctx["org_id"])
    if err or not acc:
        raise HTTPException(status_code=400, detail=err or "Account lookup failed")

    secs = await seconds_since_last_incoming(acc["phoneNumberId"], to_num)
    if secs is None or secs > SERVICE_WINDOW_SECONDS:
        raise HTTPException(
            status_code=409,
            detail="Outside 24-hour customer service window. Send an approved template instead."
        )

    ctx_id = sanitize_context_id(payload.contextMessageId)
    local_id = await insert_pending_row(
        account=acc,
        to_number=to_num,
        message_type="text",
        message_body=text,
        context_message_id=ctx_id
    )

    has_link = bool(re.search(r"https?://\S+", text, re.IGNORECASE))
    await enqueue_or_dispatch_send(
        kind="text",
        account=acc,
        to=to_num,
        local_message_id=local_id,
        payload={"body": text, "previewUrl": has_link, "contextMessageId": ctx_id}
    )

    return {"ok": True, "messageId": local_id, "status": "sending"}

@router.post("/messages/send-media", status_code=202)
async def send_media_msg(
    fromNumber: str = Form(...),
    toNumber: str = Form(...),
    caption: Optional[str] = Form(""),
    contextMessageId: Optional[str] = Form(None),
    file: UploadFile = File(...),
    tenant_ctx: dict = Depends(get_tenant_context),
):
    await assert_contact_access(tenant_ctx["user"], fromNumber, toNumber, tenant_ctx)
    acc, err = await resolve_account(from_phone_number=fromNumber, org_id=tenant_ctx["org_id"])
    if err or not acc:
        raise HTTPException(status_code=400, detail=err or "Account not found")

    secs = await seconds_since_last_incoming(acc["phoneNumberId"], toNumber)
    if secs is None or secs > SERVICE_WINDOW_SECONDS:
        raise HTTPException(status_code=409, detail="Outside 24-hour customer service window.")

    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="file required")

    mime = file.content_type or "application/octet-stream"
    kind = "document"
    if mime.startswith("image/"):
        kind = "image"
    elif mime.startswith("video/"):
        kind = "video"
    elif mime.startswith("audio/"):
        kind = "audio"

    from app.integrations.meta_client import upload_media
    try:
        media_id = await upload_media(
            access_token=acc["accessToken"],
            phone_number_id=acc["phoneNumberId"],
            file_bytes=file_bytes,
            mime_type=mime,
            filename=file.filename
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Meta upload error: {e}")

    ctx_id = sanitize_context_id(contextMessageId)
    local_id = await insert_pending_row(
        account=acc,
        to_number=toNumber,
        message_type=kind,
        message_body=caption or file.filename,
        media_mime=mime,
        context_message_id=ctx_id
    )

    ext = (file.filename or "").split(".")[-1].lower() if "." in (file.filename or "") else "bin"
    abs_path, size = await persist_outbound_media(
        account_digits=normalize_phone(acc.get("displayPhoneNumber")),
        message_id=local_id,
        file_bytes=file_bytes,
        ext=ext,
        mime_type=mime,
    )

    await db.execute(
        """
        UPDATE coexistence.chat_history
        SET media_storage_path = $1, media_status = 'stored',
            media_size_bytes = $2, media_filename = $3,
            media_downloaded_at = NOW()
        WHERE message_id = $4
        """,
        abs_path, size, file.filename, local_id
    )

    await enqueue_or_dispatch_send(
        kind="media",
        account=acc,
        to=toNumber,
        local_message_id=local_id,
        payload={
            "type": kind,
            "mediaId": media_id,
            "caption": caption or None,
            "filename": file.filename if kind == "document" else None,
            "contextMessageId": ctx_id
        }
    )

    return {"ok": True, "messageId": local_id, "status": "sending", "mediaId": media_id}
