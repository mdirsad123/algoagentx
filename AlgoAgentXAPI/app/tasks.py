"""
Celery tasks for background job processing with Redis fallback support.
"""
from datetime import date
import pandas as pd
import json
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, delete, and_
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import SQLAlchemyError
from .celery_app import celery_app, is_celery_available
from .core.logging_config import configure_logging
from .db.session import async_session, engine
from .db.models import JobStatus, PerformanceMetric, Trade, EquityCurve, PnLCalendar, FundedBacktestRun
from .services.backtest_service import BacktestService
from .services.metrics import MetricsCalculator
from .services.credits.management import CreditManagementService
from .services.ai_screener.job_handlers import AIScreenerJobService, _handle_job_failure as _handle_ai_screener_job_failure
from .services.live.recovery_task import RecoveryTask

configure_logging()
logger = logging.getLogger(__name__)


def get_sync_db():
    """Get synchronous database session for Celery tasks."""
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return SessionLocal()


@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def run_backtest_task(self, job_id: str, user_id: str, backtest_params: Dict[str, Any]):
    """
    Celery task to run backtest in background with proper error handling and retry policy.

    Args:
        job_id: Unique job identifier
        user_id: User who initiated the job
        backtest_params: Dictionary with backtest parameters
    """
    try:
        logger.info(f"Starting backtest task - Job: {job_id}, User: {user_id}")
        logger.debug(f"Backtest parameters: {backtest_params}")

        # Update job status to running
        update_job_status(job_id, "running", 10, "Initializing backtest...")

        # Get database session
        db = get_sync_db()

        try:
            # Step 1: FETCH_DATA (20%)
            update_job_status(job_id, "running", 20, "Fetching market data...")

            # Convert date strings back to date objects for the backtest service
            from .db.session import get_db_session
            async def run_async_backtest():
                async with get_db_session() as async_db:
                    return await BacktestService.run_backtest(
                        db=async_db,
                        strategy_id=backtest_params["strategy_id"],
                        instrument_id=backtest_params["instrument_id"],
                        timeframe=backtest_params["timeframe"],
                        start_date=date.fromisoformat(backtest_params["start_date"]),
                        end_date=date.fromisoformat(backtest_params["end_date"]),
                        initial_capital=backtest_params["capital"]
                    )

            service_response = asyncio.run(run_async_backtest())

            # Step 2: GENERATE_SIGNALS (50%)
            update_job_status(job_id, "running", 50, "Generating trading signals...")

            # Step 3: BUILD_TRADES (70%)
            update_job_status(job_id, "running", 70, "Building trade history...")

            # Calculate additional metrics if needed
            equity_df = create_equity_dataframe(service_response.result.equity_curve)
            trades_df = create_trades_dataframe(service_response.result.trades)

            metrics = MetricsCalculator.calculate_all_metrics(
                equity_curve=equity_df,
                trades=trades_df,
                initial_capital=backtest_params["capital"]
            )

            # Step 4: METRICS (90%)
            update_job_status(job_id, "running", 90, "Calculating performance metrics...")

            # Save results to database
            backtest_id = save_backtest_results(
                db=db,
                user_id=user_id,
                backtest_params=backtest_params,
                service_response=service_response,
                metrics=metrics
            )

            # Prepare result data
            result_data = {
                "backtest_id": str(backtest_id),
                "strategy_name": service_response.strategy_name,
                "instrument_symbol": service_response.instrument_symbol,
                "timeframe": service_response.timeframe,
                "start_date": service_response.start_date.isoformat(),
                "end_date": service_response.end_date.isoformat(),
                "initial_capital": float(service_response.initial_capital),
                "final_capital": float(service_response.final_capital),
                "net_profit": metrics["net_profit"],
                "max_drawdown": metrics["max_drawdown"],
                "sharpe_ratio": metrics["sharpe_ratio"],
                "win_rate": metrics["win_rate"],
                "profit_factor": metrics["profit_factor"],
                "total_trades": service_response.total_trades,
                "trades": [
                    {
                        "entry_time": trade.entry_datetime.isoformat(),
                        "exit_time": trade.exit_datetime.isoformat() if trade.exit_datetime else None,
                        "side": trade.direction,
                        "quantity": float(trade.quantity),
                        "entry_price": float(trade.entry_price),
                        "exit_price": float(trade.exit_price) if trade.exit_price else None,
                        "pnl": float(trade.pnl) if trade.pnl else None,
                        "exit_type": trade.exit_reason
                    }
                    for trade in service_response.result.trades
                ],
                "equity_curve": [
                    {
                        "timestamp": service_response.start_date.isoformat(),
                        "equity": float(equity)
                    }
                    for equity in service_response.result.equity_curve
                ]
            }

            # Update job as completed
            update_job_status(
                job_id,
                "completed",
                100,
                "Backtest completed successfully",
                json.dumps(result_data)
            )

            logger.info(f"Job {job_id} completed successfully")
            return result_data

        finally:
            db.close()

    except Exception as exc:
        logger.error(f"Job {job_id} failed: {exc}", exc_info=True)
        return handle_job_failure(self, job_id, user_id, exc)


@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def run_ai_screener_news_task(self, job_id: str, user_id: str, job_data: Dict[str, Any]):
    """Celery task to run AI Screener news refresh in background."""
    try:
        logger.info(f"Starting AI Screener news task - Job: {job_id}, User: {user_id}")
        
        # Import here to avoid circular imports
        from .db.session import get_db_session
        import asyncio
        
        async def run_async_task():
            async with get_db_session() as db:
                # Create storage service
                from .services.ai_screener import StorageService
                storage_service = StorageService(db)

                # Create screener run record
                run_id = await storage_service.create_screener_run(
                    run_type="ai_screener_news_refresh",
                    status="RUNNING"
                )

                try:
                    # Execute news refresh
                    await AIScreenerJobService._execute_news_refresh(
                        db, job_id, user_id, job_data, storage_service, run_id
                    )

                    # Update screener run as completed
                    await storage_service.update_screener_run_status(
                        run_id, "completed", finished_at=datetime.utcnow()
                    )

                    logger.info(f"AI Screener news task {job_id} completed successfully")

                except Exception as e:
                    # Update screener run as failed
                    await storage_service.update_screener_run_status(
                        run_id, "failed", finished_at=datetime.utcnow(), error=str(e)
                    )
                    raise

        asyncio.run(run_async_task())
        return {"job_id": job_id, "status": "completed"}

    except Exception as exc:
        logger.error(f"AI Screener news task {job_id} failed: {exc}", exc_info=True)
        return _handle_ai_screener_job_failure(self, job_id, user_id, exc)


