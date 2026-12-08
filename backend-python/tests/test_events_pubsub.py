import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from redis.exceptions import RedisError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings
from app.core.events import EventBus, format_sse_frame, normalize_stream_cursor


class TestEventsRedisStream(unittest.IsolatedAsyncioTestCase):
    def test_normalize_stream_cursor(self):
        self.assertEqual(normalize_stream_cursor("1796704349244-0"), "1796704349244-0")
        self.assertEqual(normalize_stream_cursor(" 123-4 "), "123-4")
        self.assertEqual(normalize_stream_cursor(None), "$")
        self.assertEqual(normalize_stream_cursor("bad-id"), "$")

    def test_format_sse_frame_includes_id_when_present(self):
        frame = format_sse_frame("message-status", {"status": "read"}, event_id="100-0")
        self.assertTrue(frame.startswith("id: 100-0\nevent: message-status\n"))
        self.assertIn('"status": "read"', frame)

    async def test_emit_local_when_redis_disabled(self):
        bus = EventBus()
        q1 = bus.subscribe()
        q2 = bus.subscribe()

        with patch.object(settings, "EVENTS_REDIS_ENABLED", False):
            entry_id = await bus.emit("message-status", {"messageId": "m1", "status": "read"})

        self.assertIsNone(entry_id)
        msg1 = q1.get_nowait()
        msg2 = q2.get_nowait()
        self.assertIn("event: message-status", msg1)
        self.assertIn('"status": "read"', msg1)
        self.assertEqual(msg1, msg2)

    async def test_emit_adds_to_redis_stream_when_enabled(self):
        bus = EventBus()
        mock_redis = MagicMock()
        mock_redis.xadd = AsyncMock(return_value="1700-0")
        bus._pub_redis = mock_redis

        with patch.object(settings, "EVENTS_REDIS_ENABLED", True), \
             patch.object(settings, "EVENTS_STREAM", "synapticchat:events"), \
             patch.object(settings, "EVENTS_STREAM_MAXLEN", 10000):
            entry_id = await bus.emit("template-status", {"name": "welcome", "status": "APPROVED"})

        self.assertEqual(entry_id, "1700-0")
        mock_redis.xadd.assert_awaited_once()
        stream_name, fields = mock_redis.xadd.call_args[0]
        self.assertEqual(stream_name, "synapticchat:events")
        self.assertEqual(fields["event"], "template-status")
        self.assertEqual(json.loads(fields["data"])["status"], "APPROVED")

    async def test_emit_falls_back_local_on_redis_error(self):
        bus = EventBus()
        q = bus.subscribe()
        mock_redis = MagicMock()
        mock_redis.xadd = AsyncMock(side_effect=RedisError("down"))
        bus._pub_redis = mock_redis

        with patch.object(settings, "EVENTS_REDIS_ENABLED", True):
            await bus.emit("message-status", {"messageId": "m2", "status": "delivered"})

        self.assertIn("delivered", q.get_nowait())

    async def test_stream_redis_events_replays_from_last_event_id(self):
        bus = EventBus()
        mock_client = MagicMock()
        mock_client.xread = AsyncMock(side_effect=[
            [["synapticchat:events", [("100-1", {"event": "message-status", "data": '{"status":"read"}'})]]],
        ])
        mock_client.aclose = AsyncMock()
        disconnect_checks = iter([False, True])

        async def is_disconnected():
            return next(disconnect_checks, True)

        with patch("app.core.events.aioredis.from_url", return_value=mock_client):
            frames = []
            async for frame in bus.stream_redis_events(last_id="100-0", is_disconnected=is_disconnected):
                frames.append(frame)

        self.assertEqual(len(frames), 1)
        self.assertIn("id: 100-1\n", frames[0])
        self.assertIn("event: message-status\n", frames[0])
        first_xread_streams = mock_client.xread.call_args_list[0][0][0]
        self.assertEqual(first_xread_streams, {settings.EVENTS_STREAM: "100-0"})


if __name__ == "__main__":
    unittest.main()
