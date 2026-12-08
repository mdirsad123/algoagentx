"""Knowledge-gap detection (AS-4). Deterministic: no AI is involved and nothing is published.

Signals (window of N days): tickets still open, tickets that were reopened, and tickets where the
Copilot found no approved documentation. Tickets are clustered by category + their two most
common subject keywords within that category. Each cluster is checked against the live retrieval
corpus (curated files + published articles):

* no sufficiently relevant document  -> ``missing``
* best match is a knowledge-base article flagged needs_review or not updated for 180 days
  -> ``outdated`` (linked to that article)
* otherwise the cluster is covered and not suggested.

Suggestions store only ticket ids (admin-only) and keywords, never ticket text. Converting a
suggestion creates a DRAFT article (or flags the outdated article for review); a publisher still
has to review and publish it.
"""
from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.admin_copilot import AdminCopilotUsage
from app.db.models.knowledge_base import GapStatus, KnowledgeArticle, KnowledgeGapSuggestion, VerificationStatus
from app.db.models.support_tickets import SupportTicket, SupportTicketEvent, TicketStatus
from app.services.ai.support.knowledge_base import KnowledgeBase, tokenize

from .articles import CATEGORIES, ArticleInput, KBError, create_article
from .audit import record_audit

# Words that say nothing about the topic of a support request.
_GENERIC = frozenset(
    "help issue problem question please urgent need want unable cannot cant dont doesnt wont isnt "
    "hi hello thank thanks support ticket regard regarding still again sir madam team asap".split()
)
TICKET_CATEGORY_TO_KB = {
    "account": "account_authentication",
    "login": "account_authentication",
    "billing": "subscription_credits",
    "subscription": "subscription_credits",
    "credits": "subscription_credits",
    "broker": "broker_integration",
    "strategy": "strategy_builder",
    "backtest": "backtesting",
    "backtesting": "backtesting",
    "funded": "funded_backtesting",
    "live_trading": "live_trading",
    "trading": "live_trading",
    "alerts": "alerts",
    "technical": "technical_troubleshooting",
    "bug": "common_errors",
}
OUTDATED_AFTER_DAYS = 180


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _keywords(subject: str) -> list[str]:
    return [t for t in dict.fromkeys(tokenize(subject)) if t not in _GENERIC and len(t) > 2 and not t.isdigit()]


async def _candidate_tickets(db: AsyncSession, since: datetime) -> dict[str, tuple[str, str]]:
    open_rows = (await db.execute(
        select(SupportTicket.id, SupportTicket.subject, SupportTicket.category).where(
            SupportTicket.created_at >= since, SupportTicket.status.notin_([TicketStatus.RESOLVED, TicketStatus.CLOSED])
        )
    )).all()
    reopened_ids = select(SupportTicketEvent.ticket_id).where(
        SupportTicketEvent.created_at >= since,
        or_(SupportTicketEvent.event_type == "reopened",
            (SupportTicketEvent.event_type == "status_changed") & SupportTicketEvent.from_value.in_(["resolved", "closed"])),
    )
    no_docs_ids = select(AdminCopilotUsage.ticket_id).where(AdminCopilotUsage.created_at >= since, AdminCopilotUsage.documentation_found.is_(False), AdminCopilotUsage.ticket_id.isnot(None))
    other_rows = (await db.execute(
        select(SupportTicket.id, SupportTicket.subject, SupportTicket.category).where(or_(SupportTicket.id.in_(reopened_ids), SupportTicket.id.in_(no_docs_ids)))
    )).all()
    out: dict[str, tuple[str, str]] = {}
    for tid, subject, category in [*open_rows, *other_rows]:
        out[str(tid)] = (subject or "", category or "other")
    return out


async def _article_state(db: AsyncSession, slugs: set[str]) -> dict[str, KnowledgeArticle]:
    if not slugs:
        return {}
    rows = (await db.execute(select(KnowledgeArticle).where(KnowledgeArticle.slug.in_(slugs)))).scalars().all()
    return {r.slug: r for r in rows}


