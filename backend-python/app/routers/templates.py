import re
import json
import httpx
import time
import logging
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, HTTPException, Depends, Query, UploadFile, File, Form, Request
from pydantic import BaseModel, Field

from app.core.database import db
from app.middleware.auth import get_current_user, require_permission
from app.middleware.tenant import get_tenant_context, get_optional_tenant_context
from app.services.whatsapp_service import get_account_with_token
from app.services.account_health import mark_account_health
from app.integrations import meta_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/templates", tags=["Templates"])

def extract_vars(t: Optional[str]) -> List[str]:
    if not t:
        return []
    matches = re.findall(r"\{\{(\d+)\}\}", t)
    seen = set()
    res = []
    for m in matches:
        if m not in seen:
            seen.add(m)
            res.append(m)
    res.sort(key=lambda x: int(x))
    return res

def name_ok(n: str) -> bool:
    return bool(re.match(r"^[a-z0-9_]+$", n))

def run_validation(data: dict) -> Dict[str, str]:
    e = {}
    name = data.get("name")
    body = data.get("body")
    header_type = data.get("header_type")
    header_text = data.get("header_text")
    media_handle = data.get("media_handle")
    footer = data.get("footer")
    buttons = data.get("buttons") or []
    samples = data.get("samples") or {}
    category = data.get("category")
    code_expiry = data.get("code_expiry_minutes")

    if not name or not name.strip():
        e["name"] = "Template name is required"
    elif not name_ok(name):
        e["name"] = "Only lowercase letters, numbers, underscores"
    elif len(name) > 512:
        e["name"] = "Max 512 characters"

    if not body or not body.strip():
        e["body"] = "Body text is required"

    hv = extract_vars(header_text) if header_type == "TEXT" else []
    if len(hv) > 1:
        e["headerVars"] = "Header allows only 1 variable — {{1}}"
    if header_text and len(header_text) > 60:
        e["headerTextLen"] = "Header text max 60 characters"

    if header_type in ("IMAGE", "VIDEO", "DOCUMENT") and not (media_handle or "").strip():
        e["mediaHandle"] = "Meta file handle required for media header"

    if extract_vars(footer):
        e["footer"] = "Footer cannot contain variables"
    if footer and len(footer) > 60:
        e["footerLen"] = "Footer max 60 characters"

    bv = extract_vars(body)
    miss = [v for v in bv if not (samples.get(v) or "").strip()]
    if miss:
        e["bodySamples"] = f"Fill samples for: {', '.join(f'{{{{{v}}}}}' for v in miss)}"
    if hv and not (samples.get(hv[0]) or "").strip():
        e["headerSamples"] = f"Fill sample for header {{{{{hv[0]}}}}}"

    url_btns = [b for b in buttons if b.get("type") == "URL"]
    phone_btns = [b for b in buttons if b.get("type") == "PHONE_NUMBER"]
    if len(url_btns) > 2:
        e["btnMaxUrl"] = "Max 2 URL buttons"
    if len(phone_btns) > 1:
        e["btnMaxPhone"] = "Max 1 phone button"

    for i, btn in enumerate(buttons):
        if not (btn.get("text") or "").strip() and btn.get("type") != "OTP":
            e[f"btn_text_{i}"] = "Button text required"
        if btn.get("type") == "URL":
            val = btn.get("value") or ""
            if val and not val.startswith("https://"):
                e[f"btn_url_{i}"] = "URL must start with https://"
            if extract_vars(val) and not (btn.get("urlSample") or "").strip():
                e[f"btn_urlsample_{i}"] = "Sample URL required for dynamic URL variable"
        if btn.get("type") == "PHONE_NUMBER" and btn.get("value"):
            clean = re.sub(r"[\s\-()]", "", btn.get("value") or "")
            if not re.match(r"^\+\d{7,15}$", clean):
                e[f"btn_phone_{i}"] = "Use E.164 format: +919876543210"

    if category == "AUTHENTICATION" and code_expiry is not None and str(code_expiry).strip():
        try:
            n = int(code_expiry)
            if n < 1 or n > 90:
                e["codeExpiry"] = "Expiry must be 1–90 minutes"
        except ValueError:
            e["codeExpiry"] = "Expiry must be 1–90 minutes"

    return e