@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def run_ai_screener_announcements_task(self, job_id: str, user_id: str, job_data: Dict[str, Any]):
    """Celery task to run AI Screener announcements refresh in background."""
    try:
        logger.info(f"Starting AI Screener announcements task - Job: {job_id}, User: {user_id}")
        
        # Import here to avoid circular imports
        from .db.session import get_db_session
        import asyncio
        
        async def run_async_task():
            async with get_db_session() as db:
                # Create storage service
                from .services.ai_screener import StorageService
                storage_service = StorageService(db)

                # Create screener run record
                run_id = await storage_service.create_screener_run(
                    run_type="ai_screener_announcements_refresh",
                    status="RUNNING"
                )

                try:
                    # Execute announcements refresh
                    await AIScreenerJobService._execute_announcements_refresh(
                        db, job_id, user_id, job_data, storage_service, run_id
                    )

                    # Update screener run as completed
                    await storage_service.update_screener_run_status(
                        run_id, "completed", finished_at=datetime.utcnow()
                    )

                    logger.info(f"AI Screener announcements task {job_id} completed successfully")

                except Exception as e:
                    # Update screener run as failed
                    await storage_service.update_screener_run_status(
                        run_id, "failed", finished_at=datetime.utcnow(), error=str(e)
                    )
                    raise

        asyncio.run(run_async_task())
        return {"job_id": job_id, "status": "completed"}

    except Exception as exc:
        logger.error(f"AI Screener announcements task {job_id} failed: {exc}", exc_info=True)
        return _handle_ai_screener_job_failure(self, job_id, user_id, exc)


def handle_job_failure(task_self, job_id: str, user_id: str, exc: Exception) -> None:
    """Handle job failure with retry logic and credit refund."""
    try:
        # Get current retry count
        retry_count = get_current_retry_count(job_id)
        max_retries = get_job_max_retries(job_id)

        if retry_count < max_retries:
            # Retry with exponential backoff
            delay = 60 * (2 ** retry_count)  # 60s, 120s, 240s
            logger.warning(f"Job {job_id} retrying... (attempt {retry_count + 1}/{max_retries})")
            
            update_job_status(
                job_id,
                "retry",
                0,
                f"Job failed, retrying... (attempt {retry_count + 1}/{max_retries}): {str(exc)}"
            )
            
            # Retry with exponential backoff
            task_self.retry(countdown=delay, exc=exc)
        else:
            # Max retries reached - mark as failed and refund credits
            logger.error(f"Job {job_id} failed permanently after {max_retries} retries")
            return mark_job_failed(job_id, user_id, exc, retry_count)

    except Exception as handler_error:
        logger.error(f"Error in failure handler for job {job_id}: {handler_error}", exc_info=True)
        # Still raise the original exception
        raise exc


def mark_job_failed(job_id: str, user_id: str, exc: Exception, retry_count: int) -> None:
    """Mark job as failed and attempt to refund credits."""
    try:
        # Get debit transaction ID from job status
        db = get_sync_db()
        try:
            job = db.query(JobStatus).filter(JobStatus.id == job_id).first()
            debit_txn_id = job.debit_txn_id if job else None

            refund_info = None
            if debit_txn_id:
                try:
                    # Attempt to refund credits
                    refund_transaction = CreditManagementService.refund_transaction(
                        db=db,
                        transaction_id=debit_txn_id
                    )
                    refund_info = {
                        "refund_transaction_id": str(refund_transaction.id),
                        "refund_amount": float(refund_transaction.amount)
                    }
                    logger.info(f"Auto-refunded credits for failed job {job_id}: {refund_transaction.amount}")
                except Exception as refund_exc:
                    logger.error(f"Failed to auto-refund credits for job {job_id}: {refund_exc}")

            # Update job status with failure details
            failure_details = {
                "error": str(exc),
                "retry_count": retry_count,
                "max_retries": get_job_max_retries(job_id)
            }
            if refund_info:
                failure_details["refund"] = refund_info

            update_job_status(
                job_id,
                "failed",
                0,
                f"Job failed permanently after {retry_count} retries: {str(exc)}",
                json.dumps(failure_details)
            )

        finally:
            db.close()

    except Exception as e:
        logger.error(f"Failed to mark job {job_id} as failed: {e}")

    # Raise the original exception to trigger Celery failure handling
    raise exc


@celery_app.task(bind=True, max_retries=3, default_retry_delay=300)  # 5 minute delay for cleanup
def cleanup_old_jobs_task(self, days_to_keep: int = 30, batch_size: int = 100):
    """
    Periodic task to clean up old job records to prevent database bloat.
    This task runs independently of Redis availability.
    """
    try:
        logger.info(f"Starting job cleanup - removing jobs older than {days_to_keep} days")
        
        db = get_sync_db()
        cutoff_date = datetime.utcnow() - timedelta(days=days_to_keep)
        total_deleted = 0

        try:
            while True:
                # Delete in batches to avoid long-running transactions
                result = db.execute(
                    delete(JobStatus)
                    .where(
                        and_(
                            JobStatus.created_at < cutoff_date,
                            JobStatus.status.in_(["completed", "failed"])
                        )
                    )
                    .limit(batch_size)
                )
                
                deleted = result.rowcount
                total_deleted += deleted

                if deleted == 0:
                    break

                db.commit()
                logger.info(f"Deleted batch of {deleted} old job records")

            logger.info(f"Job cleanup completed - total deleted: {total_deleted}")
            return {"deleted_count": total_deleted, "days_kept": days_to_keep}

        finally:
            db.close()

    except Exception as exc:
        logger.error(f"Job cleanup failed: {exc}", exc_info=True)
        # Retry cleanup task with longer delays
        self.retry(countdown=600, exc=exc)  # Retry after 10 minutes


def update_job_status(job_id: str, status: str, progress: int, message: str, result_data: str = None):
    """Update job status in database with proper error handling."""
    db = get_sync_db()

    try:
        update_data = {
            "status": status,
            "progress": progress,
            "message": message,
            "updated_at": datetime.utcnow()
        }

        if status == "running" and not get_job_started_at(job_id):
            update_data["started_at"] = datetime.utcnow()

        if status in ["completed", "failed"]:
            update_data["completed_at"] = datetime.utcnow()

        if result_data:
            update_data["result_data"] = result_data

        db.execute(
            update(JobStatus)
            .where(JobStatus.id == job_id)
            .values(**update_data)
        )
        db.commit()
    except Exception as e:
        logger.error(f"Failed to update job status for {job_id}: {e}")
        db.rollback()
        raise e
    finally:
        db.close()


def get_current_retry_count(job_id: str) -> int:
    """Get current retry count for job."""
    db = get_sync_db()
    try:
        job = db.query(JobStatus).filter(JobStatus.id == job_id).first()
        return job.retry_count if job else 0
    except Exception as e:
        logger.error(f"Failed to get retry count for job {job_id}: {e}")
        return 0
    finally:
        db.close()


def get_job_max_retries(job_id: str) -> int:
    """Get maximum retry count for job."""
    db = get_sync_db()
    try:
        job = db.query(JobStatus).filter(JobStatus.id == job_id).first()
        return job.max_retries if job else 3
    except Exception as e:
        logger.error(f"Failed to get max retries for job {job_id}: {e}")
        return 3
    finally:
        db.close()


