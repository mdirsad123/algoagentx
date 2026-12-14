"""Allow every live order status the execution engine writes.

live_orders_status_check only accepted PENDING/PLACED/FILLED/REJECTED/CANCELLED/ERROR. The engine also
stores SKIPPED (an order that provably never left the platform and may be retried) and the working/final
statuses reported by brokers. Saving SKIPPED raised a CheckViolation, rolled the execution back and left a
PENDING order plus a held funded reservation that blocked every later signal on that account.

Only the accepted set grows: no row is changed and the previous code keeps working with this constraint.
"""
from alembic import op

revision = "20270108_live_order_status_values"
down_revision = "20270107_funded_copy_follower_accounts"
branch_labels = None
depends_on = None

OLD = ("PENDING", "PLACED", "FILLED", "REJECTED", "CANCELLED", "ERROR")
NEW = OLD + ("SKIPPED", "SUBMITTED", "ACCEPTED", "PENDING_DEMO", "PARTIALLY_FILLED", "RECONCILED", "OPEN", "CLOSED",
             "EXPIRED", "FAILED", "CANCELED", "PARTIAL")


def _replace(values) -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE live_orders DROP CONSTRAINT IF EXISTS live_orders_status_check")
    op.execute("ALTER TABLE live_orders ADD CONSTRAINT live_orders_status_check CHECK (status IN ("
               + ", ".join(f"'{v}'" for v in values) + "))")


def upgrade():
    _replace(NEW)


def downgrade():
    # Statuses unknown to the previous constraint never reached the broker or are final: keep the rows.
    op.execute("UPDATE live_orders SET status = 'ERROR' WHERE status IN ('SKIPPED', 'EXPIRED', 'FAILED')")
    op.execute("UPDATE live_orders SET status = 'CANCELLED' WHERE status = 'CANCELED'")
    op.execute("UPDATE live_orders SET status = 'FILLED' WHERE status IN ('RECONCILED', 'CLOSED', 'OPEN', 'PARTIALLY_FILLED', 'PARTIAL')")
    op.execute("UPDATE live_orders SET status = 'PLACED' WHERE status IN ('SUBMITTED', 'ACCEPTED', 'PENDING_DEMO')")
    _replace(OLD)
