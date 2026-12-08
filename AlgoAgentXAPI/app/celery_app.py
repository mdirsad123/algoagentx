from celery import Celery
from celery.schedules import crontab
from .core.config import settings

# Initialize Celery with Redis backend
celery_app = Celery(
    "AlgoAgentXAPI",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=[
        "app.tasks",
        "app.services.ai_screener.job_handlers"
    ]
)

# Configure Celery settings
celery_app.conf.update(
    # Task settings
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    
    # Worker settings
    worker_prefetch_multiplier=1,
    task_routes={
        "app.tasks.run_backtest_v2_task": {"queue": "backtest"},
        "app.tasks.run_strategy_sandbox_v2_task": {"queue": "backtest"},
    },
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    
    # Long backtests can legitimately run for several hours. Keep Redis'
    # visibility window longer than the supported 3-4 hour execution window so
    # an acknowledged-late task is not redelivered while it is still running.
    # JobStatus in PostgreSQL remains the authoritative result/progress store.
    broker_transport_options={"visibility_timeout": 21600},  # 6 hours
    result_backend_transport_options={"visibility_timeout": 21600},
    visibility_timeout=21600,

    # Celery result metadata is secondary to JobStatus but keeping it for 6 hours
    # makes worker diagnostics useful for long runs.
    result_expires=21600,
    
    # Beat scheduler settings
    beat_schedule={
        # Backtest cleanup task - runs daily at 2 AM UTC
        "cleanup-old-jobs": {
            "task": "app.tasks.cleanup_old_jobs_task",
            "schedule": crontab(hour=2, minute=0),
            "args": (30, 100),  # Keep 30 days, batch size 100
        },

        # Support AI conversations: purge after SUPPORT_AI_RETENTION_DAYS idle - daily 03:15 UTC
        "support-ai-retention-purge": {
            "task": "app.tasks.support_ai_retention_purge_task",
            "schedule": crontab(hour=3, minute=15),
        },

        # Admin Copilot usage rows (content-free): purge after ADMIN_COPILOT_USAGE_RETENTION_DAYS - daily 03:25 UTC
        "admin-copilot-usage-purge": {
            "task": "app.tasks.admin_copilot_usage_purge_task",
            "schedule": crontab(hour=3, minute=25),
        },
        
        # AI Screener scheduled runs - every 30 minutes
        "ai-screener-news-refresh-scheduled": {
            "task": "app.tasks.run_ai_screener_news_task",
            "schedule": crontab(minute="*/30"),  # Every 30 minutes
            "args": (
                "scheduled-news-refresh",  # job_id
                "system",  # user_id
                {
                    "symbols": ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"],
                    "top_n": 10
                }
            ),
        },
        
        "ai-screener-announcements-refresh-scheduled": {
            "task": "app.tasks.run_ai_screener_announcements_task",
            "schedule": crontab(minute="*/30"),  # Every 30 minutes
            "args": (
                "scheduled-announcements-refresh",  # job_id
                "system",  # user_id
                {
                    "symbols": ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"],
                    "top_n": 10
                }
            ),
        },
    }
)


def is_celery_available() -> bool:
    """Check if Celery is available and configured."""
    try:
        # Try to ping the broker
        with celery_app.connection_or_acquire() as conn:
            conn.ensure_connection(max_retries=1)
            return True
    except Exception:
        return False


def is_celery_worker_available(timeout: float = 1.0) -> bool:
    """Return True only when at least one Celery worker answers ping.

    Redis being reachable does not prove a worker is running. Long backtests
    therefore fall back to FastAPI's threaded background runner when Redis is
    online but no Celery worker is consuming tasks.
    """
    try:
        inspector = celery_app.control.inspect(timeout=timeout)
        replies = inspector.ping() if inspector is not None else None
        return bool(replies)
    except Exception:
        return False


# Export the app
__all__ = ["celery_app", "is_celery_available", "is_celery_worker_available"]