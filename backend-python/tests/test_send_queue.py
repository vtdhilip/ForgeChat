import asyncio
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from redis.exceptions import RedisError

from app.core.config import settings
from app.integrations.meta_client import MetaAPIError
from app.queue.send_queue import (
    enqueue_or_dispatch_send,
    enqueue_send_task,
    is_retryable_error,
    process_send_job,
)


class TestSendQueue(unittest.IsolatedAsyncioTestCase):
    async def test_enqueue_send_task_omits_access_token(self):
        mock_redis = MagicMock()
        mock_redis.xadd = AsyncMock(return_value="1700000000000-0")

        entry_id = await enqueue_send_task(
            kind="text",
            account_id=42,
            to="919999999999",
            local_message_id="local-1",
            payload={"body": "Hello"},
            redis_client=mock_redis,
        )

        self.assertEqual(entry_id, "1700000000000-0")
        stream_name, fields = mock_redis.xadd.call_args[0]
        self.assertEqual(stream_name, settings.SEND_QUEUE_STREAM)
        decoded = json.loads(fields["job"])
        self.assertEqual(decoded["account_id"], 42)
        self.assertEqual(decoded["kind"], "text")
        self.assertEqual(decoded["attempt"], 1)
        self.assertNotIn("accessToken", decoded)

    async def test_enqueue_or_dispatch_uses_redis_when_enabled(self):
        mock_enqueue = AsyncMock(return_value="1700-0")
        mock_dispatch = AsyncMock()
        with patch.object(settings, "SEND_QUEUE_ENABLED", True), \
             patch("app.queue.send_queue.enqueue_send_task", mock_enqueue), \
             patch("app.queue.send_queue.dispatch_send_task", mock_dispatch):
            res = await enqueue_or_dispatch_send(
                kind="text",
                account={"id": 7, "accessToken": "secret-tok", "phoneNumberId": "pid"},
                to="919999999999",
                local_message_id="local-2",
                payload={"body": "Queued"},
            )

        self.assertEqual(res, "1700-0")
        mock_enqueue.assert_awaited_once()
        mock_dispatch.assert_not_called()

    async def test_enqueue_or_dispatch_runs_inline_when_disabled(self):
        mock_enqueue = AsyncMock()
        mock_dispatch = AsyncMock()
        with patch.object(settings, "SEND_QUEUE_ENABLED", False), \
             patch("app.queue.send_queue.enqueue_send_task", mock_enqueue), \
             patch("app.queue.send_queue.dispatch_send_task", mock_dispatch):
            res = await enqueue_or_dispatch_send(
                kind="text",
                account={"id": 7, "accessToken": "secret-tok", "phoneNumberId": "pid"},
                to="919999999999",
                local_message_id="local-3",
                payload={"body": "Inline"},
            )
            await asyncio.sleep(0)

        self.assertIsNone(res)
        mock_enqueue.assert_not_called()
        mock_dispatch.assert_called_once()

    async def test_enqueue_falls_back_inline_on_redis_error(self):
        mock_dispatch = AsyncMock()
        with patch.object(settings, "SEND_QUEUE_ENABLED", True), \
             patch("app.queue.send_queue.enqueue_send_task", new=AsyncMock(side_effect=RedisError("conn refused"))), \
             patch("app.queue.send_queue.dispatch_send_task", mock_dispatch):
            res = await enqueue_or_dispatch_send(
                kind="text",
                account={"id": 7, "accessToken": "secret-tok", "phoneNumberId": "pid"},
                to="919999999999",
                local_message_id="local-4",
                payload={"body": "Fallback"},
            )
            await asyncio.sleep(0)

        self.assertIsNone(res)
        mock_dispatch.assert_called_once()

    async def test_process_send_job_success_acks(self):
        mock_redis = MagicMock()
        mock_redis.xack = AsyncMock(return_value=1)
        fields = {"job": json.dumps({"kind": "text", "account_id": 1, "to": "9198", "local_message_id": "loc-1", "payload": {"body": "hi"}, "attempt": 1})}

        with patch("app.queue.send_queue.resolve_account", new=AsyncMock(return_value=({"id": 1, "accessToken": "tok", "phoneNumberId": "pid"}, None))), \
             patch("app.queue.send_queue.dispatch_send_task", new=AsyncMock()) as mock_dispatch:
            outcome = await process_send_job("1-0", fields, redis_client=mock_redis)

        self.assertEqual(outcome, "sent")
        mock_dispatch.assert_awaited_once()
        mock_redis.xack.assert_awaited_once_with(settings.SEND_QUEUE_STREAM, settings.SEND_QUEUE_GROUP, "1-0")

    async def test_process_send_job_retries_transient_error(self):
        mock_redis = MagicMock()
        mock_redis.xadd = AsyncMock(return_value="2-0")
        mock_redis.xack = AsyncMock(return_value=1)
        fields = {"job": json.dumps({"kind": "text", "account_id": 1, "to": "9198", "local_message_id": "loc-2", "payload": {"body": "hi"}, "attempt": 1})}

        with patch("app.queue.send_queue.resolve_account", new=AsyncMock(return_value=({"id": 1, "accessToken": "tok", "phoneNumberId": "pid"}, None))), \
             patch("app.queue.send_queue.dispatch_send_task", new=AsyncMock(side_effect=MetaAPIError(503, {"error": {"message": "Upstream unavailable"}}))), \
             patch("app.queue.send_queue.asyncio.sleep", new=AsyncMock()) as mock_sleep, \
             patch("app.queue.send_queue.mark_failed", new=AsyncMock()) as mock_mark_failed:
            outcome = await process_send_job("1-0", fields, redis_client=mock_redis)

        self.assertEqual(outcome, "retried")
        mock_sleep.assert_awaited_once()
        mock_mark_failed.assert_not_called()
        stream_name, re_fields = mock_redis.xadd.call_args[0]
        self.assertEqual(stream_name, settings.SEND_QUEUE_STREAM)
        self.assertEqual(json.loads(re_fields["job"])["attempt"], 2)
        mock_redis.xack.assert_awaited_once()

    async def test_process_send_job_permanent_error_goes_to_dlq(self):
        mock_redis = MagicMock()
        mock_redis.xadd = AsyncMock(return_value="dlq-1")
        mock_redis.xack = AsyncMock(return_value=1)
        fields = {"job": json.dumps({"kind": "text", "account_id": 1, "to": "9198", "local_message_id": "loc-3", "payload": {"body": "hi"}, "attempt": 1})}

        with patch("app.queue.send_queue.resolve_account", new=AsyncMock(return_value=({"id": 1, "accessToken": "tok", "phoneNumberId": "pid"}, None))), \
             patch("app.queue.send_queue.dispatch_send_task", new=AsyncMock(side_effect=MetaAPIError(401, {"error": {"message": "Invalid OAuth token"}}))), \
             patch("app.queue.send_queue.mark_failed", new=AsyncMock()) as mock_mark_failed, \
             patch("app.queue.send_queue.mark_origin_status", new=AsyncMock()):
            outcome = await process_send_job("1-0", fields, redis_client=mock_redis)

        self.assertEqual(outcome, "failed")
        mock_mark_failed.assert_awaited_once()
        dlq_stream, _ = mock_redis.xadd.call_args[0]
        self.assertEqual(dlq_stream, settings.SEND_QUEUE_DLQ)
        mock_redis.xack.assert_awaited_once()

    async def test_process_send_job_max_attempts_exhausted_goes_to_dlq(self):
        mock_redis = MagicMock()
        mock_redis.xadd = AsyncMock(return_value="dlq-2")
        mock_redis.xack = AsyncMock(return_value=1)
        fields = {"job": json.dumps({"kind": "text", "account_id": 1, "to": "9198", "local_message_id": "loc-4", "payload": {"body": "hi"}, "attempt": settings.SEND_QUEUE_MAX_ATTEMPTS})}

        with patch("app.queue.send_queue.resolve_account", new=AsyncMock(return_value=({"id": 1, "accessToken": "tok", "phoneNumberId": "pid"}, None))), \
             patch("app.queue.send_queue.dispatch_send_task", new=AsyncMock(side_effect=httpx.ConnectTimeout("timed out"))), \
             patch("app.queue.send_queue.mark_failed", new=AsyncMock()) as mock_mark_failed, \
             patch("app.queue.send_queue.mark_origin_status", new=AsyncMock()):
            outcome = await process_send_job("1-0", fields, redis_client=mock_redis)

        self.assertEqual(outcome, "failed")
        mock_mark_failed.assert_awaited_once()
        dlq_stream, _ = mock_redis.xadd.call_args[0]
        self.assertEqual(dlq_stream, settings.SEND_QUEUE_DLQ)
        mock_redis.xack.assert_awaited_once()

    def test_is_retryable_error(self):
        self.assertTrue(is_retryable_error(httpx.ConnectTimeout("timeout")))
        self.assertTrue(is_retryable_error(MetaAPIError(429, {})))
        self.assertTrue(is_retryable_error(MetaAPIError(502, {})))
        self.assertFalse(is_retryable_error(MetaAPIError(400, {})))
        self.assertFalse(is_retryable_error(MetaAPIError(401, {})))
        self.assertFalse(is_retryable_error(ValueError("bad kind")))


if __name__ == "__main__":
    unittest.main()
