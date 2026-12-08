"""Add the BASIC subscription tier (monthly + yearly) as configurable plan rows.

Data-only and non-destructive:
* Inserts BASIC/MONTHLY ($7.99, 50 credits) and BASIC/YEARLY ($79.90 = 10 x monthly, 600 credits)
  only when no BASIC row exists for that billing period. Existing plans, prices, subscriptions,
  payments and invoices are never read-modified-written.
* Entitlements stored here are the launch defaults; Admin Pricing Master edits them afterwards.
  Keys not stored fall back to app/services/subscriptions/entitlements.py defaults.

Downgrade removes only BASIC rows created by this migration and only if no subscription or
payment references them (otherwise the rows are deactivated instead, preserving history).

Run manually against development/test first. Never run automatically against production.
"""
from __future__ import annotations

import json
import uuid

import sqlalchemy as sa
from alembic import op

revision = "20261212_basic_plan_tier"
down_revision = "20261210_auth_session_hardening"
branch_labels = None
depends_on = None

MARKER = "migration:20261212_basic_plan_tier"

BASIC_FEATURES = {
    "summary": "Brokers, Alerts and professional strategy requests",
    "daily_backtests": 10,
    "backtests_per_day": 10,
    "daily_ai_screener_runs": 5,
    "ai_runs_per_day": 5,
    "max_date_range_days": 90,
    "max_custom_strategies": 10,
    "monthly_strategy_requests": 2,
    "strategy_requests_access": True,
    "brokers_access": True,
    "alerts_access": True,
    "live_trading_access": False,
    "max_broker_connections": 1,
    "max_active_alerts": 5,
    "max_concurrent_backtests": 1,
    "report_level": "standard",
    "support_level": "standard",
    "export_results": False,
    "seeded_by": MARKER,
}

ROWS = (
    # (billing_period, price_usd, price_inr (legacy Razorpay path, USD x 83), included_credits)
    ("MONTHLY", "7.99", 663, 50),
    ("YEARLY", "79.90", 6632, 600),
)


def upgrade() -> None:
    bind = op.get_bind()
    for period, price_usd, price_inr, credits in ROWS:
        exists = bind.execute(
            sa.text("SELECT 1 FROM plans WHERE UPPER(code) = 'BASIC' AND UPPER(billing_period) = :period LIMIT 1"),
            {"period": period},
        ).scalar()
        if exists:
            continue
        bind.execute(
            sa.text(
                """
                INSERT INTO plans (id, code, billing_period, price_inr, price_usd, included_credits, features, is_active, created_at)
                VALUES (:id, 'BASIC', :period, :price_inr, CAST(:price_usd AS NUMERIC), :credits, CAST(:features AS JSON), TRUE, NOW())
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "period": period,
                "price_inr": price_inr,
                "price_usd": price_usd,
                "credits": credits,
                "features": json.dumps(BASIC_FEATURES),
            },
        )


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id FROM plans WHERE UPPER(code) = 'BASIC' AND CAST(features AS TEXT) LIKE :marker"),
        {"marker": f"%{MARKER}%"},
    ).scalars().all()
    for plan_id in rows:
        referenced = bind.execute(
            sa.text(
                """
                SELECT EXISTS (SELECT 1 FROM user_subscriptions WHERE plan_id = :id)
                    OR EXISTS (SELECT 1 FROM payments WHERE plan_id = :id)
                """
            ),
            {"id": plan_id},
        ).scalar()
        if referenced:
            bind.execute(sa.text("UPDATE plans SET is_active = FALSE WHERE id = :id"), {"id": plan_id})
        else:
            bind.execute(sa.text("DELETE FROM plans WHERE id = :id"), {"id": plan_id})
