import asyncio
import json
import logging
from typing import Any, Optional, Set

from redis import asyncio as aioredis
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger(__name__)


class EventBus:
    """SSE event broadcaster supporting both process-local and Redis Pub/Sub fanout."""

    def __init__(self):
        self._subscribers: Set[asyncio.Queue] = set()
        self._pub_redis: Optional[aioredis.Redis] = None
        self._listener_task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _emit_local(self, event: str, data: Any) -> None:
        if not self._subscribers:
            return
        msg = f"event: {event}\ndata: {json.dumps(data)}\n\n"
        for q in list(self._subscribers):
            try:
                q.put_nowait(msg)
            except Exception:
                pass

    def _get_pub_client(self) -> aioredis.Redis:
        if self._pub_redis is None:
            self._pub_redis = aioredis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=10,
            )
        return self._pub_redis

    async def emit(self, event: str, data: Any) -> None:
        if settings.EVENTS_REDIS_ENABLED:
            try:
                payload = json.dumps({"event": event, "data": data})
                await self._get_pub_client().publish(settings.EVENTS_CHANNEL, payload)
                return
            except RedisError as err:
                logger.warning("[events] Redis publish failed, falling back to local SSE: %s", err)
        self._emit_local(event, data)

    def handle_pubsub_message(self, raw_data: Any) -> None:
        if not isinstance(raw_data, str):
            return
        try:
            parsed = json.loads(raw_data)
            event = parsed.get("event")
            if event:
                self._emit_local(event, parsed.get("data"))
        except Exception as err:
            logger.warning("[events] Ignoring malformed pubsub payload: %s", err)

    async def _listen_loop(self) -> None:
        while self._stop_event and not self._stop_event.is_set():
            sub_client = None
            pubsub = None
            try:
                sub_client = aioredis.from_url(
                    settings.REDIS_URL,
                    decode_responses=True,
                    socket_connect_timeout=5,
                )
                pubsub = sub_client.pubsub()
                await pubsub.subscribe(settings.EVENTS_CHANNEL)
                logger.info("[events] Subscribed to Redis Pub/Sub channel '%s'", settings.EVENTS_CHANNEL)
                while self._stop_event and not self._stop_event.is_set():
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if message and message.get("type") == "message":
                        self.handle_pubsub_message(message.get("data"))
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.warning("[events] Pub/Sub listener error (reconnecting): %s", err)
                await asyncio.sleep(1.0)
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.unsubscribe(settings.EVENTS_CHANNEL)
                        await pubsub.aclose()
                    except Exception:
                        pass
                if sub_client is not None:
                    try:
                        await sub_client.aclose()
                    except Exception:
                        pass

    async def start_listener(self) -> None:
        if not settings.EVENTS_REDIS_ENABLED or self._listener_task is not None:
            return
        self._stop_event = asyncio.Event()
        self._listener_task = asyncio.create_task(self._listen_loop())

    async def stop_listener(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._listener_task is not None:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass
            self._listener_task = None
        if self._pub_redis is not None:
            try:
                await self._pub_redis.aclose()
            finally:
                self._pub_redis = None


bus = EventBus()