def get_job_started_at(job_id: str):
    """Check if job has been started."""
    db = get_sync_db()
    try:
        job = db.query(JobStatus).filter(JobStatus.id == job_id).first()
        return job.started_at if job else None
    except Exception as e:
        logger.error(f"Failed to get started_at for job {job_id}: {e}")
        return None
    finally:
        db.close()


def create_equity_dataframe(equity_curve: list) -> 'pd.DataFrame':
    """Create pandas DataFrame from equity curve data."""
    import pandas as pd
    return pd.DataFrame({
        'timestamp': range(len(equity_curve)),
        'equity': equity_curve
    })


def create_trades_dataframe(trades: list) -> 'pd.DataFrame':
    """Create pandas DataFrame from trades data."""
    import pandas as pd
    return pd.DataFrame([
        {
            'entry_time': trade.entry_datetime,
            'exit_time': trade.exit_datetime,
            'pnl': trade.pnl
        }
        for trade in trades
    ])


def save_backtest_results(db, user_id: str, backtest_params: Dict[str, Any],
                         service_response, metrics: Dict[str, Any]) -> str:
    """Save backtest results to database with proper error handling."""
    from uuid import uuid4
    from datetime import date
    from decimal import Decimal

    backtest_id = uuid4()

    try:
        # Save performance metrics
        db.add(PerformanceMetric(
            id=backtest_id,
            user_id=user_id,
            strategy_id=backtest_params["strategy_id"],
            instrument_id=backtest_params["instrument_id"],
            timeframe=backtest_params["timeframe"],
            start_date=date.fromisoformat(backtest_params["start_date"]),
            end_date=date.fromisoformat(backtest_params["end_date"]),
            initial_capital=Decimal(str(backtest_params["capital"])),
            final_capital=Decimal(str(service_response.final_capital)),
            net_profit=Decimal(str(metrics["net_profit"])),
            max_drawdown=Decimal(str(metrics["max_drawdown"])),
            sharpe_ratio=Decimal(str(metrics["sharpe_ratio"])),
            win_rate=Decimal(str(metrics["win_rate"])),
            total_trades=service_response.total_trades,
            status="completed"
        ))

        # Save trades
        if service_response.result.trades:
            for trade in service_response.result.trades:
                db.add(Trade(
                    backtest_id=backtest_id,
                    instrument_id=backtest_params["instrument_id"],
                    entry_time=trade.entry_datetime,
                    exit_time=trade.exit_datetime,
                    side=trade.direction,
                    quantity=int(trade.quantity),
                    entry_price=Decimal(str(trade.entry_price)),
                    exit_price=Decimal(str(trade.exit_price)) if trade.exit_price else None,
                    pnl=Decimal(str(trade.pnl)) if trade.pnl else None,
                    exit_type=trade.exit_reason
                ))

        # Save equity curve
        if service_response.result.equity_curve:
            base_date = service_response.start_date
            for i, equity in enumerate(service_response.result.equity_curve):
                db.add(EquityCurve(
                    backtest_id=backtest_id,
                    timestamp=base_date,
                    equity=Decimal(str(equity))
                ))

        # Save PnL calendar
        pnl_data = {}
        for trade in service_response.result.trades:
            day = trade.exit_datetime.date()
            if day not in pnl_data:
                pnl_data[day] = 0
            pnl_data[day] += trade.pnl

        if pnl_data:
            for day, pnl in pnl_data.items():
                db.add(PnLCalendar(
                    backtest_id=backtest_id,
                    date=day,
                    pnl=Decimal(str(pnl))
                ))

        db.commit()
        return str(backtest_id)

    except Exception as e:
        db.rollback()
        logger.error(f"Failed to save backtest results for job {backtest_params.get('job_id', 'unknown')}: {e}")
        raise e
# ---------------------------------------------------------------------------
# Long-running backtest queue (v2)
# ---------------------------------------------------------------------------
# These tasks intentionally use the current API execution implementation rather
# than the legacy save_backtest_results helpers above. This keeps billing,
# advanced filters, runtime configuration, reports and transparency fields
# identical to /api/v1/backtests/run.


def _fresh_async_engine_and_sessionmaker():
    """Create a DB engine bound to the worker/background thread event loop."""
    from sqlalchemy.ext.asyncio import AsyncSession as _AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker as _sessionmaker
    from .core.config import settings

    connect_args = {}
    if settings.database_url.startswith("postgresql+asyncpg"):
        connect_args = {
            "command_timeout": 14400,
            "timeout": max(3, int(settings.db_connect_timeout_seconds)),
        }
    worker_engine = create_async_engine(
        settings.database_url,
        echo=False,
        future=True,
        pool_pre_ping=True,
        pool_recycle=1800,
        # Background workers do one/few jobs at a time.  Bound their DB pools so
        # a full live stack cannot create dozens of idle/overflow connections.
        pool_size=max(1, min(2, int(settings.db_pool_size))),
        max_overflow=max(0, min(1, int(settings.db_max_overflow))),
        pool_timeout=max(3, int(settings.db_pool_timeout_seconds)),
        connect_args=connect_args,
    )
    factory = _sessionmaker(bind=worker_engine, class_=_AsyncSession, expire_on_commit=False)
    return worker_engine, factory


async def _mark_background_job_failed(session_factory, job_id: str, exc: Exception) -> None:
    """Best-effort terminal state so the browser never polls forever."""
    try:
        async with session_factory() as db:
            job = await db.get(JobStatus, str(job_id))
            if job is None:
                return
            if str(job.status or "").lower() == "completed":
                return
            detail = getattr(exc, "detail", None)
            if isinstance(detail, dict):
                message = str(detail.get("message") or detail.get("code") or detail)
            elif detail:
                message = str(detail)
            else:
                message = str(exc) or exc.__class__.__name__
            job.status = "failed"
            job.progress = 0
            job.message = message[:4000]
            job.completed_at = datetime.utcnow()
            job.result_data = json.dumps({"error": message, "stage": "background_execution"})
            await db.commit()
    except Exception:
        logger.exception("Failed to persist terminal status for queued job %s", job_id)


async def _run_backtest_v2_async(job_id: str, user_id=None, payload_dict=None, plan_code=None):
    from .services.backtest_jobs import execute_job, current_claim
    from .services.backtest_control import checkpoint
    from .schemas.backtests import BacktestRunRequest
    from .api.v1.backtests import _execute_backtest_sync

    worker_engine, session_factory = _fresh_async_engine_and_sessionmaker()
    try:
        async def execute(db, durable_user_id, durable_payload, durable_plan):
            async def publish_progress(progress, message):
                checkpoint()
                claim = current_claim.get()
                async with session_factory() as progress_db:
                    from sqlalchemy import text
                    await progress_db.execute(text("""
                        UPDATE job_status SET progress=:progress, message=:message, updated_at=now()
                        WHERE id=:job AND status='running' AND EXISTS (
                            SELECT 1 FROM backtest_execution WHERE job_id=:job AND fence=:fence AND owner=:owner
                        )
                    """), {"job": job_id, "progress": int(progress), "message": str(message)[:4000],
                           "fence": claim.fence, "owner": claim.owner})
                    await progress_db.commit()
            return await _execute_backtest_sync(
                BacktestRunRequest.model_validate(durable_payload), db,
                {"user_id": durable_user_id}, {"plan_code": durable_plan},
                execution_job_id=job_id, progress_callback=publish_progress,
            )
        return await execute_job(job_id, session_factory, execute)
    finally:
        await worker_engine.dispose()