def _get_sample_value(samples: Any, key: str, default: str) -> str:
    if not isinstance(samples, dict):
        return default
    val = samples.get(str(key))
    if (val is None or val == "") and str(key).isdigit():
        val = samples.get(int(key))
    if val is None or val == "":
        return default
    return str(val)

def _match_template(templates: List[dict], name: str, lang: str) -> Optional[dict]:
    """Find matching template on Meta by name and language (exact or en <-> en_US)."""
    for m in templates:
        if m.get("name") == name and m.get("language") == lang:
            return m
    lang_base = (lang or "").lower().split("_")[0]
    for m in templates:
        m_lang_base = (m.get("language") or "").lower().split("_")[0]
        if m.get("name") == name and m_lang_base == lang_base:
            return m
    return None

def build_payload(data: dict) -> dict:
    name = (data.get("name") or "").strip()
    category = (data.get("category") or "").strip()
    language = (data.get("language") or "").strip()
    header_type = data.get("header_type") or "NONE"
    header_text = data.get("header_text")
    media_handle = data.get("media_handle")
    body = data.get("body") or ""
    footer = data.get("footer")
    buttons = data.get("buttons") or []
    samples = data.get("samples") or {}
    security_rec = data.get("security_recommendation")
    code_expiry = data.get("code_expiry_minutes")
    allow_cat_change = data.get("allow_category_change")

    if isinstance(buttons, str):
        try:
            buttons = json.loads(buttons)
        except Exception:
            buttons = []

    if isinstance(samples, str):
        try:
            samples = json.loads(samples)
        except Exception:
            samples = {}

    components = []

    if header_type != "NONE":
        hc = {"type": "HEADER", "format": header_type}
        if header_type == "TEXT":
            hc["text"] = header_text
            hv = extract_vars(header_text)
            if hv:
                hc["example"] = {"header_text": [_get_sample_value(samples, hv[0], "Sample")]}
        else:
            if media_handle:
                hc["example"] = {"header_handle": [media_handle]}
        components.append(hc)

    bc = {"type": "BODY", "text": body}
    if security_rec and category == "AUTHENTICATION":
        bc["add_security_recommendation"] = True
    bv = extract_vars(body)
    if bv:
        bc["example"] = {"body_text": [[_get_sample_value(samples, v, f"sample_{v}") for v in bv]]}
    components.append(bc)

    if category != "AUTHENTICATION" and footer:
        components.append({"type": "FOOTER", "text": footer})
    if category == "AUTHENTICATION" and code_expiry:
        try:
            exp_int = int(code_expiry)
            components.append({"type": "FOOTER", "code_expiration_minutes": exp_int})
        except (ValueError, TypeError):
            pass

    if buttons:
        btns = []
        for b in buttons:
            if not isinstance(b, dict):
                continue
            b_type = b.get("type")
            if b_type == "OTP":
                item = {
                    "type": "OTP",
                    "otp_type": b.get("otpType") or "COPY_CODE",
                    "text": b.get("text") or "Copy Code"
                }
                if b.get("otpType") == "ONE_TAP":
                    item["autofill_text"] = "Autofill"
                    item["package_name"] = b.get("packageName") or ""
                    item["signature_hash"] = b.get("signatureHash") or ""
                btns.append(item)
            elif b_type == "URL":
                item = {"type": "URL", "text": b.get("text"), "url": b.get("value")}
                if extract_vars(b.get("value")):
                    item["example"] = [b.get("urlSample") or b.get("value")]
                btns.append(item)
            elif b_type == "PHONE_NUMBER":
                btns.append({"type": "PHONE_NUMBER", "text": b.get("text"), "phone_number": b.get("value")})
            elif b_type == "COPY_CODE":
                btns.append({"type": "COPY_CODE", "example": [b.get("value") or "PROMO50"]})
            else:
                btns.append({"type": "QUICK_REPLY", "text": b.get("text")})
        if btns:
            components.append({"type": "BUTTONS", "buttons": btns})

    payload = {
        "name": name,
        "language": language,
        "category": category,
        "components": components
    }
    if allow_cat_change is not None and category != "AUTHENTICATION":
        payload["allow_category_change"] = bool(allow_cat_change)

    return payload

