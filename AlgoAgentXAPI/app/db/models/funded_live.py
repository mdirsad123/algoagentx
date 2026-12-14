import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import attributes, relationship
from sqlalchemy import event
from sqlalchemy.sql import func, text

from ..base import Base

MONEY = Numeric(20, 8)
PCT = Numeric(18, 10)


class FundedLiveState(Base):
    __tablename__ = "funded_live_states"
    __table_args__ = (
        UniqueConstraint("deployment_id", name="uq_funded_live_states_deployment"),
        Index("idx_funded_live_states_status", "guard_status"),
        Index("idx_funded_live_states_rule_date", "rule_date"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    guard_status = Column(String(40), nullable=False, server_default="NOT_INITIALIZED")
    guard_reason = Column(Text, nullable=True)
    rule_date = Column(Date, nullable=True)
    rule_timezone = Column(String(100), nullable=False, server_default="UTC")
    daily_reset_time = Column(String(8), nullable=False, server_default="00:00")
    initial_account_size = Column(MONEY, nullable=False)
    phase_number = Column(Integer, nullable=True)
    phase_start_balance = Column(MONEY, nullable=True)
    phase_start_equity = Column(MONEY, nullable=True)
    day_start_balance = Column(MONEY, nullable=True)
    day_start_equity = Column(MONEY, nullable=True)
    high_water_balance = Column(MONEY, nullable=True)
    high_water_equity = Column(MONEY, nullable=True)
    last_balance = Column(MONEY, nullable=True)
    last_equity = Column(MONEY, nullable=True)
    last_free_margin = Column(MONEY, nullable=True)
    daily_floor = Column(MONEY, nullable=True)
    max_loss_floor = Column(MONEY, nullable=True)
    remaining_daily_capacity = Column(MONEY, nullable=True)
    remaining_max_capacity = Column(MONEY, nullable=True)
    account_return_pct = Column(PCT, nullable=False, server_default="0")
    selected_risk_tier_name = Column(String(120), nullable=True)
    selected_risk_tier_sort_order = Column(Integer, nullable=True)
    requested_risk_pct = Column(PCT, nullable=True)
    requested_risk_amount = Column(MONEY, nullable=True)
    effective_risk_pct = Column(PCT, nullable=True)
    effective_risk_amount = Column(MONEY, nullable=True)
    limiting_rule = Column(String(80), nullable=True)
    trading_days = Column(Integer, nullable=False, server_default="0")
    qualifying_days = Column(Integer, nullable=False, server_default="0")
    target_balance = Column(MONEY, nullable=True)
    target_progress_pct = Column(PCT, nullable=True)
    target_reached_at = Column(DateTime(timezone=True), nullable=True)
    payout_eligible_at = Column(DateTime(timezone=True), nullable=True)
    payout_ready_at = Column(DateTime(timezone=True), nullable=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    last_evaluated_at = Column(DateTime(timezone=True), nullable=True)
    warning_state_json = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    deployment = relationship("StrategyDeployment", lazy="joined")


class FundedLiveDailySnapshot(Base):
    __tablename__ = "funded_live_daily_snapshots"
    __table_args__ = (
        UniqueConstraint("deployment_id", "rule_date", name="uq_funded_live_daily_deployment_date"),
        Index("idx_funded_live_daily_deployment_date", "deployment_id", "rule_date"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    rule_date = Column(Date, nullable=False)
    start_balance = Column(MONEY, nullable=False)
    start_equity = Column(MONEY, nullable=False)
    end_balance = Column(MONEY, nullable=True)
    end_equity = Column(MONEY, nullable=True)
    peak_balance = Column(MONEY, nullable=True)
    peak_equity = Column(MONEY, nullable=True)
    low_equity = Column(MONEY, nullable=True)
    day_realized_pnl = Column(MONEY, nullable=False, server_default="0")
    day_unrealized_pnl = Column(MONEY, nullable=False, server_default="0")
    day_total_pnl = Column(MONEY, nullable=False, server_default="0")
    daily_drawdown_amount = Column(MONEY, nullable=False, server_default="0")
    daily_drawdown_pct = Column(PCT, nullable=False, server_default="0")
    trades_count = Column(Integer, nullable=False, server_default="0")
    winning_trades = Column(Integer, nullable=False, server_default="0")
    losing_trades = Column(Integer, nullable=False, server_default="0")
    qualifying_day = Column(Boolean, nullable=False, server_default="false")
    qualifying_profit_threshold = Column(MONEY, nullable=True)
    consistency_pct = Column(PCT, nullable=True)
    state = Column(String(40), nullable=False, server_default="RUNNING")
    failure_reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class FundedLiveEvent(Base):
    __tablename__ = "funded_live_events"
    __table_args__ = (
        Index("idx_funded_live_events_deployment_time", "deployment_id", "event_timestamp"),
        Index("idx_funded_live_events_type", "event_type"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    event_timestamp = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    event_type = Column(String(80), nullable=False)
    severity = Column(String(20), nullable=False, server_default="INFO")
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=True)
    metadata_json = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class FundedLiveRiskDecision(Base):
    __tablename__ = "funded_live_risk_decisions"
    __table_args__ = (
        Index("idx_funded_live_risk_deployment_time", "deployment_id", "evaluated_at"),
        Index("idx_funded_live_risk_signal", "signal_id"),
        Index("idx_funded_live_risk_order", "order_id"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="SET NULL"), nullable=True)
    order_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_orders.id", ondelete="SET NULL"), nullable=True)
    evaluated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    balance = Column(MONEY, nullable=True)
    equity = Column(MONEY, nullable=True)
    daily_floor = Column(MONEY, nullable=True)
    max_floor = Column(MONEY, nullable=True)
    remaining_daily_capacity = Column(MONEY, nullable=True)
    remaining_max_capacity = Column(MONEY, nullable=True)
    risk_mode = Column(String(20), nullable=True)
    risk_tier = Column(String(120), nullable=True)
    requested_risk_pct = Column(PCT, nullable=True)
    requested_risk_amount = Column(MONEY, nullable=True)
    effective_risk_pct = Column(PCT, nullable=True)
    effective_risk_amount = Column(MONEY, nullable=True)
    limiting_rule = Column(String(80), nullable=True)
    allowed = Column(Boolean, nullable=False, server_default="false")
    reason = Column(Text, nullable=True)
    metadata_json = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


# Account-level Funded V1 lifecycle. Deployment-level FundedLiveState keeps its own guard_status.
FUNDED_ACCOUNT_STATUSES = (
    "PENDING_VERIFICATION",  # created; no verified broker snapshot/baselines yet
    "ACTIVE",                # verified and trading allowed by the account guard
    "LOCKED",                # new risk blocked (lock_reason/locked_at required)
    "TARGET_REACHED",        # phase profit target hit; awaiting other pass conditions
    "PASSED",                # phase passed
    "BREACHED",              # hard rule breach; terminal for the phase
    "PAYOUT_ELIGIBLE",       # funded phase payout conditions met
    "CLOSED",                # retired by admin/user; no further evaluation
    # Phase 4 lifecycle (account level). None of these is an official firm decision except
    # OFFICIALLY_CONFIRMED_PASS, which is only ever set by an explicit user confirmation.
    "DAY_PAUSED",                    # daily loss capacity exhausted (floor NOT breached); resets on a verified new day
    "TARGET_PENDING_QUALIFICATION",  # target met, minimum trading/qualifying days not yet met; entries still allowed
    "PASS_READY",                    # target + qualification calculated as met; locked and flattened
    "OFFICIALLY_CONFIRMED_PASS",     # user confirmed the firm's official pass (manual)
    "PHASE_TRANSITION_PENDING",      # user started the manual next-phase setup; nothing is created automatically
)
# Statuses in which new funded entries may be authorized. Everything else blocks new risk.
ENTRY_ALLOWED_STATUSES = ("ACTIVE", "TARGET_PENDING_QUALIFICATION")
# Statuses evaluated for breach/target on each verified broker snapshot.
EVALUATED_STATUSES = ("ACTIVE", "TARGET_PENDING_QUALIFICATION", "DAY_PAUSED", "LOCKED", "TARGET_REACHED", "PASS_READY")
_STATUS_SQL = ", ".join(f"'{s}'" for s in FUNDED_ACCOUNT_STATUSES)


class FundedBrokerAccountState(Base):
    """Durable Funded V1 runtime state: exactly one row per funded broker account.

    Ownership is enforced in the database: (broker_account_id, user_id) must match a
    broker_accounts (id, user_id) pair, so the state can never point at another user's account.
    The profile/phase/risk-plan snapshots are the rules the account is evaluated against;
    later edits to funded_account_profiles do not change them (phase rows are recreated on
    profile edit, so the phase is assigned by number plus snapshot, not by phase-row id).
    state_version is the ORM optimistic-concurrency counter.
    """

    __tablename__ = "funded_broker_account_states"
    __table_args__ = (
        UniqueConstraint("broker_account_id", name="uq_funded_broker_account_states_account"),
        ForeignKeyConstraint(
            ["broker_account_id", "user_id"],
            ["broker_accounts.id", "broker_accounts.user_id"],
            name="fk_funded_broker_account_states_account_owner",
            ondelete="CASCADE",
        ),
        Index("idx_funded_broker_account_states_user_status", "user_id", "status"),
        Index("idx_funded_broker_account_states_profile", "profile_id"),
        Index("idx_funded_broker_account_states_status", "status"),
        CheckConstraint(f"status IN ({_STATUS_SQL})", name="ck_funded_account_state_status"),
        CheckConstraint("phase_number >= 1", name="ck_funded_account_state_phase"),
        CheckConstraint("state_version >= 1", name="ck_funded_account_state_version"),
        CheckConstraint("initial_account_size > 0", name="ck_funded_account_state_size"),
        CheckConstraint(
            "jsonb_typeof(profile_snapshot) = 'object' AND jsonb_typeof(phase_rules_snapshot) = 'object' "
            "AND jsonb_typeof(risk_plan_snapshot) = 'array'",
            name="ck_funded_account_state_snapshots",
        ),
        CheckConstraint(
            "(last_verified_balance IS NULL AND last_verified_equity IS NULL AND broker_snapshot_at IS NULL) OR "
            "(last_verified_balance IS NOT NULL AND last_verified_equity IS NOT NULL AND broker_snapshot_at IS NOT NULL)",
            name="ck_funded_account_state_verified_snapshot",
        ),
        CheckConstraint(
            "(daily_rule_date IS NULL AND daily_baseline_balance IS NULL AND daily_baseline_equity IS NULL "
            "AND daily_baseline_at IS NULL) OR (daily_rule_date IS NOT NULL AND daily_baseline_balance IS NOT NULL "
            "AND daily_baseline_at IS NOT NULL AND (daily_baseline_equity IS NOT NULL OR "
            "upper(coalesce(phase_rules_snapshot->>'daily_drawdown_mode', '')) = 'START_OF_DAY_BALANCE'))",
            name="ck_funded_account_state_daily_baseline",
        ),
        CheckConstraint(
            "status <> 'ACTIVE' OR (broker_snapshot_at IS NOT NULL AND daily_rule_date IS NOT NULL "
            "AND max_loss_floor IS NOT NULL)",
            name="ck_funded_account_state_active_ready",
        ),
        CheckConstraint(
            "status <> 'LOCKED' OR (lock_reason IS NOT NULL AND locked_at IS NOT NULL)",
            name="ck_funded_account_state_locked",
        ),
        CheckConstraint(
            "status <> 'BREACHED' OR (breached_at IS NOT NULL AND breach_reason IS NOT NULL)",
            name="ck_funded_account_state_breached",
        ),
        CheckConstraint("status <> 'TARGET_REACHED' OR target_reached_at IS NOT NULL", name="ck_funded_account_state_target"),
        CheckConstraint("status <> 'PASSED' OR passed_at IS NOT NULL", name="ck_funded_account_state_passed"),
        CheckConstraint("status <> 'PAYOUT_ELIGIBLE' OR payout_eligible_at IS NOT NULL", name="ck_funded_account_state_payout"),
        CheckConstraint("status <> 'CLOSED' OR closed_at IS NOT NULL", name="ck_funded_account_state_closed"),
        CheckConstraint("status <> 'DAY_PAUSED' OR (day_paused_at IS NOT NULL AND day_paused_rule_date IS NOT NULL "
                        "AND lock_reason IS NOT NULL)", name="ck_funded_account_state_day_paused"),
        CheckConstraint("status <> 'TARGET_PENDING_QUALIFICATION' OR target_reached_at IS NOT NULL",
                        name="ck_funded_account_state_target_pending"),
        CheckConstraint("status <> 'PASS_READY' OR (pass_ready_at IS NOT NULL AND target_reached_at IS NOT NULL)",
                        name="ck_funded_account_state_pass_ready"),
        CheckConstraint("status NOT IN ('OFFICIALLY_CONFIRMED_PASS', 'PHASE_TRANSITION_PENDING') OR "
                        "(official_pass_confirmed_at IS NOT NULL AND official_pass_confirmed_by IS NOT NULL)",
                        name="ck_funded_account_state_official_pass"),
        CheckConstraint("status <> 'PHASE_TRANSITION_PENDING' OR phase_transition_pending_at IS NOT NULL",
                        name="ck_funded_account_state_transition"),
        CheckConstraint("trading_days >= 0 AND qualifying_days >= 0", name="ck_funded_account_state_days"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    broker_account_id = Column(PG_UUID(as_uuid=True), nullable=False)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    # Profile / phase assignment and the frozen rule set.
    profile_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_account_profiles.id", ondelete="RESTRICT"), nullable=False)
    phase_number = Column(Integer, nullable=False)
    profile_snapshot = Column(JSONB, nullable=False)
    phase_rules_snapshot = Column(JSONB, nullable=False)
    risk_plan_snapshot = Column(JSONB, nullable=False, server_default="[]")
    rule_engine_version = Column(String(40), nullable=False)
    snapshot_taken_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    account_currency = Column(String(12), nullable=False, server_default="USD")
    initial_account_size = Column(MONEY, nullable=False)
    rule_timezone = Column(String(100), nullable=False, server_default="UTC")
    daily_reset_time = Column(String(8), nullable=False, server_default="00:00")

    # Lifecycle / guard.
    status = Column(String(40), nullable=False, server_default="PENDING_VERIFICATION")
    lock_reason = Column(Text, nullable=True)
    locked_at = Column(DateTime(timezone=True), nullable=True)

    # Last verified broker state.
    last_verified_balance = Column(MONEY, nullable=True)
    last_verified_equity = Column(MONEY, nullable=True)
    broker_snapshot_at = Column(DateTime(timezone=True), nullable=True)

    # Phase start and daily baseline.
    phase_started_at = Column(DateTime(timezone=True), nullable=True)
    phase_start_balance = Column(MONEY, nullable=True)
    phase_start_equity = Column(MONEY, nullable=True)
    daily_rule_date = Column(Date, nullable=True)
    daily_baseline_balance = Column(MONEY, nullable=True)
    daily_baseline_equity = Column(MONEY, nullable=True)
    daily_baseline_at = Column(DateTime(timezone=True), nullable=True)

    # Maximum-drawdown reference.
    max_drawdown_mode = Column(String(40), nullable=True)
    max_drawdown_reference = Column(MONEY, nullable=True)
    high_water_balance = Column(MONEY, nullable=True)
    high_water_equity = Column(MONEY, nullable=True)
    max_loss_floor = Column(MONEY, nullable=True)
    max_drawdown_reference_at = Column(DateTime(timezone=True), nullable=True)

    # Target / breach lifecycle.
    target_reached_at = Column(DateTime(timezone=True), nullable=True)
    passed_at = Column(DateTime(timezone=True), nullable=True)
    breached_at = Column(DateTime(timezone=True), nullable=True)
    breach_rule = Column(String(80), nullable=True)
    breach_reason = Column(Text, nullable=True)
    payout_eligible_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)

    # Phase 4: exact breach record, target/qualification progress and manual pass confirmation.
    breach_threshold = Column(MONEY, nullable=True)        # the floor that was crossed
    breach_measured_value = Column(MONEY, nullable=True)   # the verified value that crossed it
    breach_metric = Column(String(20), nullable=True)      # EQUITY (all floors are compared with equity)
    lock_state_version = Column(BigInteger, nullable=True)  # state_version of the triggering transition
    day_paused_at = Column(DateTime(timezone=True), nullable=True)
    day_paused_rule_date = Column(Date, nullable=True)
    target_metric = Column(String(12), nullable=True)
    target_value = Column(MONEY, nullable=True)
    target_progress_pct = Column(Numeric(12, 6), nullable=True)
    trading_days = Column(Integer, nullable=False, server_default="0")
    qualifying_days = Column(Integer, nullable=False, server_default="0")
    last_trading_day = Column(Date, nullable=True)
    qualification_json = Column(JSONB, nullable=False, server_default="{}")
    pass_ready_at = Column(DateTime(timezone=True), nullable=True)
    official_pass_confirmed_at = Column(DateTime(timezone=True), nullable=True)
    official_pass_confirmed_by = Column(PG_UUID(as_uuid=True), nullable=True)
    official_pass_note = Column(Text, nullable=True)
    phase_transition_pending_at = Column(DateTime(timezone=True), nullable=True)
    protection_status = Column(String(40), nullable=True)   # mirror of the latest protection run

    # Phase 1C account-wide exposure summary. Authoritative rows live in funded_risk_reservations
    # and funded_account_exposures; these totals are recomputed under the row lock on each change.
    exposure_synced_at = Column(DateTime(timezone=True), nullable=True)
    exposure_complete = Column(Boolean, nullable=False, server_default="false")
    exposure_incomplete_reason = Column(Text, nullable=True)
    reserved_risk = Column(MONEY, nullable=False, server_default="0")
    open_exposure_risk = Column(MONEY, nullable=False, server_default="0")
    unknown_exposure_count = Column(Integer, nullable=False, server_default="0")

    state_version = Column(BigInteger, nullable=False, server_default="1")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    broker_account = relationship("BrokerAccount", lazy="joined", foreign_keys=[broker_account_id, user_id])
    profile = relationship("FundedAccountProfile", lazy="joined")

    __mapper_args__ = {"version_id_col": state_version}


# Rule-defining columns. They may change only while the account is still PENDING_VERIFICATION
# (re-assignment before activation) or when a released (CLOSED) account is explicitly reopened
# as a new PENDING_VERIFICATION assignment; an ACTIVE/verified account's rules are immutable.
FROZEN_RULE_COLUMNS = (
    "profile_id", "phase_number", "profile_snapshot", "phase_rules_snapshot", "risk_plan_snapshot",
    "rule_engine_version", "initial_account_size", "account_currency", "rule_timezone", "daily_reset_time",
)


@event.listens_for(FundedBrokerAccountState, "before_update")
def _reject_frozen_rule_changes(_mapper, _connection, target):
    status = attributes.get_history(target, "status")
    previous = (status.deleted or status.unchanged or [None])[0]
    if previous == "PENDING_VERIFICATION":
        return
    # Explicit reopen of a released (CLOSED) assignment: the account starts a new, unverified
    # assignment in the same flush. History stays in funded_account_state_events.
    if previous == "CLOSED" and target.status == "PENDING_VERIFICATION":
        return
    changed = [c for c in FROZEN_RULE_COLUMNS if attributes.get_history(target, c).has_changes()]
    if changed:
        raise ValueError(f"Funded account rules are immutable once verified (status {previous}): {', '.join(changed)}")


class FundedAccountStateEvent(Base):
    """Transactional outbox for FundedBrokerAccountState.

    Written in the SAME transaction as the state change it describes; exactly one event per
    state version. id is stable (uuid5 of state id + version). A relay publishes unpublished rows
    to a Redis Stream (at-least-once); consumers apply them by state_version, so duplicates and
    out-of-order deliveries can never move a derived view backwards.
    """

    __tablename__ = "funded_account_state_events"
    __table_args__ = (
        UniqueConstraint("account_state_id", "state_version", name="uq_funded_account_state_events_version"),
        Index("idx_funded_account_state_events_unpublished", "created_at", postgresql_where=text("published_at IS NULL")),
        Index("idx_funded_account_state_events_account", "broker_account_id", "state_version"),
        CheckConstraint("state_version >= 1", name="ck_funded_account_state_events_version"),
        CheckConstraint("publish_attempts >= 0", name="ck_funded_account_state_events_attempts"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_funded_account_state_events_payload"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True)
    account_state_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_broker_account_states.id", ondelete="CASCADE"), nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), nullable=False)
    user_id = Column(PG_UUID(as_uuid=True), nullable=False)
    event_type = Column(String(60), nullable=False)
    state_version = Column(BigInteger, nullable=False)
    payload = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    published_at = Column(DateTime(timezone=True), nullable=True)
    stream_message_id = Column(String(64), nullable=True)
    publish_attempts = Column(Integer, nullable=False, server_default="0")
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
