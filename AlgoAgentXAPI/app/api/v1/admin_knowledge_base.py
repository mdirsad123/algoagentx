"""Admin Knowledge Base API (AS-4), mounted at ``/admin/knowledge-base``.

Editing (``manage_knowledge``) and publishing (``publish_knowledge``) are separate permissions;
publish/unpublish/archive also need a recent MFA verification. Every change is written to the
hash-chained admin audit log in the same transaction. AI never calls these endpoints: content
reaches the AI only after a human publishes it.
"""
from __future__ import annotations

import logging
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import ensure_recent_admin_mfa, get_admin_user, get_db
from app.db.models.knowledge_base import AdminAuditLog, VerificationStatus
from app.services.support_kb import articles as kb
from app.services.support_kb.access import admin_names, require_permission
from app.services.support_kb.audit import audit_payload, verify_chain
from app.services.support_kb.extract import ExtractionError, extract_document
from app.services.support_kb.gaps import convert_gap, detect_gaps, dismiss_gap, list_gaps
from app.services.support_kb.retrieval import combined_knowledge_base
from app.utils.api_response import success_response

logger = logging.getLogger(__name__)
router = APIRouter()

EDIT = "manage_knowledge"
PUBLISH = "publish_knowledge"


def _raise(exc: kb.KBError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail())


def _invalid(exc: ValidationError) -> HTTPException:
    fields = sorted({".".join(str(p) for p in e.get("loc", ())) or "body" for e in exc.errors()})[:6]
    first = exc.errors()[0].get("msg", "Invalid value") if exc.errors() else "Invalid value"
    return HTTPException(status_code=422, detail={"code": "KB_INVALID", "message": f"{first} ({', '.join(fields)})"})


async def _article_view(db: AsyncSession, article: Any) -> dict[str, Any]:
    names = await admin_names(db, [article.owner_id, article.updated_by_id])
    return kb.article_payload(article, names=names)


# ------------------------------------------------------------------ meta

