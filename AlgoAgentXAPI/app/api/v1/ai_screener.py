from datetime import date as date_type
from datetime import datetime, timezone
from typing import Any, Callable, List, Optional
from uuid import UUID, uuid4
import json
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_admin_user, get_current_user, get_db, get_user_entitlements, require_feature
from ...db.models import JobStatus
from ...services.ai.control import build_screener_dependency
from ...services.ai_screener.service import AIScreenerService

logger = logging.getLogger(__name__)

router = APIRouter()

VALID_MODES = ["basic", "advanced", "premium"]
VALID_DEPTHS = ["light", "medium", "deep"]
ADMIN_RUN_TYPES = ["news", "announcements"]

# Background work opens its own session; tests replace this factory.
_session_factory: Optional[Callable[[], Any]] = None


def _factory():
    if _session_factory is not None:
        return _session_factory
    from ...db.session import async_session

    return async_session


# Response schemas
class NewsItemResponse(BaseModel):
    title: str
    summary: str = ""
    url: str = ""
    date: date_type
    sentiment_label: str
    sentiment_score: float
    symbol: str


class AnnouncementItemResponse(BaseModel):
    title: str
    summary: str = ""
    url: str = ""
    date: date_type
    symbol: str
    exchange: str
    nse_link: Optional[str] = None
    bse_link: Optional[str] = None


class NewsSearchResponse(BaseModel):
    items: List[NewsItemResponse]
    total: int
    query: str
    date: Optional[str] = None


class TopNewsResponse(BaseModel):
    items: List[NewsItemResponse]
    total: int
    date: str
    sentiment_type: str


class LatestAnnouncementsResponse(BaseModel):
    items: List[AnnouncementItemResponse]
    total: int
    date: Optional[str] = None


def _parse_date(value: Optional[str]) -> Optional[date_type]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format. Use YYYY-MM-DD format.")


def _plan_gate(mode: str, depth: str, entitlements: dict) -> None:
    """Plan-based mode/depth access (unchanged rules)."""
    plan_code = str(entitlements.get("plan_code") or "FREE").upper()
    if plan_code == "FREE":
        if mode != "basic" or depth != "light":
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "detail": "Upgrade required",
                    "code": "PLAN_REQUIRED",
                    "message": "Advanced AI screener features require a premium subscription. Free users can only use basic mode with light depth.",
                },
            )
    elif entitlements.get("is_trial", False):
        if mode not in ["basic", "advanced"] or depth not in ["light", "medium"]:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "detail": "Upgrade required",
                    "code": "PLAN_REQUIRED",
                    "message": "Deep analysis and premium features require a paid subscription. Trial users can access basic and advanced modes with light and medium depth.",
                },
            )


# AC-2: AI Control Center availability + request limits run after the feature-access gate.
@router.post("/run", response_model=dict, status_code=status.HTTP_202_ACCEPTED,
             dependencies=[Depends(require_feature("ai_screener")), Depends(build_screener_dependency())])
async def run_ai_screener(
    background_tasks: BackgroundTasks,
    mode: str = Query(..., description="AI screener mode"),
    depth: str = Query(..., description="AI screener depth"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
    entitlements: dict = Depends(get_user_entitlements),
):
    """Submit an AI screener job. Credits are debited together with the job row; a failed run is refunded."""
    if mode not in VALID_MODES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid AI screener mode. Valid modes: {VALID_MODES}")
    if depth not in VALID_DEPTHS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid AI screener depth. Valid depths: {VALID_DEPTHS}")
    _plan_gate(mode, depth, entitlements)

    user_id = current_user["user_id"]
    try:
        job_id, policy = await AIScreenerService.submit_job(db, user_id, mode, depth)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc))
    except Exception:
        logger.exception("AI screener submission failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to submit AI screener job")

    background_tasks.add_task(AIScreenerService.execute_job, job_id, str(user_id), mode, depth, _factory())

    return {
        "job_id": job_id,
        "status": "accepted",
        "message": "AI screener job submitted for processing",
        "mode": mode,
        "depth": depth,
        "policy": policy["policy"],
        "cost": policy["cost"],
        "deducted": policy["deducted"],
        "remaining_balance": policy["remaining_balance"],
        "remaining_included": policy["remaining_included"],
        "policy_message": policy["message"],
        "poll_url": f"/api/v1/ai-screener/{job_id}",
    }