async def _legacy_unclaimed_backtest_v2_async(job_id: str, user_id: str, payload_dict: Dict[str, Any], plan_code: str | None = None):
    worker_engine, session_factory = _fresh_async_engine_and_sessionmaker()
    try:
        from .api.v1.backtests import _execute_backtest_sync
        from .schemas.backtests import BacktestRunRequest

        payload = BacktestRunRequest.model_validate(payload_dict)

        async def publish_progress(progress: int, message: str) -> None:
            # Use a separate short transaction for status updates so the browser
            # can see real progress without committing the main billing/result
            # transaction early. This also avoids holding the JobStatus row lock
            # throughout a long strategy run.
            try:
                async with session_factory() as progress_db:
                    await progress_db.execute(
                        update(JobStatus)
                        .where(JobStatus.id == str(job_id))
                        .values(status="running", progress=int(progress), message=str(message)[:4000])
                    )
                    await progress_db.commit()
            except Exception:
                logger.exception("Failed to publish progress for queued backtest %s", job_id)

        async with session_factory() as db:
            return await _execute_backtest_sync(
                payload=payload,
                db=db,
                current_user={"user_id": user_id},
                entitlements={"plan_code": plan_code} if plan_code else {},
                execution_job_id=str(job_id),
                progress_callback=publish_progress,
            )
    except Exception as exc:
        await _mark_background_job_failed(session_factory, job_id, exc)
        logger.exception("Queued backtest job %s failed", job_id)
        return {"job_id": job_id, "status": "failed", "error": str(getattr(exc, "detail", None) or exc)}
    finally:
        await worker_engine.dispose()


@celery_app.task(name="app.tasks.run_backtest_v2_task", bind=True, max_retries=0)
def run_backtest_v2_task(self, job_id: str, user_id=None, payload_dict=None, plan_code=None):
    """Durable Celery execution for multi-year Standard Backtests."""
    return asyncio.run(_run_backtest_v2_async(job_id, user_id, payload_dict, plan_code))


def run_backtest_v2_fallback(job_id: str, user_id: str, payload_dict: Dict[str, Any], plan_code: str | None = None):
    """FastAPI BackgroundTasks fallback when Redis/Celery dispatch is unavailable.

    FastAPI runs synchronous background functions in a worker thread, so the
    HTTP response is returned immediately and the main event loop remains free.
    For production durability, run a Celery worker and Redis.
    """
    raise RuntimeError("In-process backtest fallback is disabled; durable dispatch must recover this job")

async def _run_strategy_sandbox_v2_async(job_id: str, admin_user_id: str, strategy_id: str, payload_dict: Dict[str, Any]):
    worker_engine, session_factory = _fresh_async_engine_and_sessionmaker()
    try:
        from .api.v1.admin_strategy_requests import StrategySandboxBacktestIn, _execute_sandbox_backtest
        from .services.sandbox_jobs import (
            claim_sandbox, finish_sandbox, expire_stale_sandbox, update_sandbox_progress,
        )

        payload = StrategySandboxBacktestIn.model_validate(payload_dict)

        async def publish_sandbox_progress(progress: int, message: str) -> None:
            # Separate short transaction: the backtest's DB session may hold a
            # streaming result or long transaction while the engine executes.
            async with session_factory() as progress_db:
                await update_sandbox_progress(progress_db, job_id, progress, message)
        async with session_factory() as db:
            job = await db.get(JobStatus, str(job_id))
            if job is None:
                logger.error("SANDBOX_JOB_NOT_FOUND job=%s", job_id)
                return {"job_id": job_id, "status": "failed", "error": "Job not found"}
            await expire_stale_sandbox(db, job)
            if not await claim_sandbox(db, job_id):
                await db.refresh(job)
                logger.info("SANDBOX_JOB_NOT_CLAIMED job=%s status=%s", job_id, job.status)
                return {"job_id": job_id, "status": job.status}
            logger.info("SANDBOX_JOB_STARTED job=%s strategy=%s", job_id, strategy_id)

            response = await _execute_sandbox_backtest(
                strategy_id=strategy_id,
                payload=payload,
                admin_user={"user_id": admin_user_id, "role": "admin"},
                db=db,
                progress_callback=publish_sandbox_progress,
            )
            data = response.get("data") if isinstance(response, dict) else response
            if not await finish_sandbox(db, job_id, "completed", "Strategy sandbox completed", data):
                await db.refresh(job)
                return {"job_id": job_id, "status": job.status}
            logger.info("SANDBOX_JOB_COMPLETE job=%s strategy=%s", job_id, strategy_id)
            return data
    except Exception as exc:
        from .services.sandbox_jobs import finish_sandbox
        async with session_factory() as failure_db:
            message = str(getattr(exc, "detail", None) or exc)
            await finish_sandbox(failure_db, job_id, "failed", message, {"error": message})
        logger.exception("Queued strategy sandbox job %s failed", job_id)
        return {"job_id": job_id, "status": "failed", "error": str(getattr(exc, "detail", None) or exc)}
    finally:
        await worker_engine.dispose()


@celery_app.task(name="app.tasks.run_strategy_sandbox_v2_task", bind=True, max_retries=0)
def run_strategy_sandbox_v2_task(self, job_id: str, admin_user_id: str, strategy_id: str, payload_dict: Dict[str, Any]):
    """Durable Celery execution for admin strategy sandbox backtests."""
    return asyncio.run(_run_strategy_sandbox_v2_async(job_id, admin_user_id, strategy_id, payload_dict))


def run_strategy_sandbox_v2_fallback(job_id: str, admin_user_id: str, strategy_id: str, payload_dict: Dict[str, Any]):
    """Threaded FastAPI background fallback for sandbox backtests."""
    return asyncio.run(_run_strategy_sandbox_v2_async(job_id, admin_user_id, strategy_id, payload_dict))

