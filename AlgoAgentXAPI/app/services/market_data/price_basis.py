"""Historical candle price basis (BID / MID / ASK / UNKNOWN) for backtest datasets.

Verified per provider from the ingestion code (see docs/backtest-costs.md):
  CTRADER     -> BID. History uses ProtoOAGetTrendbarsReq, which has no price-type
                 selector; cTrader trendbars are built from bid prices.
  TRADELOCKER -> UNKNOWN. /trade/history is called without a bar-type parameter, so
                 the basis is the broker's undocumented default.
  MT5         -> not recorded. copy_rates_* bars follow the symbol's chart mode
                 (bid for most FX/CFD symbols, last for exchange symbols); imports
                 store neither the mode nor the per-bar spread.
Legacy/admin imports into market_data carry no provenance, so their basis is the
admin-declared Instrument.historical_price_basis (NULL = UNKNOWN).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PRICE_BASES = ("BID", "MID", "ASK", "UNKNOWN")
PROVIDER_PRICE_BASIS = {"CTRADER": "BID", "CTRADER_API": "BID"}


def provider_price_basis(provider: Any) -> str:
    return PROVIDER_PRICE_BASIS.get(str(provider or "").strip().upper(), "UNKNOWN")


def _basis(value: Any) -> str:
    text_value = str(value or "").strip().upper()
    return text_value if text_value in PRICE_BASES else "UNKNOWN"


def combine_price_bases(counts: dict[str, int]) -> str:
    """One basis for the whole dataset, or UNKNOWN when sources disagree or are unknown."""
    present = {basis for basis, count in counts.items() if count}
    return present.pop() if len(present) == 1 else "UNKNOWN"


async def resolve_dataset_price_basis(
    db: AsyncSession,
    *,
    instrument: Any,
    timeframe: str,
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    """Price basis of the market_data candles a backtest will trade on.

    Candles published from a broker feed take the feed's basis; candles without
    provenance take the instrument's declared basis.
    """
    legacy_basis = _basis(getattr(instrument, "historical_price_basis", None))
    rows = (await db.execute(text(
        """
        SELECT p.feed_id AS feed_id, c.price_basis AS feed_basis, COUNT(*) AS n
        FROM market_data m
        LEFT JOIN market_data_canonical_provenance p
               ON p.instrument_id = m.instrument_id AND p.timeframe = m.timeframe AND p.timestamp = m.timestamp
        LEFT JOIN market_data_sync_configs c ON c.id = p.feed_id
        WHERE m.instrument_id = :instrument_id AND m.timeframe = :timeframe
          AND m.timestamp >= :start AND m.timestamp <= :end
        GROUP BY 1, 2
        """
    ), {"instrument_id": int(instrument.id), "timeframe": timeframe, "start": start, "end": end})).all()
    counts: dict[str, int] = {}
    # Candles per source (LEGACY = no feed provenance, else the feed id) and that source's basis:
    # part of the preview fingerprint, so a re-import or feed relabel makes a preview stale.
    provenance: dict[str, dict[str, Any]] = {}
    for feed_id, feed_basis, n in rows:
        is_legacy = feed_id is None
        basis = legacy_basis if is_legacy else _basis(feed_basis)
        counts[basis] = counts.get(basis, 0) + int(n or 0)
        key = "LEGACY" if is_legacy else str(feed_id)
        entry = provenance.setdefault(key, {"price_basis": basis, "candles": 0})
        entry["candles"] += int(n or 0)
    return {"price_basis": combine_price_bases(counts), "candle_counts_by_basis": counts, "provenance": provenance}
