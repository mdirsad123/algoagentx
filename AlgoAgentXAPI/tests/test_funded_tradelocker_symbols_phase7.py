"""Phase 7 (Gate 2 finding): TradeLocker account-specific broker names (XAUUSD.X, NAS100.X).

* Exposure rows carry the broker name, the instrument master the canonical symbol: the spec lookup
  must map "XAUUSD.X" to the unique "XAUUSD" row (exact prefix before the suffix, never fuzzy),
  otherwise an open funded position is valued UNKNOWN and blocks the account.
* The funded contract check must resolve the order's instrument by the deployment's broker symbol
  (NAS100 only exists as NAS100.X at the broker).
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.test_funded_reservations_phase1c import _world, pg, requires_pg  # noqa: F401


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._rows))

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _MasterDb:
    """Answers load_instrument_spec queries from an in-memory instrument master."""

    def __init__(self, rows):
        self.rows, self.queries = rows, []

    async def execute(self, stmt):
        params = stmt.compile().params
        self.queries.append(params)
        wanted = {str(v) for v in params.values()}
        return _Rows([r for r in self.rows if r.symbol in wanted or r.broker_symbol in wanted])


def _inst(symbol, broker_symbol):
    return SimpleNamespace(symbol=symbol, broker_symbol=broker_symbol, quantity_mode="LOTS", tick_size=Decimal("0.01"),
                           tick_value_per_lot=Decimal("1"), contract_size=Decimal("100"), quote_currency="USD",
                           account_currency="USD", default_spread_price=None, default_slippage_price=None,
                           commission_per_lot_round_turn=None)


def test_suffixed_broker_name_maps_to_unique_master_row():
    from app.services.live.funded_exposure_math import load_instrument_spec

    db = _MasterDb([_inst("XAUUSD", "XAUUSDm"), _inst("NAS100", "NAS100.X")])
    assert asyncio.run(load_instrument_spec(db, "XAUUSD.X"))["symbol"] == "XAUUSD"     # suffix fallback
    assert asyncio.run(load_instrument_spec(db, "NAS100.X"))["symbol"] == "NAS100"     # exact broker symbol
    assert asyncio.run(load_instrument_spec(db, "XAUUSD"))["symbol"] == "XAUUSD"       # canonical unchanged


def test_suffix_fallback_is_exact_never_fuzzy_or_ambiguous():
    from app.services.live.funded_exposure_math import load_instrument_spec

    db = _MasterDb([_inst("XAUUSD", "XAUUSDm")])
    assert asyncio.run(load_instrument_spec(db, "XAU.X")) is None        # prefix of a symbol is not a match
    assert asyncio.run(load_instrument_spec(db, "XAUUSDX")) is None      # no suffix separator: no fallback
    dup = _MasterDb([_inst("XAUUSD", "A"), _inst("XAUUSD", "B")])
    assert asyncio.run(load_instrument_spec(dup, "XAUUSD.X")) is None    # ambiguous master: fail closed


def test_contract_check_resolves_order_by_deployment_broker_symbol(monkeypatch):
    from app.services.brokers import factory
    from app.services.live import funded_execution_service as fes

    asked = []

    class Adapter:
        async def get_instrument_details(self, name):
            asked.append(name)
            if name != "NAS100.X":
                raise ValueError("not found")
            return {"name": "NAS100.X"}

    class Db:
        def __init__(self):
            self.n = 0

        async def execute(self, stmt):
            self.n += 1
            text = str(stmt)
            if "broker_accounts" in text:
                return _Rows([SimpleNamespace(broker_code="TRADELOCKER", broker_name="TRADELOCKER")])
            if "funded_broker_account_states" in text:
                return _Rows(["USD"])
            return SimpleNamespace(scalars=lambda: iter(["NAS100.X"]))   # the open exposure: same instrument

    async def spec(db, sym):
        return {"symbol": sym}

    monkeypatch.setattr(factory, "get_broker_adapter", lambda broker, db: Adapter())
    monkeypatch.setattr(factory, "get_broker_code", lambda broker: "TRADELOCKER")
    monkeypatch.setattr("app.services.live.funded_exposure_math.load_instrument_spec", spec)
    monkeypatch.setattr(fes, "check_tradelocker_contract", lambda details, spec, **kw: None)
    dep = SimpleNamespace(broker_account_id=uuid.uuid4(), broker_symbol="NAS100.X")
    assert asyncio.run(fes.verify_contract_specs(Db(), dep, symbol="NAS100", qty=Decimal("0.01"))) is None
    assert asyncio.run(fes.verify_contract_specs(Db(), SimpleNamespace(broker_account_id=uuid.uuid4(), broker_symbol=None),
                                                 symbol="NAS100", qty=Decimal("0.01"))).startswith("NAS100: TradeLocker")
    # with a broker symbol: one lookup by the broker name (the same-instrument exposure is not re-checked);
    # without one (old deployments): the canonical name is tried and fails closed, as before.
    assert asked == ["NAS100.X", "NAS100"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_open_suffixed_position_is_valued_not_unknown(pg):
    """A broker position named EURUSD.X is valued with the EURUSD master spec (KNOWN risk)."""
    from app.services.live.funded_exposure_math import load_instrument_spec

    await _world(pg)
    async with pg() as db:
        spec = await load_instrument_spec(db, "EURUSD.X")
        assert spec is not None and spec["symbol"] == "EURUSD" and spec["tick_value_per_lot"] == Decimal("10")
        assert await load_instrument_spec(db, "EUR.X") is None


# --------------------------------------------------------------------------- equity (Gate 3 finding)
# TradeLocker exposes no 'equity' column (info["equity"] is None); verified equity is account_equity.


def test_funded_create_reads_tradelocker_account_equity_only_as_fallback():
    from app.api.v1.live_deployments import _funded_broker_equity

    assert _funded_broker_equity({"equity": None, "account_equity": "4999.60"}) == "4999.60"
    assert _funded_broker_equity({"equity": "10", "account_equity": "20"}) == "10"      # a real equity column wins
    assert _funded_broker_equity({"balance": "5"}) is None                              # never balance as equity


def test_standard_metadata_and_adapter_keep_equity_unset():
    """Standard capital sizing reads metadata equity/account_equity: the fix must not write either."""
    import inspect
    from app.api.v1 import live_deployments
    from app.services.brokers import tradelocker

    assert "'equity': self._account_value(details, 'equity', 'accountEquity')" in inspect.getsource(tradelocker)
    src = inspect.getsource(live_deployments._fresh_funded_broker_info)
    assert '"equity": str(info.get("equity"))' in src and "account_equity" not in src.split("metadata_json")[1]


@requires_pg
@pytest.mark.asyncio
async def test_pg_guard_uses_fresh_verified_equity_and_refuses_stale(pg):
    from datetime import datetime, timedelta, timezone

    from app.services.live import funded_account_state_service as svc
    from app.services.live.funded_guard_service import _with_verified_account_equity

    w = await _world(pg)
    async with pg() as db:   # the world recorded a verified 100000 snapshot just now
        out = await _with_verified_account_equity(db, w.a, {"equity": None, "balance": Decimal("100000")}, 300)
        assert out["equity"] == Decimal("100000") and out["equity_source"] == "FUNDED_VERIFIED_SNAPSHOT"
        stale = await _with_verified_account_equity(db, w.a, {"equity": None}, 0)
        assert stale["equity"] is None                        # not fresh enough => stays unknown => blocked
        missing = await _with_verified_account_equity(db, uuid.uuid4(), {"equity": None}, 300)
        assert missing["equity"] is None
        state = await svc._lock_state(db, w.a)
        state.broker_snapshot_at = datetime.now(timezone.utc) - timedelta(seconds=600)
        await db.flush()
        assert (await _with_verified_account_equity(db, w.a, {"equity": None}, 300))["equity"] is None
        await db.rollback()


# --------------------------------------------------------------------------- copy dispatch (Gate 3 finding)


def test_pre_trade_broker_refresh_failure_is_retried_never_broker_rejections():
    import inspect

    from app.services.live import execution_engine as ee
    from app.services.live import funded_copy_service as fcs

    reason = "Broker state refresh failed safely before execution: TradeLocker API rate limit cooldown exceeds request budget"
    assert fcs.classify_order_outcome(None, {"rejection_reason": reason})[0] == "RETRY"
    # the prefix is exactly what the engine writes on its pre-trade path, which precedes any reservation/order POST
    body = inspect.getsource(ee._execute_signal_for_account_inner)
    pre = body.index('f"Broker state refresh failed safely before execution: {exc}"')
    assert pre < body.index("await _reserve_funded_entry(")       # before the funded reservation and any order send
    assert "return None" in body[pre:pre + 400]                    # the path returns before reaching them
    assert fcs.classify_order_outcome(None, {"rejection_reason": "Broker rejected order: insufficient margin"})[0] == "REJECTED"
    assert fcs.classify_order_outcome(SimpleNamespace(status="REJECTED", error_message="x"), {})[0] == "REJECTED"
