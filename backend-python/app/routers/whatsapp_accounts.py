from fastapi import APIRouter, HTTPException, Depends, Query, Request
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from app.core.database import db
from app.core.crypto import encrypt, decrypt, mask_secret
from app.middleware.auth import get_current_user, require_permission
from app.middleware.tenant import get_tenant_context, get_optional_tenant_context
from app.services.whatsapp_service import fetch_phone_meta, get_account_by_phone_number

router = APIRouter(prefix="/api/whatsapp-accounts", tags=["WhatsApp Accounts"])

ORG_LIMIT_DETAIL = "Only one WhatsApp Business account is allowed per organization. Edit the existing account instead."
PHONE_DUP_DETAIL = "This Phone Number ID is already connected"


def _unique_violation_detail(err: Exception) -> Optional[str]:
    """Map PostgreSQL unique_violation errors to an accurate 409 detail message."""
    err_str = str(err)
    is_unique = getattr(err, "sqlstate", None) == "23505" or "23505" in err_str or "unique" in err_str.lower()
    if not is_unique:
        return None
    constraint = (getattr(err, "constraint_name", None) or "").lower()
    if "one_per_org" in constraint or "one_default" in constraint or "singleton" in constraint:
        return ORG_LIMIT_DETAIL
    if "phone_number_id" in constraint or "phone_number_id" in err_str.lower():
        return PHONE_DUP_DETAIL
    return ORG_LIMIT_DETAIL

def public_shape(row: dict, include_secrets: bool = False) -> Optional[dict]:
    if not row:
        return None
    out = {
        "id": row["id"],
        "displayName": row.get("display_name"),
        "displayPhoneNumber": row.get("display_phone_number"),
        "phoneNumberId": row.get("phone_number_id"),
        "wabaId": row.get("waba_id"),
        "metaAppId": row.get("meta_app_id"),
        "hasMetaAppSecret": bool(row.get("meta_app_secret_encrypted")),
        "isDefault": row.get("is_default"),
        "isActive": row.get("is_active"),
        "healthStatus": row.get("health_status") or "unknown",
        "lastErrorAt": row["last_error_at"].isoformat() if row.get("last_error_at") else None,
        "lastErrorMessage": row.get("last_error_message"),
        "lastSuccessAt": row["last_success_at"].isoformat() if row.get("last_success_at") else None,
        "createdAt": row["created_at"].isoformat() if row.get("created_at") else None,
        "updatedAt": row["updated_at"].isoformat() if row.get("updated_at") else None,
    }
    if include_secrets:
        dec_token = decrypt(row.get("access_token_encrypted"))
        out["accessTokenMasked"] = mask_secret(dec_token) if dec_token else ""
        out["verifyToken"] = decrypt(row.get("verify_token_encrypted")) or ""
        dec_app_secret = decrypt(row.get("meta_app_secret_encrypted"))
        out["metaAppSecretMasked"] = mask_secret(dec_app_secret) if dec_app_secret else ""
        out["hasMetaAppSecret"] = bool(dec_app_secret or row.get("meta_app_secret_encrypted"))
    return out

class WhatsAppAccountCreate(BaseModel):
    phoneNumberId: str
    wabaId: str
    accessToken: str
    verifyToken: Optional[str] = None
    metaAppId: Optional[str] = None
    metaAppSecret: Optional[str] = None

class WhatsAppAccountUpdate(BaseModel):
    phoneNumberId: Optional[str] = None
    wabaId: Optional[str] = None
    accessToken: Optional[str] = None
    verifyToken: Optional[str] = None
    metaAppId: Optional[str] = None
    metaAppSecret: Optional[str] = None
    isActive: Optional[bool] = None

@router.get("")
async def list_accounts(
    activeOnly: Optional[str] = None,
    tenant_ctx: dict = Depends(get_optional_tenant_context)
):
    user = tenant_ctx["user"]
    org_id = tenant_ctx.get("org_id")
    if not org_id:
        return []
    
    query = "SELECT * FROM coexistence.whatsapp_accounts WHERE ($1::boolean IS NULL OR is_active = $1)"
    params = [True if activeOnly == "true" else None]

    if org_id:
        params.append(org_id)
        query += f" AND org_id = ${len(params)}::uuid"

    query += " ORDER BY is_default DESC, display_name ASC"
    rows = await db.fetch(query, *params)
    org_settings = (tenant_ctx.get("org") or {}).get("settings")
    if not isinstance(org_settings, dict):
        org_settings = {}
    org_features = org_settings.get("features", {})
    if not isinstance(org_features, dict):
        org_features = {}
    include_secrets = user.get("role") in ("admin", "org_admin") or bool(org_features.get("allow_wa_config"))
    return [public_shape(dict(r), include_secrets=include_secrets) for r in rows]