async def _run_funded_backtest_v2_async(run_id: str, user_id: str, payload_dict: Dict[str, Any], user_role: str = ""):
    worker_engine, session_factory = _fresh_async_engine_and_sessionmaker()
    try:
        from uuid import UUID
        from .api.v1.funded_backtests import _execute_funded_backtest_run
        from .schemas.funded_backtests import FundedRunRequest

        payload = FundedRunRequest.model_validate(payload_dict)

        async def publish_progress(progress: int, message: str) -> None:
            try:
                async with session_factory() as progress_db:
                    run = await progress_db.get(FundedBacktestRun, UUID(str(run_id)))
                    if run is None:
                        return
                    summary = dict(run.summary_json or {})
                    summary["execution_progress"] = int(progress)
                    summary["execution_message"] = str(message)[:1000]
                    summary.setdefault("execution_started_at", datetime.utcnow().isoformat() + "Z")
                    summary["execution_heartbeat_at"] = datetime.utcnow().isoformat() + "Z"
                    run.summary_json = summary
                    await progress_db.commit()
            except Exception:
                logger.exception("Failed to publish funded progress for run %s", run_id)

        async with session_factory() as db:
            return await _execute_funded_backtest_run(
                db=db,
                run_id=UUID(str(run_id)),
                payload=payload,
                user_id=str(user_id),
                user_role=str(user_role or ""),
                progress_callback=publish_progress,
            )
    except Exception as exc:
        logger.exception("Queued funded backtest run %s failed", run_id)
        try:
            from uuid import UUID
            from .db.models import FundedBacktestRun
            async with session_factory() as db:
                run = await db.get(FundedBacktestRun, UUID(str(run_id)))
                if run is not None and str(run.status or "").upper() == "RUNNING":
                    detail = getattr(exc, "detail", None)
                    if isinstance(detail, dict):
                        message = str(detail.get("message") or detail.get("code") or detail)
                    else:
                        message = str(detail or exc)
                    run.status = "SIMULATION_ERROR"
                    run.failure_reason = message[:4000]
                    run.summary_json = {
                        "status": "SIMULATION_ERROR",
                        "technical_error": message,
                        "execution_mode": "background",
                    }
                    await db.commit()
        except Exception:
            logger.exception("Failed to mark funded run %s as SIMULATION_ERROR", run_id)
        return {"funded_backtest_id": run_id, "status": "SIMULATION_ERROR", "error": str(getattr(exc, "detail", None) or exc)}
    finally:
        await worker_engine.dispose()


@celery_app.task(name="app.tasks.run_funded_backtest_v2_task", bind=True, max_retries=0)
def run_funded_backtest_v2_task(self, run_id: str, user_id: str, payload_dict: Dict[str, Any], user_role: str = ""):
    """Durable Celery execution for long-running funded simulations."""
    return asyncio.run(_run_funded_backtest_v2_async(run_id, user_id, payload_dict, user_role))


def run_funded_backtest_v2_fallback(run_id: str, user_id: str, payload_dict: Dict[str, Any], user_role: str = ""):
    """Threaded FastAPI background fallback for funded simulations."""
    return asyncio.run(_run_funded_backtest_v2_async(run_id, user_id, payload_dict, user_role))


async def _warm_live_strategy_history_async(deployment_id: str, required_count: int) -> dict[str, Any]:
    """Background-only broker history warm-up for one live deployment."""
    from uuid import UUID
    from .db.models import StrategyDeployment
    from .services.live.broker_candle_service import (
        ensure_deployment_candle_history,
        get_deployment_candle_history_status,
    )

    worker_engine, session_factory = _fresh_async_engine_and_sessionmaker()
    try:
        async with session_factory() as db:
            deployment = await db.get(StrategyDeployment, UUID(str(deployment_id)))
            if deployment is None:
                return {
                    "deployment_id": str(deployment_id),
                    "status": "deployment_not_found",
                    "ready": False,
                }
            status = await get_deployment_candle_history_status(db, deployment, int(required_count))
            if status.get("ready"):
                return {"deployment_id": str(deployment_id), "status": "already_ready", **status}
            result = await ensure_deployment_candle_history(db, deployment, int(required_count))
            return {"deployment_id": str(deployment_id), "status": "completed" if result.get("ready") else "incomplete", **result}
    finally:
        await worker_engine.dispose()


@celery_app.task(
    name="app.tasks.warm_live_strategy_history_task",
    bind=True,
    max_retries=8,
    default_retry_delay=90,
)
def warm_live_strategy_history_task(self, deployment_id: str, required_count: int):
    """Single resumable background warm-up per deployment.

    The queue marker remains set ACROSS Celery retries; only a completed or
    terminally failed run clears it. A separate short running lock prevents
    overlapping task bodies. Never retry a Celery Retry exception itself.
    """
    import redis
    from celery.exceptions import Retry
    from .core.config import settings

    lock_key = f"live:history:warmup:lock:{deployment_id}"
    queue_key = f"live:history:warmup:queued:{deployment_id}"
    status_key = f"live:history:warmup:status:{deployment_id}"
    r = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    acquired = bool(r.set(lock_key, str(self.request.id), nx=True, ex=3600))
    if not acquired:
        r.close()
        return {"deployment_id": str(deployment_id), "status": "already_running"}

    retry_scheduled = False
    try:
        r.hset(status_key, mapping={
            "status": "RUNNING",
            "required_count": str(int(required_count)),
            "updated_at": datetime.utcnow().isoformat() + "Z",
        })
        r.expire(status_key, 604800)
        result = asyncio.run(_warm_live_strategy_history_async(str(deployment_id), int(required_count)))
        if result.get("error") and not result.get("ready"):
            raise RuntimeError(str(result["error"]))
        r.hset(status_key, mapping={
            "status": "READY" if result.get("ready") else str(result.get("status") or "INCOMPLETE").upper(),
            "stored_count": str(int(result.get("stored_count") or 0)),
            "required_count": str(int(result.get("required_count") or required_count)),
            "updated_at": datetime.utcnow().isoformat() + "Z",
        })
        r.expire(status_key, 604800)
        return result
    except Retry:
        raise
    except Exception as exc:
        retries = int(getattr(self.request, "retries", 0) or 0)
        max_retries = int(self.max_retries or 8)
        terminal = retries >= max_retries
        r.hset(status_key, mapping={
            "status": "FAILED" if terminal else "RETRYING",
            "error": str(exc)[:1000],
            "updated_at": datetime.utcnow().isoformat() + "Z",
        })
        r.expire(status_key, 604800)
        if terminal:
            raise
        # Slow exponential backoff reduces request storms after HTTP 429.
        # Every successful history page was committed before this task failed.
        countdown = min(600, 90 * (2 ** min(retries, 3)))
        retry_scheduled = True
        raise self.retry(exc=exc, countdown=countdown)
    finally:
        try:
            r.delete(lock_key)
            if not retry_scheduled:
                r.delete(queue_key)
        finally:
            r.close()


