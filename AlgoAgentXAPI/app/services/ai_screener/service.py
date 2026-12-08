import json
import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional
from uuid import UUID, uuid4

from sqlalchemy import and_, asc, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import JobStatus, ScreenerAnnouncements, ScreenerNews, ScreenerRuns
from ...services.credits.management import CreditManagementService
from .job_handlers import AIScreenerJobService

logger = logging.getLogger(__name__)

JOB_TYPE = "AI_SCREENER"
POSITIVE_LABELS = ("POSITIVE", "VERY_POSITIVE")
NEGATIVE_LABELS = ("NEGATIVE", "VERY_NEGATIVE")
# screener_runs.run_type values written by each refresh path, grouped for the status endpoint.
NEWS_RUN_TYPES = ("NEWS", "ai_screener_news_refresh", "admin_news_refresh")
ANNOUNCEMENT_RUN_TYPES = ("ANNOUNCEMENTS", "ai_screener_announcements_refresh", "admin_announcements_refresh")
HISTORY_SORT_FIELDS = ("created_at", "updated_at", "completed_at", "status")


def _uid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _load_json(raw: Any) -> Dict[str, Any]:
    """job_status stores parameters/results as JSON text; tolerate NULL and malformed values."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _news_item(item: ScreenerNews) -> Dict[str, Any]:
    return {
        "title": item.title,
        "summary": item.summary or "",
        "url": item.url or "",
        "date": item.news_date,
        "sentiment_label": item.sentiment_label or "NEUTRAL",
        "sentiment_score": float(item.sentiment_score or 0.0),
        "symbol": item.symbol,
    }


def _announcement_item(item: ScreenerAnnouncements) -> Dict[str, Any]:
    exchange = (item.exchange or "").upper()
    return {
        "title": item.title,
        "summary": item.category or "",
        "url": item.url or "",
        "date": item.announce_date,
        "symbol": item.symbol,
        "exchange": item.exchange,
        "nse_link": item.url if exchange == "NSE" else None,
        "bse_link": item.url if exchange == "BSE" else None,
    }


def _label_in(labels) -> Any:
    return func.upper(ScreenerNews.sentiment_label).in_(labels)


class AIScreenerService:
    """Main service for AI Screener operations with credit management."""

    # ------------------------------------------------------------------ submission

    @staticmethod
    async def submit_job(db: AsyncSession, user_id: str, mode: str, depth: str) -> tuple[str, Dict[str, Any]]:
        """Create the job and debit its credits in ONE transaction.

        Either both the job row and the debit are committed, or neither is: a failure after the
        debit can no longer leave the user charged for a job that does not exist.
        Raises ValueError for insufficient credits (nothing is written).
        """
        job_id = str(uuid4())
        cost = await CreditManagementService.compute_ai_screener_cost(mode, depth)
        try:
            balance = await CreditManagementService.get_user_balance(db, user_id)
            if balance < cost:
                raise ValueError(f"Insufficient credits. Current balance: {balance}, Required: {cost}")
            policy = {
                "policy": "credits_deducted",
                "cost": float(cost),
                "deducted": float(cost),
                "remaining_balance": float(balance - cost),
                "remaining_included": 0,  # No included credits for AI screener
                "message": f"AI screener credits deducted: {cost}",
            }
            job = JobStatus(
                id=job_id,
                user_id=_uid(user_id),
                job_type=JOB_TYPE,
                status="PENDING",
                progress=0,
                message="AI screener job submitted",
                job_data=json.dumps({
                    "mode": mode, "depth": depth, "policy": policy["policy"], "cost": policy["cost"],
                    "deducted": policy["deducted"], "policy_message": policy["message"],
                    "remaining_balance": policy["remaining_balance"], "remaining_included": policy["remaining_included"],
                }),
                max_retries=0,
                retry_count=0,
            )
            db.add(job)
            await db.flush()  # credit_transactions.job_id references this row
            txn = await CreditManagementService.debit_credits(
                db=db,
                user_id=user_id,
                amount=cost,
                description=f"AI screener run: {mode} mode, {depth} depth",
                job_id=job_id,
                metadata={"operation": "ai_screener", "mode": mode, "depth": depth, "cost": float(cost)},
                auto_commit=False,
            )
            job.debit_txn_id = txn.id
            policy["remaining_balance"] = float(txn.balance_after)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        return job_id, policy

    @staticmethod
    async def check_subscription_and_credits(db: AsyncSession, user_id: str, mode: str, depth: str) -> Dict[str, Any]:
        """Backward-compatible wrapper: submit (job + debit) and return the policy with its job_id."""
        job_id, policy = await AIScreenerService.submit_job(db, user_id, mode, depth)
        return {**policy, "job_id": job_id}

    # ------------------------------------------------------------------ reads

    @staticmethod
    def job_payload(job: JobStatus) -> Dict[str, Any]:
        params = _load_json(job.job_data)
        return {
            "job_id": job.id,
            "status": job.status,
            "progress": job.progress,
            "message": job.message,
            "mode": params.get("mode"),
            "depth": params.get("depth"),
            "policy": params.get("policy"),
            "cost": params.get("cost"),
            "deducted": params.get("deducted"),
            "policy_message": params.get("policy_message"),
            "remaining_balance": params.get("remaining_balance"),
            "remaining_included": params.get("remaining_included"),
            "created_at": _iso(job.created_at),
            "updated_at": _iso(job.updated_at),
            "started_at": _iso(job.started_at),
            "completed_at": _iso(job.completed_at),
            "result": _load_json(job.result_data) or None,
        }

    @staticmethod
    async def get_job_status(db: AsyncSession, job_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        """The caller's own AI screener job, or None (other users' jobs are indistinguishable from missing)."""
        result = await db.execute(
            select(JobStatus).where(JobStatus.id == job_id, JobStatus.user_id == _uid(user_id), JobStatus.job_type == JOB_TYPE)
        )
        job = result.scalar_one_or_none()
        return AIScreenerService.job_payload(job) if job else None

    @staticmethod
    async def get_history(
        db: AsyncSession,
        user_id: str,
        *,
        mode: Optional[str] = None,
        depth: Optional[str] = None,
        status_filter: Optional[str] = None,
        start_date_from: Optional[datetime] = None,
        start_date_to: Optional[datetime] = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[List[Dict[str, Any]], int]:
        query = select(JobStatus).where(JobStatus.user_id == _uid(user_id), JobStatus.job_type == JOB_TYPE)
        if status_filter:
            query = query.where(JobStatus.status == status_filter)
        if start_date_from:
            query = query.where(JobStatus.created_at >= start_date_from)
        if start_date_to:
            query = query.where(JobStatus.created_at <= start_date_to)
        column = getattr(JobStatus, sort_by if sort_by in HISTORY_SORT_FIELDS else "created_at")
        query = query.order_by(asc(column) if sort_order.lower() == "asc" else desc(column))
        jobs = [AIScreenerService.job_payload(j) for j in (await db.execute(query)).scalars().all()]
        # mode/depth live inside the JSON job_data text column: filter after decoding.
        if mode:
            jobs = [j for j in jobs if j["mode"] == mode]
        if depth:
            jobs = [j for j in jobs if j["depth"] == depth]
        start = (page - 1) * page_size
        return jobs[start:start + page_size], len(jobs)

    # ------------------------------------------------------------------ status updates

    @staticmethod
    async def update_job_status(
        db: AsyncSession,
        job_id: str,
        status: str,
        result: Optional[Dict[str, Any]] = None,
        *,
        message: Optional[str] = None,
        progress: Optional[int] = None,
        commit: bool = True,
    ) -> None:
        now = _utcnow()
        values: Dict[str, Any] = {"status": status, "updated_at": now}
        if status == "RUNNING":
            values["started_at"] = now
        elif status in ("COMPLETED", "FAILED"):
            values["completed_at"] = now
        if result is not None:
            values["result_data"] = json.dumps(result, default=str)
        if message is not None:
            values["message"] = message
        if progress is not None:
            values["progress"] = progress
        await db.execute(update(JobStatus).where(JobStatus.id == job_id).values(**values))
        if commit:
            await db.commit()

    @staticmethod
    async def refund_credits_on_failure(db: AsyncSession, user_id: str, cost: float, job_id: str, *, auto_commit: bool = True) -> None:
        if cost and cost > 0:
            await CreditManagementService.refund_credits(
                db=db,
                user_id=user_id,
                amount=Decimal(str(cost)),
                description=f"AI screener job failed: {job_id}",
                job_id=job_id,
                metadata={"refunded_for_job": job_id},
                auto_commit=auto_commit,
            )

    @staticmethod
    async def fail_and_refund(db: AsyncSession, job_id: str, user_id: str, error: str) -> bool:
        """Mark the job FAILED and refund its debit exactly once (both in one transaction).

        Returns False when the job was already finished, so a repeated failure never refunds twice.
        """
        await db.rollback()  # discard whatever the failed step left in the session
        job = (await db.execute(select(JobStatus).where(JobStatus.id == job_id).with_for_update())).scalar_one_or_none()
        if job is None or job.status in ("COMPLETED", "FAILED"):
            await db.rollback()
            return False
        cost = float(_load_json(job.job_data).get("deducted") or 0)
        await AIScreenerService.update_job_status(
            db, job_id, "FAILED",
            {"status": "failed", "error": error, "refunded": cost, "execution_time": _utcnow().isoformat()},
            message="AI screener analysis failed; credits refunded", progress=0, commit=False,
        )
        await AIScreenerService.refund_credits_on_failure(db, user_id, cost, job_id, auto_commit=False)
        await db.commit()
        return True

    # ------------------------------------------------------------------ execution

    @staticmethod
    async def build_analysis(db: AsyncSession, mode: str, depth: str, today: Optional[date] = None) -> Dict[str, Any]:
        """Result payload from stored, already sentiment-scored news and announcements.

        Uses the most recent day with stored news (not later than today), so a refresh that has not
        yet run today still yields the latest available analysis.
        """
        today = today or _utcnow().date()
        news_day = (await db.execute(select(func.max(ScreenerNews.news_date)).where(ScreenerNews.news_date <= today))).scalar()
        ann_day = (await db.execute(
            select(func.max(ScreenerAnnouncements.announce_date)).where(ScreenerAnnouncements.announce_date <= today)
        )).scalar()
        positive = await AIScreenerService.get_top_positive_news(db, news_day, 10) if news_day else []
        negative = await AIScreenerService.get_top_negative_news(db, news_day, 10) if news_day else []
        announcements = await AIScreenerService.get_latest_announcements(db, ann_day, 20) if ann_day else []

        def _serialize(items):
            return [{**i, "date": _iso(i["date"])} for i in items]

        return {
            "status": "completed",
            "mode": mode,
            "depth": depth,
            "analysis_date": _iso(news_day or today),
            "execution_time": _utcnow().isoformat(),
            "top_positive_news": _serialize(positive),
            "top_negative_news": _serialize(negative),
            "latest_announcements": _serialize(announcements),
            "summary": {
                "total_positive_news": len(positive),
                "total_negative_news": len(negative),
                "total_announcements": len(announcements),
                "analysis_mode": mode,
                "analysis_depth": depth,
                "data_available": bool(news_day or ann_day),
            },
        }

    @staticmethod
    async def execute_job(
        job_id: str,
        user_id: str,
        mode: str,
        depth: str,
        session_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        """Background execution with its OWN session (the request session is closed by now)."""
        if session_factory is None:
            from ...db.session import async_session as session_factory
        async with session_factory() as db:
            try:
                await AIScreenerService.update_job_status(
                    db, job_id, "RUNNING", message="Processing AI screener analysis...", progress=10
                )
                result = await AIScreenerService.build_analysis(db, mode, depth)
                await AIScreenerService.update_job_status(
                    db, job_id, "COMPLETED", result, message="AI screener analysis completed", progress=100
                )
            except Exception as exc:  # noqa: BLE001 - every failure must end FAILED + refunded
                logger.error("AI screener job %s failed: %s", job_id, exc)
                try:
                    await AIScreenerService.fail_and_refund(db, job_id, user_id, "AI screener analysis failed")
                except Exception as refund_error:  # noqa: BLE001
                    logger.error("AI screener job %s: could not mark failed/refund: %s", job_id, refund_error)

    # ------------------------------------------------------------------ stored data queries

    @staticmethod
    async def get_top_positive_news(db: AsyncSession, date: date, limit: int = 10) -> List[Dict[str, Any]]:
        query = (
            select(ScreenerNews)
            .where(ScreenerNews.news_date == date, _label_in(POSITIVE_LABELS))
            .order_by(desc(ScreenerNews.sentiment_score))
            .limit(limit)
        )
        return [_news_item(i) for i in (await db.execute(query)).scalars().all()]

    @staticmethod
    async def get_top_negative_news(db: AsyncSession, date: date, limit: int = 10) -> List[Dict[str, Any]]:
        query = (
            select(ScreenerNews)
            .where(ScreenerNews.news_date == date, _label_in(NEGATIVE_LABELS))
            .order_by(asc(ScreenerNews.sentiment_score))
            .limit(limit)
        )
        return [_news_item(i) for i in (await db.execute(query)).scalars().all()]

    @staticmethod
    async def search_news(db: AsyncSession, query: str, date: Optional[date] = None, limit: int = 100) -> List[Dict[str, Any]]:
        pattern = f"%{query}%"
        stmt = select(ScreenerNews).where(
            or_(
                ScreenerNews.title.ilike(pattern),
                ScreenerNews.summary.ilike(pattern),
                ScreenerNews.symbol.ilike(pattern),
                ScreenerNews.stock_name.ilike(pattern),
            )
        )
        if date:
            stmt = stmt.where(ScreenerNews.news_date == date)
        stmt = stmt.order_by(desc(ScreenerNews.news_date)).limit(limit)
        return [_news_item(i) for i in (await db.execute(stmt)).scalars().all()]

    @staticmethod
    async def get_latest_announcements(db: AsyncSession, date: Optional[date] = None, limit: int = 50) -> List[Dict[str, Any]]:
        stmt = select(ScreenerAnnouncements)
        if date:
            stmt = stmt.where(ScreenerAnnouncements.announce_date == date)
        stmt = stmt.order_by(desc(ScreenerAnnouncements.announce_date), desc(ScreenerAnnouncements.created_at)).limit(limit)
        return [_announcement_item(i) for i in (await db.execute(stmt)).scalars().all()]

    @staticmethod
    async def get_screener_status(db: AsyncSession) -> Dict[str, Any]:
        async def latest(run_types):
            stmt = (
                select(ScreenerRuns)
                .where(ScreenerRuns.run_type.in_(run_types))
                .order_by(desc(ScreenerRuns.started_at))
                .limit(1)
            )
            run = (await db.execute(stmt)).scalar_one_or_none()
            return {
                "last_run": _iso(run.started_at) if run else None,
                "status": run.status if run else "never_run",
                "finished_at": _iso(run.finished_at) if run else None,
                "error": run.error if run else None,
            }

        return {"news": await latest(NEWS_RUN_TYPES), "announcements": await latest(ANNOUNCEMENT_RUN_TYPES)}

    @staticmethod
    async def trigger_admin_run(
        db: AsyncSession,
        user_id: str,
        run_type: str,
        symbols: Optional[List[str]] = None,
        top_n: Optional[int] = None
    ) -> str:
        """
        Trigger admin-run AI screener job.
        
        Args:
            db: Database session
            user_id: Admin user ID
            run_type: Type of run (news or announcements)
            symbols: Optional list of symbols
            top_n: Optional number of items per symbol
            
        Returns:
            Job ID
        """
        job_type = f"ADMIN_AI_SCREENER_{run_type.upper()}"
        
        # Create job parameters
        job_data = {
            "symbols": symbols or [],
            "top_n": top_n or 10
        }
        
        # Create job record
        job_id = await AIScreenerJobService.create_ai_screener_job(
            db=db,
            user_id=user_id,
            job_type=job_type,
            job_data=job_data,
            max_retries=3
        )
        
