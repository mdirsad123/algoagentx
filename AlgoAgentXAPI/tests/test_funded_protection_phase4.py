"""Funded V1 Phase 4: account target/breach lifecycle and the protection workflow.

Static tests always run (pure lifecycle rules, TradeLocker classification and cancel semantics with a
patched _request, request-outcome mapping, copy isolation, migration/model parity).
PostgreSQL tests reuse the disposable Phase 1C world (FUNDED_STATE_TEST_DATABASE_URL) and a fake
TradeLocker adapter. No real broker is ever contacted and no real close/cancel request is sent.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_funded_execution_phase1d import FakeBroker, _engine_entry, _no_shared_redis, logs  # noqa: F401
from test_funded_reservations_phase1c import _reconcile, _rs, _world, now, pg, requires_pg  # noqa: F401

D = Decimal
API_ROOT = Path(__file__).resolve().parents[1]
REVISION = "20270103_funded_account_protection"
PARENT = "20270102_funded_risk_reservations"
T0 = datetime(2027, 1, 4, 10, 0, tzinfo=timezone.utc)   # a Monday, 10:00 UTC


def _lc():
    _rs()
    from app.services.live import funded_account_lifecycle as lc
    return lc


def _ps():
    _rs()
    from app.services.live import funded_protection_service as ps
    return ps


# --------------------------------------------------------------------------- static: lifecycle rules


def state(**kw):
    """Account state double: $100k, 5% daily (START_OF_DAY_EQUITY), 10% max (static), 8% BALANCE target."""
    phase = {"phase_number": 1, "daily_drawdown_pct": "0.05", "daily_drawdown_mode": "START_OF_DAY_EQUITY",
             "max_drawdown_pct": "0.10", "max_drawdown_mode": "STATIC_INITIAL_BALANCE", "profit_target_pct": "0.08",
             "profit_target_required": True, "minimum_trading_days": 0, "qualifying_day_mode": "ANY_TRADE_DAY"}
    phase.update(kw.pop("phase", {}))
    metric = kw.pop("metric", "BALANCE")
    base = dict(status="ACTIVE", initial_account_size=D("100000"), phase_rules_snapshot=phase,
                profile_snapshot={"profile": {"rules_json": {"profit_target_metric": metric}}},
                max_drawdown_mode=phase["max_drawdown_mode"], max_loss_floor=D("90000"), rule_timezone="UTC",
                daily_reset_time="00:00", daily_rule_date=T0.date(), daily_baseline_balance=D("100000"),
                daily_baseline_equity=D("100000"), open_exposure_risk=D("0"), reserved_risk=D("0"),
                lock_reason=None, locked_at=None, breached_at=None, breach_rule=None, breach_reason=None,
                breach_threshold=None, breach_measured_value=None, breach_metric=None, target_reached_at=None,
                target_metric=None, target_value=None, target_progress_pct=None, pass_ready_at=None,
                day_paused_at=None, day_paused_rule_date=None, trading_days=0, qualifying_days=0,
                last_trading_day=None, qualification_json={}, phase_started_at=T0, passed_at=None,
                official_pass_confirmed_at=None, official_pass_confirmed_by=None, official_pass_note=None,
                phase_transition_pending_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def ev(s, balance, equity, *, at=T0, rolled=False, daily_floor=D("95000")):
    return _lc().evaluate_snapshot(s, balance=D(balance), equity=D(equity), at=at, rolled=rolled, daily_floor=daily_floor)


def test_1_balance_target_reached_is_pass_ready_and_locks():
    s = state()
    t = ev(s, "108000", "108000")
    assert s.status == "PASS_READY" and t.protection_trigger == "PASS_READY"
    assert s.target_value == D("108000") and s.target_reached_at == T0 and s.pass_ready_at == T0
    assert s.lock_reason.startswith("PASS_READY") and not _lc().entries_allowed(s.status)
    assert [n[0] for n in t.notifications] == ["FUNDED_PASS_READY"]
    assert "not the firm's official decision" in t.notifications[0][3]
    # a calculated pass is never an official pass
    assert s.official_pass_confirmed_at is None and s.status != "OFFICIALLY_CONFIRMED_PASS"


def test_2_equity_target_uses_equity_and_balance_target_uses_balance():
    s = state(metric="EQUITY")
    ev(s, "107000", "108000.01")
    assert s.status == "PASS_READY" and s.target_metric == "EQUITY"
    b = state(metric="BALANCE")
    ev(b, "107000", "108500")   # floating profit does not count for a BALANCE target
    assert b.status == "ACTIVE" and b.target_progress_pct == D("87.500000")


def test_3_minimum_trading_days_counted_once_per_day_from_observed_positions():
    lc = _lc()
    s = state(phase={"minimum_trading_days": 3})
    assert lc.note_trading_day(s, date(2027, 1, 4)) is True
    assert lc.note_trading_day(s, date(2027, 1, 4)) is False     # same day: idempotent
    assert lc.note_trading_day(s, date(2027, 1, 3)) is False     # older day: never re-counted
    assert lc.note_trading_day(s, date(2027, 1, 5)) is True
    assert s.trading_days == 2 and s.qualifying_days == 2
    ev(s, "108000", "108000")
    assert s.status == "TARGET_PENDING_QUALIFICATION"
    lc.note_trading_day(s, date(2027, 1, 6))
    ev(s, "108100", "108100", at=T0 + timedelta(minutes=1))
    assert s.status == "PASS_READY"


def test_3b_min_profit_day_counts_only_closed_qualifying_days():
    lc = _lc()
    s = state(phase={"minimum_trading_days": 1, "qualifying_day_mode": "MIN_PROFIT_DAY",
                     "minimum_qualifying_day_profit_pct": "0.005"})
    lc.note_trading_day(s, T0.date())
    assert s.trading_days == 1 and s.qualifying_days == 0          # decided only when the day closes
    rec = lc.close_funded_day(s, T0.date(), D("100400"))            # +$400 < $500 threshold
    assert rec["qualified"] is False and s.qualifying_days == 0
    s.daily_baseline_balance = D("100400")
    lc.note_trading_day(s, T0.date() + timedelta(days=1))
    rec = lc.close_funded_day(s, T0.date() + timedelta(days=1), D("100900"))
    assert rec["qualified"] is True and s.qualifying_days == 1


def test_4_pending_qualification_keeps_trading_then_clears_when_target_lost():
    lc = _lc()
    s = state(phase={"minimum_trading_days": 5})
    t = ev(s, "108000", "108000")
    assert s.status == "TARGET_PENDING_QUALIFICATION" and lc.entries_allowed(s.status)
    assert t.protection_trigger is None and t.notifications[0][0] == "FUNDED_TARGET_PENDING_QUALIFICATION"
    again = ev(s, "108200", "108200", at=T0 + timedelta(minutes=1))
    assert again.event_type is None and again.notifications == []   # no duplicate transition/notification
    ev(s, "107900", "107900", at=T0 + timedelta(minutes=2))
    assert s.status == "ACTIVE" and s.target_reached_at == T0          # history kept


def test_4b_undefined_qualification_is_target_reached_not_pass_ready():
    s = state(phase={"minimum_trading_days": None})
    t = ev(s, "108000", "108000")
    assert s.status == "TARGET_REACHED" and t.protection_trigger == "TARGET_REACHED"
    assert "qualification cannot be evaluated" in s.lock_reason


def test_4c_target_undefined_metric_is_never_evaluated():
    s = state(metric=None)
    t = ev(s, "120000", "120000")
    assert s.status == "ACTIVE" and t.event_type is None and _lc().target_rules(s)["issue"]


def test_5_daily_drawdown_breach_records_exact_rule():
    s = state()
    t = ev(s, "99000", "95000", daily_floor=D("95000"))
    assert s.status == "BREACHED" and s.breach_rule == "DAILY_DRAWDOWN" and t.protection_trigger == "DAILY_DRAWDOWN_BREACH"
    assert (s.breach_threshold, s.breach_measured_value, s.breach_metric, s.breached_at) == (D("95000"), D("95000"), "EQUITY", T0)
    assert "START_OF_DAY_EQUITY" in s.breach_reason and t.notifications[0][0] == "FUNDED_DAILY_DRAWDOWN_BREACH"


def test_6_max_drawdown_breach_wins_over_daily():
    s = state()
    ev(s, "90000", "89999", daily_floor=D("95000"))
    assert s.breach_rule == "MAX_DRAWDOWN" and s.breach_threshold == D("90000") and "max-loss floor" in s.breach_reason


def test_7_trailing_drawdown_breach():
    s = state(phase={"max_drawdown_mode": "TRAILING_EQUITY"}, max_loss_floor=D("99000"))
    t = ev(s, "105000", "99000", daily_floor=D("94000"))
    assert s.breach_rule == "TRAILING_DRAWDOWN" and t.protection_trigger == "TRAILING_DRAWDOWN_BREACH"


def test_breached_never_unlocks_on_recovery_or_new_day():
    s = state()
    ev(s, "94000", "94000")
    for i, rolled in enumerate((False, True)):
        t = ev(s, "120000", "120000", at=T0 + timedelta(days=i + 1), rolled=rolled)
        assert s.status == "BREACHED" and t.event_type is None


def test_24_day_paused_is_not_a_breach_and_resets_only_on_verified_new_day():
    s = state(open_exposure_risk=D("700"))
    t = ev(s, "100000", "95600")          # equity above the $95k floor, $600 room < $700 open risk
    assert s.status == "DAY_PAUSED" and s.breach_rule is None and t.protection_trigger is None
    assert s.day_paused_rule_date == T0.date() and not _lc().entries_allowed(s.status)
    s.open_exposure_risk = D("0")
    ev(s, "100000", "99000", at=T0 + timedelta(hours=1))                   # same day: stays paused
    assert s.status == "DAY_PAUSED"
    s.daily_rule_date = T0.date() + timedelta(days=1)                       # verified new baseline
    t = ev(s, "99000", "99000", at=T0 + timedelta(days=1), rolled=True, daily_floor=D("94050"))
    assert s.status == "ACTIVE" and t.event_type == "DAY_PAUSE_RESET" and s.lock_reason is None
    # a real floor breach during a pause is BREACHED, not a pause
    p = state(status="DAY_PAUSED", day_paused_at=T0, day_paused_rule_date=T0.date(), lock_reason="DAY_PAUSED: x")
    ev(p, "95000", "94900")
    assert p.status == "BREACHED"


def test_day_pause_reset_requires_a_resetting_daily_rule():
    lc = _lc()
    assert lc.daily_reset_allowed(state())
    assert not lc.daily_reset_allowed(state(phase={"daily_drawdown_mode": "SOMETHING_ELSE"}))


def test_manual_confirmation_rules():
    lc = _lc()
    s = state(status="PASS_READY", pass_ready_at=T0, target_reached_at=T0)
    with pytest.raises(lc.LifecycleActionError):
        lc.confirm_official_pass(s, user_id=uuid.uuid4(), protection_status="IN_PROGRESS", note=None)
    with pytest.raises(lc.LifecycleActionError):
        lc.start_phase_transition(s)
    uid = uuid.uuid4()
    lc.confirm_official_pass(s, user_id=uid, protection_status="VERIFIED_FLAT", note="ref 123")
    assert s.status == "OFFICIALLY_CONFIRMED_PASS" and s.official_pass_confirmed_by == uid
    lc.start_phase_transition(s)
    assert s.status == "PHASE_TRANSITION_PENDING"
    with pytest.raises(lc.LifecycleActionError):
        lc.confirm_official_pass(state(), user_id=uid, protection_status="VERIFIED_FLAT", note=None)


# --------------------------------------------------------------------------- static: classification / TradeLocker


def tl_pos(pid, side="buy", qty="1", sl=None, tp=None):
    return {"id": pid, "broker_position_id": pid, "side": side, "qty": qty, "stopLossId": sl, "takeProfitId": tp,
            "tradableInstrumentId": 77, "symbol": "EURUSD", "openDate": "1767952099156"}


def tl_ord(oid, *, type_="limit", side="buy", qty="1", status="New", position_id=None, is_open="true"):
    return {"id": oid, "type": type_, "side": side, "qty": qty, "status": status, "positionId": position_id,
            "isOpen": is_open, "filledQty": "0", "tradableInstrumentId": 77}


def test_13_sl_tp_classification_never_cancels_live_protection():
    ps = _ps()
    c = ps.classify_tradelocker(
        [tl_pos("101", sl="501", tp="502")],
        [tl_ord("501", type_="stop", side="sell", position_id="101"),          # referenced SL
         tl_ord("502", type_="limit", side="sell", position_id="101"),         # referenced TP
         tl_ord("503", type_="limit", side="sell", position_id="101"),         # unreferenced opposite-side TP
         tl_ord("504", type_="market", side="sell", position_id="101", is_open="false"),  # closing order
         tl_ord("601", type_="limit"),                                         # pending entry
         tl_ord("602", type_="limit", side="buy", position_id="101"),          # same-side add-on = entry
         tl_ord("603", status="Filled"), tl_ord("604", status="Cancelled")])
    assert {o["ref"] for o in c.live_protective} == {"501", "502", "503", "504"}
    assert {o["ref"] for o in c.entry_orders} == {"601", "602"} and not c.dangling_orders and not c.flat
    # After the position is closed its SL/TP are leftovers: cancelled as DANGLING_PROTECTIVE, never as ENTRY.
    after = ps.classify_tradelocker([], [tl_ord("501", type_="stop", side="sell", position_id="101"),
                                         tl_ord("502", type_="limit", side="sell", position_id="101")])
    assert {o["ref"] for o in after.dangling_orders} == {"501", "502"} and not after.entry_orders
    assert {o["order_class"] for o in after.dangling_orders} == {"DANGLING_PROTECTIVE"}
    assert ps.classify_tradelocker([], [tl_ord("9", status="Filled")]).flat


def test_unclassifiable_broker_rows_are_never_flat():
    ps = _ps()
    with pytest.raises(ps.ProtectionReadError):
        ps.classify_tradelocker([], [{"id": "7", "status": ""}])
    with pytest.raises(ps.ProtectionReadError):
        ps.classify_tradelocker([{"id": "1"}], [])


class _Resp:
    pass


def _tl(monkeypatch, *, enabled=True, environment="demo"):
    from app.services.brokers.tradelocker import TradeLockerAdapter
    adapter = TradeLockerAdapter.__new__(TradeLockerAdapter)
    adapter.environment = environment
    calls = []
    monkeypatch.setenv("TRADELOCKER_ORDER_EXECUTION_ENABLED", "true" if enabled else "false")
    monkeypatch.delenv("TRADELOCKER_LIVE_EXECUTION_ENABLED", raising=False)
    return adapter, calls


@pytest.mark.asyncio
async def test_tradelocker_cancel_order_semantics_without_network(monkeypatch):
    import httpx
    adapter, calls = _tl(monkeypatch)

    async def ok(method, path, **kw):
        calls.append((method, path, kw))
        return {"s": "ok"}
    monkeypatch.setattr(adapter, "_request", ok)
    res = await adapter.cancel_order("123456")
    assert res.success and res.status == "PLACED" and res.raw_response["requires_reconciliation"]
    assert calls == [("DELETE", "/trade/orders/123456", {})]       # documented endpoint, no body

    assert (await adapter.cancel_order("SL-1")).status == "REJECTED"           # non-numeric id never sent
    assert len(calls) == 1

    async def timeout(*_a, **_k):
        raise httpx.TransportError("deadline elapsed after send; reconcile before retry")
    monkeypatch.setattr(adapter, "_request", timeout)
    assert (await adapter.cancel_order("1")).status == "UNCERTAIN"

    async def rejected(*_a, **_k):
        raise RuntimeError("TradeLocker DELETE /trade/orders/1 returned HTTP 400.")
    monkeypatch.setattr(adapter, "_request", rejected)
    assert (await adapter.cancel_order("1")).status == "REJECTED"

    off, _ = _tl(monkeypatch, enabled=False)
    assert not off.protection_execution_enabled() and (await off.cancel_order("1")).status == "REJECTED"
    live, _ = _tl(monkeypatch, environment="live")            # live needs the second gate too
    assert not live.protection_execution_enabled()
    assert (await live.close_position("1", "buy", D("1"))).status == "REJECTED"


def test_base_adapter_cancel_interface_is_unsupported_by_default():
    from app.services.brokers.base import BrokerAdapter
    assert BrokerAdapter().protection_execution_enabled() is False
    with pytest.raises(NotImplementedError):
        asyncio.run(BrokerAdapter().cancel_order("1"))
    assert _ps().SUPPORTED_PROVIDERS == frozenset({"TRADELOCKER"})


@pytest.mark.asyncio
async def test_14_request_outcomes_map_to_reconcile_states():
    from app.services.brokers.base import BrokerOrderResult
    ps = _ps()

    class A:
        def __init__(self, result=None, exc=None):
            self.result, self.exc = result, exc

        async def close_position(self, *a):
            if self.exc:
                raise self.exc
            return self.result

        cancel_order = close_position

    act = {"id": 1, "type": "CLOSE_POSITION", "ref": "1", "side": "buy", "qty": D("1")}
    assert (await ps._send(A(BrokerOrderResult(True, "PLACED", "ok")), act))["status"] == "SENT"
    assert (await ps._send(A(BrokerOrderResult(False, "UNCERTAIN", "timeout")), act))["status"] == "AMBIGUOUS"
    assert (await ps._send(A(BrokerOrderResult(False, "REJECTED", "no")), act))["status"] == "FAILED"
    assert (await ps._send(A(exc=TimeoutError()), act))["status"] == "AMBIGUOUS"


# --------------------------------------------------------------------------- static: isolation / migration


def test_21_protection_never_reaches_signals_orders_or_copy_fanout():
    src = (API_ROOT / "app/services/live/funded_protection_service.py").read_text(encoding="utf-8").split('"""', 2)[2]  # code, not docstring
    for forbidden in ("execute_signal", "LiveSignal", "LiveOrder", "copy_broker_account_ids", "execution_engine",
                      "signal_service", "copy_dispatch"):
        assert forbidden not in src, forbidden
    from app.db.models.funded_protection import ORIGIN, FundedAccountProtection, FundedProtectionAction
    assert ORIGIN == "FUNDED_GUARD"
    for model in (FundedAccountProtection, FundedProtectionAction):
        checks = {c.name: str(c.sqltext) for c in model.__table__.constraints if c.name and "origin" in c.name}
        assert list(checks.values()) == ["origin = 'FUNDED_GUARD'"]
    engine = (API_ROOT / "app/services/live/execution_engine.py").read_text(encoding="utf-8")
    assert 'account_policy_type", "STANDARD") or "STANDARD").upper() == "STANDARD"' in engine  # copy = STANDARD only


