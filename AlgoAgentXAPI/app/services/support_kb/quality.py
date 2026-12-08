"""AI quality monitoring for the Admin Support Copilot (AS-4).

Sources: ``admin_copilot_usage`` (one row per request, with retrieval facts and the admin-reported
draft outcome), ``ai_quality_feedback`` (human ratings) and ``ai_review_items`` (review queue).

A provider answer is never treated as "correct": success only means a schema-valid reply was
returned. Quality is reported only from human feedback and draft outcomes. Nothing here changes
documentation, tickets or prompts automatically, and nothing is used to train any model.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.admin_copilot import AdminCopilotUsage, CopilotUsageStatus
from app.db.models.knowledge_base import (
    FEEDBACK_RATINGS,
    NEGATIVE_RATINGS,
    AIQualityFeedback,
    AIReviewItem,
    GapStatus,
    KnowledgeGapSuggestion,
    ReviewStatus,
)
from app.db.models.users import User
from app.services.ai.admin_copilot.settings import OPERATION_LABELS

from .audit import record_audit

DRAFT_ACTIONS = ("inserted", "discarded", "sent")


class QualityError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code, self.code, self.message = status_code, code, message

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _uid(value: Any) -> Optional[uuid.UUID]:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


class FeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    rating: str
    comment: str = Field(default="", max_length=1000)
    article_refs: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("rating")
    @classmethod
    def _rating(cls, value: str) -> str:
        if value not in FEEDBACK_RATINGS:
            raise ValueError("Unknown rating")
        return value

    @field_validator("article_refs")
    @classmethod
    def _refs(cls, value: list[str]) -> list[str]:
        return [str(v).strip()[:160] for v in value if str(v).strip()][:10]


class OutcomeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str
    edited: Optional[bool] = None

    @field_validator("action")
    @classmethod
    def _action(cls, value: str) -> str:
        if value not in DRAFT_ACTIONS:
            raise ValueError("Unknown action")
        return value


async def _own_usage(db: AsyncSession, usage_id: Any, admin_id: str) -> AdminCopilotUsage:
    """A Copilot request the CURRENT admin made (feedback/outcomes are first-hand only)."""
    uid = _uid(usage_id)
    row = await db.get(AdminCopilotUsage, uid) if uid else None
    if row is None or str(row.admin_id or "").lower() != str(admin_id).lower():
        raise QualityError(404, "AI_USAGE_NOT_FOUND", "Copilot result not found.")
    return row


async def submit_feedback(db: AsyncSession, usage_id: Any, admin_id: str, data: FeedbackInput) -> dict[str, Any]:
    usage = await _own_usage(db, usage_id, admin_id)
    if usage.status not in (CopilotUsageStatus.SUCCESS, CopilotUsageStatus.INVALID_OUTPUT):
        raise QualityError(409, "AI_FEEDBACK_NOT_ALLOWED", "Feedback can only be given on a completed Copilot result.")
    row = (await db.execute(select(AIQualityFeedback).where(AIQualityFeedback.usage_id == usage.id, AIQualityFeedback.admin_id == _uid(admin_id)))).scalar_one_or_none()
    if row is None:
        row = AIQualityFeedback(usage_id=usage.id, admin_id=_uid(admin_id), created_at=_now())
        db.add(row)
    row.rating, row.comment, row.article_refs, row.updated_at = data.rating, data.comment, list(data.article_refs), _now()
    queued = False
    if data.rating in NEGATIVE_RATINGS:
        queued = await _queue(db, usage.id, data.rating)
    await db.commit()
    return {"usage_id": str(usage.id), "rating": data.rating, "queued_for_review": queued}


async def _queue(db: AsyncSession, usage_id: uuid.UUID, reason: str) -> bool:
    existing = (await db.execute(select(AIReviewItem).where(AIReviewItem.usage_id == usage_id))).scalar_one_or_none()
    if existing is not None:
        if existing.status != ReviewStatus.OPEN:
            existing.status, existing.reason = ReviewStatus.OPEN, reason[:40]
        return True
    db.add(AIReviewItem(usage_id=usage_id, reason=reason[:40], status=ReviewStatus.OPEN, created_at=_now()))
    return True


async def record_outcome(db: AsyncSession, usage_id: Any, admin_id: str, data: OutcomeInput) -> dict[str, Any]:
    usage = await _own_usage(db, usage_id, admin_id)
    if usage.operation not in ("reply_generation", "translation"):
        raise QualityError(409, "AI_OUTCOME_NOT_ALLOWED", "Draft outcomes apply to reply drafts and translations only.")
    # "sent" is final; "inserted" upgrades "discarded" (admin changed their mind) but never downgrades "sent".
    if usage.draft_action == "sent" and data.action != "sent":
        return {"usage_id": str(usage.id), "draft_action": usage.draft_action, "draft_edited": usage.draft_edited}
    usage.draft_action = data.action
    if data.action == "sent":
        usage.draft_edited = bool(data.edited)
    await db.commit()
    return {"usage_id": str(usage.id), "draft_action": usage.draft_action, "draft_edited": usage.draft_edited}


async def add_to_review(db: AsyncSession, usage_id: Any, actor: str) -> dict[str, Any]:
    uid = _uid(usage_id)
    usage = await db.get(AdminCopilotUsage, uid) if uid else None
    if usage is None:
        raise QualityError(404, "AI_USAGE_NOT_FOUND", "Copilot result not found.")
    await _queue(db, usage.id, "manual")
    await record_audit(db, actor_id=actor, action="ai.review_queued", entity_type="copilot_usage", entity_id=usage.id, details={"reason": "manual"})
    await db.commit()
    return {"usage_id": str(usage.id), "queued": True}


# ------------------------------------------------------------------ metrics

def _filters(*, start: datetime, end: datetime, provider: Optional[str], model: Optional[str], operation: Optional[str], admin_id: Optional[str], outcome: Optional[str]) -> list[Any]:
    conds: list[Any] = [AdminCopilotUsage.created_at >= start, AdminCopilotUsage.created_at < end]
    if provider:
        conds.append(AdminCopilotUsage.provider == provider)
    if model:
        conds.append(AdminCopilotUsage.model == model)
    if operation:
        conds.append(AdminCopilotUsage.operation == operation)
    if admin_id:
        uid = _uid(admin_id)
        if uid is None:
            raise QualityError(422, "AI_QUALITY_BAD_FILTER", "Unknown admin.")
        conds.append(AdminCopilotUsage.admin_id == uid)
    if outcome == "success":
        conds.append(AdminCopilotUsage.status == CopilotUsageStatus.SUCCESS)
    elif outcome == "failed":
        conds.append(AdminCopilotUsage.status.in_([CopilotUsageStatus.FAILED, CopilotUsageStatus.INVALID_OUTPUT]))
    elif outcome:
        raise QualityError(422, "AI_QUALITY_BAD_FILTER", "Unknown outcome filter.")
    return conds


def _bucket_columns():
    U = AdminCopilotUsage
    return (
        func.count(U.id),
        func.sum(case((U.status == CopilotUsageStatus.SUCCESS, 1), else_=0)),
        func.sum(case((U.status == CopilotUsageStatus.FAILED, 1), else_=0)),
        func.sum(case((U.status == CopilotUsageStatus.INVALID_OUTPUT, 1), else_=0)),
        func.sum(case((U.status == CopilotUsageStatus.PENDING, 1), else_=0)),
        func.sum(case((U.fallback_used.is_(True), 1), else_=0)),
        func.coalesce(func.sum(U.total_tokens), 0),
        func.coalesce(func.sum(U.estimated_cost_usd), 0),
        func.avg(case((U.status.in_([CopilotUsageStatus.SUCCESS, CopilotUsageStatus.INVALID_OUTPUT]), U.latency_ms), else_=None)),
    )


def _bucket(row: Any) -> dict[str, Any]:
    requests, success, failed, invalid, pending, fallback, tokens, cost, latency = row
    requests = int(requests or 0)
    finished = requests - int(pending or 0)
    return {
        "requests": requests,
        "success": int(success or 0),
        "failed": int(failed or 0),
        "invalid_output": int(invalid or 0),
        "in_progress": int(pending or 0),
        "success_rate_pct": round(100 * int(success or 0) / finished, 1) if finished else None,
        "fallback_rate_pct": round(100 * int(fallback or 0) / requests, 1) if requests else None,
        "total_tokens": int(tokens or 0),
        "estimated_cost_usd": round(float(cost or 0), 6),
        "avg_latency_ms": round(float(latency), 0) if latency is not None else None,
    }


async def quality_metrics(db: AsyncSession, *, days: int = 30, provider: Optional[str] = None, model: Optional[str] = None,
                          operation: Optional[str] = None, admin_id: Optional[str] = None, outcome: Optional[str] = None,
                          now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or _now()
    start = now - timedelta(days=int(days))
    conds = _filters(start=start, end=now, provider=provider, model=model, operation=operation, admin_id=admin_id, outcome=outcome)
    U = AdminCopilotUsage
    overall = _bucket((await db.execute(select(*_bucket_columns()).where(*conds))).one())

    async def grouped(col: Any) -> list[tuple[Any, dict[str, Any]]]:
        rows = (await db.execute(select(col, *_bucket_columns()).where(*conds).group_by(col))).all()
        return [(r[0], _bucket(r[1:])) for r in rows]

    by_provider = [{"provider": k or "none", **v} for k, v in await grouped(U.provider)]
    by_model = [{"model": k or "none", **v} for k, v in await grouped(U.model)]
    by_operation = [{"operation": k, "label": OPERATION_LABELS.get(k, k), **v} for k, v in await grouped(U.operation)]
    for rows in (by_provider, by_model, by_operation):
        rows.sort(key=lambda r: -r["requests"])

    # latency p95 (successful calls) from the latency column only
    latencies = sorted(int(v) for v in (await db.execute(select(U.latency_ms).where(*conds, U.latency_ms.isnot(None), U.status == CopilotUsageStatus.SUCCESS))).scalars().all())
    overall["p95_latency_ms"] = latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))] if latencies else None

    errors = [{"error_kind": k or "unknown", "count": int(n)} for k, n in (await db.execute(
        select(U.error_kind, func.count(U.id)).where(*conds, U.status.in_([CopilotUsageStatus.FAILED, CopilotUsageStatus.INVALID_OUTPUT])).group_by(U.error_kind)
    )).all()]
    errors.sort(key=lambda r: -r["count"])

    # Human feedback on requests in the window
    F = AIQualityFeedback
    fb_rows = (await db.execute(select(F.rating, func.count(F.id)).join(U, U.id == F.usage_id).where(*conds).group_by(F.rating))).all()
    feedback = {r: 0 for r in FEEDBACK_RATINGS}
    for rating, n in fb_rows:
        feedback[rating] = int(n)
    rated = sum(feedback.values())
    feedback_summary = {
        "counts": feedback,
        "rated_requests": rated,
        "helpful_pct": round(100 * (feedback["helpful"] + 0.5 * feedback["partially_helpful"]) / rated, 1) if rated else None,
        "coverage_pct": round(100 * rated / overall["success"], 1) if overall["success"] else None,
        "note": "Quality is measured from admin feedback only. A successful provider response is not treated as a correct answer.",
    }

    # Reply-draft outcomes reported by the admins' clients
    draft_conds = [*conds, U.operation == "reply_generation", U.status == CopilotUsageStatus.SUCCESS]
    drafts, inserted, discarded, sent, sent_edited = (await db.execute(select(
        func.count(U.id),
        func.sum(case((U.draft_action.in_(["inserted", "sent"]), 1), else_=0)),
        func.sum(case((U.draft_action == "discarded", 1), else_=0)),
        func.sum(case((U.draft_action == "sent", 1), else_=0)),
        func.sum(case((and_(U.draft_action == "sent", U.draft_edited.is_(True)), 1), else_=0)),
    ).where(*draft_conds))).one()
    drafts, inserted, discarded, sent, sent_edited = (int(x or 0) for x in (drafts, inserted, discarded, sent, sent_edited))
    draft_summary = {
        "drafts_generated": drafts,
        "inserted": inserted,
        "discarded": discarded,
        "no_action_reported": max(0, drafts - inserted - discarded),
        "sent": sent,
        "sent_edited": sent_edited,
        "acceptance_rate_pct": round(100 * inserted / drafts, 1) if drafts else None,
        "edit_rate_pct": round(100 * sent_edited / sent, 1) if sent else None,
    }

    # Retrieval: questions where no approved documentation matched
    no_docs_total = int((await db.execute(select(func.count(U.id)).where(*conds, U.documentation_found.is_(False)))).scalar() or 0)
    docs_known = int((await db.execute(select(func.count(U.id)).where(*conds, U.documentation_found.isnot(None)))).scalar() or 0)
    no_docs_recent = [
        {"usage_id": str(uid), "ticket_id": str(tid) if tid else None, "operation": op, "created_at": _iso(ts)}
        for uid, tid, op, ts in (await db.execute(
            select(U.id, U.ticket_id, U.operation, U.created_at).where(*conds, U.documentation_found.is_(False)).order_by(U.created_at.desc()).limit(20)
        )).all()
    ]

    # Repeated failures: the same ticket+operation failing 2+ times in the window
    repeated = [
        {"ticket_id": str(tid) if tid else None, "operation": op, "failures": int(n), "last_error": None}
        for tid, op, n in (await db.execute(
            select(U.ticket_id, U.operation, func.count(U.id)).where(*conds, U.status.in_([CopilotUsageStatus.FAILED, CopilotUsageStatus.INVALID_OUTPUT]))
            .group_by(U.ticket_id, U.operation).having(func.count(U.id) >= 2).order_by(func.count(U.id).desc()).limit(20)
        )).all()
    ]

    review_open = int((await db.execute(select(func.count(AIReviewItem.id)).where(AIReviewItem.status == ReviewStatus.OPEN))).scalar() or 0)
    return {
        "period": {"days": int(days), "start": start.isoformat(), "end": now.isoformat(), "timezone": "UTC"},
        "filters": {"provider": provider, "model": model, "operation": operation, "admin_id": admin_id, "outcome": outcome},
        "overall": overall,
        "by_provider": by_provider,
        "by_model": by_model,
        "by_operation": by_operation,
        "errors": errors,
        "feedback": feedback_summary,
        "drafts": draft_summary,
        "documentation": {
            "no_documentation": no_docs_total,
            "requests_with_retrieval": docs_known,
            "no_documentation_pct": round(100 * no_docs_total / docs_known, 1) if docs_known else None,
            "recent": no_docs_recent,
        },
        "repeated_failures": repeated,
        "review_queue_open": review_open,
        "generated_at": now.isoformat(),
    }


# ------------------------------------------------------------------ review queue

async def _names(db: AsyncSession, ids: set[Any]) -> dict[str, str]:
    uids = [u for u in (_uid(i) for i in ids if i) if u]
    if not uids:
        return {}
    rows = (await db.execute(select(User.id, User.fullname, User.email).where(User.id.in_(uids)))).all()
    return {str(uid).lower(): (fullname or email or "Admin") for uid, fullname, email in rows}


def _snapshot(value: Optional[str]) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return {"text": value}


async def review_queue(db: AsyncSession, *, status: str = "open", page: int = 1, page_size: int = 20) -> dict[str, Any]:
    R, U = AIReviewItem, AdminCopilotUsage
    conds = [R.status == status] if status != "all" else []
    total = int((await db.execute(select(func.count(R.id)).where(*conds))).scalar() or 0)
    rows = (await db.execute(
        select(R, U).join(U, U.id == R.usage_id).where(*conds).order_by(R.created_at.desc(), R.id.asc()).offset((page - 1) * page_size).limit(page_size)
    )).all()
    usage_ids = [u.id for _, u in rows]
    feedback: dict[str, list[AIQualityFeedback]] = {}
    if usage_ids:
        for fb in (await db.execute(select(AIQualityFeedback).where(AIQualityFeedback.usage_id.in_(usage_ids)))).scalars().all():
            feedback.setdefault(str(fb.usage_id), []).append(fb)
    names = await _names(db, {u.admin_id for _, u in rows} | {r.reviewer_id for r, _ in rows} | {f.admin_id for fbs in feedback.values() for f in fbs})
    items = []
    for item, usage in rows:
        items.append({
            "id": str(item.id),
            "usage_id": str(usage.id),
            "reason": item.reason,
            "status": item.status,
            "operation": usage.operation,
            "operation_label": OPERATION_LABELS.get(usage.operation, usage.operation),
            "ticket_id": str(usage.ticket_id) if usage.ticket_id else None,
            "admin_name": names.get(str(usage.admin_id or "").lower()),
            "provider": usage.provider,
            "model": usage.model,
            "usage_status": usage.status,
            "failure_reason": usage.error_kind,
            "fallback_used": bool(usage.fallback_used),
            "prompt_version": usage.prompt_version,
            "documentation_found": usage.documentation_found,
            "retrieved_articles": usage.retrieved_articles or [],
            # Redacted output, only while within the response retention period.
            "response": _snapshot(usage.response_snapshot),
            "response_retained": bool(usage.response_snapshot),
            "feedback": [
                {"rating": f.rating, "comment": f.comment, "article_refs": list(f.article_refs or []), "admin_name": names.get(str(f.admin_id or "").lower()),
                 "created_at": _iso(f.updated_at or f.created_at)}
                for f in feedback.get(str(usage.id), [])
            ],
            "reviewer_name": names.get(str(item.reviewer_id or "").lower()),
            "review_note": item.review_note,
            "kb_task_id": str(item.kb_task_id) if item.kb_task_id else None,
            "created_at": _iso(item.created_at),
            "reviewed_at": _iso(item.reviewed_at),
            "requested_at": _iso(usage.created_at),
        })
    return {"items": items, "total": total, "page": page, "page_size": page_size}


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: str
    note: str = Field(default="", max_length=1000)
    create_kb_task: bool = False
    kb_task_title: str = Field(default="", max_length=200)
    kb_task_category: Optional[str] = Field(default=None, max_length=60)

    @field_validator("status")
    @classmethod
    def _status(cls, value: str) -> str:
        if value not in (ReviewStatus.REVIEWED, ReviewStatus.DISMISSED, ReviewStatus.OPEN):
            raise ValueError("Unknown status")
        return value


async def decide_review(db: AsyncSession, item_id: Any, actor: str, data: ReviewDecision) -> dict[str, Any]:
    uid = _uid(item_id)
    item = await db.get(AIReviewItem, uid) if uid else None
    if item is None:
        raise QualityError(404, "AI_REVIEW_NOT_FOUND", "Review item not found.")
    usage = await db.get(AdminCopilotUsage, item.usage_id)
    item.status = data.status
    item.review_note = data.note
    item.reviewer_id = _uid(actor)
    item.reviewed_at = _now() if data.status != ReviewStatus.OPEN else None
    task_id = None
    if data.create_kb_task and item.kb_task_id is None:
        from .articles import CATEGORIES

        category = data.kb_task_category if data.kb_task_category in CATEGORIES else None
        title = data.kb_task_title or f"Improve documentation for {OPERATION_LABELS.get(usage.operation, usage.operation) if usage else 'Copilot'} answer"
        task = KnowledgeGapSuggestion(
            signature=f"review:{item.usage_id}", kind="review_task", source="ai_review", category=category, title=title[:200], keywords=[],
            ticket_count=1 if usage and usage.ticket_id else 0, ticket_refs=[str(usage.ticket_id)] if usage and usage.ticket_id else [],
            detail=(data.note or "Raised from an AI quality review.")[:500], status=GapStatus.OPEN, created_by_id=_uid(actor),
            first_seen_at=_now(), last_seen_at=_now(),
        )
        db.add(task)
        await db.flush()
        item.kb_task_id = task.id
        task_id = str(task.id)
    await record_audit(db, actor_id=actor, action="ai.review_decision", entity_type="ai_review_item", entity_id=item.id,
                       details={"status": data.status, "usage_id": str(item.usage_id), "kb_task_created": bool(task_id)})
    await db.commit()
    return {"id": str(item.id), "status": item.status, "kb_task_id": str(item.kb_task_id) if item.kb_task_id else None}
