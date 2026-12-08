from sqlalchemy import Boolean, Column, String, Text, DateTime, ForeignKey, Integer
from sqlalchemy.dialects.postgresql import UUID as PG_UUID, JSONB
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship

from ..base import Base


class Strategy(Base):
    __tablename__ = "strategies"

    id = Column(String(64), primary_key=True)
    name = Column(String, nullable=False, index=True)
    description = Column(Text, nullable=True)
    parameters = Column(JSONB, nullable=True, default=dict)

    default_runtime_config = Column(JSONB, nullable=True)
    runtime_config_schema = Column(JSONB, nullable=True)
    supports_runtime_config = Column(Boolean, nullable=False, server_default="true", index=True)
    config_version = Column(Integer, nullable=False, server_default="1")


    created_by = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    visibility = Column(String(16), nullable=False, server_default="PRIVATE", index=True)

    source_request_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("strategy_requests.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    published_by = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    lifecycle_status = Column(String(40), nullable=False, server_default="DRAFT", index=True)
    is_deployable_paper = Column(Boolean, nullable=False, server_default="false", index=True)
    is_deployable_demo = Column(Boolean, nullable=False, server_default="false", index=True)
    is_live_approved = Column(Boolean, nullable=False, server_default="false", index=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    sandbox_passed_at = Column(DateTime(timezone=True), nullable=True)
    paper_enabled_at = Column(DateTime(timezone=True), nullable=True)
    demo_enabled_at = Column(DateTime(timezone=True), nullable=True)
    live_approved_at = Column(DateTime(timezone=True), nullable=True)
    approved_by = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # User-authored strategies (Phase C). NULL for admin/template/request-built rows.
    # INDICATOR_BUILDER | PYTHON_EDITOR | PYTHON_UPLOAD
    creation_method = Column(String(32), nullable=True, index=True)
    # sha256 of the executable content (source + params + builder + runtime defaults).
    content_sha256 = Column(String(64), nullable=True)
    latest_verification_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("strategy_verifications.id", ondelete="SET NULL", use_alter=True, name="fk_strategies_latest_verification"),
        nullable=True,
    )

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    creator = relationship("User", foreign_keys=[created_by], lazy="joined")
    assets = relationship("StrategyAsset", cascade="all, delete-orphan", order_by="StrategyAsset.sort_order", back_populates="strategy")


class StrategyAsset(Base):
    __tablename__ = "strategy_assets"

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    strategy_id = Column(String(64), ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False, index=True)
    file_name = Column(String(255), nullable=False)
    original_name = Column(String(255), nullable=True)
    file_path = Column(Text, nullable=False)
    public_url = Column(Text, nullable=True)
    mime_type = Column(String(100), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    sort_order = Column(Integer, nullable=False, server_default="0")
    is_public = Column(Boolean, nullable=False, server_default="true", index=True)
    is_cover = Column(Boolean, nullable=False, server_default="false", index=True)
    caption = Column(Text, nullable=True)
    uploaded_by = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    strategy = relationship("Strategy", back_populates="assets", lazy="joined")

class StrategyRuntimePreset(Base):
    __tablename__ = "strategy_runtime_presets"

    id = Column(String(64), primary_key=True)
    strategy_id = Column(String(64), ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    config_json = Column(JSONB, nullable=False, default=dict)
    risk_label = Column(String(100), nullable=True)
    is_default = Column(Boolean, nullable=False, server_default="false", index=True)
    is_active = Column(Boolean, nullable=False, server_default="true", index=True)
    created_by = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    strategy = relationship("Strategy", lazy="joined")


class StrategyVerification(Base):
    """One backtest-compatibility verification run of a user-authored strategy.

    Pinned to the exact content hash it verified. A strategy is backtest-ready only
    while its latest PASSED run's content_sha256 equals strategies.content_sha256.
    """
    __tablename__ = "strategy_verifications"

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    strategy_id = Column(String(64), ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False, index=True)
    requested_by = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # QUEUED | RUNNING | PASSED | FAILED | ERROR
    status = Column(String(16), nullable=False, server_default="QUEUED", index=True)
    content_sha256 = Column(String(64), nullable=False)
    contract_version = Column(String(32), nullable=False)
    errors = Column(JSONB, nullable=False, server_default="[]")
    warnings = Column(JSONB, nullable=False, server_default="[]")
    report = Column(JSONB, nullable=True)
    # Exact executable content this run verified (source, params, builder, runtime
    # defaults). Backtests pinned to this run execute this snapshot. NULL for runs
    # created before migration 20261206.
    content_snapshot = Column(JSONB, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
