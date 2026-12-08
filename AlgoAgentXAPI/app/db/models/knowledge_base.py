"""Support knowledge base, AI quality review and admin audit (AS-4).

* ``knowledge_articles`` / ``knowledge_article_versions``: admin-managed help articles. Every save
  is a new immutable version. AI retrieval reads ONLY the version recorded in
  ``published_version`` of an article whose status is ``published``: drafts, unpublished edits,
  archived articles and uploaded documents awaiting review are never indexed.
* ``knowledge_gap_suggestions``: deterministic clusters of unanswered/unresolved questions (and
  knowledge-base tasks raised from AI reviews). Converting one creates a DRAFT article only.
* ``ai_quality_feedback`` / ``ai_review_items``: human feedback on Copilot output and the review
  queue. Nothing here changes documentation or tickets automatically, and nothing is used for
  model training.
* ``admin_audit_log``: append-only, hash-chained record of knowledge-base and AI-settings
  decisions. Rows are never updated or deleted by the application; on PostgreSQL a trigger also
  rejects UPDATE/DELETE, and ``verify_chain`` detects any edited or removed row.
"""
from __future__ import annotations

import uuid

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.sql import func

from ..base import Base


class ArticleStatus:
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class VerificationStatus:
    UNVERIFIED = "unverified"
    VERIFIED = "verified"
    NEEDS_REVIEW = "needs_review"


class KnowledgeArticle(Base):
    __tablename__ = "knowledge_articles"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug = Column(String(120), nullable=False, unique=True)
    # Working copy (= latest version). The published copy lives in knowledge_article_versions.
    title = Column(String(200), nullable=False)
    summary = Column(String(500), nullable=False, default="")
    body = Column(Text, nullable=False, default="")
    category = Column(String(60), nullable=False, index=True)
    tags = Column(JSON, nullable=False, default=list)
    status = Column(String(20), nullable=False, default=ArticleStatus.DRAFT, index=True)
    verification_status = Column(String(20), nullable=False, default=VerificationStatus.UNVERIFIED)
    owner_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    current_version = Column(Integer, nullable=False, default=1)
    published_version = Column(Integer, nullable=True)
    # "manual" | "upload" | "gap_suggestion"; upload metadata (filename, type, size, sha256) in source_meta.
    source_type = Column(String(30), nullable=False, default="manual")
    source_meta = Column(JSON, nullable=True)
    created_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    published_at = Column(DateTime(timezone=True), nullable=True)
    published_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    verified_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (Index("ix_knowledge_articles_status_updated", "status", "updated_at"),)


class KnowledgeArticleVersion(Base):
    __tablename__ = "knowledge_article_versions"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    article_id = Column(PGUUID(as_uuid=True), ForeignKey("knowledge_articles.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)
    title = Column(String(200), nullable=False)
    summary = Column(String(500), nullable=False, default="")
    body = Column(Text, nullable=False, default="")
    category = Column(String(60), nullable=False)
    tags = Column(JSON, nullable=False, default=list)
    change_note = Column(String(300), nullable=False, default="")
    created_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (UniqueConstraint("article_id", "version", name="uq_knowledge_article_version"),)


class GapStatus:
    OPEN = "open"
    CONVERTED = "converted"
    DISMISSED = "dismissed"


class KnowledgeGapSuggestion(Base):
    __tablename__ = "knowledge_gap_suggestions"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Stable dedupe key: "<kind>:<category>:<keywords>" for detected gaps, "review:<usage id>" for review tasks.
    signature = Column(String(200), nullable=False, unique=True)
    kind = Column(String(20), nullable=False)  # missing | outdated | review_task
    source = Column(String(20), nullable=False, default="detected")  # detected | ai_review
    category = Column(String(60), nullable=True)
    title = Column(String(200), nullable=False)
    keywords = Column(JSON, nullable=False, default=list)
    ticket_count = Column(Integer, nullable=False, default=0)
    # Ticket ids only (admin-only view): no ticket text is stored here.
    ticket_refs = Column(JSON, nullable=False, default=list)
    article_id = Column(PGUUID(as_uuid=True), ForeignKey("knowledge_articles.id", ondelete="SET NULL"), nullable=True)
    detail = Column(String(500), nullable=False, default="")
    status = Column(String(20), nullable=False, default=GapStatus.OPEN, index=True)
    draft_article_id = Column(PGUUID(as_uuid=True), ForeignKey("knowledge_articles.id", ondelete="SET NULL"), nullable=True)
    created_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)


class FeedbackRating:
    HELPFUL = "helpful"
    PARTIALLY_HELPFUL = "partially_helpful"
    NOT_HELPFUL = "not_helpful"
    INCORRECT = "incorrect_information"
    MISSING_DOCS = "missing_documentation"
    OUTDATED_DOCS = "outdated_documentation"


FEEDBACK_RATINGS = (
    FeedbackRating.HELPFUL,
    FeedbackRating.PARTIALLY_HELPFUL,
    FeedbackRating.NOT_HELPFUL,
    FeedbackRating.INCORRECT,
    FeedbackRating.MISSING_DOCS,
    FeedbackRating.OUTDATED_DOCS,
)
# Ratings that put the response in the human review queue.
NEGATIVE_RATINGS = frozenset({FeedbackRating.NOT_HELPFUL, FeedbackRating.INCORRECT, FeedbackRating.MISSING_DOCS, FeedbackRating.OUTDATED_DOCS})


class AIQualityFeedback(Base):
    __tablename__ = "ai_quality_feedback"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usage_id = Column(PGUUID(as_uuid=True), ForeignKey("admin_copilot_usage.id", ondelete="CASCADE"), nullable=False)
    admin_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rating = Column(String(30), nullable=False)
    comment = Column(String(1000), nullable=False, default="")
    article_refs = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("usage_id", "admin_id", name="uq_ai_quality_feedback_usage_admin"),
        Index("ix_ai_quality_feedback_created", "created_at"),
    )


class ReviewStatus:
    OPEN = "open"
    REVIEWED = "reviewed"
    DISMISSED = "dismissed"


class AIReviewItem(Base):
    __tablename__ = "ai_review_items"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usage_id = Column(PGUUID(as_uuid=True), ForeignKey("admin_copilot_usage.id", ondelete="CASCADE"), nullable=False, unique=True)
    reason = Column(String(40), nullable=False)  # feedback rating, "invalid_output" or "manual"
    status = Column(String(20), nullable=False, default=ReviewStatus.OPEN, index=True)
    reviewer_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    review_note = Column(String(1000), nullable=False, default="")
    kb_task_id = Column(PGUUID(as_uuid=True), ForeignKey("knowledge_gap_suggestions.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    reviewed_at = Column(DateTime(timezone=True), nullable=True)


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor_id = Column(String(36), nullable=True)
    action = Column(String(60), nullable=False)
    entity_type = Column(String(40), nullable=False)
    entity_id = Column(String(64), nullable=True)
    # Short, non-secret facts only (field names, versions, statuses): never article bodies or keys.
    details = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), nullable=False)
    prev_hash = Column(String(64), nullable=False)
    entry_hash = Column(String(64), nullable=False, unique=True)

    __table_args__ = (
        Index("ix_admin_audit_log_entity", "entity_type", "entity_id"),
        Index("ix_admin_audit_log_created", "created_at"),
    )