def shape_template(r: dict) -> dict:
    d = dict(r)
    for dt_col in ("created_at", "updated_at", "submitted_at", "last_synced_at"):
        if d.get(dt_col):
            d[dt_col] = d[dt_col].isoformat()
    return d

def map_meta_status(status: Optional[str]) -> str:
    s = (status or "PENDING").upper()
    if s in ("APPROVED", "ACTIVE"):
        return "APPROVED"
    if s == "REJECTED":
        return "REJECTED"
    if s in ("PAUSED", "DISABLED", "DRAFT"):
        return s
    return "SUBMITTED"

async def _find_meta_template(acc: dict, name: str, lang: str, meta_template_id: Optional[str] = None) -> Optional[dict]:
    """Find a template on Meta by ID first, then by list_templates matching exact name and language."""
    if meta_template_id:
        try:
            m = await meta_client.get_template(str(meta_template_id), acc["accessToken"])
            if m:
                return m
        except Exception:
            pass

    meta_list = await meta_client.list_templates(acc["wabaId"], acc["accessToken"], name=name)
    if meta_template_id:
        match = next((m for m in meta_list if str(m.get("id")) == str(meta_template_id)), None)
        if match:
            return match
    match = _match_template(meta_list, name, lang)
    if match:
        return match

    meta_list_all = await meta_client.list_templates(acc["wabaId"], acc["accessToken"])
    if meta_template_id:
        match = next((m for m in meta_list_all if str(m.get("id")) == str(meta_template_id)), None)
        if match:
            return match
    return _match_template(meta_list_all, name, lang)

@router.get("")
async def list_templates(
    accountId: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    tenant_ctx: dict = Depends(get_optional_tenant_context)
):
    org_id = tenant_ctx.get("org_id")
    if not org_id:
        return []
    where = []
    params = []

    if org_id:
        params.append(org_id)
        where.append(f"(t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)")

    if accountId == "unassigned":
        where.append("t.whatsapp_account_id IS NULL")
    elif accountId:
        params.append(int(accountId))
        where.append(f"t.whatsapp_account_id = ${len(params)}")

    if status and status != "all":
        params.append(status)
        where.append(f"t.status = ${len(params)}")

    if q and q.strip():
        params.append(f"%{q.strip().lower()}%")
        where.append(f"(lower(t.name) LIKE ${len(params)} OR lower(t.body) LIKE ${len(params)})")

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    query = f"""
      SELECT t.id, t.name, t.category, t.language, t.header_type, t.header_text, t.media_handle,
             t.header_media_library_id, t.body, t.footer,
             t.buttons, t.samples, t.security_recommendation, t.code_expiry_minutes,
             t.allow_category_change, t.status, t.meta_template_id, t.submitted_at,
             t.quality_score, t.rejection_reason, t.previous_category, t.last_synced_at,
             t.template_group_key,
             t.created_at, t.updated_at,
             t.whatsapp_account_id AS "whatsappAccountId",
             wa.display_name AS "whatsappAccountName",
             wa.display_phone_number AS "whatsappAccountPhone",
             (SELECT COUNT(*) FROM coexistence.broadcasts WHERE template_id = t.id)::int AS "broadcastCount",
             (SELECT COUNT(*) FROM coexistence.broadcast_logs bl
               JOIN coexistence.broadcasts b ON b.id = bl.broadcast_id
              WHERE b.template_id = t.id AND bl.action = 'BROADCAST')::int AS "sendCount"
      FROM coexistence.message_templates t
      LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
      {where_sql}
      ORDER BY t.updated_at DESC
    """
    rows = await db.fetch(query, *params)
    return [shape_template(dict(r)) for r in rows]

