import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from redis.exceptions import RedisError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings
from app.core.events import EventBus


class TestEventsPubSub(unittest.IsolatedAsyncioTestCase):
    async def test_emit_local_when_redis_disabled(self):
        bus = EventBus()
        q1 = bus.subscribe()
        q2 = bus.subscribe()

        with patch.object(settings, "EVENTS_REDIS_ENABLED", False):
            await bus.emit("message-status", {"messageId": "m1", "status": "read"})

        msg1 = q1.get_nowait()
        msg2 = q2.get_nowait()
        self.assertIn("event: message-status", msg1)
        self.assertIn('"status": "read"', msg1)
        self.assertEqual(msg1, msg2)

    async def test_emit_publishes_to_redis_when_enabled(self):
        bus = EventBus()
        mock_redis = MagicMock()
        mock_redis.publish = AsyncMock(return_value=2)
        bus._pub_redis = mock_redis

        with patch.object(settings, "EVENTS_REDIS_ENABLED", True), \
             patch.object(settings, "EVENTS_CHANNEL", "synapticchat:events"):
            await bus.emit("template-status", {"name": "welcome", "status": "APPROVED"})

        mock_redis.publish.assert_awaited_once()
        channel, payload = mock_redis.publish.call_args[0]
        self.assertEqual(channel, "synapticchat:events")
        self.assertEqual(json.loads(payload)["event"], "template-status")

    async def test_emit_falls_back_local_on_redis_error(self):
        bus = EventBus()
        q = bus.subscribe()
        mock_redis = MagicMock()
        mock_redis.publish = AsyncMock(side_effect=RedisError("down"))
        bus._pub_redis = mock_redis

        with patch.object(settings, "EVENTS_REDIS_ENABLED", True):
            await bus.emit("message-status", {"messageId": "m2", "status": "delivered"})

        self.assertIn("delivered", q.get_nowait())

    def test_handle_pubsub_message_fans_out_to_subscribers(self):
        bus = EventBus()
        q1 = bus.subscribe()
        q2 = bus.subscribe()

        raw = json.dumps({"event": "message-status", "data": {"messageId": "wamid.1", "status": "read"}})
        bus.handle_pubsub_message(raw)

        self.assertIn("wamid.1", q1.get_nowait())
        self.assertIn("wamid.1", q2.get_nowait())


if __name__ == "__main__":
    unittest.main()
