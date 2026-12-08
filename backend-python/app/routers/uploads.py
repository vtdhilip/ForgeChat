import os
import re
import time
from fastapi import APIRouter, HTTPException, UploadFile, File, Depends, Response
from app.core.config import settings
from app.middleware.auth import get_current_user
from app.util import storage

router = APIRouter(prefix="/api", tags=["Uploads"])
public_uploads_router = APIRouter(tags=["Uploads"])

UPLOAD_DIR = os.getenv("UPLOADS_DIR", "/app/uploads")
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png"}
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@router.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user)
):
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Only JPG and PNG files are allowed")

    contents = await file.read()
    if len(contents) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 2MB)")

    if ext == ".png" and not contents.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=400, detail="Invalid PNG file signature")
    if ext in (".jpg", ".jpeg") and not contents.startswith(b"\xff\xd8\xff"):
        raise HTTPException(status_code=400, detail="Invalid JPEG file signature")

    filename = f"bda-{int(time.time() * 1000)}-{os.urandom(4).hex()}{ext}"
    mime = "image/png" if ext == ".png" else "image/jpeg"

    if settings.OBJECT_STORAGE_ENABLED:
        await storage.ensure_bucket()
        await storage.put_object(f"uploads/{filename}", contents, mime)
    else:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        path = os.path.join(UPLOAD_DIR, filename)
        with open(path, "wb") as f:
            f.write(contents)

    return {"url": f"/uploads/{filename}"}


@public_uploads_router.get("/uploads/{filename}")
async def serve_upload(filename: str):
    if not SAFE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")

    ext = os.path.splitext(filename)[1].lower()
    mime = "image/png" if ext == ".png" else "image/jpeg" if ext in (".jpg", ".jpeg") else "application/octet-stream"

    if settings.OBJECT_STORAGE_ENABLED:
        try:
            data, _, _ = await storage.get_object_bytes(f"uploads/{filename}", backend_hint="s3")
            return Response(
                content=data,
                media_type=mime,
                headers={"Cache-Control": "public, max-age=86400"},
            )
        except Exception:
            pass

    safe_base = os.path.realpath(UPLOAD_DIR)
    target = os.path.realpath(os.path.join(safe_base, filename))
    if not target.startswith(safe_base + os.sep) or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="Upload not found")

    with open(target, "rb") as f:
        return Response(
            content=f.read(),
            media_type=mime,
            headers={"Cache-Control": "public, max-age=86400"},
        )
