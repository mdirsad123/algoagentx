"""Dedicated durable dispatch loop. Never computes or imports live runners."""
import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from app.services.backtest_jobs import recover_jobs

logger = logging.getLogger(__name__)

# Read by Admin Platform Operations (platform_monitoring). The container healthcheck keeps using
# the local file; the Redis key makes the dispatcher observable from the API container too.
REDIS_HEARTBEAT_KEY = "backtest:dispatcher:heartbeat"
REDIS_HEARTBEAT_TTL_SECONDS = 120


async def publish_redis_heartbeat() -> None:
    """Best effort: a Redis outage must never stop durable dispatch from PostgreSQL."""
    try:
        from app.core.redis_manager import redis_manager

        if await redis_manager.ensure_connected() and redis_manager.client is not None:
            await redis_manager.client.set(
                REDIS_HEARTBEAT_KEY, datetime.now(timezone.utc).isoformat(), ex=REDIS_HEARTBEAT_TTL_SECONDS
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Backtest dispatcher Redis heartbeat failed: %s", type(exc).__name__)


async def main():
    while True:
        try:
            await recover_jobs()
            Path("/tmp/backtest-dispatch-heartbeat").touch()
            await publish_redis_heartbeat()  # only after a successful dispatch cycle
        except Exception:
            logger.exception("Backtest durable dispatch failed; pending jobs remain in PostgreSQL")
        await asyncio.sleep(30)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())