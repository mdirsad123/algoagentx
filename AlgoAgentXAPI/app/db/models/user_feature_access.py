"""Per-user feature access grants (database-backed authorization).

A missing row means "no individual setting": the feature follows its global mode.
A row with ``expires_at`` in the past is treated exactly like a missing row (temporary
access or a temporary block has lapsed); the row itself is kept for the audit trail.
"""
import uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from ..base import Base


class UserFeatureAccess(Base):
    __tablename__ = "user_feature_access"

    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    feature_key = Column(String(64), primary_key=True)
    enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    # Temporary grant/block: NULL = permanent. Past = lapsed (ignored by every resolver).
    expires_at = Column(DateTime(timezone=True), nullable=True)
    reason = Column(Text, nullable=True)
    updated_by = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class UserFeatureAccessAudit(Base):
    __tablename__ = "user_feature_access_audit"

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    feature_key = Column(String(64), nullable=False)
    # NULL means "no individual setting" (e.g. before the first grant, or after a clear).
    old_enabled = Column(Boolean, nullable=True)
    new_enabled = Column(Boolean, nullable=True)
    action = Column(String(16), nullable=True)  # grant | block | clear (NULL on pre-AC-1 rows)
    reason = Column(Text, nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    changed_by = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    changed_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("ix_user_feature_access_audit_user_changed", "user_id", "changed_at"),)


class FeatureAccessGlobalSetting(Base):
    """Platform-wide access mode per gated feature.

    A missing row means mode 'selected' (only individually granted users), which is exactly
    the behaviour that existed before global modes were introduced.
    """

    __tablename__ = "feature_access_global_settings"

    feature_key = Column(String(64), primary_key=True)
    mode = Column(String(16), nullable=False, default="selected", server_default="selected")
    updated_by = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class FeatureAccessGlobalAudit(Base):
    __tablename__ = "feature_access_global_audit"

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    feature_key = Column(String(64), nullable=False)
    old_mode = Column(String(16), nullable=False)
    new_mode = Column(String(16), nullable=False)
    changed_by = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    changed_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("ix_feature_access_global_audit_feature_changed", "feature_key", "changed_at"),)
