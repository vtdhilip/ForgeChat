import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import List

import asyncpg

from app.core.config import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("app.migrate")

MIGRATE_ADVISORY_LOCK_ID = 424242


def resolve_migrations_dir() -> Path:
    candidates = [
        os.getenv("MIGRATIONS_DIR"),
        "/app/db/migrations",
        str(Path(__file__).resolve().parents[2] / "db" / "migrations"),
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(candidate):
            return Path(candidate)
    raise FileNotFoundError(f"Migrations directory not found in candidates: {candidates}")


async def apply_pending_migrations(conn: asyncpg.Connection, migrations_dir: Path) -> List[str]:
    """Acquire Postgres advisory lock and apply pending SQL migrations idempotently."""
    await conn.execute("SELECT pg_advisory_lock($1)", MIGRATE_ADVISORY_LOCK_ID)
    applied_now: List[str] = []
    try:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS coexistence")
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS coexistence.schema_migrations (
              filename   VARCHAR(255) PRIMARY KEY,
              applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )

        rows = await conn.fetch("SELECT filename FROM coexistence.schema_migrations")
        already_applied = {r["filename"] for r in rows}

        files = sorted(p for p in migrations_dir.iterdir() if p.is_file() and p.name.endswith(".sql"))
        pending = [p for p in files if p.name not in already_applied]
        if not pending:
            logger.info("[migrate] Schema up to date (%d migration(s))", len(files))
            return applied_now

        for sql_file in pending:
            sql_text = sql_file.read_text(encoding="utf-8")
            logger.info("[migrate] Applying %s...", sql_file.name)
            async with conn.transaction():
                await conn.execute("SET LOCAL search_path TO coexistence, public")
                await conn.execute(sql_text)
                await conn.execute(
                    "INSERT INTO coexistence.schema_migrations (filename) VALUES ($1) ON CONFLICT DO NOTHING",
                    sql_file.name,
                )
            applied_now.append(sql_file.name)
            logger.info("[migrate] Applied %s", sql_file.name)

        return applied_now
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATE_ADVISORY_LOCK_ID)


async def main() -> None:
    migrations_dir = resolve_migrations_dir()
    dsn = settings.DATABASE_URL
    if dsn.startswith("postgres://"):
        dsn = dsn.replace("postgres://", "postgresql://", 1)

    conn = await asyncpg.connect(dsn=dsn)
    try:
        applied = await apply_pending_migrations(conn, migrations_dir)
        logger.info("[migrate] Done (%d newly applied)", len(applied))
    finally:
        await conn.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        logger.error("[migrate] FAILED: %s", exc)
        sys.exit(1)
