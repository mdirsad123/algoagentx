"""The firm's own daily-drawdown rule for live funded accounts.

Goat Funded Trader resets its trading day at 5:00 PM New York time. The daily reference is the higher of
balance and equity at that reset and stays fixed until the next one:

    daily_reference = max(balance, equity) at the reset
    daily_floor     = daily_reference x (1 - the profile's daily drawdown %)
    remaining       = current equity - daily_floor

The percentage always comes from the assigned profile. The reset is a New York wall-clock time, so daylight
saving is handled by the time zone. Other providers keep the mode and clock configured in their profile.
Live accounts only: profiles are not changed and backtests do not use this module.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable

from ..funded_backtest.rule_engine import calculate_daily_floor

GFT_PROVIDERS = {"GFT", "GOATFUNDEDTRADER", "GOATFUNDED"}
GFT_RESET_TIMEZONE, GFT_RESET_TIME = "America/New_York", "17:00"
HIGHER_OF_BALANCE_EQUITY = "START_OF_DAY_HIGHER_OF_BALANCE_OR_EQUITY"


def _profile(profile_snapshot: Any) -> dict[str, Any]:
    raw = profile_snapshot.get("profile") if isinstance(profile_snapshot, dict) else None
    return raw if isinstance(raw, dict) else {}


def is_gft(profile_snapshot: Any) -> bool:
    name = str(_profile(profile_snapshot).get("provider_name") or "")
    return "".join(ch for ch in name.upper() if ch.isalnum()) in GFT_PROVIDERS


def daily_clock(profile_snapshot: Any) -> tuple[str, str]:
    """(IANA time zone, HH:MM) at which this account's funded day starts."""
    if is_gft(profile_snapshot):
        return GFT_RESET_TIMEZONE, GFT_RESET_TIME
    rules = _profile(profile_snapshot).get("rules_json")
    rules = rules if isinstance(rules, dict) else {}
    return str(rules.get("rule_timezone") or "UTC"), str(rules.get("daily_reset_time") or "00:00")[:5]


def daily_mode(profile_snapshot: Any, configured: Any) -> str:
    return HIGHER_OF_BALANCE_EQUITY if is_gft(profile_snapshot) else str(configured or "").upper()


def daily_reference(start_balance: Any, start_equity: Any) -> Decimal:
    if start_balance is None or start_equity is None:
        raise ValueError("Balance and equity at the daily reset are both required")
    return max(Decimal(str(start_balance)), Decimal(str(start_equity)))


def live_daily_floor(mode: Any, *, initial_balance: Any, start_balance: Any, start_equity: Any, drawdown_pct: Any) -> Decimal:
    if str(mode or "").upper() == HIGHER_OF_BALANCE_EQUITY:
        return daily_reference(start_balance, start_equity) * (Decimal("1") - Decimal(str(drawdown_pct)))
    return calculate_daily_floor(mode, initial_balance=initial_balance, start_balance=start_balance,
                                 start_equity=start_equity, drawdown_pct=drawdown_pct)


def reset_near(moment: datetime, tz_name: Any, reset: Any, *, max_gap_seconds: int) -> datetime | None:
    """The daily reset within max_gap_seconds of `moment` (just passed or about to come), if any."""
    from .funded_in_progress_state import rule_window
    gap = timedelta(seconds=max_gap_seconds)
    reset_at = rule_window(moment + gap, str(tz_name or "UTC"), str(reset or "00:00"))[1]
    return reset_at if abs(reset_at - moment) <= gap else None


def closest_around_reset(reset_at: datetime, seen: Iterable[list]) -> list[list]:
    """Of [ISO time, equity] readings, the last one before the reset and the first one after it."""
    timed = sorted((datetime.fromisoformat(str(at)), [at, equity]) for at, equity in seen)
    before = [row for at, row in timed if at < reset_at]
    after = [row for at, row in timed if at >= reset_at]
    return before[-1:] + after[:1]


def equity_at_reset(reset_at: datetime, observations: Iterable[tuple[datetime | None, Any]], *, max_gap_seconds: int) -> Decimal | None:
    """Broker equity observed closest to the reset, or None when nothing was observed near enough to it."""
    near = [(abs((at - reset_at).total_seconds()), Decimal(str(equity))) for at, equity in observations
            if at is not None and equity is not None]
    near = [item for item in near if item[0] <= max_gap_seconds]
    return min(near, key=lambda item: item[0])[1] if near else None