async def detect_gaps(db: AsyncSession, kb: KnowledgeBase, *, days: int = 60, min_tickets: int = 2, min_score: float = 2.0, actor: Any = None) -> dict[str, Any]:
    now = _now()
    tickets = await _candidate_tickets(db, now - timedelta(days=int(days)))
    by_category: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for tid, (subject, category) in tickets.items():
        words = _keywords(subject)
        if words:
            by_category[category].append((tid, words))

    clusters: dict[tuple[str, tuple[str, ...]], list[str]] = defaultdict(list)
    cluster_words: dict[tuple[str, tuple[str, ...]], Counter] = defaultdict(Counter)
    for category, items in by_category.items():
        freq = Counter(w for _, words in items for w in words)
        for tid, words in items:
            # Most shared words first; on ties prefer the longer (more specific) word.
            key = tuple(sorted(sorted(words, key=lambda w: (-freq[w], -len(w), w))[:2]))
            clusters[(category, key)].append(tid)
            cluster_words[(category, key)].update(words)

    candidates = []
    for (category, key), ids in clusters.items():
        if len(ids) < min_tickets:
            continue
        kb_category = TICKET_CATEGORY_TO_KB.get(category, category if category in CATEGORIES else None)
        top_words = [w for w, _ in cluster_words[(category, key)].most_common(6)]
        query = " ".join(top_words) + " " + (CATEGORIES.get(kb_category or "", "") if kb_category else "")
        hits = kb.search(query, top_k=1)
        best = hits[0] if hits else None
        candidates.append((category, kb_category, key, ids, best))

    slugs = set()
    for *_, best in candidates:
        if best and best.score >= min_score and best.article.id.startswith("kb-"):
            slugs.add(best.article.id[3:].split("#", 1)[0])
    articles = await _article_state(db, slugs)

    created = updated = 0
    found: list[dict[str, Any]] = []
    for category, kb_category, key, ids, best in candidates:
        kind, article, detail = None, None, ""
        if best is None or best.score < min_score:
            kind = "missing"
            detail = "No approved documentation matched these questions."
        elif best.article.id.startswith("kb-"):
            article = articles.get(best.article.id[3:].split("#", 1)[0])
            stale = article is not None and _utc(article.updated_at) and _utc(article.updated_at) < now - timedelta(days=OUTDATED_AFTER_DAYS)
            if article is not None and (article.verification_status == VerificationStatus.NEEDS_REVIEW or stale):
                kind = "outdated"
                detail = "Closest article is flagged for review." if article.verification_status == VerificationStatus.NEEDS_REVIEW else f"Closest article has not been updated for {OUTDATED_AFTER_DAYS}+ days."
        if kind is None:
            continue
        signature = f"{kind}:{category}:{'+'.join(key)}"[:200]
        row = (await db.execute(select(KnowledgeGapSuggestion).where(KnowledgeGapSuggestion.signature == signature))).scalar_one_or_none()
        title = f"{CATEGORIES.get(kb_category or '', category.replace('_', ' ').title())}: {' / '.join(key)}"
        if row is None:
            row = KnowledgeGapSuggestion(
                id=uuid.uuid4(), signature=signature, kind=kind, source="detected", category=kb_category, title=title[:200], keywords=list(key),
                ticket_count=len(ids), ticket_refs=sorted(ids)[:50], article_id=article.id if article else None, detail=detail,
                status=GapStatus.OPEN, first_seen_at=now, last_seen_at=now,
            )
            db.add(row)
            created += 1
        else:
            row.ticket_count = len(ids)
            row.ticket_refs = sorted(ids)[:50]
            row.last_seen_at = now
            row.detail = detail
            updated += 1
        found.append({"signature": signature, "kind": kind, "tickets": len(ids)})
    await record_audit(db, actor_id=actor, action="kb.gaps_refreshed", entity_type="knowledge_gap", entity_id=None,
                       details={"days": int(days), "candidates": len(tickets), "created": created, "updated": updated})
    await db.commit()
    return {"tickets_considered": len(tickets), "created": created, "updated": updated, "suggestions": found}


def gap_payload(g: KnowledgeGapSuggestion) -> dict[str, Any]:
    return {
        "id": str(g.id),
        "kind": g.kind,
        "source": g.source,
        "category": g.category,
        "category_label": CATEGORIES.get(g.category or "", None),
        "title": g.title,
        "keywords": list(g.keywords or []),
        "ticket_count": g.ticket_count,
        "ticket_refs": list(g.ticket_refs or []),
        "article_id": str(g.article_id) if g.article_id else None,
        "detail": g.detail,
        "status": g.status,
        "draft_article_id": str(g.draft_article_id) if g.draft_article_id else None,
        "first_seen_at": g.first_seen_at.isoformat() if g.first_seen_at else None,
        "last_seen_at": g.last_seen_at.isoformat() if g.last_seen_at else None,
    }


