"""Funded copy followers become account configurations of the one primary deployment.

Before: a follower was a separate StrategyDeployment (funded_copy_followers.target_deployment_id).
After:  a follower is (source deployment, broker account) plus its own funded profile/phase/risk.

* follower configuration columns are added and backfilled from the legacy follower deployments;
* a follower stays enabled only if its legacy deployment was RUNNING with Auto Trade on, so the upgrade
  never lets an account trade that could not trade before (add it again in Settings to enable it);
* target_deployment_id stays only as an optional reference to a legacy follower deployment and is
  ON DELETE SET NULL, so removing that old deployment never removes the follower or its history;
* dispatch idempotency is (source deployment, signal, follower broker account).

No deployment, order, position or account-state row is changed or deleted.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20270107_funded_copy_follower_accounts"
down_revision = "20270106_funded_balance_only_daily_baseline"
branch_labels = None
depends_on = None

F, D = "funded_copy_followers", "funded_copy_dispatches"


def _target_fk(table: str, ondelete: str) -> None:
    name = f"{table}_target_deployment_id_fkey"   # PostgreSQL's default name, as created by 20270104
    op.drop_constraint(name, table, type_="foreignkey")
    op.create_foreign_key(name, table, "strategy_deployments", ["target_deployment_id"], ["id"], ondelete=ondelete)


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    uuid, jsonb = postgresql.UUID(as_uuid=True), postgresql.JSONB()

    # ---- follower configuration
    op.add_column(F, sa.Column("broker_account_id", uuid, nullable=True))
    op.add_column(F, sa.Column("funded_profile_id", uuid, nullable=True))
    op.add_column(F, sa.Column("funded_phase_number", sa.Integer(), nullable=True))
    op.add_column(F, sa.Column("funded_profile_snapshot", jsonb, nullable=True))
    op.add_column(F, sa.Column("funded_risk_plan_snapshot", jsonb, nullable=True))
    op.add_column(F, sa.Column("funded_risk_mode", sa.String(20), nullable=False, server_default="DYNAMIC"))
    op.add_column(F, sa.Column("funded_fixed_risk_pct", sa.Numeric(18, 10), nullable=True))
    op.add_column(F, sa.Column("funded_safety_buffer_pct", sa.Numeric(18, 10), nullable=False, server_default="0.05"))
    op.add_column(F, sa.Column("funded_configured_max_risk_pct", sa.Numeric(18, 10), nullable=True))
    op.add_column(F, sa.Column("funded_initialization_json", jsonb, nullable=True))

    op.execute(f"""
        UPDATE {F} f SET
            broker_account_id = t.broker_account_id, funded_profile_id = t.funded_profile_id,
            funded_phase_number = t.funded_phase_number, funded_profile_snapshot = t.funded_profile_snapshot,
            funded_risk_plan_snapshot = t.funded_risk_plan_snapshot,
            funded_risk_mode = COALESCE(upper(t.funded_risk_mode), 'DYNAMIC'),
            funded_fixed_risk_pct = CASE WHEN upper(t.funded_risk_mode) = 'FIXED' THEN t.funded_fixed_risk_pct END,
            funded_safety_buffer_pct = COALESCE(t.funded_safety_buffer_pct, 0.05),
            funded_configured_max_risk_pct = t.funded_configured_max_risk_pct,
            funded_initialization_json = t.funded_initialization_json,
            enabled = f.enabled AND t.status = 'RUNNING' AND COALESCE(t.auto_trade_enabled, FALSE)
        FROM strategy_deployments t WHERE t.id = f.target_deployment_id
    """)
    # A legacy mapping whose deployment has no account/profile could never trade; it is only a link.
    op.execute(f"DELETE FROM {F} WHERE broker_account_id IS NULL OR funded_profile_id IS NULL")
    op.execute(f"""
        DELETE FROM {F} f USING {F} k
        WHERE f.source_deployment_id = k.source_deployment_id AND f.broker_account_id = k.broker_account_id
          AND (f.created_at, f.id) > (k.created_at, k.id)
    """)
    op.alter_column(F, "broker_account_id", nullable=False)
    op.alter_column(F, "funded_profile_id", nullable=False)
    op.create_foreign_key("fk_funded_copy_followers_account", F, "broker_accounts", ["broker_account_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("fk_funded_copy_followers_profile", F, "funded_account_profiles", ["funded_profile_id"], ["id"], ondelete="RESTRICT")
    op.create_unique_constraint("uq_funded_copy_followers_source_account", F, ["source_deployment_id", "broker_account_id"])
    op.create_index("idx_funded_copy_followers_account", F, ["broker_account_id", "enabled"])
    op.create_check_constraint("ck_funded_copy_followers_risk_mode", F, "funded_risk_mode IN ('DYNAMIC', 'FIXED')")
    op.alter_column(F, "target_deployment_id", nullable=True)
    _target_fk(F, "SET NULL")

    # ---- dispatch idempotency per follower broker account
    op.execute(f"""
        UPDATE {D} d SET target_broker_account_id = t.broker_account_id
        FROM strategy_deployments t WHERE t.id = d.target_deployment_id AND d.target_broker_account_id IS NULL
    """)
    # History only: an (unexpected) second legacy row for the same signal+account keeps its record
    # without claiming the idempotency key.
    op.execute(f"""
        UPDATE {D} d SET target_broker_account_id = NULL
        FROM {D} k WHERE d.source_deployment_id = k.source_deployment_id AND d.signal_id = k.signal_id
          AND d.target_broker_account_id = k.target_broker_account_id AND (d.created_at, d.id) > (k.created_at, k.id)
    """)
    op.create_unique_constraint("uq_funded_copy_dispatches_source_signal_account", D,
                                ["source_deployment_id", "signal_id", "target_broker_account_id"])
    op.alter_column(D, "target_deployment_id", nullable=True)
    _target_fk(D, "SET NULL")


def downgrade():
    """Followers/dispatches created after the upgrade have no follower deployment and cannot be
    represented in the old schema; only those rows are removed. Orders and positions are untouched."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"DELETE FROM {D} WHERE target_deployment_id IS NULL")
    op.execute(f"DELETE FROM {F} WHERE target_deployment_id IS NULL")
    _target_fk(D, "CASCADE")
    op.alter_column(D, "target_deployment_id", nullable=False)
    op.drop_constraint("uq_funded_copy_dispatches_source_signal_account", D, type_="unique")

    _target_fk(F, "CASCADE")
    op.alter_column(F, "target_deployment_id", nullable=False)
    op.drop_constraint("ck_funded_copy_followers_risk_mode", F, type_="check")
    op.drop_index("idx_funded_copy_followers_account", table_name=F)
    op.drop_constraint("uq_funded_copy_followers_source_account", F, type_="unique")
    for column in ("funded_initialization_json", "funded_configured_max_risk_pct", "funded_safety_buffer_pct",
                   "funded_fixed_risk_pct", "funded_risk_mode", "funded_risk_plan_snapshot", "funded_profile_snapshot",
                   "funded_phase_number", "funded_profile_id", "broker_account_id"):
        op.drop_column(F, column)