@router.get("/history")
async def get_ai_screener_history(
    mode: Optional[str] = Query(None, description="Filter by AI screener mode"),
    depth: Optional[str] = Query(None, description="Filter by AI screener depth"),
    status_filter: Optional[str] = Query(None, description="Filter by job status"),
    start_date_from: Optional[datetime] = Query(None, description="Filter by start date from"),
    start_date_to: Optional[datetime] = Query(None, description="Filter by start date to"),
    sort_by: str = Query("created_at", description="Sort field"),
    sort_order: str = Query("desc", description="Sort order (asc/desc)"),
    page: int = Query(1, description="Page number", ge=1),
    page_size: int = Query(20, description="Items per page", ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """The caller's own AI screener job history with filtering and pagination."""
    jobs, total_count = await AIScreenerService.get_history(
        db, current_user["user_id"], mode=mode, depth=depth, status_filter=status_filter,
        start_date_from=start_date_from, start_date_to=start_date_to, sort_by=sort_by, sort_order=sort_order,
        page=page, page_size=page_size,
    )
    return {
        "jobs": jobs,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_count": total_count,
            "total_pages": (total_count + page_size - 1) // page_size,
        },
        "filters_applied": {
            "mode": mode,
            "depth": depth,
            "status": status_filter,
            "start_date_from": start_date_from.isoformat() if start_date_from else None,
            "start_date_to": start_date_to.isoformat() if start_date_to else None,
        },
    }


# STORED DATA ENDPOINTS (authenticated users)

@router.get("/news/top-positive", response_model=TopNewsResponse)
async def get_top_positive_news(
    date: str = Query(..., description="Date in YYYY-MM-DD format"),
    limit: int = Query(10, ge=1, le=100, description="Number of items to return"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    items = await AIScreenerService.get_top_positive_news(db, _parse_date(date), limit)
    return {"items": items, "total": len(items), "date": date, "sentiment_type": "positive"}


@router.get("/news/top-negative", response_model=TopNewsResponse)
async def get_top_negative_news(
    date: str = Query(..., description="Date in YYYY-MM-DD format"),
    limit: int = Query(10, ge=1, le=100, description="Number of items to return"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    items = await AIScreenerService.get_top_negative_news(db, _parse_date(date), limit)
    return {"items": items, "total": len(items), "date": date, "sentiment_type": "negative"}


@router.get("/news/search", response_model=NewsSearchResponse)
async def search_news(
    query: str = Query(..., min_length=2, description="Search query (symbol or stock name)"),
    date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    items = await AIScreenerService.search_news(db, query, _parse_date(date))
    return {"items": items, "total": len(items), "query": query, "date": date}


@router.get("/announcements/latest", response_model=LatestAnnouncementsResponse)
async def get_latest_announcements(
    date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format"),
    limit: int = Query(50, ge=1, le=200, description="Number of items to return"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    items = await AIScreenerService.get_latest_announcements(db, _parse_date(date), limit)
    return {"items": items, "total": len(items), "date": date}


@router.get("/status")
async def get_screener_status(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Last run time and status of the NEWS and ANNOUNCEMENTS refreshes."""
    return await AIScreenerService.get_screener_status(db)


# ADMIN ENDPOINTS

@router.post("/admin/run", response_model=dict, status_code=status.HTTP_202_ACCEPTED)
async def admin_trigger_ai_screener_run(
    background_tasks: BackgroundTasks,
    type: str = Query(..., description="Type of AI screener run (news or announcements)"),
    db: AsyncSession = Depends(get_db),
    admin_user: dict = Depends(get_admin_user),
):
    """Admin endpoint to trigger manual AI screener runs."""
    if type not in ADMIN_RUN_TYPES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid AI screener type. Valid types: {ADMIN_RUN_TYPES}")

    job_id = str(uuid4())
    db.add(JobStatus(
        id=job_id,
        user_id=UUID(str(admin_user["user_id"])),
        job_type="ADMIN_AI_SCREENER",
        status="PENDING",
        progress=0,
        message=f"Admin-triggered {type} refresh",
        job_data=json.dumps({"type": type, "triggered_by": "admin"}),
        max_retries=3,
        retry_count=0,
    ))
    await db.commit()

    background_tasks.add_task(_admin_run_refresh, type, job_id, str(admin_user["user_id"]), _factory())

    return {
        "job_id": job_id,
        "status": "accepted",
        "message": f"Admin-triggered {type} refresh submitted for processing",
        "type": type,
        "triggered_by": admin_user["user_id"],
        "poll_url": f"/api/v1/jobs/{job_id}",
    }


async def _admin_run_refresh(kind: str, job_id: str, admin_user_id: str, session_factory) -> None:
    """Admin background refresh (news or announcements) in its own session."""
    from ...services.ai_screener import StorageService
    from ...services.ai_screener.job_handlers import AIScreenerJobService

    label = "news" if kind == "news" else "announcements"
    execute = AIScreenerJobService._execute_news_refresh if kind == "news" else AIScreenerJobService._execute_announcements_refresh

    async with session_factory() as db:
        async def finish(status_value: str, message: str) -> None:
            await db.execute(
                update(JobStatus).where(JobStatus.id == job_id).values(
                    status=status_value, progress=100 if status_value == "COMPLETED" else 0,
                    message=message, completed_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()

        run_id = None
        storage = StorageService(db)
        try:
            await db.execute(
                update(JobStatus).where(JobStatus.id == job_id).values(
                    status="RUNNING", progress=10, message=f"Initializing admin {label} refresh...",
                    started_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()
            run_id = await storage.create_screener_run(run_type=f"admin_{label}_refresh", status="RUNNING", user_id=admin_user_id)
            await execute(db, job_id, admin_user_id, {"symbols": [], "top_n": 10}, storage, run_id)
            await storage.update_screener_run_status(run_id, "completed", finished_at=datetime.now(timezone.utc))
            await finish("COMPLETED", f"Admin {label} refresh completed successfully")
        except Exception as exc:  # noqa: BLE001 - the job must always end in a terminal state
            logger.error("Admin %s refresh %s failed: %s", label, job_id, exc)
            await db.rollback()
            if run_id:
                try:
                    await storage.update_screener_run_status(run_id, "failed", finished_at=datetime.now(timezone.utc), error=str(exc)[:500])
                except Exception:  # noqa: BLE001
                    logger.exception("Could not mark screener run %s failed", run_id)
            await finish("FAILED", f"Admin {label} refresh failed")


# Declared last: a single-segment path parameter would otherwise shadow /status and /history.
@router.get("/{job_id}", response_model=dict)
async def get_ai_screener_job_status(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """The caller's own AI screener job; other users' jobs return 404."""
    job_status = await AIScreenerService.get_job_status(db, job_id, current_user["user_id"])
    if not job_status:
        raise HTTPException(status_code=404, detail="AI screener job not found")
    return job_status
