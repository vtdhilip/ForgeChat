#!/usr/bin/env python3
"""
Checksum-verified migration of media blobs from PostgreSQL (`media_objects` BYTEA)
and local disk (`chat_history.media_storage_path`) into S3-compatible object storage.

Run in dry-run mode first:
    python scripts/migrate_media_to_s3.py --dry-run
Run live migration:
    python scripts/migrate_media_to_s3.py --batch-size 50 --include-chat-media
"""
import argparse
import asyncio
import hashlib
import logging
import os
import sys
from pathlib import Path
from typing import Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.core.database import db
from app.util import storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("migrate_media_to_s3")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def migrate_library_batch(batch_size: int, dry_run: bool) -> Tuple[int, int]:
    """Migrate media_library rows backed by Postgres BYTEA into S3 with SHA-256 check."""
    rows = await db.fetch(
        """
        SELECT ml.id, ml.storage_key, ml.mime_type, ml.sha256, mo.data
          FROM coexistence.media_library ml
          JOIN coexistence.media_objects mo ON mo.object_key = ml.storage_key
         WHERE ml.deleted_at IS NULL
           AND ml.storage_backend = 'postgres'
         ORDER BY ml.id ASC
         LIMIT $1
        """,
        batch_size,
    )
    migrated = 0
    failed = 0
    for row in rows:
        key = row["storage_key"]
        raw = bytes(row["data"])
        expected_sha = row["sha256"] or sha256_hex(raw)
        actual_sha = sha256_hex(raw)

        if actual_sha != expected_sha:
            logger.error("[library id=%s] Source SHA-256 mismatch (%s != %s); skipping", row["id"], actual_sha, expected_sha)
            failed += 1
            continue

        if dry_run:
            logger.info("[DRY RUN] Would upload library id=%s key=%s bytes=%d sha256=%s", row["id"], key, len(raw), actual_sha[:12])
            migrated += 1
            continue

        await storage.put_object(key, raw, row["mime_type"])
        readback, _, _ = await storage.get_object_bytes(key, backend_hint="s3")
        if sha256_hex(readback) != actual_sha:
            logger.error("[library id=%s] S3 readback SHA-256 mismatch; leaving storage_backend='postgres'", row["id"])
            failed += 1
            continue

        await db.execute(
            "UPDATE coexistence.media_library SET storage_backend = 's3', sha256 = $1 WHERE id = $2",
            actual_sha,
            row["id"],
        )
        migrated += 1
        logger.info("[library id=%s] Migrated key=%s sha256=%s", row["id"], key, actual_sha[:12])
    return migrated, failed


async def migrate_chat_media_batch(batch_size: int, dry_run: bool) -> Tuple[int, int]:
    """Migrate local disk chat_history media files into S3 with SHA-256 verification."""
    rows = await db.fetch(
        """
        SELECT message_id, wa_number, media_storage_path, media_mime_type
          FROM coexistence.chat_history
         WHERE media_status = 'stored'
           AND media_storage_path IS NOT NULL
           AND media_storage_path NOT LIKE 's3://%'
         ORDER BY id ASC
         LIMIT $1
        """,
        batch_size,
    )
    migrated = 0
    failed = 0
    for row in rows:
        local_path = row["media_storage_path"]
        if not os.path.isfile(local_path):
            logger.warning("[chat msg=%s] Local file missing (%s); skipping", row["message_id"], local_path)
            failed += 1
            continue

        raw = Path(local_path).read_bytes()
        digest = sha256_hex(raw)
        wa = row["wa_number"] or "unknown"
        object_key = f"chat-media/{wa}/{Path(local_path).name}"

        if dry_run:
            logger.info("[DRY RUN] Would upload chat msg=%s -> s3://%s sha256=%s", row["message_id"], object_key, digest[:12])
            migrated += 1
            continue

        await storage.put_object(object_key, raw, row["media_mime_type"])
        readback, _, _ = await storage.get_object_bytes(object_key, backend_hint="s3")
        if sha256_hex(readback) != digest:
            logger.error("[chat msg=%s] S3 readback SHA-256 mismatch; keeping disk path", row["message_id"])
            failed += 1
            continue

        await db.execute(
            "UPDATE coexistence.chat_history SET media_storage_path = $1 WHERE message_id = $2",
            f"s3://{object_key}",
            row["message_id"],
        )
        migrated += 1
        logger.info("[chat msg=%s] Migrated -> s3://%s sha256=%s", row["message_id"], object_key, digest[:12])
    return migrated, failed


async def run(batch_size: int, dry_run: bool, include_chat_media: bool) -> int:
    if not settings.OBJECT_STORAGE_ENABLED:
        logger.error("OBJECT_STORAGE_ENABLED must be true to migrate media to S3")
        return 1

    await db.connect()
    try:
        if not dry_run:
            await storage.ensure_bucket()

        lib_ok, lib_err = 0, 0
        while True:
            ok, err = await migrate_library_batch(batch_size, dry_run)
            lib_ok += ok
            lib_err += err
            if dry_run or (ok == 0 and err == 0) or ok < batch_size:
                break

        chat_ok, chat_err = 0, 0
        if include_chat_media:
            while True:
                ok, err = await migrate_chat_media_batch(batch_size, dry_run)
                chat_ok += ok
                chat_err += err
                if dry_run or (ok == 0 and err == 0) or ok < batch_size:
                    break

        logger.info(
            "Summary: library(ok=%d, err=%d) chat_media(ok=%d, err=%d) dry_run=%s",
            lib_ok, lib_err, chat_ok, chat_err, dry_run,
        )
        return 1 if (lib_err or chat_err) else 0
    finally:
        await db.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate Postgres/disk media to S3 with SHA-256 verification")
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-chat-media", action="store_true")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.batch_size, args.dry_run, args.include_chat_media)))