@router.get("/{template_id}")
async def get_template(template_id: int, tenant_ctx: dict = Depends(get_tenant_context)):
    org_id = tenant_ctx.get("org_id")
    where_org = ""
    params = [template_id]
    if org_id:
        params.append(org_id)
        where_org = f"AND (t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)"

    query = f"""
      SELECT t.id, t.name, t.category, t.language, t.header_type, t.header_text, t.media_handle,
             t.header_media_library_id, t.body, t.footer,
             t.buttons, t.samples, t.security_recommendation, t.code_expiry_minutes,
             t.allow_category_change, t.status, t.meta_template_id, t.submitted_at,
             t.quality_score, t.rejection_reason, t.previous_category, t.last_synced_at,
             t.template_group_key,
             t.created_at, t.updated_at,
             t.whatsapp_account_id AS "whatsappAccountId",
             wa.display_name AS "whatsappAccountName",
             wa.display_phone_number AS "whatsappAccountPhone",
             (SELECT COUNT(*) FROM coexistence.broadcasts WHERE template_id = t.id)::int AS "broadcastCount",
             (SELECT COUNT(*) FROM coexistence.broadcast_logs bl
               JOIN coexistence.broadcasts b ON b.id = bl.broadcast_id
              WHERE b.template_id = t.id AND bl.action = 'BROADCAST')::int AS "sendCount"
      FROM coexistence.message_templates t
      LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
      WHERE t.id = $1 {where_org}
    """
    row = await db.fetchrow(query, *params)
    if not row:
        raise HTTPException(status_code=404, detail="Template not found")
    return shape_template(dict(row))

