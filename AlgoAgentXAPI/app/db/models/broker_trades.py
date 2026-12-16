"""Saved broker trade history for the account overview (Brokers page).

Written only by the broker trade sync (Sync button or the daily job). The overview page and its
analytics read these tables and never call the broker.
"""
from sqlalchemy import Boolean, CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.sql import func

from ..base import Base


class BrokerClosedTrade(Base):
    """One broker row that carries P&L.

    TradeLocker: one row per close (closeTradeId). MT5: one row per deal of a position (entry deals carry
    their commission, exit deals carry the profit), so a position's fees are counted once each. Rows are
    grouped into trades by position_id when statistics are calculated.
    """

    __tablename__ = "broker_closed_trades"
    __table_args__ = (
        UniqueConstraint("broker_account_id", "external_account_id", "external_trade_id",
                         name="uq_broker_closed_trades_account_trade"),
        Index("idx_broker_closed_trades_account_date", "broker_account_id", "external_account_id", "trade_date"),
        Index("idx_broker_closed_trades_account_position", "broker_account_id", "external_account_id", "position_id"),
        CheckConstraint("deal_kind IN ('CLOSE', 'OPEN')", name="ck_broker_closed_trades_deal_kind"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False)
    # TradeLocker account id or MT5 login: an edited broker entry never mixes two accounts' histories.
    external_account_id = Column(String(100), nullable=False)
    external_trade_id = Column(String(100), nullable=False)
    position_id = Column(String(100), nullable=True)
    # CLOSE (realizes P&L) or OPEN (MT5 entry deal: commission only). A trade needs at least one CLOSE row.
    deal_kind = Column(String(10), nullable=False, server_default="CLOSE")
    symbol = Column(String(100), nullable=True)
    side = Column(String(10), nullable=True)  # LONG / SHORT of the position
    quantity = Column(Numeric(28, 10), nullable=True)
    open_price = Column(Numeric(28, 10), nullable=True)
    close_price = Column(Numeric(28, 10), nullable=True)
    opened_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=False)
    # Calendar day of the close: TradeLocker account timezone (UTC by default), MT5 broker server date.
    trade_date = Column(Date, nullable=False)
    gross_pnl = Column(Numeric(20, 8), nullable=False, server_default="0")
    commission = Column(Numeric(20, 8), nullable=False, server_default="0")
    swap = Column(Numeric(20, 8), nullable=False, server_default="0")
    net_pnl = Column(Numeric(20, 8), nullable=False, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class BrokerTradeSyncState(Base):
    """Sync status of one broker account (one row per account)."""

    __tablename__ = "broker_trade_sync_state"
    __table_args__ = (
        CheckConstraint("status IN ('IDLE', 'QUEUED', 'RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED')",
                        name="ck_broker_trade_sync_state_status"),
    )

    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), primary_key=True)
    # IDLE, QUEUED, RUNNING, SUCCESS, FAILED, SKIPPED
    status = Column(String(20), nullable=False, server_default="IDLE")
    last_trigger = Column(String(20), nullable=True)  # MANUAL or DAILY
    external_account_id = Column(String(100), nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)  # last successful sync
    queued_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    history_from = Column(DateTime(timezone=True), nullable=True)
    history_complete = Column(Boolean, nullable=False, server_default="true")
    open_positions = Column(JSONB, nullable=True)
    open_positions_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    details = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class BrokerTradeJournal(Base):
    """User's note and tags for one trade (a position) of a broker account.

    Keyed by the same trade id the overview shows (broker position id), so it survives every re-sync.
    """

    __tablename__ = "broker_trade_journal"
    __table_args__ = (
        UniqueConstraint("broker_account_id", "external_account_id", "trade_id", name="uq_broker_trade_journal_trade"),
        Index("idx_broker_trade_journal_account", "broker_account_id", "external_account_id"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False)
    external_account_id = Column(String(100), nullable=False)
    trade_id = Column(String(100), nullable=False)
    note = Column(Text, nullable=True)
    tags = Column(JSONB, nullable=False, server_default="[]")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
