import asyncio
import logging
from contextlib import asynccontextmanager

from .core.logging_config import configure_logging

# Configure logging before importing the rest of the application so modules
# inherit the same quiet production policy.
configure_logging()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api.v1.router import api_router
from .core.config import settings
from .core.redis_manager import redis_manager
from .middleware.security import (
    HealthCheckMiddleware,
    RequestIDMiddleware,
    SecurityHeadersMiddleware,
)

logger = logging.getLogger(__name__)


async def _redis_reconnect_loop() -> None:
    """Keep observer/API Redis access recoverable after Docker DNS hiccups."""
    while True:
        try:
            await redis_manager.ensure_connected()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Redis reconnect attempt failed: %s", exc)
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.debug("Starting AlgoAgentX API")
    logger.debug(
        "Database configuration | url=%s | database=%s | host=%s | port=%s | environment=%s",
        settings.masked_database_url,
        settings.database_name,
        settings.database_host,
        settings.database_port,
        settings.env,
    )

    from .db.init_db import init_db
    await init_db()

    redis_available = await redis_manager.initialize()
    if redis_available:
        logger.debug("Redis connection established successfully")
    else:
        logger.error("Redis unavailable; using fallback background execution")

    redis_reconnect_task = asyncio.create_task(_redis_reconnect_loop(), name="api-redis-reconnect")
    runner_task = None
    broker_sync_task = None
    event_strategy_active = bool(
        settings.live_event_pipeline_enabled and settings.live_strategy_stream_enabled
    )
    legacy_runner_active = bool(
        settings.live_runner_enabled
        and settings.live_legacy_runner_enabled
    )
    if legacy_runner_active:
        from .services.live.auto_runner_service import auto_runner_loop
        runner_task = asyncio.create_task(auto_runner_loop())
        logger.debug("Legacy live auto runner started for deployments outside the cTrader event pipeline")
    elif event_strategy_active:
        logger.info("Legacy live runner disabled by flag; dedicated Redis strategy worker owns cTrader execution")
    else:
        logger.info("Live auto runner is disabled")

    dedicated_reconcile_active = bool(
        settings.live_event_pipeline_enabled and settings.live_reconcile_worker_enabled
    )
    if getattr(settings, "live_broker_sync_enabled", True) and not dedicated_reconcile_active:
        from .services.live.broker_sync_service import broker_sync_loop
        broker_sync_task = asyncio.create_task(broker_sync_loop())
        logger.debug("Live broker sync background loop enabled")
    elif dedicated_reconcile_active:
        logger.info("API broker sync loop disabled; dedicated reconcile worker owns synchronization")
    else:
        logger.debug("Live broker sync background loop disabled")

    subscription_sweep_task = None
    if getattr(settings, "subscription_lifecycle_sweep_enabled", True):
        from .services.subscriptions.expiry import subscription_lifecycle_loop
        subscription_sweep_task = asyncio.create_task(subscription_lifecycle_loop(), name="subscription-lifecycle-sweep")

    try:
        yield
    finally:
        logger.debug("Shutting down AlgoAgentX API")
        if subscription_sweep_task is not None:
            subscription_sweep_task.cancel()
            try:
                await subscription_sweep_task
            except asyncio.CancelledError:
                pass
        redis_reconnect_task.cancel()
        try:
            await redis_reconnect_task
        except asyncio.CancelledError:
            pass
        if runner_task is not None:
            runner_task.cancel()
            try:
                await runner_task
            except asyncio.CancelledError:
                pass
        if broker_sync_task is not None:
            broker_sync_task.cancel()
            try:
                await broker_sync_task
            except asyncio.CancelledError:
                pass
        await redis_manager.close()


app = FastAPI(
    title="AlgoAgentX API",
    description="AlgoAgentX trading platform API",
    version="1.0.0",
    # Interactive API docs are a reconnaissance aid: disabled in production.
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(HealthCheckMiddleware)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(SecurityHeadersMiddleware)

CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
CORS_ALLOW_HEADERS = ["Authorization", "Content-Type", "Accept", "X-CSRF-Token", "X-Requested-With", "X-Request-ID"]
CORS_EXPOSE_HEADERS = ["X-Request-ID", "Content-Disposition", "Retry-After"]


def build_cors_options() -> dict:
    """Credentialed CORS. Production/staging: only the exact configured origins (no
    wildcard, no localhost, no regex). Development also allows local dev servers."""
    configured = [o for o in settings.allowed_origins if o and o.strip() != "*"]
    if settings.is_production or settings.is_staging:
        # A staging stack run on this machine (web on localhost:3000) may opt in to the
        # exact localhost origins it lists in WEB_ORIGIN. Never honoured in production.
        keep_local = settings.is_staging and bool(getattr(settings, "cors_allow_local_origins", False))
        origins = [o for o in configured if keep_local or ("localhost" not in o and "127.0.0.1" not in o)]
        regex = None
    else:
        origins = list(dict.fromkeys(configured + [
            "http://localhost:3000", "http://127.0.0.1:3000", "http://localhost:3001", "http://127.0.0.1:3001",
        ]))
        regex = r"https?://(localhost|127\.0\.0\.1)(:\d+)?"
    return {
        "allow_origins": origins,
        "allow_origin_regex": regex,
        "allow_credentials": True,
        "allow_methods": CORS_ALLOW_METHODS,
        "allow_headers": CORS_ALLOW_HEADERS,
        "expose_headers": CORS_EXPOSE_HEADERS,
        "max_age": 600,
    }


app.add_middleware(CORSMiddleware, **build_cors_options())

app.include_router(api_router, prefix="/api/v1")


@app.get("/")
async def root():
    return {"message": "AlgoAgentX API", "version": "1.0.0"}


@app.get("/health")
async def health_check():
    return {"status": "healthy", "service": "AlgoAgentX API"}


@app.get("/health/redis")
async def redis_health_check():
    try:
        return await redis_manager.health_check()
    except Exception as exc:
        logger.exception("Redis health check failed")
        return {
            "redis_available": False,
            "error": type(exc).__name__,
            "message": "Failed to check Redis health",
        }


@app.get("/health/db")
async def database_health_check():
    try:
        from .db.init_db import check_db_connection

        await check_db_connection()
        return {"db_available": True}
    except Exception as exc:
        logger.exception("Database health check failed")
        return {"db_available": False, "error": type(exc).__name__}


@app.get("/ready")
async def readiness_check():
    try:
        redis_health = await redis_manager.health_check()
        redis_available = redis_health.get("redis_available", False)

        if redis_available or not settings.is_production:
            return {
                "status": "ready",
                "service": "AlgoAgentX API",
                "redis_available": redis_available,
                "environment": settings.env,
            }

        return {
            "status": "not_ready",
            "service": "AlgoAgentX API",
            "redis_available": False,
            "message": "Redis is required for production deployment",
        }
    except Exception as exc:
        logger.exception("Readiness check failed")
        return {
            "status": "error",
            "service": "AlgoAgentX API",
            "error": str(exc),
            "message": "Readiness check failed",
        }
