"""Single source of truth for Market Master availability flags.

* is_active            -> instrument usable at all (incl. automatic broker-history fetching)
* is_tradeable_backtest -> may be selected for new backtests
* is_tradeable_live     -> enforced by live order preview / guardrails (unchanged here)

Deactivating an instrument never deletes or rewrites feed configs, candles or
backtests; it only stops NEW work from being started.
"""
from __future__ import annotations

INSTRUMENT_INACTIVE = "INSTRUMENT_INACTIVE"
INSTRUMENT_INACTIVE_MESSAGE = (
    "INSTRUMENT_INACTIVE: Market Master instrument is inactive; history fetching is paused "
    "until it is reactivated (Auto Fetch preference kept)"
)


def market_data_block_reason(instrument) -> str | None:
    if instrument is None:
        return "INSTRUMENT_MISSING: Market Master instrument no longer exists"
    if not bool(getattr(instrument, "is_active", False)):
        return INSTRUMENT_INACTIVE_MESSAGE
    return None


def backtest_block_reason(instrument) -> str | None:
    if instrument is None:
        return "Instrument not found"
    symbol = getattr(instrument, "symbol", "") or ""
    if not bool(getattr(instrument, "is_active", False)):
        return f"{symbol} is inactive in Market Master and cannot be backtested"
    if not bool(getattr(instrument, "is_tradeable_backtest", False)):
        return f"{symbol} is not enabled for backtesting in Market Master"
    return None
