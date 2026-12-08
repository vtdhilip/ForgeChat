import os
import re
from typing import Optional
from fastapi import APIRouter, HTTPException, Depends, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from app.core.database import db
from app.middleware.auth import get_current_user, assert_contact_access
from app.middleware.tenant import get_tenant_context
from app.util import storage

router = APIRouter(prefix="/api/media", tags=["Media"])

MEDIA_DIR = os.getenv("MEDIA_DIR", "/app/media")

def resolve_safe(abs_path: str) -> Optional[str]:
    if not abs_path:
        return None
    resolved = os.path.realpath(abs_path)
    base = os.path.realpath(MEDIA_DIR)
    if not resolved.startswith(base + os.sep) and resolved != base:
        return None
    return resolved

@router.get("/{message_id}")
async def get_media(
    message_id: str,
    request: Request,
    download: Optional[str] = None,
    tenant_ctx: dict = Depends(get_tenant_context)
):
    row = await db.fetchrow(
        """
        SELECT message_id, message_type, media_storage_path, media_mime_type,
               media_status, media_filename, message_body, wa_number, contact_number
        FROM coexistence.chat_history
        WHERE message_id = $1
        """,
        message_id
    )
    if not row:
        raise HTTPException(status_code=404, detail="Message not found")

    await assert_contact_access(tenant_ctx["user"], row["wa_number"], row["contact_number"], tenant_ctx)

    if row["media_status"] != "stored" or not row["media_storage_path"]:
        raise HTTPException(status_code=404, detail="Media not available")

    mime = row["media_mime_type"] or "application/octet-stream"
    fname = row["media_filename"] or row["message_body"] or message_id
    clean_fname = re.sub(r"[^\w. -]", "_", fname)

    content_disposition = (
        f'attachment; filename="{clean_fname}"'
        if download == "1" or row["message_type"] == "document"
        else f'inline; filename="{clean_fname}"'
    )

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=86400",
        "Content-Disposition": content_disposition
    }
    range_header = request.headers.get("Range")

    storage_path = row["media_storage_path"]
    if storage_path.startswith("s3://"):
        object_key = storage_path[len("s3://"):]
        try:
            data, content_range, _ = await storage.get_object_bytes(
                object_key,
                byte_range=range_header,
                backend_hint="s3",
            )
        except Exception as err:
            raise HTTPException(status_code=404, detail=f"Media object not found: {err}")

        if range_header and content_range:
            headers["Content-Range"] = content_range
            headers["Content-Length"] = str(len(data))
            return Response(content=data, status_code=206, media_type=mime, headers=headers)

        headers["Content-Length"] = str(len(data))
        return Response(content=data, media_type=mime, headers=headers)

    safe_path = resolve_safe(storage_path)
    if not safe_path or not os.path.isfile(safe_path):
        raise HTTPException(status_code=404, detail="File missing on disk")

    file_size = os.path.getsize(safe_path)

    # Handle Range header
    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)", range_header)
        if m:
            start_str, end_str = m.groups()
            start = int(start_str) if start_str else 0
            end = int(end_str) if end_str else file_size - 1
            if end >= file_size:
                end = file_size - 1
            if start > end or start >= file_size:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

            chunk_len = end - start + 1
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(chunk_len)

            def iter_file():
                with open(safe_path, "rb") as f:
                    f.seek(start)
                    remaining = chunk_len
                    while remaining > 0:
                        chunk = f.read(min(remaining, 64 * 1024))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            return StreamingResponse(iter_file(), status_code=206, media_type=mime, headers=headers)

    return FileResponse(safe_path, media_type=mime, headers=headers)

@router.post("/{message_id}/retry")
async def retry_media(message_id: str, tenant_ctx: dict = Depends(get_tenant_context)):
    row = await db.fetchrow(
        "SELECT wa_number, contact_number FROM coexistence.chat_history WHERE message_id = $1",
        message_id
    )
    if not row:
        raise HTTPException(status_code=404, detail="Message not found")

    await assert_contact_access(tenant_ctx["user"], row["wa_number"], row["contact_number"], tenant_ctx)
    return {"ok": True, "message": "Retry queued"}
