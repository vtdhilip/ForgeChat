import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.migrate import MIGRATE_ADVISORY_LOCK_ID, apply_pending_migrations
from app.routers.webhooks import process_whatsapp_webhook
from app.scheduler import run_once
from scripts.migrate_media_to_s3 import migrate_library_batch


class _TxCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _ConnCtx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *args):
        return False


class TestStagingHardening(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_run_once_acquires_and_skips_when_locked(self):
        mock_redis = MagicMock()
        mock_redis.set = AsyncMock(side_effect=[True, False])
        fn = AsyncMock()

        ran_first = await run_once(mock_redis, "status_reconcile", 55, fn)
        ran_second = await run_once(mock_redis, "status_reconcile", 55, fn)

        self.assertTrue(ran_first)
        self.assertFalse(ran_second)
        self.assertEqual(fn.await_count, 1)
        self.assertEqual(mock_redis.set.call_args_list[0].kwargs, {"nx": True, "ex": 55})

    async def test_migrate_acquires_and_releases_advisory_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "001_init.sql").write_text("SELECT 1;", encoding="utf-8")
            (p / "002_next.sql").write_text("CREATE TABLE t(id int);", encoding="utf-8")

            conn = MagicMock()
            conn.transaction = MagicMock(return_value=_TxCtx())
            conn.fetch = AsyncMock(return_value=[{"filename": "001_init.sql"}])
            conn.execute = AsyncMock()

            applied = await apply_pending_migrations(conn, p)

        self.assertEqual(applied, ["002_next.sql"])
        lock_calls = [c for c in conn.execute.call_args_list if "pg_advisory_" in c.args[0]]
        self.assertEqual(lock_calls[0].args, ("SELECT pg_advisory_lock($1)", MIGRATE_ADVISORY_LOCK_ID))
        self.assertEqual(lock_calls[-1].args, ("SELECT pg_advisory_unlock($1)", MIGRATE_ADVISORY_LOCK_ID))

    async def test_webhook_duplicate_message_skips_side_effects(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [{
                    "field": "messages",
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"phone_number_id": "pid1", "display_phone_number": "91999"},
                        "contacts": [{"wa_id": "91888", "profile": {"name": "Alice"}}],
                        "messages": [{
                            "id": "wamid.dup.1",
                            "from": "91888",
                            "type": "text",
                            "timestamp": "1700000000",
                            "text": {"body": "hello"},
                        }],
                    },
                }]
            }],
        }
        raw = json.dumps(payload).encode("utf-8")
        req = MagicMock()
        req.headers = {}
        req.body = AsyncMock(return_value=raw)

        conn = MagicMock()
        conn.transaction = MagicMock(return_value=_TxCtx())
        conn.execute = AsyncMock()
        # First call resolves org_id, second call is INSERT ... RETURNING id -> None (duplicate!)
        conn.fetchrow = AsyncMock(side_effect=[{"org_id": "org-uuid"}, None])

        mock_pool = MagicMock()
        mock_pool.acquire = MagicMock(return_value=_ConnCtx(conn))

        mock_eval = AsyncMock()
        mock_route = AsyncMock()

        with patch("app.routers.webhooks.db", SimpleNamespace(pool=mock_pool)), \
             patch("app.routers.webhooks.resolve_webhook_secrets", new=AsyncMock(return_value=[])), \
             patch("app.routers.webhooks.verify_meta_signature", return_value=True), \
             patch("app.routers.webhooks.bus.emit", new=AsyncMock()) as mock_emit, \
             patch("app.engine.automation_engine.evaluate_triggers", mock_eval), \
             patch("app.services.agent_router.route_if_active", mock_route):
            res = await process_whatsapp_webhook(req)
            await asyncio.sleep(0)

        self.assertEqual(res, {"ok": True})
        mock_eval.assert_not_called()
        mock_route.assert_not_called()
        mock_emit.assert_not_called()

    async def test_media_migration_verifies_sha256_before_marking_s3(self):
        raw = b"binary-media-payload"
        good_sha = hashlib.sha256(raw).hexdigest()
        fake_rows = [
            {"id": 1, "storage_key": "library/ok.png", "mime_type": "image/png", "sha256": good_sha, "data": raw},
            {"id": 2, "storage_key": "library/corrupt.png", "mime_type": "image/png", "sha256": good_sha, "data": raw},
        ]

        mock_exec = AsyncMock()

        async def fake_get(key, backend_hint=None):
            if key == "library/ok.png":
                return raw, None, len(raw)
            return b"corrupted-bytes", None, 15

        with patch("scripts.migrate_media_to_s3.db.fetch", new=AsyncMock(return_value=fake_rows)), \
             patch("scripts.migrate_media_to_s3.db.execute", mock_exec), \
             patch("scripts.migrate_media_to_s3.storage.put_object", new=AsyncMock(return_value="s3")), \
             patch("scripts.migrate_media_to_s3.storage.get_object_bytes", side_effect=fake_get):
            migrated, failed = await migrate_library_batch(batch_size=10, dry_run=False)

        self.assertEqual(migrated, 1)
        self.assertEqual(failed, 1)
        self.assertEqual(mock_exec.await_count, 1)
        self.assertEqual(mock_exec.call_args[0][2], 1)


if __name__ == "__main__":
    unittest.main()