@celery_app.task(name="app.tasks.run_live_compatibility_task", bind=True, time_limit=1800)
def run_live_compatibility_task(self, deployment_id: str):
    """Fast repeat validation backed by a previously successful full 80K check.

    The first check of an unknown/changed source still performs the original deep
    strategy execution. Subsequent checks of the same fingerprint reuse ONLY
    the dynamic-output proof; broker, risk, routing and candle coverage are
    validated again. Auto Trade enable approval TTL remains unchanged.
    """
    from uuid import UUID
    import redis
    from sqlalchemy import select
    from .core.config import settings
    from .db.models import StrategyDeployment
    from .services.live.compatibility_service import run_live_compatibility_check
    from .services.live.compatibility_cache import (
        DEEP_CACHE_TTL_SECONDS, create_deep_cache, reuse_deep_cache,
    )
    from .services.live.settings_validation import configuration_fingerprint, COMPATIBILITY_TTL

    async def execute(*, deep: bool):
        engine, sessions = _fresh_async_engine_and_sessionmaker()
        try:
            async with sessions() as db:
                row = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == UUID(deployment_id)))).scalar_one()
                fingerprint_before = await configuration_fingerprint(db, row)
                result = await run_live_compatibility_check(db, UUID(deployment_id), deep_strategy_check=deep)
                # Fail closed if saved strategy/configuration changes during the test.
                db.expire_all()
                row_after = (await db.execute(
                    select(StrategyDeployment).where(StrategyDeployment.id == UUID(deployment_id))
                    .execution_options(populate_existing=True)
                )).scalar_one()
                fingerprint_after = await configuration_fingerprint(db, row_after)
                if fingerprint_after != fingerprint_before:
                    return fingerprint_after, {
                        'status': 'FAIL', 'summary': 'Configuration changed during compatibility validation. Re-run Check.',
                        'checks': [{'name': 'Configuration consistency', 'status': 'FAIL',
                                    'message': 'Saved configuration changed while validation was running.'}],
                    }
                return fingerprint_before, result
        finally:
            await engine.dispose()

    client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
    approval_key = f'live:compatibility:approved:{deployment_id}'
    deep_key = f'live:compatibility:deep_verified:{deployment_id}'
    try:
        fingerprint, lightweight = asyncio.run(execute(deep=False))
        stored = None
        try:
            raw = client.get(deep_key)
            stored = json.loads(raw) if raw else None
        except (TypeError, ValueError, redis.RedisError):
            stored = None
        result = reuse_deep_cache(fingerprint, lightweight, stored)
        if result is None:
            if lightweight.get('status') == 'FAIL':
                result = lightweight
            else:
                fingerprint, result = asyncio.run(execute(deep=True))
                deep_proof = create_deep_cache(fingerprint, result)
                if deep_proof:
                    client.set(deep_key, json.dumps(deep_proof, default=str), ex=DEEP_CACHE_TTL_SECONDS)
            result.setdefault('verification_mode', 'full_deep' if lightweight.get('status') != 'FAIL' else 'lightweight_failed')
        if result.get('status') in {'PASS', 'WARNING'}:
            client.set(approval_key,
                       json.dumps({'fingerprint': fingerprint, 'status': result['status'],
                                   'approved_at': __import__('time').time()}), ex=COMPATIBILITY_TTL)
        else:
            client.delete(approval_key)
        return json.loads(json.dumps(result, default=str))
    finally:
        try:
            client.eval("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                        1, f'live:compatibility:active:{deployment_id}', str(self.request.id))
        finally:
            client.close()


@celery_app.task(name="app.tasks.run_live_full_dry_test_task", bind=True)
def run_live_full_dry_test_task(self, deployment_id: str):
    """Evaluate full live dry test off the HTTP event loop, without order placement.

    Queued only after the authenticated deployment-scoped endpoint authorizes it.
    The original runner computes the same strategy; no V6.4 logic is altered.
    """
    from uuid import UUID
    import redis
    from .core.config import settings
    from .services.live.strategy_runner import run_full_dry_test_for_deployment

    async def _execute():
        # Celery runs asyncio.run() once per job. Reusing a module-level async
        # engine across separate event loops can raise cross-loop pool errors.
        # Use the same fresh worker engine helper as backtest/warm-up tasks.
        worker_engine, session_factory = _fresh_async_engine_and_sessionmaker()
        try:
            async with session_factory() as db:
                return await run_full_dry_test_for_deployment(db, UUID(deployment_id))
        finally:
            await worker_engine.dispose()

    try:
        logger.info("Full dry test started for deployment=%s job=%s", deployment_id, self.request.id)
        # Normalize datetimes/Decimals in non-order result metadata for Celery JSON.
        result = asyncio.run(_execute())
        return json.loads(json.dumps(result, default=str))
    finally:
        # Never delete a newer job's lock after this task finishes.
        try:
            client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
            client.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1, f"live:drytest:active:{deployment_id}", str(self.request.id),
            )
            client.close()
        except Exception:
            logger.exception("Could not release dry-test dedupe marker")


RUN_ONCE_OVERDUE_SECONDS = 900


def _run_once_overdue_watchdog(task, deployment_id: str, done):
    """Observe, never interrupt: a Run Once past its expected duration is
    reported (log + task state) but is NOT killed, because a hard/soft time
    limit could land between a durable order reservation and the broker
    response. Every broker call already has its own bounded timeout."""
    import threading

    def _watch():
        if done.wait(RUN_ONCE_OVERDUE_SECONDS):
            return
        logger.error("RUN_ONCE_OVERDUE deployment=%s job=%s seconds=%s not_interrupted=true",
                     deployment_id, task.request.id, RUN_ONCE_OVERDUE_SECONDS)
        try:
            task.update_state(state="PROGRESS", meta={"overdue": True, "overdue_after_s": RUN_ONCE_OVERDUE_SECONDS})
        except Exception:
            logger.exception("Could not mark Run Once job overdue")

    thread = threading.Thread(target=_watch, name=f"runonce-watchdog-{deployment_id}", daemon=True)
    thread.start()
    return thread


# No time_limit/soft_time_limit: see _run_once_overdue_watchdog. acks_late=False
# makes delivery at-most-once: a worker crash never silently re-runs Run Once;
# the durable PENDING order reservation + reconciliation cover the crash.
@celery_app.task(name="app.tasks.run_live_auto_runner_once_task", bind=True, acks_late=False)
def run_live_auto_runner_once_task(self, deployment_id: str):
    """Run Once off the HTTP request: the SAME run_deployment_if_due(force=True).

    Execution, risk, locking (per-deployment advisory lock) and broker checks
    are unchanged; only the caller moved from the API request to this job.
    """
    import threading
    finished = threading.Event()
    _run_once_overdue_watchdog(self, deployment_id, finished)
    try:
        return _run_live_auto_runner_once(self, deployment_id)
    finally:
        finished.set()


def _run_live_auto_runner_once(self, deployment_id: str):
    from uuid import UUID
    import redis
    from .core.config import settings
    from .core.redis_manager import redis_manager
    from .services.live.auto_runner_service import run_deployment_if_due

    async def _execute():
        worker_engine, session_factory = _fresh_async_engine_and_sessionmaker()
        # Broker adapters share 429 cooldowns/caches through Redis exactly as
        # in the API process.
        await redis_manager.initialize()
        try:
            async with session_factory() as db:
                return await run_deployment_if_due(db, UUID(deployment_id), force=True)
        finally:
            await redis_manager.close()
            await worker_engine.dispose()

    try:
        logger.info("Run Once started deployment=%s job=%s", deployment_id, self.request.id)
        result = asyncio.run(_execute())
        return json.loads(json.dumps(result, default=str))
    finally:
        try:
            client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
            client.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1, f"live:runonce:active:{deployment_id}", str(self.request.id),
            )
            client.close()
        except Exception:
            logger.exception("Could not release run-once dedupe marker")


