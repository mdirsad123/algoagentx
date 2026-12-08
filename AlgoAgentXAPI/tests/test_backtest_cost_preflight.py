"""BT-UI-03: one trading-cost check shared by Standard/Funded preview, the pre-queue gates and Run.

The effective price basis comes from the dataset (feed provenance first, the admin-declared
instrument basis only for candles without provenance), never from the declared value alone.
"""
from datetime import date
from types import SimpleNamespace

import pytest

from app.services import backtest_service as service_module
from app.services.backtest_service import BacktestError, BacktestService
from app.api.v1 import funded_backtests as funded_module

LOTS_SPEC = {"quantity_mode": "LOTS", "tick_size": 0.01, "tick_value_per_lot": 1.0}


def _instrument(**overrides):
    values = dict(
        id=7, symbol="XAUUSD", quantity_mode="LOTS", tick_size=0.01, tick_value_per_lot=1.0,
        default_spread_price=0.25, commission_per_lot_round_turn=7.0, default_slippage_price=0.05,
        historical_price_basis=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _patch_basis(monkeypatch, basis, counts=None):
    calls = []

    async def fake(db, *, instrument, timeframe, start, end):
        calls.append((instrument.id, timeframe, start, end))
        return {"price_basis": basis, "candle_counts_by_basis": counts or {basis: 100}}

    monkeypatch.setattr(service_module, "resolve_dataset_price_basis", fake)
    return calls


async def _check(section, instrument=None, spec=LOTS_SPEC):
    return await BacktestService.check_trading_costs(
        None, section, instrument or _instrument(), spec,
        timeframe="15m", start_date=date(2026, 1, 1), end_date=date(2026, 2, 1),
    )


@pytest.mark.asyncio
async def test_no_costs_section_is_valid_and_untouched(monkeypatch):
    calls = _patch_basis(monkeypatch, "UNKNOWN")
    assert await _check(None) == {"valid": True, "errors": [], "resolved": None}
    disabled = await _check({"enabled": False})
    assert disabled["valid"] and disabled["resolved"]["enabled"] is False
    assert calls == []  # no dataset query when costs are off


@pytest.mark.asyncio
async def test_effective_basis_comes_from_dataset_not_declared_value(monkeypatch):
    # Declared basis is missing, but the candles come from a BID feed: costs are allowed.
    calls = _patch_basis(monkeypatch, "BID")
    result = await _check({"enabled": True}, _instrument(historical_price_basis=None))
    assert result["valid"] is True
    assert result["resolved"]["price_basis"] == "BID"
    assert result["resolved"]["spread_price"] == 0.25
    assert result["resolved"]["sources"]["spread_price"] == "INSTRUMENT_DEFAULT"
    assert calls and calls[0][1] == "15m"


@pytest.mark.asyncio
async def test_unknown_basis_with_nonzero_costs_is_rejected(monkeypatch):
    # Declared BID never overrides a dataset that resolves to UNKNOWN.
    _patch_basis(monkeypatch, "UNKNOWN")
    result = await _check({"enabled": True}, _instrument(historical_price_basis="BID"))
    assert result["valid"] is False
    assert result["errors"][0].startswith("Trading costs cannot be applied:")
    assert result["resolved"]["price_basis"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_mixed_basis_is_rejected(monkeypatch):
    _patch_basis(monkeypatch, "UNKNOWN", {"BID": 10, "UNKNOWN": 5})
    result = await _check({"enabled": True, "spread_price": 0.3})
    assert result["valid"] is False


@pytest.mark.asyncio
async def test_zero_costs_allowed_on_unknown_basis(monkeypatch):
    _patch_basis(monkeypatch, "UNKNOWN")
    result = await _check({"enabled": True, "spread_price": 0, "commission_per_lot_round_turn": 0, "slippage_price": 0})
    assert result["valid"] is True


@pytest.mark.asyncio
async def test_invalid_values_and_non_lot_instruments_rejected(monkeypatch):
    _patch_basis(monkeypatch, "BID")
    negative = await _check({"enabled": True, "spread_price": -1})
    assert negative["valid"] is False and "must not be negative" in negative["errors"][0]
    shares = await _check({"enabled": True}, spec={"quantity_mode": "SHARES", "tick_size": 0.05, "tick_value_per_lot": 1})
    assert shares["valid"] is False and "LOTS" in shares["errors"][0]


@pytest.mark.asyncio
async def test_run_resolution_raises_the_same_message_as_preview(monkeypatch):
    _patch_basis(monkeypatch, "UNKNOWN")
    preview = await _check({"enabled": True})
    with pytest.raises(BacktestError) as exc:
        await BacktestService._resolve_costs(
            None, {"enabled": True}, _instrument(), LOTS_SPEC,
            timeframe="15m", start_date=date(2026, 1, 1), end_date=date(2026, 2, 1),
        )
    assert str(exc.value) == preview["errors"][0]


@pytest.mark.asyncio
async def test_run_resolution_returns_resolved_settings(monkeypatch):
    _patch_basis(monkeypatch, "BID")
    resolved = await BacktestService._resolve_costs(
        None, {"enabled": True, "slippage_price": 0.02}, _instrument(), LOTS_SPEC,
        timeframe="15m", start_date=date(2026, 1, 1), end_date=date(2026, 2, 1),
    )
    assert resolved["price_basis"] == "BID" and resolved["slippage_price"] == 0.02
    assert resolved["candle_counts_by_basis"] == {"BID": 100}


@pytest.mark.asyncio
async def test_preview_summary_shape(monkeypatch):
    _patch_basis(monkeypatch, "UNKNOWN")
    summary = BacktestService.trading_costs_preview(await _check({"enabled": True}))
    assert summary["enabled"] is True and summary["valid"] is False
    assert summary["price_basis"] == "UNKNOWN" and summary["errors"]
    assert summary["model_version"] == "FOREX_CFD_BID_V1"
    assert BacktestService.trading_costs_preview({"valid": True, "errors": [], "resolved": None})["enabled"] is False


@pytest.mark.asyncio
async def test_funded_check_uses_the_same_resolution(monkeypatch):
    _patch_basis(monkeypatch, "UNKNOWN")
    payload = SimpleNamespace(runtime_config={"costs": {"enabled": True}}, timeframe="15m",
                              start_date=date(2026, 1, 1), end_date=date(2026, 2, 1))
    result = await funded_module._check_funded_trading_costs(None, payload, _instrument(), LOTS_SPEC)
    assert result["valid"] is False
    assert await funded_module._check_funded_trading_costs(None, SimpleNamespace(runtime_config={}), _instrument()) is None


@pytest.mark.asyncio
async def test_preview_without_costs_reports_verified_dataset_basis_only(monkeypatch):
    calls = _patch_basis(monkeypatch, "MID", {"MID": 40, "BID": 0})
    info = await BacktestService.dataset_price_basis_preview(
        None, _instrument(historical_price_basis="BID"),
        timeframe="15m", start_date=date(2026, 1, 1), end_date=date(2026, 2, 1),
    )
    # Dataset provenance (MID) wins over the declared BID; costs stay off and nothing is resolved.
    assert info["price_basis"] == "MID" and info["enabled"] is False and info["valid"] is True
    assert info["spread_price"] is None and info["errors"] == []
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_preview_without_costs_skips_non_lot_instruments(monkeypatch):
    calls = _patch_basis(monkeypatch, "BID")
    info = await BacktestService.dataset_price_basis_preview(
        None, _instrument(quantity_mode="SHARES"),
        timeframe="15m", start_date=date(2026, 1, 1), end_date=date(2026, 2, 1),
    )
    assert info is None and calls == []