@router.post("", status_code=201)
async def create_template(
    request: Request,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    org_id = tenant_ctx.get("org_id")
    data = await request.json()
    errors = run_validation(data)
    if errors:
        raise HTTPException(status_code=400, detail={"error": "Validation failed", "errors": errors})

    wa_id = data.get("whatsappAccountId")
    if wa_id:
        if org_id:
            wa_acc = await db.fetchrow(
                "SELECT id FROM coexistence.whatsapp_accounts WHERE id = $1 AND org_id = $2::uuid",
                wa_id, org_id
            )
            if not wa_acc:
                raise HTTPException(status_code=403, detail="WhatsApp account does not belong to your organization")
        dup = await db.fetchval(
            """
            SELECT id FROM coexistence.message_templates
            WHERE whatsapp_account_id = $1 AND lower(name) = lower($2) AND language = $3
            LIMIT 1
            """,
            wa_id, data["name"], data["language"]
        )
        if dup:
            raise HTTPException(
                status_code=409,
                detail=f"A template with name \"{data['name']}\" in language \"{data['language']}\" already exists on this WhatsApp Account."
            )

    row = await db.fetchrow(
        """
        INSERT INTO coexistence.message_templates
         (name, category, language, header_type, header_text, media_handle, body, footer,
          buttons, samples, security_recommendation, code_expiry_minutes, allow_category_change, status,
          whatsapp_account_id, template_group_key, header_media_library_id, org_id)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18::uuid)
        RETURNING *
        """,
        data["name"], data["category"], data["language"], data.get("header_type") or "NONE",
        data.get("header_text"), data.get("media_handle"), data["body"],
        data.get("footer"), data.get("buttons") or [], data.get("samples") or {},
        bool(data.get("security_recommendation")), data.get("code_expiry_minutes"),
        data.get("allow_category_change") is not False, "DRAFT",
        wa_id, str(data["name"]).lower(),
        data.get("header_media_library_id"),
        org_id
    )
    return shape_template(dict(row))

@router.put("/{template_id}")
async def update_template(
    template_id: int,
    request: Request,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    org_id = tenant_ctx.get("org_id")
    params = [template_id]
    where_org = ""
    if org_id:
        params.append(org_id)
        where_org = f"AND (t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)"

    tpl = await db.fetchrow(
        f"""
        SELECT t.* FROM coexistence.message_templates t
        LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
        WHERE t.id = $1 {where_org}
        """,
        *params
    )
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")

    if tpl["status"] in ("SUBMITTED", "PENDING"):
        raise HTTPException(status_code=409, detail="Template is under Meta review — wait for approval/rejection before editing")
    if tpl["status"] == "DISABLED":
        raise HTTPException(status_code=409, detail="DISABLED templates cannot be edited — duplicate and resubmit instead")

    data = await request.json()
    errors = run_validation(data)
    if errors:
        raise HTTPException(status_code=400, detail={"error": "Validation failed", "errors": errors})

    is_approved_edit = tpl["status"] in ("APPROVED", "PAUSED")
    if is_approved_edit:
        if data.get("name") and data["name"] != tpl["name"]:
            raise HTTPException(status_code=400, detail="Cannot rename an APPROVED template — duplicate it instead")
        if data.get("language") and data["language"] != tpl["language"]:
            raise HTTPException(status_code=400, detail="Cannot change language on an APPROVED template — add a translation instead")

    new_status = "DRAFT"
    wa_id = data.get("whatsappAccountId", tpl["whatsapp_account_id"])
    if wa_id and org_id:
        wa_acc = await db.fetchrow("SELECT id FROM coexistence.whatsapp_accounts WHERE id = $1 AND org_id = $2::uuid", wa_id, org_id)
        if not wa_acc:
            raise HTTPException(status_code=403, detail="WhatsApp account does not belong to your organization")

    if is_approved_edit:
        if not wa_id or not tpl.get("meta_template_id"):
            raise HTTPException(status_code=400, detail="Template missing account link or Meta ID — cannot edit at Meta")
        account = await get_account_with_token(wa_id)
        if not account or not account.get("accessToken"):
            raise HTTPException(status_code=400, detail="WhatsApp account credentials missing")
        payload = build_payload(data)
        try:
            await meta_client.edit_template(account["wabaId"], account["accessToken"], tpl["meta_template_id"], payload)
            new_status = "SUBMITTED"
            await mark_account_health(account["id"], "healthy")
        except Exception as err:
            await mark_account_health(account["id"], "unknown_error", str(err))
            raise HTTPException(status_code=400, detail=f"Meta edit failed: {err}")

    row = await db.fetchrow(
        """
        UPDATE coexistence.message_templates
        SET name = $1, category = $2, language = $3, header_type = $4, header_text = $5,
            media_handle = $6, body = $7, footer = $8, buttons = $9, samples = $10,
            security_recommendation = $11, code_expiry_minutes = $12,
            allow_category_change = $13, status = $14, whatsapp_account_id = $15,
            template_group_key = $16, header_media_library_id = $17,
            meta_template_id = CASE WHEN $19::boolean THEN NULL ELSE meta_template_id END,
            updated_at = NOW()
        WHERE id = $18
        RETURNING *
        """,
        data.get("name", tpl["name"]), data.get("category", tpl["category"]),
        data.get("language", tpl["language"]), data.get("header_type") or "NONE",
        data.get("header_text"), data.get("media_handle"), data["body"],
        data.get("footer"), data.get("buttons") or [], data.get("samples") or {},
        bool(data.get("security_recommendation")), data.get("code_expiry_minutes"),
        data.get("allow_category_change") is not False, new_status,
        wa_id, str(data.get("name", tpl["name"])).lower(),
        data.get("header_media_library_id"),
        template_id,
        new_status == "DRAFT" and not is_approved_edit
    )
    return shape_template(dict(row))

@router.post("/{template_id}/duplicate")
async def duplicate_template(
    template_id: int,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    org_id = tenant_ctx.get("org_id")
    where_org = ""
    params = [template_id]
    if org_id:
        params.append(org_id)
        where_org = f"AND (t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)"

    tpl = await db.fetchrow(
        f"""
        SELECT t.* FROM coexistence.message_templates t
        LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
        WHERE t.id = $1 {where_org}
        """,
        *params
    )
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")

    new_name = f"{tpl['name']}_copy_{int(time.time())}"[:512]
    row = await db.fetchrow(
        """
        INSERT INTO coexistence.message_templates
         (name, category, language, header_type, header_text, media_handle, body, footer,
          buttons, samples, security_recommendation, code_expiry_minutes, allow_category_change, status,
          whatsapp_account_id, template_group_key, header_media_library_id, org_id)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,'DRAFT',$14,$15,$16,$17::uuid)
        RETURNING *
        """,
        new_name, tpl["category"], tpl["language"], tpl["header_type"],
        tpl["header_text"], tpl["media_handle"], tpl["body"],
        tpl["footer"], tpl["buttons"] or [], tpl["samples"] or {},
        tpl["security_recommendation"], tpl["code_expiry_minutes"],
        tpl["allow_category_change"], tpl["whatsapp_account_id"],
        new_name.lower(), tpl["header_media_library_id"], org_id or tpl.get("org_id")
    )
    return shape_template(dict(row))

@router.delete("/{template_id}")
async def delete_template(
    template_id: int,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    org_id = tenant_ctx.get("org_id")
    where_org = ""
    params = [template_id]
    if org_id:
        params.append(org_id)
        where_org = f"AND (t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)"

    row = await db.fetchrow(
        f"""
        SELECT t.* FROM coexistence.message_templates t
        LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
        WHERE t.id = $1 {where_org}
        """,
        *params
    )
    if not row:
        raise HTTPException(status_code=404, detail="Template not found")

    if row.get("whatsapp_account_id") and row.get("status") in ("APPROVED", "SUBMITTED", "PENDING", "PAUSED"):
        acc = await get_account_with_token(row["whatsapp_account_id"])
        if acc and acc.get("wabaId") and acc.get("accessToken"):
            try:
                await meta_client.delete_template(acc["wabaId"], acc["accessToken"], row["name"])
            except Exception as e:
                logger.warning(f"[templates] Meta delete error (ignoring to delete local): {e}")

    await db.execute("DELETE FROM coexistence.message_templates WHERE id = $1", template_id)
    return {"ok": True}

@router.post("/{template_id}/submit")
async def submit_template_endpoint(
    template_id: int,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    org_id = tenant_ctx.get("org_id")
    where_org = ""
    params = [template_id]
    if org_id:
        params.append(org_id)
        where_org = f"AND (t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)"

    tpl = await db.fetchrow(
        f"""
        SELECT t.* FROM coexistence.message_templates t
        LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
        WHERE t.id = $1 {where_org}
        """,
        *params
    )
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")

    wa_id = tpl["whatsapp_account_id"]
    if not wa_id:
        raise HTTPException(status_code=400, detail="Template must be linked to a WhatsApp Account before submitting")

    acc = await get_account_with_token(wa_id)
    if not acc or not acc.get("accessToken") or not acc.get("wabaId"):
        raise HTTPException(status_code=400, detail="WhatsApp Account credentials missing")

    # Only short-circuit if status is under review or already approved
    if tpl.get("meta_template_id") and tpl.get("status") in ("SUBMITTED", "PENDING", "APPROVED"):
        try:
            m = await meta_client.get_template(str(tpl["meta_template_id"]), acc["accessToken"])
            if m:
                m_status = map_meta_status(m.get("status"))
                rej_reason = None if m_status == "APPROVED" else m.get("rejected_reason")
                row = await db.fetchrow(
                    """
                    UPDATE coexistence.message_templates
                    SET status = $1, quality_score = $2,
                        rejection_reason = $3,
                        submitted_at = COALESCE(submitted_at, NOW()), updated_at = NOW(),
                        last_synced_at = NOW()
                    WHERE id = $4
                    RETURNING *
                    """,
                    m_status,
                    m.get("quality_score", {}).get("score") if isinstance(m.get("quality_score"), dict) else m.get("quality_score"),
                    rej_reason,
                    template_id
                )
                await mark_account_health(acc["id"], "healthy")
                return shape_template(dict(row))
        except Exception as e:
            logger.info(f"[templates] meta_template_id check before submit failed: {e}")

    payload = build_payload(dict(tpl))
    try:
        res = await meta_client.submit_template(acc["wabaId"], acc["accessToken"], payload)
        meta_id = str(res.get("id") or "")
        meta_status = map_meta_status(res.get("status"))
        row = await db.fetchrow(
            """
            UPDATE coexistence.message_templates
            SET status = $1, meta_template_id = COALESCE(NULLIF($2, ''), meta_template_id),
                submitted_at = NOW(), updated_at = NOW(),
                last_synced_at = NOW()
            WHERE id = $3
            RETURNING *
            """,
            meta_status, meta_id, template_id
        )
        await mark_account_health(acc["id"], "healthy")
        return shape_template(dict(row))
    except Exception as err:
        err_msg = str(err)
        logger.warning(f"[templates] Meta submission error for template {template_id} ({tpl['name']}): {err_msg}")

        # Only reconcile if Meta explicitly indicates a duplicate / already exists
        is_dup = False
        if isinstance(err, meta_client.MetaAPIError) and err.is_duplicate:
            is_dup = True
        elif any(k in err_msg.lower() for k in ("already exists", "duplicate")):
            is_dup = True

        if is_dup:
            try:
                match = await _find_meta_template(acc, tpl["name"], tpl["language"], tpl.get("meta_template_id"))
                if match:
                    logger.info(f"[templates] Reconciled matching template on Meta for {tpl['name']}: {match.get('id')}")
                    m_status = map_meta_status(match.get("status"))
                    m_id = str(match.get("id") or "")
                    rej_reason = None if m_status == "APPROVED" else match.get("rejected_reason")
                    row = await db.fetchrow(
                        """
                        UPDATE coexistence.message_templates
                        SET status = $1,
                            meta_template_id = COALESCE(NULLIF(meta_template_id, ''), NULLIF($2, '')),
                            quality_score = $3,
                            rejection_reason = $4,
                            submitted_at = COALESCE(submitted_at, NOW()), updated_at = NOW(),
                            last_synced_at = NOW()
                        WHERE id = $5
                        RETURNING *
                        """,
                        m_status, m_id,
                        match.get("quality_score", {}).get("score") if isinstance(match.get("quality_score"), dict) else match.get("quality_score"),
                        rej_reason,
                        template_id
                    )
                    await mark_account_health(acc["id"], "healthy")
                    return shape_template(dict(row))
            except Exception as sync_err:
                logger.warning(f"[templates] auto-sync fallback failed: {sync_err}")

        is_auth = (getattr(err, "status_code", None) == 401) or any(k in err_msg for k in ("401", "190", "expired"))
        if is_auth:
            await mark_account_health(acc["id"], "invalid_token", err_msg)
        raise HTTPException(status_code=400, detail=err_msg)

@router.post("/{template_id}/sync")
async def sync_template_endpoint(
    template_id: int,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    org_id = tenant_ctx.get("org_id")
    where_org = ""
    params = [template_id]
    if org_id:
        params.append(org_id)
        where_org = f"AND (t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)"

    tpl = await db.fetchrow(
        f"""
        SELECT t.* FROM coexistence.message_templates t
        LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
        WHERE t.id = $1 {where_org}
        """,
        *params
    )
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")

    wa_id = tpl["whatsapp_account_id"]
    if not wa_id:
        return shape_template(dict(tpl))

    acc = await get_account_with_token(wa_id)
    if not acc or not acc.get("accessToken") or not acc.get("wabaId"):
        return shape_template(dict(tpl))

    try:
        match = await _find_meta_template(acc, tpl["name"], tpl["language"], tpl.get("meta_template_id"))
        if match:
            local_status = map_meta_status(match.get("status", tpl["status"]))
            rej_reason = None if local_status == "APPROVED" else match.get("rejected_reason")
            row = await db.fetchrow(
                """
                UPDATE coexistence.message_templates
                SET status = $1, quality_score = $2,
                    rejection_reason = $3,
                    previous_category = $4,
                    meta_template_id = COALESCE(NULLIF($5, ''), meta_template_id),
                    last_synced_at = NOW(), updated_at = NOW()
                WHERE id = $6
                RETURNING *
                """,
                local_status,
                match.get("quality_score", {}).get("score") if isinstance(match.get("quality_score"), dict) else match.get("quality_score"),
                rej_reason,
                match.get("previous_category"),
                str(match.get("id") or ""),
                template_id
            )
            return shape_template(dict(row))
    except Exception as e:
        logger.error(f"[templates] sync error: {e}")

    return shape_template(dict(tpl))

class BulkSubmitRequest(BaseModel):
    ids: List[int] = Field(default=[], min_length=1, max_length=50)

@router.post("/bulk-submit")
async def bulk_submit_templates_endpoint(
    body: BulkSubmitRequest,
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    ids = body.ids or []
    succeeded = 0
    failed = 0
    errors = []
    for tid in ids:
        try:
            await submit_template_endpoint(tid, tenant_ctx, user)
            succeeded += 1
        except Exception as e:
            failed += 1
            errors.append({"id": tid, "error": str(e)})
    return {
        "total": len(ids),
        "succeeded": succeeded,
        "failed": failed,
        "errors": errors
    }

@router.post("/sync-all")
async def sync_all_templates_endpoint(
    tenant_ctx: dict = Depends(get_tenant_context),
    user: dict = Depends(require_permission("template-builder"))
):
    org_id = tenant_ctx.get("org_id")
    if org_id:
        accounts = await db.fetch("SELECT id FROM coexistence.whatsapp_accounts WHERE is_active = true AND org_id = $1::uuid", org_id)
    else:
        accounts = await db.fetch("SELECT id FROM coexistence.whatsapp_accounts WHERE is_active = true")

    total_synced = 0
    for a in accounts:
        acc = await get_account_with_token(a["id"])
        if not acc or not acc.get("accessToken") or not acc.get("wabaId"):
            continue
        try:
            meta_list = await meta_client.list_templates(acc["wabaId"], acc["accessToken"])
            for m in meta_list:
                m_name = m.get("name")
                m_lang = m.get("language")
                m_status = m.get("status")
                m_id = str(m.get("id") or "")
                if m_name and m_lang and m_status:
                    local_status = map_meta_status(m_status)
                    q_score = m.get("quality_score", {}).get("score") if isinstance(m.get("quality_score"), dict) else m.get("quality_score")
                    rej_reason = None if local_status == "APPROVED" else m.get("rejected_reason")

                    res = await db.execute(
                        """
                        UPDATE coexistence.message_templates
                        SET status = $1,
                            quality_score = $2,
                            rejection_reason = $3,
                            meta_template_id = COALESCE(NULLIF($4, ''), meta_template_id),
                            whatsapp_account_id = COALESCE(whatsapp_account_id, $5),
                            last_synced_at = NOW(), updated_at = NOW()
                        WHERE ($8::uuid IS NULL OR org_id = $8::uuid OR whatsapp_account_id = $5)
                          AND (
                            (meta_template_id = $4 AND $4 != '')
                            OR (
                              (whatsapp_account_id = $5 OR (whatsapp_account_id IS NULL AND ($8::uuid IS NULL OR org_id = $8::uuid)))
                              AND lower(name) = lower($6)
                              AND (lower(language) = lower($7) OR split_part(lower(language), '_', 1) = split_part(lower($7), '_', 1))
                            )
                          )
                        """,
                        local_status,
                        q_score,
                        rej_reason,
                        m_id,
                        acc["id"],
                        m_name,
                        m_lang,
                        org_id
                    )
                    if res and res.startswith("UPDATE "):
                        total_synced += int(res.split(" ")[1])
        except Exception as e:
            logger.error(f"[templates] sync_all for account {acc['id']} failed: {e}")

    return {"ok": True, "synced": total_synced}

@router.get("/{template_id}/payload")
async def preview_template_payload(template_id: int, tenant_ctx: dict = Depends(get_tenant_context)):
    org_id = tenant_ctx.get("org_id")
    where_org = ""
    params = [template_id]
    if org_id:
        params.append(org_id)
        where_org = f"AND (t.org_id = ${len(params)}::uuid OR wa.org_id = ${len(params)}::uuid)"

    tpl = await db.fetchrow(
        f"""
        SELECT t.* FROM coexistence.message_templates t
        LEFT JOIN coexistence.whatsapp_accounts wa ON wa.id = t.whatsapp_account_id
        WHERE t.id = $1 {where_org}
        """,
        *params
    )
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")
    return build_payload(dict(tpl))