async def _verified_gap_reseed_async(deployment_id: str, missing_iso: str, target_iso: str) -> dict[str, Any]:
    """Validate session closure AGAIN before a one-time, order-suppressed rebase."""
    from uuid import UUID
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select, func
    from .db.models import BrokerAccount, StrategyDeployment, LiveMarketCandle
    from .services.brokers.factory import get_broker_adapter, get_broker_code
    from .services.live.broker_session_gap import fetch_tradelocker_calendar, classify_missing_slots
    from .services.live.strategy_runner import run_strategy_for_deployment
    from .services.live.runner_scheduler import parse_timeframe_to_seconds

    deployment_uuid = UUID(deployment_id)
    requested_missing = datetime.fromisoformat(missing_iso)
    target = datetime.fromisoformat(target_iso)
    if requested_missing.tzinfo is None or target.tzinfo is None:
        return {'success': False, 'reason': 'unaware_times'}
    engine, sessions = _fresh_async_engine_and_sessionmaker()
    try:
        async with sessions() as db:
            deployment = (await db.execute(select(StrategyDeployment).where(
                StrategyDeployment.id == deployment_uuid))).scalar_one_or_none()
            if (not deployment or deployment.status != 'RUNNING'
                    or str(deployment.mode or '').upper() not in {'DEMO', 'LIVE'}):
                return {'success': False, 'reason': 'deployment_not_eligible'}
            step = parse_timeframe_to_seconds(str(deployment.timeframe))
            cursor = deployment.last_processed_candle_time
            if cursor is None:
                return {'success': False, 'reason': 'no_cursor'}
            cursor = cursor if cursor.tzinfo else cursor.replace(tzinfo=timezone.utc)
            if cursor + timedelta(seconds=step) != requested_missing:
                return {'success': False, 'reason': 'cursor_advanced_or_gap_changed'}
            first = (await db.execute(select(func.min(LiveMarketCandle.candle_time)).where(
                LiveMarketCandle.deployment_id == deployment_uuid,
                LiveMarketCandle.timeframe == deployment.timeframe,
                LiveMarketCandle.is_closed.is_(True),
                LiveMarketCandle.candle_time > cursor,
            ))).scalar_one_or_none()
            if first is None:
                return {'success': False, 'reason': 'missing_postclosure_candles'}
            first = first if first.tzinfo else first.replace(tzinfo=timezone.utc)
            if first <= requested_missing or first > target:
                return {'success': False, 'reason': 'gap_no_longer_matches'}
            broker = (await db.execute(select(BrokerAccount).where(
                BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
            if broker is None or get_broker_code(broker) != 'TRADELOCKER':
                return {'success': False, 'reason': 'broker_not_supported'}
            adapter = get_broker_adapter(broker, db)
            calendar = await fetch_tradelocker_calendar(
                adapter, str(deployment.broker_symbol or deployment.instrument))
            verification = classify_missing_slots(calendar=calendar, missing_open=requested_missing,
                first_pending=first, timeframe_seconds=step) if calendar else 'UNKNOWN'
            if verification != 'CLOSED':
                return {'success': False, 'reason': f'broker_session_{verification.lower()}'}
            # One-time actual 80K cold evaluation. Every older signal, including
            # the latest *reseed* signal, has broker orders unconditionally blocked.
            await db.rollback()
            result = await run_strategy_for_deployment(
                db, deployment_uuid, execute=True, refresh_broker_candles=False,
                candle_time=target, suppress_broker_order_for_catchup=True,
                allow_demo_gap_reseed=True, recovery_calendar=calendar,
                recovery_expected_cursor=cursor)
            # A completed Celery task is not a recovered strategy. Verify that
            # the durable cursor moved to the exact real closed target candle.
            await db.refresh(deployment)
            advanced = deployment.last_processed_candle_time
            advanced = advanced if advanced is None or advanced.tzinfo else advanced.replace(tzinfo=timezone.utc)
            return {**result, 'recovery_cursor_valid': advanced == target,
                    'recovery_cursor_after': advanced.isoformat() if advanced else None}
    finally:
        await engine.dispose()


# Prevent immediate redelivery storms if a heavy recovery child is SIGKILLed.
# Global Celery task_reject_on_worker_lost=True remains unchanged for all
# other tasks; the recovery cursor stays unchanged until verified replay.
@celery_app.task(name='app.tasks.verified_gap_reseed_task', bind=True, base=RecoveryTask, max_retries=0,
                 time_limit=2400, soft_time_limit=2300,
                 acks_late=True, reject_on_worker_lost=False)
def verified_gap_reseed_task(self, deployment_id: str, missing_iso: str, target_iso: str):
    """Run on EXISTING live_history worker; normal strategy runner remains responsive."""
    import redis
    from .core.config import settings

    from .services.live.recovery_lifecycle import claim, finish, exception_reason, MAX_ATTEMPTS
    r = redis.Redis.from_url(settings.redis_url, decode_responses=True,
                             socket_connect_timeout=2, socket_timeout=2)
    token = None
    attempts = 0
    task_id = str(self.request.id)
    try:
        token, attempts = claim(r, deployment_id, task_id, missing_iso, target_iso)
        if token is None:
            return {'deployment_id': deployment_id, 'success': False,
                    'status': 'DUPLICATE_OR_HELD', 'admission': attempts}
        logger.warning('RUNNER_RECOVERY_TASK_STARTED deployment=%s task_id=%s '
                       'attempts=%s historical_orders_suppressed=true',
                       deployment_id, self.request.id, attempts)
        result = asyncio.run(_verified_gap_reseed_async(deployment_id, missing_iso, target_iso))
        good = (bool(result.get('success')) and result.get('recovery_cursor_valid') is True
                and str(result.get('final_action')) not in {
                    'LOCK_SKIPPED', 'HOLD_INCREMENTAL_PRIME_FAILED', 'HOLD_GAP_RESEED_NOT_APPROVED',
                    'HOLD_CANDLE_GAP', 'CANDLE_ALREADY_PROCESSED'})
        # Broker-session UNKNOWN and deployment-lock contention are transient;
        # neither justifies moving a cursor. Back off durably and re-verify the
        # CLOSED market interval in each new task. Source, prime, parity, and
        # historical data validation failures are terminal until repaired.
        from .services.live.verified_recovery import (TRANSIENT_RECOVERY_REASONS,
                                                      recovery_retry_delay_seconds)
        reason = str(result.get('final_action') or result.get('reason') or 'unknown')[:200]
        stage = ('RECOVERED' if good else 'RETRYABLE' if reason in TRANSIENT_RECOVERY_REASONS and attempts < MAX_ATTEMPTS
                 else 'REQUIRES_ATTENTION')
        retry_at = int(__import__('time').time()) + recovery_retry_delay_seconds(attempts)
        finish(r, deployment_id, task_id, token, stage=stage, reason=reason, retry_at=retry_at)
        logger.warning('RUNNER_RECOVERY_TASK_STATUS deployment=%s stage=%s reason=%s '
                       'attempts=%s cursor_valid=%s historical_orders_suppressed=true',
                       deployment_id, stage, reason, attempts,
                       result.get('recovery_cursor_valid'))
        return {'deployment_id': deployment_id, 'success': good,
                'status': stage, 'reason': reason}
    except Exception as exc:
        from .services.live.verified_recovery import (TRANSIENT_RECOVERY_REASONS,
                                                      recovery_retry_delay_seconds)
        reason = exception_reason(exc)
        stage = 'RETRYABLE' if reason in TRANSIENT_RECOVERY_REASONS and attempts < MAX_ATTEMPTS else 'REQUIRES_ATTENTION'
        retry_at = int(__import__('time').time()) + recovery_retry_delay_seconds(attempts)
        if token is not None:
            finish(r, deployment_id, task_id, token, stage=stage, reason=reason, retry_at=retry_at)
        logger.error('RUNNER_RECOVERY_TASK_EXCEPTION deployment=%s stage=%s '
                     'reason=%s attempts=%s cursor_unchanged_or_unverified=true',
                     deployment_id, stage, reason, attempts)
        # No broker orders are retried. Historical parity failures still block.
        raise
    finally:
        r.close()


# This signal is delivered by the Celery parent for a lost prefork child.
# The child itself cannot update Redis after a SIGKILL.
from celery.signals import task_failure


@task_failure.connect(weak=False)
def _hold_lost_verified_gap_reseed(sender=None, task_id=None, exception=None,
                                  args=None, **kwargs):
    if (getattr(sender, 'name', None) != 'app.tasks.verified_gap_reseed_task'
            or type(exception).__name__ not in {'WorkerLostError', 'TimeLimitExceeded'}
            or not isinstance(args, (list, tuple)) or len(args) < 2
            or not task_id):
        return
    from .services.live.recovery_worker_loss import (
        worker_loss_reason, worker_loss_cgroup_memory_events,
    )
    from .core.config import settings
    import redis

    deployment_id, missing_iso = str(args[0]), str(args[1])
    reason = ('TimeLimitExceeded' if type(exception).__name__ == 'TimeLimitExceeded'
              else worker_loss_reason(str(exception)))
    r = redis.Redis.from_url(settings.redis_url, decode_responses=True,
                             socket_connect_timeout=2, socket_timeout=2)
    try:
        from .services.live.recovery_lifecycle import worker_lost
        changed = worker_lost(r, deployment_id, str(task_id), missing_iso, reason)
        if changed:
            logger.error('RUNNER_RECOVERY_WORKER_LOST deployment=%s task_id=%s '
                         'reason=%s cursor_requires_database_verification=true bounded_retry=true '
                         'cgroup_memory_events=%s',
                         deployment_id, task_id, reason,
                         worker_loss_cgroup_memory_events())
    except Exception:
        logger.exception('RUNNER_RECOVERY_WORKER_LOST_STATUS_FAILED deployment=%s '
                         'task_id=%s', deployment_id, task_id)
    finally:
        r.close()


async def _support_ai_retention_purge_async(retention_days: int) -> int:
    from .services.ai.support.service import purge_expired_conversations

    worker_engine, factory = _fresh_async_engine_and_sessionmaker()
    try:
        async with factory() as db:
            return await purge_expired_conversations(db, retention_days=retention_days)
    finally:
        await worker_engine.dispose()


@celery_app.task(bind=True, max_retries=2, default_retry_delay=900)
def support_ai_retention_purge_task(self, retention_days: Optional[int] = None):
    """Delete Support AI conversations idle longer than SUPPORT_AI_RETENTION_DAYS (daily beat)."""
    from .core.config import settings as _settings

    days = int(retention_days or _settings.support_ai_retention_days)
    try:
        deleted = asyncio.run(_support_ai_retention_purge_async(days))
        return {"deleted_conversations": deleted, "retention_days": days}
    except Exception as exc:
        logger.error("Support AI retention purge failed: %s", type(exc).__name__)
        raise self.retry(exc=exc)


async def _admin_copilot_usage_purge_async(retention_days: int) -> int:
    from .core.config import settings as _settings
    from .services.ai.admin_copilot import purge_old_snapshots, purge_old_usage

    worker_engine, factory = _fresh_async_engine_and_sessionmaker()
    try:
        async with factory() as db:
            deleted = await purge_old_usage(db, retention_days)
            # AS-4: redacted output snapshots kept for quality review have a shorter retention.
            await purge_old_snapshots(db, int(_settings.admin_copilot_response_retention_days))
            return deleted
    finally:
        await worker_engine.dispose()


@celery_app.task(bind=True, max_retries=2, default_retry_delay=900)
def admin_copilot_usage_purge_task(self, retention_days: Optional[int] = None):
    """Delete content-free Admin Copilot usage rows older than ADMIN_COPILOT_USAGE_RETENTION_DAYS."""
    from .core.config import settings as _settings

    days = int(retention_days or _settings.admin_copilot_usage_retention_days)
    try:
        deleted = asyncio.run(_admin_copilot_usage_purge_async(days))
        return {"deleted_rows": deleted, "retention_days": days}
    except Exception as exc:
        logger.error("Admin Copilot usage purge failed: %s", type(exc).__name__)
        raise self.retry(exc=exc)


# ---------------------------------------------------------------------------
# Brokers account overview: saved trade history (read-only broker sync).
# Runs on the main celery_worker (default queue). Never on live_history.
# ---------------------------------------------------------------------------

async def _broker_trade_sync_async(coro_factory):
    from .core.redis_manager import redis_manager

    worker_engine, factory = _fresh_async_engine_and_sessionmaker()
    # Each task runs in a new event loop: reconnect Redis here so TradeLocker reads keep yielding to orders
    # and share the platform-wide rate limiter.
    await redis_manager.initialize()
    try:
        return await coro_factory(factory, redis_manager.client)
    finally:
        await worker_engine.dispose()


@celery_app.task(name="app.tasks.broker_trade_sync_task", bind=True, max_retries=0, acks_late=False)
def broker_trade_sync_task(self, broker_account_id: str, trigger: str = "MANUAL"):
    """Sync button: one account's closed trades, balance/equity and open positions."""
    from uuid import UUID
    from .services.broker_analytics.sync import sync_account

    return asyncio.run(_broker_trade_sync_async(
        lambda factory, redis: sync_account(factory, UUID(str(broker_account_id)), trigger, redis=redis)))


@celery_app.task(name="app.tasks.broker_daily_trade_sync_task", bind=True, max_retries=0, acks_late=False)
def broker_daily_trade_sync_task(self):
    """Daily job (sent by the market data scheduler at BROKER_DAILY_SYNC_TIME): every connected
    TradeLocker and MT5 account, one after another. Off unless BROKER_DAILY_SYNC_ENABLED=true."""
    from .services.broker_analytics.sync import run_daily_sync
    from .core.config import settings as _settings

    if not _settings.broker_daily_sync_enabled:
        return {"status": "DISABLED"}
    return asyncio.run(_broker_trade_sync_async(lambda factory, redis: run_daily_sync(factory, redis=redis)))
