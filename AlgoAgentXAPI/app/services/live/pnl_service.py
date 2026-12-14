from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import BrokerAccount, LiveEquityPoint, LivePosition, LiveTradeLog, StrategyDeployment
from .capital_service import get_effective_trading_capital


def to_decimal(value: object, default: str = "0") -> Decimal:
    try:
        if value is None or value == "":
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def calculate_position_pnl(side: str, entry_price: object, exit_price: object, qty: object) -> Decimal:
    entry = to_decimal(entry_price)
    exit_value = to_decimal(exit_price)
    size = to_decimal(qty)
    if str(side).upper() == "SHORT":
        return ((entry - exit_value) * size).quantize(Decimal("0.0001"))
    return ((exit_value - entry) * size).quantize(Decimal("0.0001"))


async def totals_for_deployment(db: AsyncSession, deployment_id) -> tuple[Decimal, Decimal]:
    realized_result = await db.execute(
        select(func.coalesce(func.sum(LivePosition.realized_pnl), 0)).where(LivePosition.deployment_id == deployment_id)
    )
    unrealized_result = await db.execute(
        select(func.coalesce(func.sum(LivePosition.unrealized_pnl), 0)).where(
            LivePosition.deployment_id == deployment_id,
            LivePosition.status == "OPEN",
        )
    )
    return to_decimal(realized_result.scalar()), to_decimal(unrealized_result.scalar())


async def create_equity_point(db: AsyncSession, deployment: StrategyDeployment, event: str = "EQUITY_UPDATED") -> LiveEquityPoint | None:
    if getattr(deployment, "_funded_follower_id", None):
        return None  # the equity history is the primary account's; a follower's equity is on its account state
    realized, unrealized = await totals_for_deployment(db, deployment.id)
    broker_account = None
    if getattr(deployment, "broker_account_id", None):
        broker_account = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    capital_snapshot = get_effective_trading_capital(deployment, broker_account)
    capital = capital_snapshot.effective_capital
    equity = (capital + realized + unrealized).quantize(Decimal("0.0001"))
    point = LiveEquityPoint(
        deployment_id=deployment.id,
        user_id=deployment.user_id,
        timestamp=datetime.now(timezone.utc),
        equity=equity,
        balance=(capital + realized).quantize(Decimal("0.0001")),
        unrealized_pnl=unrealized.quantize(Decimal("0.0001")),
        realized_pnl=realized.quantize(Decimal("0.0001")),
    )
    db.add(point)
    db.add(LiveTradeLog(
        deployment_id=deployment.id,
        user_id=deployment.user_id,
        event_type=event,
        level="INFO",
        message=f"Equity updated to {equity}",
        metadata_json={"equity": str(equity), "realized_pnl": str(realized), "unrealized_pnl": str(unrealized), "effective_capital": str(capital), "effective_capital_source": capital_snapshot.effective_capital_source},
    ))
    return point


def trading_day_start(broker_account: BrokerAccount | None, now: datetime | None = None) -> tuple[datetime, str]:
    """Start of the account's current trading day as a UTC instant, plus its label.

    Precedence: an explicit per-account metadata_json['trading_day_timezone']
    (IANA), then settings.live_trading_day_timezone (default UTC). Brokers that
    report their own "today" figures (TradeLocker todayNet) are used directly
    by callers instead of this local boundary.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    from ...core.config import settings

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    meta = getattr(broker_account, "metadata_json", None) or {}
    name = meta.get("trading_day_timezone") if isinstance(meta, dict) else None
    source = "ACCOUNT_SETTING" if name else "PLATFORM_DEFAULT"
    name = str(name or getattr(settings, "live_trading_day_timezone", "UTC") or "UTC")
    if source == "PLATFORM_DEFAULT" and name.upper() in {"UTC", "ETC/UTC", "Z"}:
        # Broker server timezone is unknown for this account: say so explicitly.
        name, source = "UTC", "UTC_FALLBACK_BROKER_TIMEZONE_UNKNOWN"
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        zone, name, source = timezone.utc, "UTC", "INVALID_TIMEZONE_FALLBACK_UTC"
    local = now.astimezone(zone)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), f"{name}:{source}"
