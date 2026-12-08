import asyncio
import json
import logging
import re
from typing import Any, AsyncIterator, Callable, Awaitable, Optional, Set

from redis import asyncio as aioredis
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger(__name__)

_STREAM_ID_RE = re.compile(r"^\d+-\d+$")


def normalize_stream_cursor(last_id: Optional[str]) -> str:
    """Validate an SSE Last-Event-ID for Redis XREAD; default new tabs to '$'."""
    if isinstance(last_id, str):
        cleaned = last_id.strip()
        if _STREAM_ID_RE.match(cleaned):
            return cleaned
    return "$"


def format_sse_frame(event: str, data: Any, event_id: Optional[str] = None) -> str:
    """Format a Server-Sent Event frame with an optional SSE id field."""
    prefix = f"id: {event_id}\n" if event_id else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data)}\n\n"


class EventBus:
    """SSE event broadcaster backed by Redis Streams (with local fallback)."""

    def __init__(self):
        self._subscribers: Set[asyncio.Queue] = set()
        self._pub_redis: Optional[aioredis.Redis] = None

    def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _emit_local(self, event: str, data: Any, event_id: Optional[str] = None) -> None:
        if not self._subscribers:
            return
        msg = format_sse_frame(event, data, event_id=event_id)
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

    async def emit(self, event: str, data: Any) -> Optional[str]:
        """Publish an event to the bounded Redis Stream (or local queues if disabled)."""
        if settings.EVENTS_REDIS_ENABLED:
            try:
                entry_id = await self._get_pub_client().xadd(
                    settings.EVENTS_STREAM,
                    {"event": event, "data": json.dumps(data)},
                    maxlen=settings.EVENTS_STREAM_MAXLEN,
                    approximate=True,
                )
                return entry_id
            except RedisError as err:
                logger.warning("[events] Redis XADD failed, falling back to local SSE: %s", err)
        self._emit_local(event, data)
        return None

    async def stream_redis_events(
        self,
        last_id: Optional[str] = None,
        is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
        block_ms: int = 15000,
    ) -> AsyncIterator[str]:
        """Yield SSE frames from Redis Stream starting after last_id, with keepalives."""
        cursor = normalize_stream_cursor(last_id)
        client = aioredis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
        )
        try:
            while True:
                if is_disconnected and await is_disconnected():
                    break
                try:
                    resp = await client.xread(
                        {settings.EVENTS_STREAM: cursor},
                        block=block_ms,
                        count=100,
                    )
                except asyncio.CancelledError:
                    break
                except RedisError as err:
                    logger.warning("[events] Redis XREAD error (retrying): %s", err)
                    await asyncio.sleep(1.0)
                    continue

                if not resp:
                    yield ": ka\n\n"
                    continue

                for _stream_name, entries in resp:
                    for entry_id, fields in entries:
                        cursor = entry_id
                        ev_name = fields.get("event")
                        raw_data = fields.get("data")
                        if not ev_name:
                            continue
                        try:
                            parsed = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
                        except Exception:
                            parsed = raw_data
                        yield format_sse_frame(ev_name, parsed, event_id=entry_id)
        finally:
            try:
                await client.aclose()
            except Exception:
                pass

    async def start_listener(self) -> None:
        return None

    async def stop_listener(self) -> None:
        if self._pub_redis is not None:
            try:
                await self._pub_redis.aclose()
            finally:
                self._pub_redis = None


bus = EventBus()