@router.get("/by-phone/{phone}")
async def resolve_by_phone(phone: str, tenant_ctx: dict = Depends(get_tenant_context)):
    org_id = tenant_ctx.get("org_id")
    clean_phone = "".join(filter(str.isdigit, phone))
    acc = await db.fetchrow(
        """
        SELECT * FROM coexistence.whatsapp_accounts
        WHERE regexp_replace(display_phone_number, '\\D', '', 'g') = $1
          AND ($2::uuid IS NULL OR org_id = $2::uuid)
        LIMIT 1
        """,
        clean_phone, org_id
    )
    if not acc:
        raise HTTPException(status_code=404, detail="No WhatsApp Business account registered for this phone")
    return {
        "id": acc["id"],
        "displayName": acc["display_name"],
        "displayPhoneNumber": acc["display_phone_number"],
        "phoneNumberId": acc["phone_number_id"],
        "wabaId": acc["waba_id"],
        "isActive": acc["is_active"]
    }

@router.get("/{account_id}")
async def get_account(account_id: int, tenant_ctx: dict = Depends(get_tenant_context)):
    user = tenant_ctx["user"]
    org_id = tenant_ctx.get("org_id")

    query = "SELECT * FROM coexistence.whatsapp_accounts WHERE id = $1"
    params = [account_id]
    if org_id:
        params.append(org_id)
        query += f" AND org_id = ${len(params)}::uuid"

    row = await db.fetchrow(query, *params)
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    return public_shape(dict(row), include_secrets=True)

@router.post("", status_code=201)
async def create_account(
    payload: WhatsAppAccountCreate,
    tenant_ctx: dict = Depends(get_tenant_context),
    admin: dict = Depends(require_permission("admin-settings:whatsapp-accounts"))
):
    phone_number_id = payload.phoneNumberId.strip()
    waba_id = payload.wabaId.strip()
    access_token = payload.accessToken.strip()
    org_id = tenant_ctx.get("org_id")

    if not phone_number_id or not waba_id or not access_token:
        raise HTTPException(status_code=400, detail="Phone Number ID, WhatsApp Business Account ID and Permanent Access Token are required")

    if org_id:
        existing = await db.fetchval("SELECT COUNT(*)::int FROM coexistence.whatsapp_accounts WHERE org_id = $1::uuid", org_id)
        if existing and existing >= 1:
            raise HTTPException(status_code=409, detail=ORG_LIMIT_DETAIL)

    display_name = f"WhatsApp {waba_id}"
    display_phone_number = ""
    try:
        meta = await fetch_phone_meta(phone_number_id, access_token)
        if meta.get("verified_name"):
            display_name = meta["verified_name"]
        if meta.get("display_phone_number"):
            display_phone_number = "".join(filter(str.isdigit, str(meta["display_phone_number"])))
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Couldn't verify this WhatsApp number with Meta. Double-check your Phone Number ID and access token. Meta said: {e}"
        )

    enc_token = encrypt(access_token)
    enc_verify = encrypt((payload.verifyToken or "").strip())
    app_secret = (payload.metaAppSecret or "").strip()
    enc_app_secret = encrypt(app_secret) if app_secret else None

    try:
        row = await db.fetchrow(
            """
            INSERT INTO coexistence.whatsapp_accounts
              (display_name, display_phone_number, phone_number_id, waba_id, meta_app_id,
               access_token_encrypted, verify_token_encrypted, meta_app_secret_encrypted, is_default, is_active, org_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, TRUE, TRUE, $9::uuid)
            RETURNING *
            """,
            display_name, display_phone_number, phone_number_id, waba_id,
            payload.metaAppId.strip() if payload.metaAppId else None,
            enc_token, enc_verify, enc_app_secret, org_id
        )
    except Exception as err:
        detail = _unique_violation_detail(err)
        if detail:
            raise HTTPException(status_code=409, detail=detail)
        raise HTTPException(status_code=500, detail="Failed to create WhatsApp Business account")

    return public_shape(dict(row), include_secrets=True)

