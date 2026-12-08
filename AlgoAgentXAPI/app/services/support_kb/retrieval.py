"""AI retrieval corpus = curated file knowledge base + PUBLISHED knowledge-base articles (AS-4).

* Only the ``published_version`` of articles with status ``published`` is indexed. Drafts,
  unpublished edits, archived articles and uploads awaiting review never reach the AI.
* No tickets, internal notes, attachments or conversations are ever indexed: the only inputs are
  the curated files and the knowledge_articles/knowledge_article_versions tables.
* The combined BM25 index is cached per process and rebuilt only when the published set changes
  (revision key = count + latest publish time), so each article is indexed exactly once and
  re-indexed when a new version is published, unpublished or archived.
* Retrieved text is still treated as untrusted by its consumers (neutralised, cited as data).
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.knowledge_base import ArticleStatus, KnowledgeArticle, KnowledgeArticleVersion
from app.services.ai.support.knowledge_base import KBArticle, KnowledgeBase, chunk_markdown, get_knowledge_base

logger = logging.getLogger("app.support_kb.retrieval")

_cache: dict[str, Any] = {"key": None, "kb": None}


def article_chunks(slug: str, title: str, summary: str, body: str, tags: list[str]) -> list[KBArticle]:
    """Chunk one published article. Text before the first ``##`` heading goes in an Overview chunk."""
    doc_id = f"kb-{slug}"
    text = "## Overview\n" + "\n\n".join(p for p in ((summary or "").strip(), (body or "").strip()) if p)
    chunks = chunk_markdown(doc_id, title, "", text)
    tag_tuple = tuple(str(t) for t in (tags or []))
    return [KBArticle(id=c.id, title=c.title, body=c.body, url="", tags=tag_tuple, source="knowledge_base") for c in chunks]


async def _revision(db: AsyncSession) -> tuple[int, str]:
    count, latest = (await db.execute(
        select(func.count(KnowledgeArticle.id), func.max(KnowledgeArticle.published_at)).where(
            KnowledgeArticle.status == ArticleStatus.PUBLISHED, KnowledgeArticle.published_version.isnot(None)
        )
    )).one()
    return int(count or 0), str(latest or "")


async def published_chunks(db: AsyncSession) -> list[KBArticle]:
    rows = (await db.execute(
        select(KnowledgeArticle.slug, KnowledgeArticleVersion.title, KnowledgeArticleVersion.summary, KnowledgeArticleVersion.body, KnowledgeArticleVersion.tags)
        .join(KnowledgeArticleVersion, (KnowledgeArticleVersion.article_id == KnowledgeArticle.id) & (KnowledgeArticleVersion.version == KnowledgeArticle.published_version))
        .where(KnowledgeArticle.status == ArticleStatus.PUBLISHED, KnowledgeArticle.published_version.isnot(None))
        .order_by(KnowledgeArticle.slug.asc())
    )).all()
    chunks: list[KBArticle] = []
    for slug, title, summary, body, tags in rows:
        chunks.extend(article_chunks(slug, title, summary, body, list(tags or [])))
    return chunks


async def combined_knowledge_base(db: AsyncSession, base: Optional[KnowledgeBase] = None) -> KnowledgeBase:
    """File KB + published articles. Falls back to the file KB if the tables are unavailable.

    Uses its own short session on the same engine so a failure can never disturb the caller's
    transaction (e.g. a database that has not run the AS-4 migration yet).
    """
    base = base if base is not None else get_knowledge_base()
    try:
        bind = db.bind
    except Exception:
        bind = None
    if bind is None:
        return base
    try:
        async with AsyncSession(bind=bind, expire_on_commit=False) as session:
            revision = await _revision(session)
            key = (id(base), revision)
            if _cache["key"] == key and _cache["kb"] is not None:
                return _cache["kb"]
            chunks = await published_chunks(session) if revision[0] else []
    except Exception:
        logger.warning("support_kb.retrieval_unavailable", exc_info=False)
        return base
    if not chunks:
        kb = base
    else:
        existing = {a.id for a in base.articles}
        kb = KnowledgeBase([*base.articles, *(c for c in chunks if c.id not in existing)])
    _cache["key"], _cache["kb"] = key, kb
    logger.info("support_kb.index_built published_chunks=%d total=%d", len(chunks), len(kb.articles))
    return kb


def clear_cache() -> None:
    _cache["key"], _cache["kb"] = None, None