def test_22_standard_shared_modules_untouched_by_phase4():
    live = API_ROOT / "app/services/live"
    for name in ("risk_manager.py", "position_service.py", "order_preview_service.py", "execution_engine.py",
                 "strategy_runner.py", "auto_runner_service.py", "signal_service.py"):
        text = (live / name).read_text(encoding="utf-8")
        assert "funded_protection" not in text and "funded_account_lifecycle" not in text, name


def test_23_backtest_engine_untouched_by_phase4():
    for path in (API_ROOT / "app/services").rglob("*.py"):
        if "backtest" in path.parts[-2] or path.name.startswith("backtest"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert "funded_protection" not in text and "funded_account_lifecycle" not in text, path


def test_entry_gates_allow_only_active_and_pending_qualification():
    from app.db.models.funded_live import ENTRY_ALLOWED_STATUSES, FUNDED_ACCOUNT_STATUSES
    rs = _rs()
    assert ENTRY_ALLOWED_STATUSES == ("ACTIVE", "TARGET_PENDING_QUALIFICATION")
    fresh = now()
    base = dict(broker_snapshot_at=fresh, daily_rule_date=fresh.date(), rule_timezone="UTC", daily_reset_time="00:00",
                exposure_synced_at=fresh, exposure_complete=True, unknown_exposure_count=0,
                last_verified_equity=D("100000"), max_loss_floor=D("90000"), initial_account_size=D("100000"),
                daily_baseline_balance=D("100000"), daily_baseline_equity=D("100000"),
                phase_rules_snapshot={"daily_drawdown_mode": "START_OF_DAY_EQUITY", "daily_drawdown_pct": "0.05"})
    for status in FUNDED_ACCOUNT_STATUSES:
        reasons = rs.blocking_reasons(SimpleNamespace(status=status, **base), fresh)
        assert (not reasons) == (status in ENTRY_ALLOWED_STATUSES), (status, reasons)


def test_alembic_single_head_and_parent():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    script = ScriptDirectory.from_config(Config(str(API_ROOT / "alembic.ini")))
    assert len(script.get_heads()) == 1  # linear graph; Phase 5 builds on this revision
    assert script.get_revision(REVISION).down_revision == PARENT


def test_migration_matches_models():
    import importlib.util

    import sqlalchemy as sa
    from app.db.base import Base
    _rs()
    spec = importlib.util.spec_from_file_location("p4", API_ROOT / "alembic" / "versions" / f"{REVISION}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cap = {"tables": {}, "indexes": {}, "added": set(), "checks": {}}

    class Op:
        def execute(self, *_a, **_k):
            pass

        def add_column(self, table, column):
            cap["added"].add((table, column.name, column.nullable))

        def drop_constraint(self, *_a, **_k):
            pass

        def create_check_constraint(self, name, table, condition):
            cap["checks"][name] = condition

        def create_table(self, name, *items):
            cap["tables"][name] = sa.Table(name, sa.MetaData(), *items)

        def create_index(self, name, table, *_a, **_k):
            cap["indexes"].setdefault(table, set()).add(name)

    module.op = Op()
    module.upgrade()
    for name, mig in cap["tables"].items():
        model = Base.metadata.tables[name]
        assert set(mig.c.keys()) == set(model.c.keys()), name
        for col in model.columns:
            assert mig.c[col.name].nullable == col.nullable, (name, col.name)
        assert {c.name for c in mig.constraints if c.name} == {c.name for c in model.constraints if c.name}, name
        assert cap["indexes"].get(name, set()) == {i.name for i in model.indexes}, name
    state_t = Base.metadata.tables["funded_broker_account_states"]
    for table, col, nullable in cap["added"]:
        assert table == state_t.name and state_t.c[col].nullable == nullable, col
    model_checks = {c.name: str(c.sqltext) for c in state_t.constraints if c.name in cap["checks"]}
    assert set(model_checks) == set(cap["checks"])
    for name, cond in cap["checks"].items():
        assert " ".join(cond.split()) == " ".join(model_checks[name].split()), name


# --------------------------------------------------------------------------- PostgreSQL: fake TradeLocker


class FakeTL:
    """In-memory TradeLocker double. Never contacts a broker; records every close/cancel request."""

    def __init__(self, positions=(), orders=(), *, enabled=True):
        self.positions = {p["id"]: dict(p) for p in positions}
        self.orders = {o["id"]: dict(o) for o in orders}
        self.enabled, self.calls, self.read_failures = enabled, [], 0
        self.close_mode, self.cancel_mode, self.hang = {}, {}, False

    def protection_execution_enabled(self):
        return self.enabled

    async def get_positions(self, symbol=None):
        if self.hang:
            await asyncio.sleep(3600)
        if self.read_failures:
            self.read_failures -= 1
            raise RuntimeError("TradeLocker positions read failed")
        return [dict(p) for p in self.positions.values()]

    async def get_orders(self):
        return [dict(o) for o in self.orders.values()]

    async def close_position(self, ref, side, qty):
        from app.services.brokers.base import BrokerOrderResult
        self.calls.append(("CLOSE", ref, str(qty)))
        mode = self.close_mode.get(ref, ["ok"])
        mode = mode.pop(0) if len(mode) > 1 else mode[0]
        if mode == "partial":
            self.positions[ref]["qty"] = str(D(self.positions[ref]["qty"]) / 2)
            return BrokerOrderResult(True, "PLACED", "Close requested")
        if mode == "reject":
            return BrokerOrderResult(False, "REJECTED", "TradeLocker HTTP 400")
        if mode in ("ok", "timeout_after_close"):
            self.positions.pop(ref, None)
        if mode.startswith("timeout"):
            return BrokerOrderResult(False, "UNCERTAIN", "TradeLocker close outcome unknown: timeout")
        return BrokerOrderResult(True, "PLACED", "Close requested")

    async def cancel_order(self, ref):
        from app.services.brokers.base import BrokerOrderResult
        self.calls.append(("CANCEL", ref))
        mode = self.cancel_mode.get(ref, ["ok"])
        mode = mode.pop(0) if len(mode) > 1 else mode[0]
        if mode == "reject":
            return BrokerOrderResult(False, "REJECTED", "TradeLocker cancel rejected: HTTP 400")
        self.orders.pop(ref, None)
        return BrokerOrderResult(True, "PLACED", "Cancel requested")


class Clock:
    def __init__(self):
        self.t = now()

    def __call__(self):
        return self.t

    def tick(self, seconds=10):
        self.t += timedelta(seconds=seconds)


async def _tl_world(Session, *, provider="TRADELOCKER"):
    from sqlalchemy import update
    from app.db.models import BrokerAccount
    w = await _world(Session)
    async with Session() as db:
        await db.execute(update(BrokerAccount).values(broker_code=provider))
        await db.commit()
    return w


async def _snap(Session, account, balance, equity, at=None):
    from app.services.live import funded_account_state_service as svc
    async with Session() as db:
        res = await svc.record_verified_broker_snapshot(db, broker_account_id=account, balance=balance, equity=equity,
                                                        snapshot_at=at or now(), currency="USD")
        await db.commit()
        return res


async def _run(Session, account):
    from sqlalchemy import select
    from app.db.models import FundedAccountProtection
    async with Session() as db:
        return (await db.execute(select(FundedAccountProtection).where(
            FundedAccountProtection.broker_account_id == account).order_by(FundedAccountProtection.created_at.desc())
        )).scalars().first()


async def _actions(Session, pid):
    from sqlalchemy import select
    from app.db.models import FundedProtectionAction
    async with Session() as db:
        return {a.broker_ref: a for a in (await db.execute(select(FundedProtectionAction).where(
            FundedProtectionAction.protection_id == pid))).scalars().all()}


async def _state(Session, account):
    from sqlalchemy import select
    from sqlalchemy.orm import noload
    from app.db.models import FundedBrokerAccountState
    async with Session() as db:
        return (await db.execute(select(FundedBrokerAccountState)
                                 .options(noload(FundedBrokerAccountState.broker_account), noload(FundedBrokerAccountState.profile))
                                 .where(FundedBrokerAccountState.broker_account_id == account))).unique().scalar_one()


async def _notifications(Session, user):
    from sqlalchemy import select
    from app.db.models.notifications import Notification
    async with Session() as db:
        return [n.type for n in (await db.execute(select(Notification).where(Notification.user_id == user)
                                                  .order_by(Notification.created_at))).scalars().all()]


async def _cycle(Session, account, fake, clock, *, owner="w1"):
    run = await _run(Session, account)
    return await _ps().run_protection_cycle(Session, run.id, owner=owner, adapter_factory=lambda b, db: fake,
                                            now_fn=clock)


@pytest.fixture
def fast(monkeypatch):
    from app.core.config import settings
    for name, value in (("funded_protection_settle_seconds", 5), ("funded_protection_max_action_attempts", 3),
                        ("funded_protection_backoff_base_seconds", 1), ("funded_protection_lock_wait_seconds", 2.0),
                        ("funded_protection_account_timeout_seconds", 5)):
        monkeypatch.setattr(settings, name, value, raising=False)
    return settings


@requires_pg
@pytest.mark.asyncio
async def test_8_9_breach_locks_every_deployment_on_that_account_only(pg, logs, fast):
    w = await _tl_world(pg)
    res = await _snap(pg, w.a, "100000", "89000")
    assert res.outcome == "BREACHED"
    st = await _state(pg, w.a)
    assert st.breach_rule == "MAX_DRAWDOWN" and st.protection_status == "PENDING" and st.lock_state_version == st.state_version
    run = await _run(pg, w.a)
    assert run.trigger == "MAX_DRAWDOWN_BREACH" and run.origin == "FUNDED_GUARD" and run.trigger_state_version == st.state_version
    await _reconcile(pg, w.a)
    for dep in ("a1", "a2"):
        r = await _engine_entry(pg, w, dep, broker=FakeBroker(pg))
        assert r.result == "BLOCKED" and "BREACHED" in r.reason
    await _reconcile(pg, w.b)
    other = await _engine_entry(pg, w, "b1", broker=FakeBroker(pg))
    assert other.result != "BLOCKED"                      # account B unaffected
    assert (await _state(pg, w.b)).status == "ACTIVE" and await _run(pg, w.b) is None


@requires_pg
@pytest.mark.asyncio
async def test_10_12_13_16_close_all_cancel_entries_then_dangling_then_verify_flat(pg, fast):
    w = await _tl_world(pg)
    await _snap(pg, w.a, "100000", "94000")
    fake = FakeTL([tl_pos("101", sl="501"), tl_pos("102", side="sell")],              # 102 = external/manual
                  [tl_ord("501", type_="stop", side="sell", position_id="101"), tl_ord("601"), tl_ord("602", type_="stop")])
    clock = Clock()
    out = await _cycle(pg, w.a, fake, clock)
    assert out["outcome"] == "SENT"
    assert {c[1] for c in fake.calls} == {"101", "102", "601", "602"}                # SL 501 untouched while 101 open
    assert fake.calls[0][0] == "CANCEL"                                              # entries cancelled first
    run = await _run(pg, w.a)
    assert run.status == "IN_PROGRESS"
    clock.tick(10)
    out = await _cycle(pg, w.a, fake, clock)                                         # SL 501 is now dangling
    assert ("CANCEL", "501") in fake.calls and out["outcome"] == "SENT"
    acts = await _actions(pg, run.id)
    assert acts["501"].order_class == "DANGLING_PROTECTIVE" and acts["601"].order_class == "ENTRY"
    assert acts["101"].status == "CONFIRMED" and all(a.origin == "FUNDED_GUARD" for a in acts.values())
    clock.tick(10)
    assert (await _cycle(pg, w.a, fake, clock))["outcome"] == "VERIFIED_FLAT"
    run = await _run(pg, w.a)
    assert run.status == "VERIFIED_FLAT" and run.flat_verified_at is not None and run.flat_snapshot["positions"] == 0
    st = await _state(pg, w.a)
    assert st.status == "BREACHED" and st.protection_status == "VERIFIED_FLAT"     # flat never unlocks
    assert "FUNDED_PROTECTION_VERIFIED_FLAT" in await _notifications(pg, w.owner)
    assert len(fake.calls) == 5                                                      # nothing resent


@requires_pg
@pytest.mark.asyncio
async def test_11_partial_close_is_reconciled_then_remaining_quantity_retried(pg, fast):
    w = await _tl_world(pg)
    await _snap(pg, w.a, "100000", "94000")
    fake = FakeTL([tl_pos("101", qty="2")])
    fake.close_mode["101"] = ["partial", "ok"]
    clock = Clock()
    await _cycle(pg, w.a, fake, clock)
    assert fake.calls == [("CLOSE", "101", "2")]
    clock.tick(2)
    assert (await _cycle(pg, w.a, fake, clock))["outcome"] == "WAIT"               # inside settle window: no resend
    clock.tick(10)
    await _cycle(pg, w.a, fake, clock)
    assert fake.calls[-1] == ("CLOSE", "101", "1")                                   # the remaining quantity
    clock.tick(10)
    assert (await _cycle(pg, w.a, fake, clock))["outcome"] == "VERIFIED_FLAT"
    acts = await _actions(pg, (await _run(pg, w.a)).id)
    assert acts["101"].attempts == 2 and acts["101"].status == "CONFIRMED"


@requires_pg
@pytest.mark.asyncio
async def test_14_timeout_is_ambiguous_and_reconciled_before_any_resend(pg, fast):
    w = await _tl_world(pg)
    await _snap(pg, w.a, "100000", "94000")
    fake = FakeTL([tl_pos("101"), tl_pos("102")])
    fake.close_mode.update({"101": ["timeout_after_close"], "102": ["timeout_open", "ok"]})
    clock = Clock()
    await _cycle(pg, w.a, fake, clock)
    run = await _run(pg, w.a)
    acts = await _actions(pg, run.id)
    assert acts["101"].status == acts["102"].status == "AMBIGUOUS"
    clock.tick(10)
    await _cycle(pg, w.a, fake, clock)
    acts = await _actions(pg, run.id)
    assert acts["101"].status == "CONFIRMED" and acts["101"].attempts == 1             # gone => never resent
    assert [c for c in fake.calls if c[1] == "102"] == [("CLOSE", "102", "1")] * 2      # still open => resent once


@requires_pg
@pytest.mark.asyncio
async def test_15_cancel_failure_retried_with_backoff_then_manual_action_and_still_locked(pg, fast):
    w = await _tl_world(pg)
    await _snap(pg, w.a, "100000", "94000")
    fake = FakeTL([], [tl_ord("601")])
    fake.cancel_mode["601"] = ["reject"]
    clock = Clock()
    for _ in range(3):
        await _cycle(pg, w.a, fake, clock)
        clock.tick(30)
    assert fake.calls.count(("CANCEL", "601")) == 3
    await _cycle(pg, w.a, fake, clock)
    run = await _run(pg, w.a)
    assert run.status == "MANUAL_ACTION_REQUIRED" and "after 3 attempts" in run.manual_reason
    assert fake.calls.count(("CANCEL", "601")) == 3                                   # bounded
    assert (await _state(pg, w.a)).status == "BREACHED"
    assert "FUNDED_PROTECTION_MANUAL_REQUIRED" in await _notifications(pg, w.owner)
    fake.orders.clear()                                                               # user cancels it manually
    clock.tick(120)
    assert (await _cycle(pg, w.a, fake, clock))["outcome"] == "VERIFIED_FLAT"


@requires_pg
@pytest.mark.asyncio
async def test_execution_gate_disabled_means_manual_never_sends(pg, fast):
    w = await _tl_world(pg)
    await _snap(pg, w.a, "100000", "94000")
    fake = FakeTL([tl_pos("101")], enabled=False)
    await _cycle(pg, w.a, fake, Clock())
    run = await _run(pg, w.a)
    assert fake.calls == [] and run.status == "MANUAL_ACTION_REQUIRED" and "safety gate" in run.manual_reason


@requires_pg
@pytest.mark.asyncio
async def test_17_19_restart_mid_send_is_reconciled_and_expired_lease_recovered(pg, fast):
    from sqlalchemy import update
    from app.db.models import FundedAccountProtection, FundedProtectionAction
    w = await _tl_world(pg)
    await _snap(pg, w.a, "100000", "94000")
    fake = FakeTL([tl_pos("101")])
    clock = Clock()
    run = await _run(pg, w.a)
    # Simulate a worker that recorded the attempt (SENDING) and died while holding the lease.
    async with pg() as db:
        db.add(FundedProtectionAction(id=uuid.uuid4(), protection_id=run.id, broker_account_id=w.a,
                                      action_type="CLOSE_POSITION", broker_ref="101",
                                      idempotency_key=_ps().idempotency_key(run.id, "CLOSE_POSITION", "101"),
                                      origin="FUNDED_GUARD", status="SENDING", attempts=1, last_sent_at=clock()))
        await db.execute(update(FundedAccountProtection).where(FundedAccountProtection.id == run.id)
                         .values(lease_owner="dead-worker", lease_until=clock() + timedelta(seconds=60),
                                 status="IN_PROGRESS"))
        await db.commit()
    assert (await _cycle(pg, w.a, fake, clock, owner="new"))["outcome"] == "BUSY"   # live lease respected
    assert await _ps().due_protection_ids(pg, now=clock()) == []
    clock.tick(61)
    assert await _ps().due_protection_ids(pg, now=clock()) == [run.id]
    await _cycle(pg, w.a, fake, clock, owner="new")
    acts = await _actions(pg, run.id)
    # the possibly-sent request is resent only because a fresh read still shows the position after settle
    assert acts["101"].attempts == 2 and fake.calls == [("CLOSE", "101", "1")]
    clock.tick(10)
    assert (await _cycle(pg, w.a, fake, clock, owner="new"))["outcome"] == "VERIFIED_FLAT"


@requires_pg
@pytest.mark.asyncio
async def test_18_duplicate_events_create_one_run_one_notification(pg, fast):
    from sqlalchemy import func, select
    from app.db.models import FundedAccountProtection
    w = await _tl_world(pg)
    at = now()
    assert (await _snap(pg, w.a, "100000", "94000", at=at)).outcome == "BREACHED"
    assert (await _snap(pg, w.a, "100000", "94000", at=at)).outcome == "STALE"         # duplicate
    assert (await _snap(pg, w.a, "100000", "93000", at=at + timedelta(seconds=1))).outcome == "UPDATED"
    async with pg() as db:
        assert (await db.execute(select(func.count(FundedAccountProtection.id)))).scalar_one() == 1
    types = await _notifications(pg, w.owner)
    assert types.count("FUNDED_DAILY_DRAWDOWN_BREACH") == 1 and types.count("FUNDED_PROTECTION_STARTED") == 1
    # exactly one outbox event per state_version, no gaps (lock + run + event in one flush)
    from app.db.models import FundedAccountStateEvent
    async with pg() as db:
        versions = sorted((await db.execute(select(FundedAccountStateEvent.state_version).where(
            FundedAccountStateEvent.broker_account_id == w.a))).scalars().all())
    assert versions == list(range(1, versions[-1] + 1)) and versions[-1] == (await _state(pg, w.a)).state_version
    # concurrent workers: exactly one claims the run
    fake, clock = FakeTL([tl_pos("101")]), Clock()
    results = await asyncio.gather(*(_cycle(pg, w.a, fake, clock, owner=f"w{i}") for i in range(4)))
    assert sum(r["outcome"] != "BUSY" for r in results) == 1 and len(fake.calls) == 1


@requires_pg
@pytest.mark.asyncio
async def test_20_unsupported_provider_fails_closed(pg, fast):
    w = await _tl_world(pg, provider="MT5")
    await _snap(pg, w.a, "100000", "94000")
    run = await _run(pg, w.a)
    assert run.status == "UNSUPPORTED" and "manually" in run.manual_reason
    assert await _ps().due_protection_ids(pg) == []                                   # never "completes"
    st = await _state(pg, w.a)
    assert st.status == "BREACHED" and st.protection_status == "UNSUPPORTED"
    assert "FUNDED_PROTECTION_MANUAL_REQUIRED" in await _notifications(pg, w.owner)


@requires_pg
@pytest.mark.asyncio
async def test_one_account_timeout_never_blocks_another(pg, fast):
    from sqlalchemy import select
    from app.db.models import BrokerAccount
    w = await _tl_world(pg)
    await _snap(pg, w.a, "100000", "94000")
    await _snap(pg, w.b, "100000", "94000")
    slow, quick = FakeTL([tl_pos("101")]), FakeTL([tl_pos("201")])
    slow.hang = True
    async with pg() as db:
        ids = {b.id: b for b in (await db.execute(select(BrokerAccount))).scalars().all()}
    out = await _ps().run_due_once(pg, owner="w", adapter_factory=lambda b, db: slow if b.id == w.a else quick)
    outcomes = {k: v["outcome"] for k, v in out["results"].items()}
    run_b = await _run(pg, w.b)
    assert outcomes[str(run_b.id)] == "SENT" and quick.calls == [("CLOSE", "201", "1")]
    assert outcomes[str((await _run(pg, w.a)).id)] == "ERROR" and ids


@requires_pg
@pytest.mark.asyncio
async def test_pass_ready_flow_and_manual_official_confirmation(pg, fast):
    from sqlalchemy import update
    from app.db.models import FundedBrokerAccountState
    from app.services.live import funded_account_state_service as svc
    w = await _tl_world(pg)
    st = await _state(pg, w.a)
    rules = {**st.phase_rules_snapshot, "profit_target_pct": "0.08", "minimum_trading_days": 1}
    profile = {**st.profile_snapshot, "profile": {**st.profile_snapshot["profile"],
                                                  "rules_json": {"rule_timezone": "UTC", "profit_target_metric": "BALANCE"}}}
    async with pg() as db:  # test setup only: Core update bypasses the frozen-rules ORM guard
        await db.execute(update(FundedBrokerAccountState).where(FundedBrokerAccountState.broker_account_id == w.a)
                         .values(phase_rules_snapshot=rules, profile_snapshot=profile))
        await db.commit()
    assert (await _snap(pg, w.a, "108000", "108000")).outcome == "TARGET_PENDING_QUALIFICATION"
    assert await _run(pg, w.a) is None
    await _reconcile(pg, w.a, positions=[{"broker_position_id": "101", "symbol": "EURUSD", "side": "buy", "qty": "1",
                                          "quantity_unit": "LOTS", "entry_price": "1.1", "stop_loss": "1.09",
                                          "unrealized_pnl": "0"}])
    assert (await _state(pg, w.a)).trading_days == 1
    assert (await _snap(pg, w.a, "108000", "108050")).outcome == "PASS_READY"
    async with pg() as db:
        with pytest.raises(svc.FundedAccountStateError):                               # not flat yet
            await svc.confirm_official_pass_for_account(db, broker_account_id=w.a, user_id=w.owner)
    fake, clock = FakeTL([tl_pos("101")]), Clock()
    await _cycle(pg, w.a, fake, clock)
    clock.tick(10)
    assert (await _cycle(pg, w.a, fake, clock))["outcome"] == "VERIFIED_FLAT"
    async with pg() as db:
        with pytest.raises(svc.FundedAccountStateError):                               # foreign user
            await svc.confirm_official_pass_for_account(db, broker_account_id=w.a, user_id=uuid.uuid4())
    async with pg() as db:
        await svc.confirm_official_pass_for_account(db, broker_account_id=w.a, user_id=w.owner, note="portal ok")
        await db.commit()
    async with pg() as db:
        await svc.start_phase_transition_for_account(db, broker_account_id=w.a, user_id=w.owner)
        await db.commit()
    st = await _state(pg, w.a)
    assert st.status == "PHASE_TRANSITION_PENDING" and st.phase_number == 1          # nothing auto-advanced
    types = await _notifications(pg, w.owner)
    for t in ("FUNDED_TARGET_PENDING_QUALIFICATION", "FUNDED_PASS_READY", "FUNDED_PROTECTION_STARTED",
              "FUNDED_PROTECTION_VERIFIED_FLAT", "FUNDED_OFFICIAL_PASS_CONFIRMED"):
        assert types.count(t) == 1, t
    async with pg() as db:
        view = await svc.funded_account_status(db, w.a)
    assert view["protection"]["status"] == "VERIFIED_FLAT" and view["entries_allowed"] is False
