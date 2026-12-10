"""Funded V1 Phase 4: account lifecycle statuses, breach/target detail and the protection workflow.

Changes:
  funded_broker_account_states:
    * status check extended with DAY_PAUSED, TARGET_PENDING_QUALIFICATION, PASS_READY,
      OFFICIALLY_CONFIRMED_PASS, PHASE_TRANSITION_PENDING (+ per-status integrity checks).
    * breach detail (threshold, measured value, metric), lock_state_version, day pause,
      target/qualification progress, manual official-pass confirmation, protection_status.
  funded_account_protections: one open protection run per broker account (partial unique index).
  funded_protection_actions: every close/cancel request persisted before it is sent
      (idempotency key unique, origin FUNDED_GUARD).

Additive: existing rows keep their status and get defaults (0 days, empty qualification).
Not applied to any persistent database by this change.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20270103_funded_account_protection"
down_revision = "20270102_funded_risk_reservations"
branch_labels = None
depends_on = None

MONEY = sa.Numeric(20, 8)
STATE = "funded_broker_account_states"
OLD_STATUSES = ("PENDING_VERIFICATION", "ACTIVE", "LOCKED", "TARGET_REACHED", "PASSED", "BREACHED",
                "PAYOUT_ELIGIBLE", "CLOSED")
NEW_STATUSES = OLD_STATUSES + ("DAY_PAUSED", "TARGET_PENDING_QUALIFICATION", "PASS_READY",
                               "OFFICIALLY_CONFIRMED_PASS", "PHASE_TRANSITION_PENDING")
PROTECTION_STATUSES = ("PENDING", "IN_PROGRESS", "VERIFIED_FLAT", "MANUAL_ACTION_REQUIRED", "UNSUPPORTED")
OPEN_PROTECTION = ("PENDING", "IN_PROGRESS", "MANUAL_ACTION_REQUIRED", "UNSUPPORTED")
ACTION_STATUSES = ("PENDING", "SENDING", "SENT", "AMBIGUOUS", "FAILED", "CONFIRMED")


def _in(values):
    return ", ".join(f"'{v}'" for v in values)


def _ts(name, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


STATE_CHECKS = {
    "ck_funded_account_state_day_paused": "status <> 'DAY_PAUSED' OR (day_paused_at IS NOT NULL AND "
                                          "day_paused_rule_date IS NOT NULL AND lock_reason IS NOT NULL)",
    "ck_funded_account_state_target_pending": "status <> 'TARGET_PENDING_QUALIFICATION' OR target_reached_at IS NOT NULL",
    "ck_funded_account_state_pass_ready": "status <> 'PASS_READY' OR (pass_ready_at IS NOT NULL AND target_reached_at IS NOT NULL)",
    "ck_funded_account_state_official_pass": "status NOT IN ('OFFICIALLY_CONFIRMED_PASS', 'PHASE_TRANSITION_PENDING') OR "
                                             "(official_pass_confirmed_at IS NOT NULL AND official_pass_confirmed_by IS NOT NULL)",
    "ck_funded_account_state_transition": "status <> 'PHASE_TRANSITION_PENDING' OR phase_transition_pending_at IS NOT NULL",
    "ck_funded_account_state_days": "trading_days >= 0 AND qualifying_days >= 0",
}


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(STATE, sa.Column("breach_threshold", MONEY))
    op.add_column(STATE, sa.Column("breach_measured_value", MONEY))
    op.add_column(STATE, sa.Column("breach_metric", sa.String(20)))
    op.add_column(STATE, sa.Column("lock_state_version", sa.BigInteger()))
    op.add_column(STATE, _ts("day_paused_at"))
    op.add_column(STATE, sa.Column("day_paused_rule_date", sa.Date()))
    op.add_column(STATE, sa.Column("target_metric", sa.String(12)))
    op.add_column(STATE, sa.Column("target_value", MONEY))
    op.add_column(STATE, sa.Column("target_progress_pct", sa.Numeric(12, 6)))
    op.add_column(STATE, sa.Column("trading_days", sa.Integer(), nullable=False, server_default="0"))
    op.add_column(STATE, sa.Column("qualifying_days", sa.Integer(), nullable=False, server_default="0"))
    op.add_column(STATE, sa.Column("last_trading_day", sa.Date()))
    op.add_column(STATE, sa.Column("qualification_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.add_column(STATE, _ts("pass_ready_at"))
    op.add_column(STATE, _ts("official_pass_confirmed_at"))
    op.add_column(STATE, sa.Column("official_pass_confirmed_by", UUID(as_uuid=True)))
    op.add_column(STATE, sa.Column("official_pass_note", sa.Text()))
    op.add_column(STATE, _ts("phase_transition_pending_at"))
    op.add_column(STATE, sa.Column("protection_status", sa.String(40)))

    op.drop_constraint("ck_funded_account_state_status", STATE, type_="check")
    op.create_check_constraint("ck_funded_account_state_status", STATE, f"status IN ({_in(NEW_STATUSES)})")
    for name, condition in STATE_CHECKS.items():
        op.create_check_constraint(name, STATE, condition)

    op.create_table(
        "funded_account_protections",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("account_state_id", UUID(as_uuid=True), sa.ForeignKey(f"{STATE}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("broker_account_id", UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("trigger", sa.String(40), nullable=False),
        sa.Column("trigger_reason", sa.Text()),
        sa.Column("trigger_state_version", sa.BigInteger(), nullable=False),
        sa.Column("origin", sa.String(20), nullable=False, server_default="FUNDED_GUARD"),
        sa.Column("status", sa.String(30), nullable=False, server_default="PENDING"),
        sa.Column("provider_code", sa.String(40)),
        sa.Column("cycles", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failures", sa.Integer(), nullable=False, server_default="0"),
        _ts("next_attempt_at"),
        sa.Column("lease_owner", sa.String(120)),
        _ts("lease_until"),
        _ts("last_cycle_at"),
        sa.Column("last_error", sa.Text()),
        sa.Column("manual_reason", sa.Text()),
        sa.Column("positions_open", sa.Integer()),
        sa.Column("entry_orders_open", sa.Integer()),
        sa.Column("protective_orders_open", sa.Integer()),
        _ts("flat_verified_at"),
        sa.Column("flat_snapshot", JSONB()),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        _ts("updated_at", nullable=False, server_default=sa.func.now()),
        _ts("completed_at"),
        sa.CheckConstraint(f"status IN ({_in(PROTECTION_STATUSES)})", name="ck_funded_account_protections_status"),
        sa.CheckConstraint("origin = 'FUNDED_GUARD'", name="ck_funded_account_protections_origin"),
        sa.CheckConstraint("status <> 'VERIFIED_FLAT' OR flat_verified_at IS NOT NULL", name="ck_funded_account_protections_flat"),
        sa.CheckConstraint("cycles >= 0", name="ck_funded_account_protections_cycles"),
    )
    op.create_index("uq_funded_account_protections_open", "funded_account_protections", ["broker_account_id"],
                    unique=True, postgresql_where=sa.text(f"status IN ({_in(OPEN_PROTECTION)})"))
    op.create_index("idx_funded_account_protections_due", "funded_account_protections", ["status", "next_attempt_at"])
    op.create_index("idx_funded_account_protections_state", "funded_account_protections", ["account_state_id", "created_at"])

    op.create_table(
        "funded_protection_actions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("protection_id", UUID(as_uuid=True),
                  sa.ForeignKey("funded_account_protections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("broker_account_id", UUID(as_uuid=True), nullable=False),
        sa.Column("action_type", sa.String(20), nullable=False),
        sa.Column("broker_ref", sa.String(100), nullable=False),
        sa.Column("order_class", sa.String(30)),
        sa.Column("symbol", sa.String(100)),
        sa.Column("side", sa.String(10)),
        sa.Column("qty", sa.Numeric(18, 8)),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("origin", sa.String(20), nullable=False, server_default="FUNDED_GUARD"),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _ts("last_sent_at"),
        _ts("next_attempt_at"),
        _ts("confirmed_at"),
        sa.Column("last_error", sa.Text()),
        sa.Column("response", JSONB()),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        _ts("updated_at", nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_funded_protection_actions_idempotency"),
        sa.CheckConstraint(f"status IN ({_in(ACTION_STATUSES)})", name="ck_funded_protection_actions_status"),
        sa.CheckConstraint("action_type IN ('CLOSE_POSITION', 'CANCEL_ORDER')", name="ck_funded_protection_actions_type"),
        sa.CheckConstraint("origin = 'FUNDED_GUARD'", name="ck_funded_protection_actions_origin"),
        sa.CheckConstraint("attempts >= 0", name="ck_funded_protection_actions_attempts"),
    )
    op.create_index("idx_funded_protection_actions_run", "funded_protection_actions", ["protection_id", "status"])


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("idx_funded_protection_actions_run", table_name="funded_protection_actions")
    op.drop_table("funded_protection_actions")
    op.drop_index("idx_funded_account_protections_state", table_name="funded_account_protections")
    op.drop_index("idx_funded_account_protections_due", table_name="funded_account_protections")
    op.drop_index("uq_funded_account_protections_open", table_name="funded_account_protections")
    op.drop_table("funded_account_protections")
    for name in STATE_CHECKS:
        op.drop_constraint(name, STATE, type_="check")
    # Downgrade refuses (check violation) if any row still uses a Phase 4 status: never silently remap.
    op.drop_constraint("ck_funded_account_state_status", STATE, type_="check")
    op.create_check_constraint("ck_funded_account_state_status", STATE, f"status IN ({_in(OLD_STATUSES)})")
    for column in ("protection_status", "phase_transition_pending_at", "official_pass_note", "official_pass_confirmed_by",
                   "official_pass_confirmed_at", "pass_ready_at", "qualification_json", "last_trading_day",
                   "qualifying_days", "trading_days", "target_progress_pct", "target_value", "target_metric",
                   "day_paused_rule_date", "day_paused_at", "lock_state_version", "breach_metric",
                   "breach_measured_value", "breach_threshold"):
        op.drop_column(STATE, column)