async def list_gaps(db: AsyncSession, *, status: str = "open", page: int = 1, page_size: int = 25) -> dict[str, Any]:
    conds = [KnowledgeGapSuggestion.status == status] if status != "all" else []
    total = int((await db.execute(select(func.count(KnowledgeGapSuggestion.id)).where(*conds))).scalar() or 0)
    rows = (await db.execute(
        select(KnowledgeGapSuggestion).where(*conds).order_by(KnowledgeGapSuggestion.ticket_count.desc(), KnowledgeGapSuggestion.last_seen_at.desc(), KnowledgeGapSuggestion.id.asc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    return {"items": [gap_payload(g) for g in rows], "total": total, "page": page, "page_size": page_size}


async def _get_gap(db: AsyncSession, gap_id: Any) -> KnowledgeGapSuggestion:
    try:
        uid = uuid.UUID(str(gap_id))
    except ValueError:
        uid = None
    gap = await db.get(KnowledgeGapSuggestion, uid) if uid else None
    if gap is None:
        raise KBError(404, "KB_GAP_NOT_FOUND", "Suggestion not found.")
    return gap


async def convert_gap(db: AsyncSession, gap_id: Any, actor: Any) -> dict[str, Any]:
    gap = await _get_gap(db, gap_id)
    if gap.status == GapStatus.CONVERTED and gap.draft_article_id:
        return {"gap": gap_payload(gap), "article_id": str(gap.draft_article_id), "created": False}
    if gap.kind == "outdated" and gap.article_id:
        article = await db.get(KnowledgeArticle, gap.article_id)
        if article is not None:
            article.verification_status = VerificationStatus.NEEDS_REVIEW
            article.updated_at = _now()
            gap.status, gap.draft_article_id, gap.resolved_at = GapStatus.CONVERTED, article.id, _now()
            gap.resolved_by_id = uuid.UUID(str(actor)) if actor else None
            await record_audit(db, actor_id=actor, action="kb.gap_converted", entity_type="knowledge_gap", entity_id=gap.id,
                               details={"article_id": str(article.id), "mode": "flag_for_review"})
            await db.commit()
            return {"gap": gap_payload(gap), "article_id": str(article.id), "created": False}
    keywords = ", ".join(gap.keywords or []) or "n/a"
    body = (
        "## Overview\n"
        "_Draft created from a knowledge-gap suggestion. Replace this outline with verified product guidance before publishing._\n\n"
        "## Symptoms\n- \n\n## Steps to resolve\n1. \n\n## If this does not help\nContact support with the details listed above.\n\n"
        f"## Related keywords\n{keywords}\n"
    )
    data = ArticleInput(title=gap.title[:200] if len(gap.title) >= 3 else "New article", summary="", body=body,
                        category=gap.category if gap.category in CATEGORIES else "common_errors", tags=[k for k in (gap.keywords or [])][:5],
                        change_note="Draft from knowledge-gap suggestion")
    article = await create_article(db, data, actor, source_type="gap_suggestion", source_meta={"gap_id": str(gap.id)},
                                   verification=VerificationStatus.NEEDS_REVIEW)
    gap = await _get_gap(db, gap.id)
    gap.status, gap.draft_article_id, gap.resolved_at = GapStatus.CONVERTED, article.id, _now()
    gap.resolved_by_id = uuid.UUID(str(actor)) if actor else None
    await record_audit(db, actor_id=actor, action="kb.gap_converted", entity_type="knowledge_gap", entity_id=gap.id,
                       details={"article_id": str(article.id), "mode": "draft_created"})
    await db.commit()
    return {"gap": gap_payload(gap), "article_id": str(article.id), "created": True}


async def dismiss_gap(db: AsyncSession, gap_id: Any, actor: Any) -> dict[str, Any]:
    gap = await _get_gap(db, gap_id)
    gap.status, gap.resolved_at = GapStatus.DISMISSED, _now()
    gap.resolved_by_id = uuid.UUID(str(actor)) if actor else None
    await record_audit(db, actor_id=actor, action="kb.gap_dismissed", entity_type="knowledge_gap", entity_id=gap.id, details={"kind": gap.kind})
    await db.commit()
    return gap_payload(gap)
