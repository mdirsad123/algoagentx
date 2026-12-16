"""Dedicated Celery app: nothing on the live/backtest queues is imported or scheduled."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from celery import Celery
from celery.schedules import crontab
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ...core.config import settings
from ...db.session import async_session, engine
from ...db.models import Instrument, MarketDataSyncBatch, MarketDataSyncConfig, MarketDataSyncRun
from ..instrument_eligibility import INSTRUMENT_INACTIVE, market_data_block_reason
from .daily_sync import enabled_globally, run_sync, safe_error, sync_schedule

logger = logging.getLogger(__name__)
def broker_daily_sync_schedule() -> dict:
    """Brokers page daily trade sync (default 03:30 in this scheduler's timezone, India time by default).

    This scheduler only sends the task; the main celery_worker (default "celery" queue) does the work.
    No scheduler is started for the main Celery app (that would also start its old AI screener jobs).
    BROKER_DAILY_SYNC_ENABLED=false removes the entry; the task checks the flag again when it runs.
    """
    if not settings.broker_daily_sync_enabled:
        return {}
    hour_text, _, minute_text = str(settings.broker_daily_sync_time or "03:30").strip().partition(":")
    hour, minute = int(hour_text), int(minute_text or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("BROKER_DAILY_SYNC_TIME must be HH:MM (24h)")
    return {"broker-trade-sync-daily": {
        "task": "app.tasks.broker_daily_trade_sync_task", "schedule": crontab(hour=hour, minute=minute),
        "options": {"queue": "celery"},
    }}


# Beat fires at HOUR:MINUTE in TIMEZONE (default 00:00 Asia/Kolkata); crontab is evaluated
# in celery_app.conf.timezone, so this is local midnight IST, not UTC.
TIMEZONE, HOUR, MINUTE = sync_schedule()
celery_app = Celery("algoagentx_market_data_history", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    timezone=TIMEZONE,
    enable_utc=True,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_default_queue="market_data_daily",
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_transport_options={"visibility_timeout": 21600},
    beat_schedule={"market-history-once-daily": {
        "task": "market_data_daily.dispatch", "schedule": crontab(hour=HOUR, minute=MINUTE), "options": {"queue": "market_data_daily"},
    }, **broker_daily_sync_schedule()},
)


async def _enqueue_run(config_id: str, run_key: str, *, scheduled_date=None):
    async with async_session() as db:
        stmt = pg_insert(MarketDataSyncRun.__table__).values(
            feed_id=UUID(config_id), run_key=run_key, scheduled_date=scheduled_date, status="QUEUED"
        ).on_conflict_do_nothing(index_elements=["run_key"]).returning(MarketDataSyncRun.id)
        run_id = (await db.execute(stmt)).scalar_one_or_none()
        if run_id is None:
            # Crash-safe replay: a durable QUEUED audit row may have been written
            # before the Celery message reached Redis. Requeue it on Beat restart.
            run_id = (await db.execute(select(MarketDataSyncRun.id).where(
                MarketDataSyncRun.run_key == run_key, MarketDataSyncRun.status == "QUEUED"))).scalar_one_or_none()
        await db.commit()
        return str(run_id) if run_id else None


RUN_IN_PROGRESS = "RUN_IN_PROGRESS: another history run for this feed is already running"


def run_lease() -> timedelta:
    """How long a QUEUED/RUNNING run counts as live. Older ones are treated as abandoned
    (crashed worker or lost message) so they can never block a feed forever."""
    try:
        hours = float(os.getenv("MARKET_DATA_RUN_LEASE_HOURS", "6"))
    except ValueError:
        hours = 6.0
    return timedelta(hours=max(1.0, min(hours, 48.0)))


def live_run_condition(now: datetime | None = None):
    """QUEUED within the lease of its creation, or RUNNING within the lease of its start."""
    cutoff = (now or datetime.now(timezone.utc)) - run_lease()
    return or_(
        and_(MarketDataSyncRun.status == "QUEUED", MarketDataSyncRun.created_at >= cutoff),
        and_(MarketDataSyncRun.status == "RUNNING",
             func.coalesce(MarketDataSyncRun.started_at, MarketDataSyncRun.created_at) >= cutoff),
    )


def scheduled_configs_query():
    """Only admin-selected (Auto Fetch ON), non-archived feeds of ACTIVE Market Master
    instruments are scheduled. An inactive instrument keeps its feed's Auto Fetch
    preference; it simply resumes being selected once reactivated."""
    return (select(MarketDataSyncConfig.id)
            .join(Instrument, Instrument.id == MarketDataSyncConfig.instrument_id)
            .where(MarketDataSyncConfig.enabled.is_(True), MarketDataSyncConfig.is_archived.is_(False),
                   Instrument.is_active.is_(True))
            .order_by(MarketDataSyncConfig.created_at))


async def dispatch_for_date(scheduled_date):
    if not enabled_globally():
        return {"status": "DISABLED", "scheduled_date": str(scheduled_date)}
    # Unique INSERT prevents another Beat replica from dispatching same calendar date.
    async with async_session() as db:
        inserted = (await db.execute(pg_insert(MarketDataSyncBatch.__table__).values(
            scheduled_date=scheduled_date).on_conflict_do_nothing(index_elements=["scheduled_date"]).returning(MarketDataSyncBatch.scheduled_date))).scalar_one_or_none()
        if inserted is None:
            await db.rollback()
            batch = await db.get(MarketDataSyncBatch, scheduled_date)
            if batch and batch.dispatched_at:
                return {"status": "ALREADY_DISPATCHED", "scheduled_date": str(scheduled_date)}
        configs = (await db.execute(scheduled_configs_query())).scalars().all()
        # Commit schedule ownership before queueing; audit run rows are durable.
        await db.commit()
    run_ids = []
    for config_id in configs:
        run_id = await _enqueue_run(str(config_id), f"daily:{scheduled_date}:{config_id}", scheduled_date=scheduled_date)
        if run_id:
            run_ids.append(run_id)
    # Mark 'dispatched' only after the tasks have been submitted.
    for i, run_id in enumerate(run_ids):
        process_market_history.apply_async(args=[run_id], queue="market_data_daily", countdown=i * max(0, int(os.getenv("MARKET_DATA_SYNC_STAGGER_SECONDS", "3"))))
    async with async_session() as db:
        batch = await db.get(MarketDataSyncBatch, scheduled_date)
        batch.dispatched_at = datetime.now(timezone.utc)
        await db.commit()
    return {"status": "DISPATCHED", "count": len(run_ids), "scheduled_date": str(scheduled_date)}


async def _run_and_dispose(coroutine):
    try:
        return await coroutine
    finally:
        await engine.dispose()


@celery_app.task(name="market_data_daily.dispatch")
def dispatch_market_history():
    local_date = datetime.now(ZoneInfo(TIMEZONE)).date()
    return asyncio.run(_run_and_dispose(dispatch_for_date(local_date)))


async def _process_one(run_id: str):
    async with async_session() as db:
        row = (await db.execute(select(MarketDataSyncRun).where(MarketDataSyncRun.id == UUID(run_id)).with_for_update(skip_locked=True))).scalar_one_or_none()
        if row is None:
            return "NOT_FOUND_OR_LOCKED"
        if row.status != "QUEUED":
            return row.status
        config = await db.get(MarketDataSyncConfig, row.feed_id)
        if config is None or config.is_archived or (row.scheduled_date is not None and not config.enabled):
            row.status = "DISABLED"
            row.finished_at = datetime.now(timezone.utc)
            await db.commit()
            return "DISABLED"
        # Recheck at execution time: the instrument may have been deactivated after queueing.
        blocked = market_data_block_reason(await db.get(Instrument, config.instrument_id))
        if blocked:
            row.status, row.error, row.finished_at = "SKIPPED", blocked[:300], datetime.now(timezone.utc)
            config.last_status, config.last_error = INSTRUMENT_INACTIVE, blocked[:300]  # enabled is preserved
            await db.commit()
            return "SKIPPED"
        # One history run per feed: the feed row lock serialises workers, and a scheduled
        # run never runs alongside a manual one for the same feed.
        await db.execute(select(MarketDataSyncConfig.id).where(
            MarketDataSyncConfig.id == config.id).with_for_update())
        other_running = (await db.execute(select(func.count()).select_from(MarketDataSyncRun).where(
            MarketDataSyncRun.feed_id == config.id, MarketDataSyncRun.id != row.id,
            MarketDataSyncRun.status == "RUNNING", live_run_condition()))).scalar_one()
        if int(other_running or 0):
            row.status, row.error, row.finished_at = "SKIPPED", RUN_IN_PROGRESS, datetime.now(timezone.utc)
            await db.commit()  # the running job owns config.last_status
            return "SKIPPED"
        row.status = "RUNNING"
        row.started_at = datetime.now(timezone.utc)
        config.last_status = "RUNNING"
        await db.commit()
        try:
            final_status = await run_sync(db, config, row)
            row.status = final_status
            config.last_status = final_status
            config.last_error = None
            row.finished_at = datetime.now(timezone.utc)
            await db.commit()
            return final_status
        except Exception as exc:
            await db.rollback()
            # refresh after rollback; never persist secrets from upstream exception strings
            row = await db.get(MarketDataSyncRun, UUID(run_id))
            config = await db.get(MarketDataSyncConfig, row.feed_id)
            status, error = safe_error(exc)
            row.status, row.error, row.finished_at = status, error, datetime.now(timezone.utc)
            config.last_status, config.last_error = status, error
            await db.commit()
            logger.warning("Market history run failed: run=%s feed=%s provider=%s stage_code=%s exception_class=%s",
                           run_id, str(config.id), config.provider, error[:140], type(exc).__name__)
            return status


@celery_app.task(name="market_data_daily.process")
def process_market_history(run_id: str):
    return asyncio.run(_run_and_dispose(_process_one(run_id)))


async def _recover_undelivered_batches():
    from datetime import timedelta
    from sqlalchemy import select
    from ...db.models import MarketDataSyncBatch
    today = datetime.now(ZoneInfo(TIMEZONE)).date()
    async with async_session() as db:
        dates = (await db.execute(select(MarketDataSyncBatch.scheduled_date).where(
            MarketDataSyncBatch.dispatched_at.is_(None),
            MarketDataSyncBatch.scheduled_date >= today - timedelta(days=7)))).scalars().all()
    for day in dates:
        await dispatch_for_date(day)


# Recover only when the dedicated scheduler starts/restarts, not in API/live processes.
from celery.signals import beat_init

@beat_init.connect
def _on_history_beat_start(**kwargs):
    if enabled_globally():
        try:
            asyncio.run(_run_and_dispose(_recover_undelivered_batches()))
        except Exception:
            logger.warning("History scheduler will retry undelivered batch on next restart")


async def _process_publish(run_id: str):
    """A separate audit run executes canonical filling on the low-priority history queue."""
    from .feed_publish import publish_all_missing
    async with async_session() as db:
        run = (await db.execute(select(MarketDataSyncRun).where(
            MarketDataSyncRun.id == UUID(run_id)).with_for_update(skip_locked=True))).scalar_one_or_none()
        if run is None or run.status != "QUEUED":
            return "NOT_FOUND_OR_ALREADY_STARTED"
        config = await db.get(MarketDataSyncConfig, run.feed_id)
        if config is None or config.is_archived or not config.is_primary or not config.publish_approved:
            run.status, run.finished_at = "DISABLED", datetime.now(timezone.utc)
            await db.commit()
            return "DISABLED"
        blocked = market_data_block_reason(await db.get(Instrument, config.instrument_id))
        if blocked:  # deactivated after queueing: publish nothing, keep approval as it was
            run.status, run.error, run.finished_at = "SKIPPED", blocked[:300], datetime.now(timezone.utc)
            await db.commit()
            return "SKIPPED"
        run.status, run.started_at = "RUNNING", datetime.now(timezone.utc)
        config.last_status = "RUNNING"
        await db.commit()
        try:
            status = await publish_all_missing(db, config, run)
            run.status, run.finished_at = status, datetime.now(timezone.utc)
            config.last_status, config.last_error = status, None
            await db.commit()
            logger.info("Canonical missing-candle publish finished run=%s feed=%s status=%s canonical_inserted=%d source_examined=%d",
                        run_id, config.id, status, run.inserted, run.fetched)
            return status
        except Exception as exc:
            await db.rollback()
            run = await db.get(MarketDataSyncRun, UUID(run_id))
            config = await db.get(MarketDataSyncConfig, run.feed_id)
            status, error = safe_error(exc)
            run.status, run.error, run.finished_at = status, error, datetime.now(timezone.utc)
            if config is not None:
                config.last_status, config.last_error = status, error
            await db.commit()
            original = getattr(exc, "orig", exc)
            sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None) or "N/A"
            logger.error("Canonical missing-candle publish failed run=%s feed=%s code=%s exception_class=%s sanitized_reason=%s",
                         run_id, run.feed_id, str(sqlstate)[:8], type(exc).__name__, error[:140])
            return status


@celery_app.task(name="market_data_daily.publish_missing")
def process_market_canonical_publish(run_id: str):
    return asyncio.run(_run_and_dispose(_process_publish(run_id)))
