from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_db
from ...utils.api_response import success_response

router = APIRouter()
logger = logging.getLogger(__name__)

# Backtest rows in performance_metrics are written with status "completed" once a run
# finishes; failed/cancelled runs never count as public achievements.
COMPLETED_BACKTEST_STATUSES = "('COMPLETED', 'SUCCESS', 'DONE')"

# Mirrors strategies.READY_BACKTEST_LIFECYCLES for PUBLIC strategies: the library a
# signed-in user can actually backtest.
LIBRARY_STRATEGY_LIFECYCLES = "('PUBLISHED', 'DEPLOYED', 'BACKTEST_READY', 'LIVE_APPROVED', 'PRIVATE_DEPLOYED', 'PRIVATE')"


async def _scalar_or_none(db: AsyncSession, sql: str) -> int | None:
    """Run an aggregate count. Returns None (unavailable) instead of a fake zero on failure."""
    try:
        result = await db.execute(text(sql))
        return int(result.scalar() or 0)
    except Exception as exc:  # pragma: no cover - defensive: optional tables/columns
        logger.warning("landing stats query failed: %s", exc)
        try:
            await db.rollback()
        except Exception:
            pass
        return None


async def _rows_or_empty(db: AsyncSession, sql: str) -> list[dict]:
    try:
        result = await db.execute(text(sql))
        return [dict(row) for row in result.mappings().all()]
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("landing markets query failed: %s", exc)
        try:
            await db.rollback()
        except Exception:
            pass
        return []


@router.get("/landing-stats")
async def get_landing_stats(db: AsyncSession = Depends(get_db)):
    """Public aggregate landing page metrics only.

    Returns counts and the backtest-eligible market catalogue only. It does not expose
    users, broker credentials, strategy code, deployment details, or trade data.
    A value of null means the metric is unavailable and must not be shown as zero.
    """
    total_users = await _scalar_or_none(db, "SELECT COUNT(*) FROM users")
    completed_backtests = await _scalar_or_none(
        db,
        f"SELECT COUNT(*) FROM performance_metrics WHERE UPPER(COALESCE(status, '')) IN {COMPLETED_BACKTEST_STATUSES}",
    )
    library_strategies = await _scalar_or_none(
        db,
        "SELECT COUNT(*) FROM strategies "
        "WHERE UPPER(COALESCE(visibility, '')) = 'PUBLIC' "
        f"AND UPPER(COALESCE(lifecycle_status, '')) IN {LIBRARY_STRATEGY_LIFECYCLES}",
    )

    instruments = await _rows_or_empty(
        db,
        "SELECT symbol, name, asset_class FROM instruments "
        "WHERE is_active IS TRUE AND is_tradeable_backtest IS TRUE "
        "ORDER BY asset_class NULLS LAST, symbol ASC LIMIT 60",
    )
    timeframes = await _rows_or_empty(
        db,
        "SELECT code, label FROM timeframes WHERE is_active IS TRUE "
        "ORDER BY display_order ASC, id ASC",
    )

    data = {
        "total_users": total_users,
        "completed_backtests": completed_backtests,
        "library_strategies": library_strategies,
        "instruments": [
            {
                "symbol": str(row.get("symbol") or ""),
                "name": row.get("name"),
                "asset_class": row.get("asset_class"),
            }
            for row in instruments
            if row.get("symbol")
        ],
        "timeframes": [
            {"code": str(row.get("code") or ""), "label": row.get("label")}
            for row in timeframes
            if row.get("code")
        ],
    }
    return success_response(data)
