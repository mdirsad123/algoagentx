"""AI quality monitoring API (AS-4), mounted at ``/admin/ai-quality``.

* ``/metrics``: request/success/failure, provider/model, tokens, cost, latency, fallback,
  feedback and draft outcomes (``review_ai_quality`` or ``view_usage``).
* ``/review``: human review queue (``review_ai_quality``). Reviewers can mark items reviewed and
  raise a knowledge-base task; documentation is never changed automatically.
* ``/results/{usage_id}/feedback`` and ``/outcome``: the admin who ran a Copilot action rates it
  and reports what they did with a reply draft. First-hand only (own results).
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_admin_user, get_db
from app.db.models.admin_copilot import AdminCopilotUsage
from app.services.support_kb.access import admin_names, require_permission
from app.services.support_kb.quality import (
    FeedbackInput,
    OutcomeInput,
    QualityError,
    ReviewDecision,
    add_to_review,
    decide_review,
    quality_metrics,
    record_outcome,
    review_queue,
    submit_feedback,
)
from app.utils.api_response import success_response

router = APIRouter()


def _raise(exc: QualityError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail())


def _invalid(exc: ValidationError, code: str) -> HTTPException:
    first = exc.errors()[0].get("msg", "Invalid value") if exc.errors() else "Invalid value"
    return HTTPException(status_code=422, detail={"code": code, "message": str(first)})


@router.get("/metrics")
async def get_quality_metrics(
    days: int = Query(30, ge=1, le=366),
    provider: Optional[str] = Query(None, max_length=30),
    model: Optional[str] = Query(None, max_length=120),
    operation: Optional[str] = Query(None, max_length=40),
    admin_id: Optional[str] = Query(None, max_length=36),
    outcome: Optional[Literal["success", "failed"]] = None,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    _, perms = await require_permission(db, current_user, "review_ai_quality", "view_usage")
    try:
        report = await quality_metrics(db, days=days, provider=provider, model=model, operation=operation, admin_id=admin_id, outcome=outcome)
    except QualityError as exc:
        _raise(exc)
    admin_ids = (await db.execute(select(AdminCopilotUsage.admin_id).where(AdminCopilotUsage.admin_id.isnot(None)).distinct().limit(200))).scalars().all()
    names = await admin_names(db, admin_ids)
    report["admins"] = sorted(({"id": k, "name": v} for k, v in names.items()), key=lambda a: a["name"].lower())
    report["permissions"] = {"review": bool(perms.get("review_ai_quality")), "view_usage": bool(perms.get("view_usage"))}
    return success_response(report)


@router.get("/review")
async def get_review_queue(
    status: Literal["open", "reviewed", "dismissed", "all"] = "open",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    await require_permission(db, current_user, "review_ai_quality")
    return success_response(await review_queue(db, status=status, page=page, page_size=page_size))


@router.post("/review/{item_id}")
async def post_review_decision(item_id: str, payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, "review_ai_quality")
    try:
        data = ReviewDecision.model_validate(payload)
    except ValidationError as exc:
        raise _invalid(exc, "AI_REVIEW_INVALID")
    try:
        return success_response(await decide_review(db, item_id, admin["user_id"], data), "Review saved")
    except QualityError as exc:
        await db.rollback()
        _raise(exc)


@router.post("/results/{usage_id}/review")
async def post_add_to_review(usage_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, "review_ai_quality")
    try:
        return success_response(await add_to_review(db, usage_id, admin["user_id"]), "Added to the review queue")
    except QualityError as exc:
        await db.rollback()
        _raise(exc)


@router.post("/results/{usage_id}/feedback")
async def post_feedback(usage_id: str, payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, "use_copilot")
    try:
        data = FeedbackInput.model_validate(payload)
    except ValidationError as exc:
        raise _invalid(exc, "AI_FEEDBACK_INVALID")
    try:
        return success_response(await submit_feedback(db, usage_id, admin["user_id"], data), "Thanks for the feedback")
    except QualityError as exc:
        await db.rollback()
        _raise(exc)


@router.post("/results/{usage_id}/outcome")
async def post_outcome(usage_id: str, payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, "use_copilot")
    try:
        data = OutcomeInput.model_validate(payload)
    except ValidationError as exc:
        raise _invalid(exc, "AI_OUTCOME_INVALID")
    try:
        return success_response(await record_outcome(db, usage_id, admin["user_id"], data))
    except QualityError as exc:
        await db.rollback()
        _raise(exc)
