"""Funded V1 Phase 1A: durable account-level funded runtime state.

Adds:
  broker_accounts: UNIQUE (id, user_id) -- uq_broker_accounts_id_user, the target of the composite
                   ownership foreign key below (trivially satisfied: id is already the primary key).
  funded_broker_account_states: one row per funded broker account (see the model docstring).

Additive only. No existing funded data is migrated or backfilled; funded_live_states,
funded_live_events, funded_live_risk_decisions and audit tables are untouched.
Downgrade drops the new table and constraint (the table holds no data until Phase 1B writes it).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261231_funded_broker_account_state"
down_revision = "20261230_funded_trade_fill_prices"
branch_labels = None
depends_on = None

TABLE = "funded_broker_account_states"
MONEY = sa.Numeric(20, 8)
STATUSES = (
    "PENDING_VERIFICATION", "ACTIVE", "LOCKED", "TARGET_REACHED",
    "PASSED", "BREACHED", "PAYOUT_ELIGIBLE", "CLOSED",
)
STATUS_SQL = ", ".join(f"'{s}'" for s in STATUSES)


def _ts(name, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_unique_constraint("uq_broker_accounts_id_user", "broker_accounts", ["id", "user_id"])
    op.create_table(
        TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("broker_account_id", UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("profile_id", UUID(as_uuid=True), sa.ForeignKey("funded_account_profiles.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("phase_number", sa.Integer(), nullable=False),
        sa.Column("profile_snapshot", JSONB(), nullable=False),
        sa.Column("phase_rules_snapshot", JSONB(), nullable=False),
        sa.Column("risk_plan_snapshot", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("rule_engine_version", sa.String(40), nullable=False),
        _ts("snapshot_taken_at", nullable=False, server_default=sa.func.now()),
        sa.Column("account_currency", sa.String(12), nullable=False, server_default="USD"),
        sa.Column("initial_account_size", MONEY, nullable=False),
        sa.Column("rule_timezone", sa.String(100), nullable=False, server_default="UTC"),
        sa.Column("daily_reset_time", sa.String(8), nullable=False, server_default="00:00"),
        sa.Column("status", sa.String(40), nullable=False, server_default="PENDING_VERIFICATION"),
        sa.Column("lock_reason", sa.Text()),
        _ts("locked_at"),
        sa.Column("last_verified_balance", MONEY),
        sa.Column("last_verified_equity", MONEY),
        _ts("broker_snapshot_at"),
        _ts("phase_started_at"),
        sa.Column("phase_start_balance", MONEY),
        sa.Column("phase_start_equity", MONEY),
        sa.Column("daily_rule_date", sa.Date()),
        sa.Column("daily_baseline_balance", MONEY),
        sa.Column("daily_baseline_equity", MONEY),
        _ts("daily_baseline_at"),
        sa.Column("max_drawdown_mode", sa.String(40)),
        sa.Column("max_drawdown_reference", MONEY),
        sa.Column("high_water_balance", MONEY),
        sa.Column("high_water_equity", MONEY),
        sa.Column("max_loss_floor", MONEY),
        _ts("max_drawdown_reference_at"),
        _ts("target_reached_at"),
        _ts("passed_at"),
        _ts("breached_at"),
        sa.Column("breach_rule", sa.String(80)),
        sa.Column("breach_reason", sa.Text()),
        _ts("payout_eligible_at"),
        _ts("closed_at"),
        sa.Column("state_version", sa.BigInteger(), nullable=False, server_default="1"),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        _ts("updated_at", nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("broker_account_id", name="uq_funded_broker_account_states_account"),
        sa.ForeignKeyConstraint(
            ["broker_account_id", "user_id"], ["broker_accounts.id", "broker_accounts.user_id"],
            name="fk_funded_broker_account_states_account_owner", ondelete="CASCADE",
        ),
        sa.CheckConstraint(f"status IN ({STATUS_SQL})", name="ck_funded_account_state_status"),
        sa.CheckConstraint("phase_number >= 1", name="ck_funded_account_state_phase"),
        sa.CheckConstraint("state_version >= 1", name="ck_funded_account_state_version"),
        sa.CheckConstraint("initial_account_size > 0", name="ck_funded_account_state_size"),
        sa.CheckConstraint(
            "jsonb_typeof(profile_snapshot) = 'object' AND jsonb_typeof(phase_rules_snapshot) = 'object' "
            "AND jsonb_typeof(risk_plan_snapshot) = 'array'",
            name="ck_funded_account_state_snapshots",
        ),
        sa.CheckConstraint(
            "(last_verified_balance IS NULL AND last_verified_equity IS NULL AND broker_snapshot_at IS NULL) OR "
            "(last_verified_balance IS NOT NULL AND last_verified_equity IS NOT NULL AND broker_snapshot_at IS NOT NULL)",
            name="ck_funded_account_state_verified_snapshot",
        ),
        sa.CheckConstraint(
            "(daily_rule_date IS NULL AND daily_baseline_balance IS NULL AND daily_baseline_equity IS NULL "
            "AND daily_baseline_at IS NULL) OR (daily_rule_date IS NOT NULL AND daily_baseline_balance IS NOT NULL "
            "AND daily_baseline_equity IS NOT NULL AND daily_baseline_at IS NOT NULL)",
            name="ck_funded_account_state_daily_baseline",
        ),
        sa.CheckConstraint(
            "status <> 'ACTIVE' OR (broker_snapshot_at IS NOT NULL AND daily_rule_date IS NOT NULL "
            "AND max_loss_floor IS NOT NULL)",
            name="ck_funded_account_state_active_ready",
        ),
        sa.CheckConstraint("status <> 'LOCKED' OR (lock_reason IS NOT NULL AND locked_at IS NOT NULL)", name="ck_funded_account_state_locked"),
        sa.CheckConstraint("status <> 'BREACHED' OR (breached_at IS NOT NULL AND breach_reason IS NOT NULL)", name="ck_funded_account_state_breached"),
        sa.CheckConstraint("status <> 'TARGET_REACHED' OR target_reached_at IS NOT NULL", name="ck_funded_account_state_target"),
        sa.CheckConstraint("status <> 'PASSED' OR passed_at IS NOT NULL", name="ck_funded_account_state_passed"),
        sa.CheckConstraint("status <> 'PAYOUT_ELIGIBLE' OR payout_eligible_at IS NOT NULL", name="ck_funded_account_state_payout"),
        sa.CheckConstraint("status <> 'CLOSED' OR closed_at IS NOT NULL", name="ck_funded_account_state_closed"),
    )
    op.create_index("idx_funded_broker_account_states_user_status", TABLE, ["user_id", "status"])
    op.create_index("idx_funded_broker_account_states_profile", TABLE, ["profile_id"])
    op.create_index("idx_funded_broker_account_states_status", TABLE, ["status"])


def downgrade():
    op.drop_index("idx_funded_broker_account_states_status", table_name=TABLE)
    op.drop_index("idx_funded_broker_account_states_profile", table_name=TABLE)
    op.drop_index("idx_funded_broker_account_states_user_status", table_name=TABLE)
    op.drop_table(TABLE)
    op.drop_constraint("uq_broker_accounts_id_user", "broker_accounts", type_="unique")
