"""Knowledge-base article management (AS-4).

Workflow: create/edit (every save = new immutable version) -> publish a specific version (needs the
publish permission) -> unpublish/archive. AI retrieval uses only the PUBLISHED version of a
published article; edits after publishing stay invisible to AI until they are published.
Uploaded documents become draft articles flagged ``needs_review``; they cannot be published until
a publisher marks them verified. AI never calls these functions.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.knowledge_base import ArticleStatus, KnowledgeArticle, KnowledgeArticleVersion, VerificationStatus
from app.services.ai.support.guardrails import redact_sensitive

from .audit import record_audit

CATEGORIES: dict[str, str] = {
    "getting_started": "Getting Started",
    "account_authentication": "Account & Authentication",
    "subscription_credits": "Subscription & Credits",
    "broker_integration": "Broker Integration",
    "strategy_builder": "Strategy Builder",
    "backtesting": "Backtesting",
    "funded_backtesting": "Funded Backtesting",
    "live_trading": "Live Trading",
    "alerts": "Alerts",
    "technical_troubleshooting": "Technical Troubleshooting",
    "common_errors": "Common Errors",
}
MAX_BODY_CHARS = 100_000
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9 \-]{0,39}$")


class KBError(Exception):
    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status_code, self.code, self.message, self.extra = status_code, code, message, extra

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _uid(value: Any) -> Optional[uuid.UUID]:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


class ArticleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=3, max_length=200)
    summary: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=MAX_BODY_CHARS)
    category: str
    tags: list[str] = Field(default_factory=list, max_length=15)
    change_note: str = Field(default="", max_length=300)

    @field_validator("category")
    @classmethod
    def _category(cls, value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError("Unknown category")
        return value

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for tag in value:
            tag = str(tag).strip().lower()
            if not tag:
                continue
            if not _TAG_RE.match(tag):
                raise ValueError("Tags may contain letters, numbers, spaces and hyphens (max 40 characters)")
            if tag not in out:
                out.append(tag)
        return out

    @field_validator("body")
    @classmethod
    def _body(cls, value: str) -> str:
        return value.replace("\r\n", "\n").replace("\x00", "")


class ArticleUpdate(ArticleInput):
    base_version: int = Field(ge=1)


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80] or "article"


async def _unique_slug(db: AsyncSession, title: str) -> str:
    base = slugify(title)
    taken = set((await db.execute(select(KnowledgeArticle.slug).where(KnowledgeArticle.slug.like(f"{base}%")))).scalars().all())
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def sensitive_kinds(*texts: str) -> list[str]:
    """Credential/card patterns found in article text (published content must not contain secrets)."""
    kinds: set[str] = set()
    for value in texts:
        kinds.update(redact_sensitive(value or "")[1])
    return sorted(kinds)


# ------------------------------------------------------------------ serialisation

def article_payload(a: KnowledgeArticle, *, names: Optional[dict[str, str]] = None, include_body: bool = True) -> dict[str, Any]:
    names = names or {}
    owner = str(a.owner_id).lower() if a.owner_id else None
    data = {
        "id": str(a.id),
        "slug": a.slug,
        "kb_id": f"kb-{a.slug}",
        "title": a.title,
        "summary": a.summary or "",
        "category": a.category,
        "category_label": CATEGORIES.get(a.category, a.category),
        "tags": list(a.tags or []),
        "status": a.status,
        "verification_status": a.verification_status,
        "owner_id": owner,
        "owner_name": names.get(owner) if owner else None,
        "current_version": a.current_version,
        "published_version": a.published_version,
        "has_unpublished_changes": a.status == ArticleStatus.PUBLISHED and a.published_version != a.current_version,
        "used_by_ai": a.status == ArticleStatus.PUBLISHED and a.published_version is not None,
        "source_type": a.source_type,
        "source_meta": a.source_meta or None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
        "published_at": a.published_at.isoformat() if a.published_at else None,
        "archived_at": a.archived_at.isoformat() if a.archived_at else None,
        "verified_at": a.verified_at.isoformat() if a.verified_at else None,
        "updated_by_name": names.get(str(a.updated_by_id).lower()) if a.updated_by_id else None,
    }
    if include_body:
        data["body"] = a.body or ""
    return data


def version_payload(v: KnowledgeArticleVersion, *, names: Optional[dict[str, str]] = None, include_body: bool = False) -> dict[str, Any]:
    data = {
        "version": v.version,
        "title": v.title,
        "summary": v.summary or "",
        "category": v.category,
        "tags": list(v.tags or []),
        "change_note": v.change_note or "",
        "created_by_name": (names or {}).get(str(v.created_by_id).lower()) if v.created_by_id else None,
        "created_at": v.created_at.isoformat() if v.created_at else None,
    }
    if include_body:
        data["body"] = v.body or ""
    return data


# ------------------------------------------------------------------ queries

async def get_article(db: AsyncSession, article_id: Any) -> KnowledgeArticle:
    uid = _uid(article_id)
    article = await db.get(KnowledgeArticle, uid) if uid else None
    if article is None:
        raise KBError(404, "KB_ARTICLE_NOT_FOUND", "Article not found.")
    return article


def _is_postgres(db: AsyncSession) -> bool:
    try:
        return db.bind.dialect.name == "postgresql"
    except Exception:
        return False


async def list_articles(
    db: AsyncSession,
    *,
    q: str = "",
    status: Optional[str] = None,
    category: Optional[str] = None,
    verification: Optional[str] = None,
    page: int = 1,
    page_size: int = 25,
) -> tuple[list[KnowledgeArticle], int]:
    conds = []
    if status:
        conds.append(KnowledgeArticle.status == status)
    if category:
        conds.append(KnowledgeArticle.category == category)
    if verification:
        conds.append(KnowledgeArticle.verification_status == verification)
    q = (q or "").strip()[:200]
    order = [KnowledgeArticle.updated_at.desc(), KnowledgeArticle.id.asc()]
    if q:
        if _is_postgres(db):
            document = func.to_tsvector(
                "english",
                func.coalesce(KnowledgeArticle.title, "") + " " + func.coalesce(KnowledgeArticle.summary, "") + " " + func.coalesce(KnowledgeArticle.body, ""),
            )
            query = func.websearch_to_tsquery("english", q)
            conds.append(or_(document.op("@@")(query), KnowledgeArticle.title.ilike(f"%{_like(q)}%", escape="\\")))
            order = [func.ts_rank(document, query).desc(), *order]
        else:
            for word in q.lower().split()[:8]:
                pattern = f"%{_like(word)}%"
                conds.append(or_(
                    func.lower(KnowledgeArticle.title).like(pattern, escape="\\"),
                    func.lower(KnowledgeArticle.summary).like(pattern, escape="\\"),
                    func.lower(KnowledgeArticle.body).like(pattern, escape="\\"),
                ))
    where = and_(*conds) if conds else None
    count_q = select(func.count()).select_from(KnowledgeArticle)
    rows_q = select(KnowledgeArticle)
    if where is not None:
        count_q, rows_q = count_q.where(where), rows_q.where(where)
    total = int((await db.execute(count_q)).scalar() or 0)
    rows = (await db.execute(rows_q.order_by(*order).offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return list(rows), total


def _like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def category_counts(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (await db.execute(select(KnowledgeArticle.category, KnowledgeArticle.status, func.count()).group_by(KnowledgeArticle.category, KnowledgeArticle.status))).all()
    counts: dict[str, dict[str, int]] = {}
    for category, status, n in rows:
        counts.setdefault(category, {})[status] = int(n)
    return [
        {"key": key, "label": label, "published": counts.get(key, {}).get("published", 0), "draft": counts.get(key, {}).get("draft", 0),
         "archived": counts.get(key, {}).get("archived", 0)}
        for key, label in CATEGORIES.items()
    ]


async def list_versions(db: AsyncSession, article_id: uuid.UUID) -> list[KnowledgeArticleVersion]:
    return list((await db.execute(
        select(KnowledgeArticleVersion).where(KnowledgeArticleVersion.article_id == article_id).order_by(KnowledgeArticleVersion.version.desc())
    )).scalars().all())


async def get_version(db: AsyncSession, article_id: uuid.UUID, version: int) -> KnowledgeArticleVersion:
    row = (await db.execute(
        select(KnowledgeArticleVersion).where(KnowledgeArticleVersion.article_id == article_id, KnowledgeArticleVersion.version == version)
    )).scalar_one_or_none()
    if row is None:
        raise KBError(404, "KB_VERSION_NOT_FOUND", "Version not found.")
    return row


# ------------------------------------------------------------------ mutations

def _add_version(db: AsyncSession, article: KnowledgeArticle, data: ArticleInput, actor: Any) -> None:
    db.add(KnowledgeArticleVersion(
        article_id=article.id, version=article.current_version, title=data.title, summary=data.summary, body=data.body,
        category=data.category, tags=list(data.tags), change_note=data.change_note, created_by_id=_uid(actor), created_at=_now(),
    ))


async def create_article(
    db: AsyncSession, data: ArticleInput, actor: Any, *, source_type: str = "manual", source_meta: Optional[dict] = None,
    verification: str = VerificationStatus.UNVERIFIED,
) -> KnowledgeArticle:
    now = _now()
    article = KnowledgeArticle(
        id=uuid.uuid4(), slug=await _unique_slug(db, data.title), title=data.title, summary=data.summary, body=data.body,
        category=data.category, tags=list(data.tags), status=ArticleStatus.DRAFT, verification_status=verification,
        owner_id=_uid(actor), current_version=1, published_version=None, source_type=source_type, source_meta=source_meta,
        created_by_id=_uid(actor), updated_by_id=_uid(actor), created_at=now, updated_at=now,
    )
    db.add(article)
    await db.flush()
    _add_version(db, article, data, actor)
    await record_audit(db, actor_id=actor, action="kb.article_created", entity_type="knowledge_article", entity_id=article.id,
                       details={"slug": article.slug, "category": article.category, "source_type": source_type, "version": 1})
    await db.commit()
    return article


async def update_article(db: AsyncSession, article: KnowledgeArticle, data: ArticleUpdate, actor: Any) -> KnowledgeArticle:
    if article.status == ArticleStatus.ARCHIVED:
        raise KBError(409, "KB_ARTICLE_ARCHIVED", "Restore the article before editing it.")
    if data.base_version != article.current_version:
        raise KBError(409, "KB_VERSION_CONFLICT", "Someone else saved a newer version. Reload the article and reapply your changes.",
                      current_version=article.current_version)
    changed = [f for f in ("title", "summary", "body", "category") if getattr(article, f) != getattr(data, f)]
    if list(article.tags or []) != list(data.tags):
        changed.append("tags")
    if not changed:
        return article
    article.current_version += 1
    article.title, article.summary, article.body, article.category, article.tags = data.title, data.summary, data.body, data.category, list(data.tags)
    article.updated_by_id = _uid(actor)
    article.updated_at = _now()
    _add_version(db, article, data, actor)
    await record_audit(db, actor_id=actor, action="kb.article_updated", entity_type="knowledge_article", entity_id=article.id,
                       details={"version": article.current_version, "fields": changed, "status": article.status})
    await db.commit()
    return article


async def restore_version(db: AsyncSession, article: KnowledgeArticle, version: int, actor: Any) -> KnowledgeArticle:
    old = await get_version(db, article.id, version)
    data = ArticleUpdate(title=old.title, summary=old.summary, body=old.body, category=old.category, tags=list(old.tags or []),
                         change_note=f"Restored from version {version}", base_version=article.current_version)
    return await update_article(db, article, data, actor)


async def publish_article(db: AsyncSession, article: KnowledgeArticle, actor: Any, *, version: Optional[int] = None, mark_verified: bool = False) -> KnowledgeArticle:
    if article.status == ArticleStatus.ARCHIVED:
        raise KBError(409, "KB_ARTICLE_ARCHIVED", "Restore the article before publishing it.")
    target = await get_version(db, article.id, int(version or article.current_version))
    if len((target.body or "").strip()) < 20:
        raise KBError(422, "KB_ARTICLE_EMPTY", "Add article content before publishing.")
    kinds = sensitive_kinds(target.title, target.summary, target.body)
    if kinds:
        raise KBError(422, "KB_SENSITIVE_CONTENT", "This version contains what looks like a credential, token or card number. Remove it before publishing.", kinds=kinds)
    if mark_verified:
        article.verification_status = VerificationStatus.VERIFIED
        article.verified_at = _now()
        article.verified_by_id = _uid(actor)
    if article.source_type == "upload" and article.verification_status != VerificationStatus.VERIFIED:
        raise KBError(409, "KB_REVIEW_REQUIRED", "Uploaded documents must be reviewed and marked verified before publishing.")
    previous = (article.status, article.published_version)
    article.status = ArticleStatus.PUBLISHED
    article.published_version = target.version
    article.published_at = _now()
    article.published_by_id = _uid(actor)
    article.updated_at = _now()
    await record_audit(db, actor_id=actor, action="kb.article_published", entity_type="knowledge_article", entity_id=article.id,
                       details={"version": target.version, "previous_status": previous[0], "previous_version": previous[1], "verified": mark_verified})
    await db.commit()
    return article


async def unpublish_article(db: AsyncSession, article: KnowledgeArticle, actor: Any) -> KnowledgeArticle:
    if article.status != ArticleStatus.PUBLISHED:
        raise KBError(409, "KB_NOT_PUBLISHED", "The article is not published.")
    version = article.published_version
    article.status = ArticleStatus.DRAFT
    article.published_version = None
    article.updated_at = _now()
    await record_audit(db, actor_id=actor, action="kb.article_unpublished", entity_type="knowledge_article", entity_id=article.id, details={"version": version})
    await db.commit()
    return article


async def archive_article(db: AsyncSession, article: KnowledgeArticle, actor: Any) -> KnowledgeArticle:
    if article.status == ArticleStatus.ARCHIVED:
        return article
    previous = article.status
    article.status = ArticleStatus.ARCHIVED
    article.published_version = None
    article.archived_at = _now()
    article.updated_at = _now()
    await record_audit(db, actor_id=actor, action="kb.article_archived", entity_type="knowledge_article", entity_id=article.id, details={"previous_status": previous})
    await db.commit()
    return article


async def restore_article(db: AsyncSession, article: KnowledgeArticle, actor: Any) -> KnowledgeArticle:
    if article.status != ArticleStatus.ARCHIVED:
        raise KBError(409, "KB_NOT_ARCHIVED", "The article is not archived.")
    article.status = ArticleStatus.DRAFT
    article.archived_at = None
    article.updated_at = _now()
    await record_audit(db, actor_id=actor, action="kb.article_restored", entity_type="knowledge_article", entity_id=article.id, details={})
    await db.commit()
    return article


async def set_verification(db: AsyncSession, article: KnowledgeArticle, value: str, actor: Any) -> KnowledgeArticle:
    if value not in (VerificationStatus.VERIFIED, VerificationStatus.NEEDS_REVIEW, VerificationStatus.UNVERIFIED):
        raise KBError(422, "KB_VERIFICATION_INVALID", "Unknown verification status.")
    previous = article.verification_status
    article.verification_status = value
    if value == VerificationStatus.VERIFIED:
        article.verified_at = _now()
        article.verified_by_id = _uid(actor)
    article.updated_at = _now()
    await record_audit(db, actor_id=actor, action="kb.article_verification", entity_type="knowledge_article", entity_id=article.id,
                       details={"from": previous, "to": value})
    await db.commit()
    return article


async def set_owner(db: AsyncSession, article: KnowledgeArticle, owner_id: Optional[str], actor: Any) -> KnowledgeArticle:
    article.owner_id = _uid(owner_id) if owner_id else None
    article.updated_at = _now()
    await record_audit(db, actor_id=actor, action="kb.article_owner", entity_type="knowledge_article", entity_id=article.id,
                       details={"owner_id": str(article.owner_id) if article.owner_id else None})
    await db.commit()
    return article


async def find_by_source_hash(db: AsyncSession, sha256: str) -> Optional[KnowledgeArticle]:
    rows = (await db.execute(select(KnowledgeArticle).where(KnowledgeArticle.source_type == "upload"))).scalars().all()
    for row in rows:
        if (row.source_meta or {}).get("sha256") == sha256:
            return row
    return None


def text_to_markdown_body(text_value: str) -> str:
    """Uploaded plain text as article markdown: HTML-like tags are neutralised, nothing is linked."""
    value = re.sub(r"<\s*/?\s*([a-zA-Z][a-zA-Z0-9]*)[^>]*>", lambda m: f"({m.group(1)})", text_value)
    return value[:MAX_BODY_CHARS]


__all__ = [
    "ArticleInput", "ArticleUpdate", "CATEGORIES", "KBError", "archive_article", "article_payload", "category_counts", "create_article",
    "find_by_source_hash", "get_article", "get_version", "list_articles", "list_versions", "publish_article", "restore_article",
    "restore_version", "sensitive_kinds", "set_owner", "set_verification", "text_to_markdown_body", "unpublish_article", "update_article",
    "version_payload",
]
