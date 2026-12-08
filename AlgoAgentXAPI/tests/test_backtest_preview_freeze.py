"""BT-QA-02: trading-cost configuration is frozen between Preview and Run.

Preview returns a backend-computed fingerprint of the resolved cost settings, their sources,
the effective price basis, the instrument defaults/declared basis and the dataset's per-feed
provenance. Run (Standard and Funded) and the workers re-resolve on the backend and reject a
mismatch with 409 PREVIEW_STALE before anything is queued or charged.
"""
import asyncio
import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import backtests as backtests_api
from app.api.v1 import funded_backtests as funded_api
from app.schemas.funded_backtests import FundedRunRequest
from app.services import backtest_service as service_module
from app.services.backtest_service import BacktestError, BacktestService
from app.services.trading.cost_settings import PREVIEW_FINGERPRINT_KEY, normalize_costs_section

LOTS_SPEC = {"quantity_mode": "LOTS", "tick_size": 0.01, "tick_value_per_lot": 1.0}
SCOPE = dict(timeframe="15m", start_date=date(2026, 1, 1), end_date=date(2026, 2, 1))
FEED = "11111111-1111-1111-1111-111111111111"


def run(coro):
    return asyncio.run(coro)


def _instrument(**overrides):
    values = dict(
        id=7, symbol="XAUUSD", quantity_mode="LOTS", tick_size=0.01, tick_value_per_lot=1.0,
        default_spread_price=0.25, commission_per_lot_round_turn=7.0, default_slippage_price=0.05,
        historical_price_basis=None, is_active=True, is_tradeable_backtest=True,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class Dataset:
    """Fake dataset resolver whose basis and provenance a test can change between Preview and Run."""

    def __init__(self, monkeypatch, *, provenance=None):
        self.provenance = provenance or {FEED: {"price_basis": "BID", "candles": 100}}
        monkeypatch.setattr(service_module, "resolve_dataset_price_basis", self)

    async def __call__(self, db, *, instrument, timeframe, start, end):
        counts = {}
        for source in self.provenance.values():
            counts[source["price_basis"]] = counts.get(source["price_basis"], 0) + source["candles"]
        bases = {basis for basis, n in counts.items() if n}
        return {
            "price_basis": bases.pop() if len(bases) == 1 else "UNKNOWN",
            "candle_counts_by_basis": counts,
            "provenance": {key: dict(value) for key, value in self.provenance.items()},
        }


async def _check(section, instrument):
    return await BacktestService.check_trading_costs(None, section, instrument, LOTS_SPEC, **SCOPE)


async def _preview(instrument, section=None):
    check = await _check(dict(section or {"enabled": True}), instrument)
    summary = BacktestService.trading_costs_preview(check)
    assert summary["valid"] and summary["fingerprint"]
    return summary


def _run_section(preview, section=None):
    return {**(section or {"enabled": True}), PREVIEW_FINGERPRINT_KEY: preview["fingerprint"]}


# --------------------------------------------------------------------------- shared check


def test_unchanged_preview_runs_with_exact_preview_settings(monkeypatch):
    Dataset(monkeypatch)
    inst = _instrument()
    preview = run(_preview(inst))
    result = run(_check(_run_section(preview), inst))
    assert result["valid"] and not result.get("stale")
    resolved = result["resolved"]
    assert resolved["fingerprint"] == preview["fingerprint"]
    for key in ("price_basis", "spread_price", "commission_per_lot_round_turn", "slippage_price", "slippage_on", "model_version", "sources"):
        assert resolved[key] == preview[key], key
    # The worker path executes the same resolution and returns those settings.
    executed = run(BacktestService._resolve_costs(None, _run_section(preview), inst, LOTS_SPEC, **SCOPE))
    assert executed["spread_price"] == 0.25 and executed["fingerprint"] == preview["fingerprint"]


@pytest.mark.parametrize("field,value", [
    ("default_spread_price", 0.30),
    ("commission_per_lot_round_turn", 6.0),
    ("default_slippage_price", 0.10),
])
def test_instrument_default_changed_after_preview_is_stale(monkeypatch, field, value):
    Dataset(monkeypatch)
    preview = run(_preview(_instrument()))
    result = run(_check(_run_section(preview), _instrument(**{field: value})))
    assert result["stale"] and not result["valid"] and "PREVIEW_STALE" in result["errors"][0]
    with pytest.raises(BacktestError, match="PREVIEW_STALE"):
        run(BacktestService._resolve_costs(None, _run_section(preview), _instrument(**{field: value}), LOTS_SPEC, **SCOPE))


def test_overridden_default_change_does_not_stale_but_used_default_does(monkeypatch):
    Dataset(monkeypatch)
    overrides = {"enabled": True, "spread_price": 0.2, "commission_per_lot_round_turn": 5, "slippage_price": 0.01}
    preview = run(_preview(_instrument(), overrides))
    # All three values are the user's, so a Market Master default change cannot alter the run.
    assert run(_check(_run_section(preview, overrides), _instrument(default_spread_price=9.0)))["valid"]
    # Spread falls back to the instrument default: changing that default makes the preview stale.
    partial = {"enabled": True, "commission_per_lot_round_turn": 5}
    preview = run(_preview(_instrument(), partial))
    assert run(_check(_run_section(preview, partial), _instrument(default_spread_price=9.0)))["stale"]


def test_historical_price_basis_changed_after_preview_is_stale(monkeypatch):
    # Legacy candles take the declared basis: declared BID at preview, then an admin changes it.
    dataset = Dataset(monkeypatch, provenance={"LEGACY": {"price_basis": "BID", "candles": 100}})
    preview = run(_preview(_instrument(historical_price_basis="BID")))
    dataset.provenance = {"LEGACY": {"price_basis": "MID", "candles": 100}}
    result = run(_check(_run_section(preview), _instrument(historical_price_basis="MID")))
    assert result["stale"] and "PREVIEW_STALE" in result["errors"][0]


def test_dataset_provenance_changed_after_preview_is_stale(monkeypatch):
    # Same basis and candle count, but the candles now come from a different feed.
    dataset = Dataset(monkeypatch)
    inst = _instrument()
    preview = run(_preview(inst))
    dataset.provenance = {"22222222-2222-2222-2222-222222222222": {"price_basis": "BID", "candles": 100}}
    assert run(_check(_run_section(preview), inst))["stale"]
    # More candles imported into the range is also a different dataset.
    dataset.provenance = {FEED: {"price_basis": "BID", "candles": 101}}
    assert run(_check(_run_section(preview), inst))["stale"]


def test_fingerprint_survives_runtime_normalisation_and_is_never_a_cost_input(monkeypatch):
    normalized = normalize_costs_section({"enabled": True, PREVIEW_FINGERPRINT_KEY: "abc", "spread_price": "0.3"})
    assert normalized[PREVIEW_FINGERPRINT_KEY] == "abc" and normalized["spread_price"] == 0.3
    Dataset(monkeypatch)
    # A forged fingerprint can only be rejected; it never changes the settings.
    result = run(_check({"enabled": True, PREVIEW_FINGERPRINT_KEY: "forged"}, _instrument()))
    assert result["stale"] and result["resolved"]["spread_price"] == 0.25


def test_preview_gate_statuses(monkeypatch):
    Dataset(monkeypatch)
    inst = _instrument()
    preview = run(_preview(inst))
    ok = run(_check(_run_section(preview), inst))
    assert BacktestService.preview_gate_error(_run_section(preview), ok) is None
    missing = run(_check({"enabled": True}, inst))
    assert BacktestService.preview_gate_error({"enabled": True}, missing)[0] == 409
    stale = run(_check({"enabled": True, PREVIEW_FINGERPRINT_KEY: "x"}, inst))
    status, detail = BacktestService.preview_gate_error({"enabled": True, PREVIEW_FINGERPRINT_KEY: "x"}, stale)
    assert status == 409 and detail["code"] == "PREVIEW_STALE"
    invalid = run(_check({"enabled": True, "spread_price": -1}, inst))
    assert BacktestService.preview_gate_error({"enabled": True, "spread_price": -1}, invalid)[0] == 422
    # Costs off: nothing to freeze, no fingerprint required.
    off = run(_check({"enabled": False}, inst))
    assert BacktestService.preview_gate_error({"enabled": False}, off) is None
    assert BacktestService.preview_gate_error(None, None) is None


# --------------------------------------------------------------------------- Standard Run


class Stop(Exception):
    pass


def _standard_run(monkeypatch, inst, costs):
    strategy = SimpleNamespace(id="s1")
    charged, queued = [], []

    class DB:
        async def get(self, model, key):
            return strategy if key == "s1" else inst

    async def allow(*a, **k):
        return {}

    async def capacity(*a, **k):
        charged.append("capacity-check")  # first billing step after the cost gate
        raise Stop()

    monkeypatch.setattr(backtests_api, "assert_strategy_backtest_access", allow)
    monkeypatch.setattr(backtests_api, "enforce_backtest_plan_limits", allow)
    monkeypatch.setattr(backtests_api.CreditManagementService, "get_credit_capacity", capacity)
    payload = SimpleNamespace(strategy_id="s1", instrument_id=7, strategy_version=None, timeframe="15m",
                              start_date=SCOPE["start_date"], end_date=SCOPE["end_date"],
                              runtime_config={"costs": costs})
    with pytest.raises((HTTPException, Stop)) as exc:
        run(backtests_api.run_backtest(payload, None, db=DB(), current_user={"user_id": "u"}, entitlements={}))
    return exc.value, charged, queued


def test_standard_stale_preview_is_409_before_billing_or_queue(monkeypatch):
    Dataset(monkeypatch)
    preview = run(_preview(_instrument()))
    err, charged, queued = _standard_run(monkeypatch, _instrument(default_spread_price=0.4), _run_section(preview))
    assert isinstance(err, HTTPException) and err.status_code == 409 and err.detail["code"] == "PREVIEW_STALE"
    assert charged == [] and queued == []


def test_standard_missing_preview_is_409(monkeypatch):
    Dataset(monkeypatch)
    err, charged, _ = _standard_run(monkeypatch, _instrument(), {"enabled": True})
    assert isinstance(err, HTTPException) and err.status_code == 409 and charged == []


def test_standard_current_preview_passes_the_gate(monkeypatch):
    Dataset(monkeypatch)
    preview = run(_preview(_instrument()))
    err, charged, _ = _standard_run(monkeypatch, _instrument(), _run_section(preview))
    assert isinstance(err, Stop) and charged == ["capacity-check"]


# --------------------------------------------------------------------------- Funded Run + worker


def _funded_payload(costs):
    return FundedRunRequest(profile_id=uuid.uuid4(), strategy_id="s1", instrument_id=7, timeframe="15m",
                            start_date=SCOPE["start_date"], end_date=SCOPE["end_date"], runtime_config={"costs": costs},
                            risk_mode="FIXED", fixed_risk_pct="0.01")


def test_funded_stale_preview_is_409_before_limits_run_row_or_queue(monkeypatch):
    Dataset(monkeypatch)
    preview = run(_preview(_instrument()))
    inst = _instrument(commission_per_lot_round_turn=9.0)

    async def refs(db, payload, user):
        return SimpleNamespace(), SimpleNamespace(id="s1"), inst

    async def limits(*a, **k):
        pytest.fail("plan limits / run row reached with a stale preview")

    monkeypatch.setattr(funded_api, "_validate_run_references", refs)
    monkeypatch.setattr(funded_api, "enforce_funded_limits", limits)
    with pytest.raises(HTTPException) as exc:
        run(funded_api.run_funded_backtest(_funded_payload(_run_section(preview)), None, current_user={"user_id": "u"}, db=None))
    assert exc.value.status_code == 409 and exc.value.detail["code"] == "PREVIEW_STALE"


def test_funded_worker_rejects_stale_preview_before_consuming_credits(monkeypatch):
    Dataset(monkeypatch)
    preview = run(_preview(_instrument()))
    inst = _instrument(default_slippage_price=0.2)  # changed while queued
    row = SimpleNamespace(id=uuid.uuid4(), status="QUEUED", failure_reason=None, summary_json=None)

    class DB:
        committed = 0

        async def get(self, model, key):
            return row

        async def commit(self):
            DB.committed += 1

    async def refs(db, payload, user):
        return SimpleNamespace(), SimpleNamespace(id="s1", name="S"), inst

    async def quote(*a, **k):
        return {}, None

    async def consume(*a, **k):
        pytest.fail("credits consumed for a stale preview")

    monkeypatch.setattr(funded_api, "_validate_run_references", refs)
    monkeypatch.setattr(funded_api, "build_funded_credit_quote", quote)
    monkeypatch.setattr(funded_api.CreditManagementService, "consume_credits_for_backtest", consume)
    with pytest.raises(HTTPException) as exc:
        run(funded_api._execute_funded_backtest_run(DB(), row.id, _funded_payload(_run_section(preview)), "u"))
    assert exc.value.status_code == 409 and exc.value.detail["code"] == "PREVIEW_STALE"
    assert row.status == "SIMULATION_ERROR" and row.summary_json["error_code"] == "PREVIEW_STALE" and DB.committed == 1


def test_standard_and_funded_share_one_fingerprint(monkeypatch):
    Dataset(monkeypatch)
    inst = _instrument()
    standard = run(_preview(inst))
    funded = run(funded_api._check_funded_trading_costs(None, _funded_payload({"enabled": True}), inst, LOTS_SPEC))
    assert funded["resolved"]["fingerprint"] == standard["fingerprint"]
