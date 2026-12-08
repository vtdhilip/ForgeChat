import asyncio
import logging
import signal

from app.core.database import db
from app.queue.send_queue import SendWorker, close_redis_client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("app.worker")


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("[Synaptic Chat] Starting outbound send worker...")
    await db.connect()
    try:
        worker = SendWorker(stop_event=stop_event)
        await worker.run_forever()
    finally:
        logger.info("[Synaptic Chat] Shutting down outbound send worker...")
        await close_redis_client()
        await db.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
