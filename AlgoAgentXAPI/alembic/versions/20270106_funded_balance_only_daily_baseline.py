"""Allow absent reset-equity baseline for balance-only funded daily limits.

A reset-time equity value cannot be reconstructed when positions span a reset.
START_OF_DAY_BALANCE rules do not use that value, so preserve it as NULL instead
of fabricating equity from balance. All equity-based daily modes retain the
original non-NULL requirement.
"""
from alembic import op

revision = "20270106_funded_balance_only_daily_baseline"
down_revision = "20270105_funded_profile_versions"
branch_labels = None
depends_on = None


OLD_CONSTRAINT = (
    "(daily_rule_date IS NULL AND daily_baseline_balance IS NULL AND daily_baseline_equity IS NULL "
    "AND daily_baseline_at IS NULL) OR (daily_rule_date IS NOT NULL AND daily_baseline_balance IS NOT NULL "
    "AND daily_baseline_equity IS NOT NULL AND daily_baseline_at IS NOT NULL)"
)
NEW_CONSTRAINT = (
    "(daily_rule_date IS NULL AND daily_baseline_balance IS NULL AND daily_baseline_equity IS NULL "
    "AND daily_baseline_at IS NULL) OR (daily_rule_date IS NOT NULL AND daily_baseline_balance IS NOT NULL "
    "AND daily_baseline_at IS NOT NULL AND (daily_baseline_equity IS NOT NULL OR "
    "upper(coalesce(phase_rules_snapshot->>'daily_drawdown_mode', '')) = 'START_OF_DAY_BALANCE'))"
)


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("ck_funded_account_state_daily_baseline", "funded_broker_account_states", type_="check")
    op.create_check_constraint(
        "ck_funded_account_state_daily_baseline", "funded_broker_account_states", NEW_CONSTRAINT
    )


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("ck_funded_account_state_daily_baseline", "funded_broker_account_states", type_="check")
    op.create_check_constraint(
        "ck_funded_account_state_daily_baseline", "funded_broker_account_states", OLD_CONSTRAINT
    )
