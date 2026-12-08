import asyncio
import logging
import re
from typing import Optional, Tuple

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from app.core.config import settings
from app.util import pg_storage

logger = logging.getLogger(__name__)

_s3_client = None


def get_s3_client():
    """Return a lazily-initialized boto3 S3 client configured for R2/S3/MinIO."""
    global _s3_client
    if _s3_client is None:
        addressing = "path" if settings.OBJECT_STORAGE_FORCE_PATH_STYLE else "auto"
        _s3_client = boto3.client(
            "s3",
            endpoint_url=settings.OBJECT_STORAGE_ENDPOINT or None,
            aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY or None,
            aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_KEY or None,
            region_name=settings.OBJECT_STORAGE_REGION or "auto",
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": addressing},
                connect_timeout=5,
                read_timeout=30,
            ),
        )
    return _s3_client


def _ensure_s3_bucket_sync() -> None:
    client = get_s3_client()
    bucket = settings.OBJECT_STORAGE_BUCKET
    try:
        client.head_bucket(Bucket=bucket)
    except ClientError as err:
        code = str(err.response.get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchBucket", "NotFound"):
            client.create_bucket(Bucket=bucket)
            logger.info("[storage] Created S3/MinIO bucket '%s'", bucket)
        else:
            raise


def _put_s3_sync(object_key: str, data: bytes, mime_type: Optional[str]) -> None:
    client = get_s3_client()
    client.put_object(
        Bucket=settings.OBJECT_STORAGE_BUCKET,
        Key=object_key,
        Body=data,
        ContentType=mime_type or "application/octet-stream",
    )


def _get_s3_sync(object_key: str, byte_range: Optional[str]) -> Tuple[bytes, Optional[str], Optional[int]]:
    client = get_s3_client()
    kwargs = {"Bucket": settings.OBJECT_STORAGE_BUCKET, "Key": object_key}
    if byte_range:
        kwargs["Range"] = byte_range
    resp = client.get_object(**kwargs)
    body = resp["Body"].read()
    content_range = resp.get("ContentRange")
    total_size = resp.get("ContentLength")
    if content_range and "/" in content_range:
        try:
            total_size = int(content_range.rsplit("/", 1)[1])
        except ValueError:
            pass
    return body, content_range, total_size


def _delete_s3_sync(object_key: str) -> None:
    client = get_s3_client()
    client.delete_object(Bucket=settings.OBJECT_STORAGE_BUCKET, Key=object_key)


def _slice_bytes(data: bytes, byte_range: Optional[str]) -> Tuple[bytes, Optional[str], int]:
    total = len(data)
    if not byte_range:
        return data, None, total
    m = re.match(r"bytes=(\d*)-(\d*)", byte_range)
    if not m:
        return data, None, total
    start_str, end_str = m.groups()
    start = int(start_str) if start_str else 0
    end = int(end_str) if end_str else total - 1
    end = min(end, total - 1)
    if start > end or start >= total:
        raise ValueError(f"Invalid byte range {byte_range} for size {total}")
    return data[start : end + 1], f"bytes {start}-{end}/{total}", total


async def ensure_bucket() -> None:
    """Ensure the active storage backend (S3/MinIO bucket or Postgres table) exists."""
    if settings.OBJECT_STORAGE_ENABLED:
        await asyncio.to_thread(_ensure_s3_bucket_sync)
    else:
        await pg_storage.ensure_bucket()


async def put_object(object_key: str, data: bytes, mime_type: Optional[str] = None) -> str:
    """Store bytes in S3/MinIO when enabled, otherwise Postgres; returns backend name."""
    if settings.OBJECT_STORAGE_ENABLED:
        await asyncio.to_thread(_put_s3_sync, object_key, data, mime_type)
        return "s3"
    await pg_storage.put_object(object_key, data, mime_type)
    return "postgres"


async def get_object_bytes(
    object_key: str,
    byte_range: Optional[str] = None,
    backend_hint: Optional[str] = None,
) -> Tuple[bytes, Optional[str], Optional[int]]:
    """Fetch object bytes (with optional HTTP Range slice) from S3 or Postgres fallback."""
    use_s3 = backend_hint == "s3" or (settings.OBJECT_STORAGE_ENABLED and backend_hint != "postgres")
    if use_s3:
        return await asyncio.to_thread(_get_s3_sync, object_key, byte_range)
    data = await pg_storage.get_object_buffer(object_key)
    return _slice_bytes(data, byte_range)


async def remove_object(object_key: str, backend_hint: Optional[str] = None) -> None:
    """Delete an object from S3 or Postgres."""
    use_s3 = backend_hint == "s3" or (settings.OBJECT_STORAGE_ENABLED and backend_hint != "postgres")
    if use_s3:
        try:
            await asyncio.to_thread(_delete_s3_sync, object_key)
        except Exception as err:
            logger.warning("[storage] Failed deleting S3 object %s: %s", object_key, err)
        return
    await pg_storage.remove_object(object_key)