@router.get("/meta")
async def kb_meta(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    from app.core.config import settings

    _, perms = await require_permission(db, current_user, EDIT, PUBLISH)
    return success_response({
        "categories": await kb.category_counts(db),
        "permissions": perms,
        "upload": {"max_bytes": int(settings.knowledge_upload_max_bytes), "types": [".pdf", ".docx", ".txt", ".md"]},
        "statuses": ["draft", "published", "archived"],
        "verification_statuses": [VerificationStatus.UNVERIFIED, VerificationStatus.VERIFIED, VerificationStatus.NEEDS_REVIEW],
        "ai_policy": "Only the published version of published articles is used by AI. Drafts, unpublished edits, archived articles and uploads awaiting review are never used.",
    })


# ------------------------------------------------------------------ articles

@router.get("/articles")
async def kb_list(
    q: str = Query("", max_length=200),
    status: Optional[Literal["draft", "published", "archived"]] = None,
    category: Optional[str] = Query(None, max_length=60),
    verification: Optional[Literal["unverified", "verified", "needs_review"]] = None,
    page: int = Query(1, ge=1, le=10_000),
    page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    await require_permission(db, current_user, EDIT, PUBLISH)
    rows, total = await kb.list_articles(db, q=q, status=status, category=category, verification=verification, page=page, page_size=page_size)
    names = await admin_names(db, {r.owner_id for r in rows} | {r.updated_by_id for r in rows})
    return success_response({"items": [kb.article_payload(r, names=names, include_body=False) for r in rows], "total": total, "page": page, "page_size": page_size})


@router.post("/articles", status_code=201)
async def kb_create(payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, EDIT)
    try:
        data = kb.ArticleInput.model_validate(payload)
    except ValidationError as exc:
        raise _invalid(exc)
    article = await kb.create_article(db, data, admin["user_id"])
    return success_response(await _article_view(db, article), "Draft article created")


@router.get("/articles/{article_id}")
async def kb_get(article_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    await require_permission(db, current_user, EDIT, PUBLISH)
    try:
        article = await kb.get_article(db, article_id)
    except kb.KBError as exc:
        _raise(exc)
    view = await _article_view(db, article)
    if article.published_version and article.published_version != article.current_version:
        published = await kb.get_version(db, article.id, article.published_version)
        view["published"] = kb.version_payload(published, include_body=True)
    return success_response(view)


@router.put("/articles/{article_id}")
async def kb_update(article_id: str, payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, EDIT)
    try:
        data = kb.ArticleUpdate.model_validate(payload)
    except ValidationError as exc:
        raise _invalid(exc)
    try:
        article = await kb.update_article(db, await kb.get_article(db, article_id), data, admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(await _article_view(db, article), "Article saved")


@router.get("/articles/{article_id}/versions")
async def kb_versions(article_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    await require_permission(db, current_user, EDIT, PUBLISH)
    try:
        article = await kb.get_article(db, article_id)
    except kb.KBError as exc:
        _raise(exc)
    versions = await kb.list_versions(db, article.id)
    names = await admin_names(db, {v.created_by_id for v in versions})
    return success_response({
        "current_version": article.current_version,
        "published_version": article.published_version,
        "items": [kb.version_payload(v, names=names) for v in versions],
    })


@router.get("/articles/{article_id}/versions/{version}")
async def kb_version(article_id: str, version: int, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    await require_permission(db, current_user, EDIT, PUBLISH)
    try:
        article = await kb.get_article(db, article_id)
        row = await kb.get_version(db, article.id, version)
    except kb.KBError as exc:
        _raise(exc)
    names = await admin_names(db, [row.created_by_id])
    return success_response(kb.version_payload(row, names=names, include_body=True))


@router.post("/articles/{article_id}/versions/{version}/restore")
async def kb_restore_version(article_id: str, version: int, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, EDIT)
    try:
        article = await kb.restore_version(db, await kb.get_article(db, article_id), version, admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(await _article_view(db, article), f"Version {version} restored as a new draft version")


class PublishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Optional[int] = Field(default=None, ge=1)
    mark_verified: bool = False


@router.post("/articles/{article_id}/publish")
async def kb_publish(article_id: str, body: PublishBody, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, PUBLISH)
    ensure_recent_admin_mfa(current_user)
    try:
        article = await kb.publish_article(db, await kb.get_article(db, article_id), admin["user_id"], version=body.version, mark_verified=body.mark_verified)
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    logger.info("kb.article_published id=%s version=%s by=%s", article.id, article.published_version, admin["user_id"])
    return success_response(await _article_view(db, article), "Article published")


@router.post("/articles/{article_id}/unpublish")
async def kb_unpublish(article_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, PUBLISH)
    ensure_recent_admin_mfa(current_user)
    try:
        article = await kb.unpublish_article(db, await kb.get_article(db, article_id), admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(await _article_view(db, article), "Article unpublished")


@router.post("/articles/{article_id}/archive")
async def kb_archive(article_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, PUBLISH)
    ensure_recent_admin_mfa(current_user)
    try:
        article = await kb.archive_article(db, await kb.get_article(db, article_id), admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(await _article_view(db, article), "Article archived")


@router.post("/articles/{article_id}/restore")
async def kb_restore(article_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, EDIT)
    try:
        article = await kb.restore_article(db, await kb.get_article(db, article_id), admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(await _article_view(db, article), "Article restored as a draft")


class VerificationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["verified", "needs_review", "unverified"]


@router.post("/articles/{article_id}/verification")
async def kb_verification(article_id: str, body: VerificationBody, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    # Marking content verified is a publishing decision; flagging it for review is an editor task.
    admin, _ = await require_permission(db, current_user, *((PUBLISH,) if body.status == "verified" else (EDIT, PUBLISH)))
    try:
        article = await kb.set_verification(db, await kb.get_article(db, article_id), body.status, admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(await _article_view(db, article), "Verification updated")


class OwnerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_id: Optional[str] = Field(default=None, max_length=36)


@router.put("/articles/{article_id}/owner")
async def kb_owner(article_id: str, body: OwnerBody, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    from app.db.models.users import User

    admin, _ = await require_permission(db, current_user, EDIT)
    if body.owner_id:
        names = await admin_names(db, [body.owner_id])
        role = None
        if names:
            from uuid import UUID

            role = (await db.execute(select(User.role).where(User.id == UUID(body.owner_id)))).scalar()
        if not names or str(role or "").lower() != "admin":
            raise HTTPException(status_code=422, detail={"code": "KB_OWNER_INVALID", "message": "The owner must be an admin."})
    try:
        article = await kb.set_owner(db, await kb.get_article(db, article_id), body.owner_id, admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(await _article_view(db, article), "Owner updated")


# ------------------------------------------------------------------ uploads

@router.post("/uploads", status_code=201)
async def kb_upload(
    file: UploadFile = File(...),
    category: str = Form("common_errors"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    """Extract text from a PDF/DOCX/TXT into a DRAFT article flagged for review. Never published here."""
    from app.core.config import settings

    admin, _ = await require_permission(db, current_user, EDIT)
    if category not in kb.CATEGORIES:
        raise HTTPException(status_code=422, detail={"code": "KB_INVALID", "message": "Unknown category."})
    limit = int(settings.knowledge_upload_max_bytes)
    data = await file.read(limit + 1)
    try:
        doc = extract_document(file.filename or "", data, max_bytes=limit)
    except ExtractionError as exc:
        raise HTTPException(status_code=413 if exc.code == "KB_UPLOAD_TOO_LARGE" else 422, detail={"code": exc.code, "message": str(exc)})
    finally:
        await file.close()
    duplicate = await kb.find_by_source_hash(db, doc.meta["sha256"])
    if duplicate is not None:
        raise HTTPException(status_code=409, detail={"code": "KB_UPLOAD_DUPLICATE", "message": "This file was already uploaded.", "article_id": str(duplicate.id)})
    title = doc.title if len(doc.title) >= 3 else "Uploaded document"
    article_in = kb.ArticleInput(title=title[:200], summary="", body=kb.text_to_markdown_body(doc.text), category=category, tags=[],
                                 change_note=f"Imported from {doc.meta['filename']}")
    article = await kb.create_article(db, article_in, admin["user_id"], source_type="upload", source_meta=doc.meta, verification=VerificationStatus.NEEDS_REVIEW)
    view = await _article_view(db, article)
    view["sensitive_content"] = kb.sensitive_kinds(doc.text)
    return success_response(view, "Document imported as a draft. Review it before publishing.")


# ------------------------------------------------------------------ retrieval preview

@router.get("/retrieval-preview")
async def kb_retrieval_preview(q: str = Query(..., min_length=2, max_length=300), db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    """What the AI would retrieve for a question (published content only). No AI call is made."""
    from app.core.config import settings

    await require_permission(db, current_user, EDIT, PUBLISH)
    index = await combined_knowledge_base(db)
    min_score = float(getattr(settings, "support_ai_min_retrieval_score", 1.5) or 1.5)
    hits = index.search(q, top_k=5)
    return success_response({
        "query": q,
        "min_score": min_score,
        "results": [{"id": h.article.id, "title": h.article.title, "source": h.article.source, "score": h.score, "used": h.score >= min_score,
                     "excerpt": h.article.body[:280]} for h in hits],
        "documentation_found": any(h.score >= min_score for h in hits),
    })


# ------------------------------------------------------------------ knowledge gaps

@router.get("/gaps")
async def kb_gaps(status: Literal["open", "converted", "dismissed", "all"] = "open", page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
                  db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    await require_permission(db, current_user, EDIT, PUBLISH)
    return success_response(await list_gaps(db, status=status, page=page, page_size=page_size))


@router.post("/gaps/refresh")
async def kb_gaps_refresh(days: int = Query(60, ge=7, le=180), db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, EDIT)
    index = await combined_knowledge_base(db)
    return success_response(await detect_gaps(db, index, days=days, actor=admin["user_id"]), "Knowledge gaps refreshed")


@router.post("/gaps/{gap_id}/convert")
async def kb_gap_convert(gap_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, EDIT)
    try:
        result = await convert_gap(db, gap_id, admin["user_id"])
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)
    return success_response(result, "Draft article created" if result["created"] else "Article flagged for review")


@router.post("/gaps/{gap_id}/dismiss")
async def kb_gap_dismiss(gap_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, EDIT)
    try:
        return success_response(await dismiss_gap(db, gap_id, admin["user_id"]), "Suggestion dismissed")
    except kb.KBError as exc:
        await db.rollback()
        _raise(exc)


# ------------------------------------------------------------------ audit log

@router.get("/audit")
async def kb_audit(
    entity_type: Optional[str] = Query(None, max_length=40),
    entity_id: Optional[str] = Query(None, max_length=64),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    await require_permission(db, current_user, EDIT, PUBLISH, "configure")
    conds = []
    if entity_type:
        conds.append(AdminAuditLog.entity_type == entity_type)
    if entity_id:
        conds.append(AdminAuditLog.entity_id == entity_id)
    total = int((await db.execute(select(func.count(AdminAuditLog.id)).where(*conds))).scalar() or 0)
    rows = (await db.execute(select(AdminAuditLog).where(*conds).order_by(AdminAuditLog.id.desc()).offset((page - 1) * page_size).limit(page_size))).scalars().all()
    names = await admin_names(db, {r.actor_id for r in rows})
    return success_response({"items": [audit_payload(r, names) for r in rows], "total": total, "page": page, "page_size": page_size})


@router.get("/audit/verify")
async def kb_audit_verify(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    await require_permission(db, current_user, "configure")
    return success_response(await verify_chain(db))