@router.put("/{account_id}")
async def update_account(
    account_id: int,
    payload: WhatsAppAccountUpdate,
    tenant_ctx: dict = Depends(get_tenant_context),
    admin: dict = Depends(require_permission("admin-settings:whatsapp-accounts"))
):
    org_id = tenant_ctx.get("org_id")
    if org_id:
        current = await db.fetchrow("SELECT * FROM coexistence.whatsapp_accounts WHERE id = $1 AND org_id = $2::uuid", account_id, org_id)
    else:
        current = await db.fetchrow("SELECT * FROM coexistence.whatsapp_accounts WHERE id = $1", account_id)
    if not current:
        raise HTTPException(status_code=404, detail="Not found")

    new_phone_id = payload.phoneNumberId.strip() if payload.phoneNumberId is not None else current["phone_number_id"]
    new_waba = payload.wabaId.strip() if payload.wabaId is not None else current["waba_id"]
    token_changed = bool(payload.accessToken and payload.accessToken.strip())
    effective_token = payload.accessToken.strip() if token_changed else decrypt(current["access_token_encrypted"])

    display_name = current["display_name"]
    display_phone_number = current["display_phone_number"]

    if (payload.phoneNumberId is not None and new_phone_id != current["phone_number_id"]) or token_changed:
        try:
            meta = await fetch_phone_meta(new_phone_id, effective_token)
            if meta.get("verified_name"):
                display_name = meta["verified_name"]
            if meta.get("display_phone_number"):
                display_phone_number = "".join(filter(str.isdigit, str(meta["display_phone_number"])))
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Couldn't verify this WhatsApp number with Meta. Double-check your Phone Number ID and access token. Meta said: {e}"
            )

    sets = ["updated_at = NOW()"]
    params = [account_id]

    params.append(display_name)
    sets.append(f"display_name = ${len(params)}")

    params.append(display_phone_number)
    sets.append(f"display_phone_number = ${len(params)}")

    params.append(new_phone_id)
    sets.append(f"phone_number_id = ${len(params)}")

    params.append(new_waba)
    sets.append(f"waba_id = ${len(params)}")

    if payload.metaAppId is not None:
        params.append(payload.metaAppId.strip() if payload.metaAppId else None)
        sets.append(f"meta_app_id = ${len(params)}")

    if token_changed:
        params.append(encrypt(effective_token))
        sets.append(f"access_token_encrypted = ${len(params)}")
        sets.append("health_status = 'unknown'")
        sets.append("last_error_message = NULL")

    if payload.verifyToken is not None:
        params.append(encrypt(payload.verifyToken.strip()))
        sets.append(f"verify_token_encrypted = ${len(params)}")

    if payload.metaAppSecret is not None and payload.metaAppSecret.strip():
        params.append(encrypt(payload.metaAppSecret.strip()))
        sets.append(f"meta_app_secret_encrypted = ${len(params)}")

    if payload.isActive is not None:
        params.append(payload.isActive)
        sets.append(f"is_active = ${len(params)}")

    where_clause = "WHERE id = $1"
    if org_id:
        params.append(org_id)
        where_clause += f" AND org_id = ${len(params)}::uuid"

    query = f"UPDATE coexistence.whatsapp_accounts SET {', '.join(sets)} {where_clause} RETURNING *"
    try:
        updated_row = await db.fetchrow(query, *params)
    except Exception as err:
        detail = _unique_violation_detail(err)
        if detail:
            raise HTTPException(status_code=409, detail=detail)
        raise HTTPException(status_code=500, detail="Failed to update WhatsApp Business account")

    return public_shape(dict(updated_row), include_secrets=True)

@router.delete("/{account_id}")
async def delete_account(
    account_id: int,
    tenant_ctx: dict = Depends(get_tenant_context),
    admin: dict = Depends(require_permission("admin-settings:whatsapp-accounts"))
):
    org_id = tenant_ctx.get("org_id")
    cnt = await db.fetchval("SELECT COUNT(*)::int FROM coexistence.whatsapp_accounts WHERE org_id = $1::uuid", org_id)
    if cnt and cnt <= 1:
        raise HTTPException(status_code=409, detail="Cannot delete the only WhatsApp Business account. Edit it to change the connected number.")
    
    if org_id:
        result = await db.execute("DELETE FROM coexistence.whatsapp_accounts WHERE id = $1 AND org_id = $2::uuid", account_id, org_id)
    else:
        result = await db.execute("DELETE FROM coexistence.whatsapp_accounts WHERE id = $1", account_id)
    if result.endswith(" 0"):
        raise HTTPException(status_code=404, detail="Not found")
    return {"ok": True}
