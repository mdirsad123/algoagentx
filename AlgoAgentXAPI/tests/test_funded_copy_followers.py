"""One primary deployment -> many follower accounts, through the REAL execution engine.

A fake TradeLocker adapter stands in for the broker (nothing is sent anywhere); the funded guard,
broker sync, account state, sizing, reservations, locks and dispatch are the production code on a
disposable PostgreSQL schema (FUNDED_STATE_TEST_DATABASE_URL, never a development/production database).
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import uuid
import warnings
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.schema import CreateIndex, CreateTable

from tests.test_funded_reservations_phase1c import DB_URL, _reconcile, now, requires_pg, verified_initialization

API_ROOT = Path(__file__).resolve().parents[1]
pytestmark = [requires_pg, pytest.mark.asyncio]


# --------------------------------------------------------------------------- fake broker


class Account:
    """State of one broker account. Every account is independent."""

    def __init__(self, balance="100000"):
        self.balance, self.equity = D(balance), D(balance)
        self.positions, self.history, self.orders, self.closed = [], [], [], []
        self.fail_reads = False       # broker temporarily unreachable
        self.reject = None            # broker-side rejection message
        self.uncertain = False        # request sent, answer lost
        self.gate = None              # (arrived, release): hold an order inside the broker
        self.max_lot = 50


class FakeTradeLocker:
    def __init__(self, account: Account, label: str):
        self.a, self.label = account, label

    def _read(self):
        if self.a.fail_reads:
            raise ConnectionError("TradeLocker temporarily unavailable (503)")

    async def get_account_info(self):
        self._read()
        return {"connected": True, "balance": str(self.a.balance), "equity": None, "account_equity": str(self.a.equity),
                "free_margin": str(self.a.equity), "currency": "USD", "snapshot_at": now().isoformat(),
                "account_login": self.label, "server": "DEMO", "positions_count": len(self.a.positions)}

    async def get_positions(self, symbol=None):
        self._read()
        return [dict(p) for p in self.a.positions]

    async def get_orders(self):
        self._read()
        return []

    async def get_order_history(self, ids, *, strategy_ids=(), position_ids=()):
        return [o for o in self.a.history if o["id"] in {str(i) for i in ids} or o.get("strategyId") in set(strategy_ids)
                or o.get("positionId") in set(position_ids)]

    def protection_execution_enabled(self):
        return True

    async def _instruments(self):
        return [await self._instrument("EURUSD"), await self._instrument("NAS100")]

    async def _instrument(self, symbol):
        return {"tradableInstrumentId": 88, "name": "NAS100"} if "NAS" in str(symbol) else {"tradableInstrumentId": 77, "name": "EURUSD"}

    async def get_instrument_details(self, symbol):
        if "NAS" in str(symbol):
            return {"name": "NAS100", "lotSize": 1, "lotStep": 0.01, "minLot": 0.01, "maxLot": 50, "quotingCurrency": "USD",
                    "baseCurrency": "USD", "tickSize": [{"leftRangeLimit": 0, "tickSize": 0.1}],
                    "tickCost": [{"leftRangeLimit": 0, "tickCost": 0.1}]}
        return {"name": "EURUSD", "lotSize": 100000, "lotStep": 0.01, "minLot": 0.01, "maxLot": self.a.max_lot,
                "quotingCurrency": "USD", "baseCurrency": "EUR", "tickSize": [{"leftRangeLimit": 0, "tickSize": 0.0001}],
                "tickCost": [{"leftRangeLimit": 0, "tickCost": 10}]}

    async def place_market_order(self, req):
        from app.services.brokers.base import BrokerOrderResult
        from app.services.brokers.request_context import order_request_context
        order_request_context.get().mark_submission()
        self.a.orders.append(req)
        if self.a.gate:
            self.a.gate[0].set()
            await self.a.gate[1].wait()
        if self.a.uncertain:
            return BrokerOrderResult(False, "UNCERTAIN", "answer lost", raw_response={"requires_reconciliation": True})
        if self.a.reject:
            return BrokerOrderResult(False, "ERROR", self.a.reject)
        oid, pid = f"{self.label}{len(self.a.orders)}01", f"{self.label}{len(self.a.orders)}77"
        self.a.history.append({"id": oid, "tradableInstrumentId": 77, "side": req.side.lower(), "type": "market",
                               "status": "Filled", "qty": str(req.qty), "filledQty": str(req.qty), "avgPrice": "1.1000",
                               "positionId": pid, "isOpen": "true", "stopLoss": str(req.stop_loss), "symbol": "EURUSD"})
        self.a.positions.append({"id": pid, "broker_position_id": pid, "tradableInstrumentId": 77, "side": req.side.lower(),
                                 "qty": str(req.qty), "avgPrice": "1.1000", "unrealizedPl": "0", "symbol": "EURUSD",
                                 "openDate": str(int(now().timestamp() * 1000)), "strategyId": None,
                                 "protection": {"status": "VERIFIED", "stop_loss": str(req.stop_loss), "target": str(req.target)}})
        return BrokerOrderResult(True, "PLACED", "accepted", broker_order_id=oid, raw_response={"orderId": oid})

    async def close_position(self, ref, side, qty):
        from app.services.brokers.base import BrokerOrderResult
        self.a.closed.append((ref, side, qty))
        # As TradeLocker reports it: a new market order on the same position; the close call returns no order id.
        self.a.history.append({"id": f"{ref}9", "positionId": str(ref), "isOpen": "false", "status": "Filled", "type": "market",
                               "side": "sell" if str(side).upper() == "LONG" else "buy", "qty": str(qty), "filledQty": str(qty),
                               "avgPrice": "1.1010", "lastModified": str(int(now().timestamp() * 1000)), "symbol": "EURUSD"})
        self.a.positions = [p for p in self.a.positions if p["id"] != str(ref)]
        return BrokerOrderResult(True, "PLACED", "close accepted", broker_order_id=str(ref), raw_response={})


# --------------------------------------------------------------------------- world


SCHEMA = f"followers_{uuid.uuid4().hex[:10]}"     # one disposable schema for this module, emptied before every test


@pytest.fixture(scope="module", autouse=True)
def _drop_schema():
    from sqlalchemy.ext.asyncio import create_async_engine
    yield

    async def drop():
        engine = create_async_engine(DB_URL)
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
        await engine.dispose()
    if DB_URL:
        asyncio.run(drop())


def _create_tables(conn, metadata):
    """create_all, minus foreign keys the old models cannot express: one reference cycle (strategies <-> jobs <->
    credits) and UUID keys onto the VARCHAR performance_metrics.id. Neither involves a live-trading table."""
    cyclic = {"credit_transactions", "job_status", "strategies", "strategy_requests"}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tables = sorted(metadata.sorted_tables, key=lambda t: t.name not in cyclic)
    for enum in {c.type.name: c.type for t in tables for c in t.columns if getattr(c.type, "enums", None)}.values():
        if getattr(enum, "native_enum", False) and enum.name:
            enum.create(conn, checkfirst=False)
    for table in tables:
        keys = [] if table.name in cyclic else [
            c for c in table.foreign_key_constraints if c.referred_table.name != "performance_metrics"]
        conn.execute(CreateTable(table, include_foreign_key_constraints=keys))
        for index in table.indexes:
            conn.execute(CreateIndex(index))


@pytest_asyncio.fixture
async def w(monkeypatch):
    """Primary deployment on account P plus connected, unassigned accounts A, B, C and two funded profiles."""
    import app.main  # noqa: F401
    from app.db.base import Base
    from app.db.models import (BrokerAccount, FundedAccountPhase, FundedAccountProfile, FundedRiskTier, Instrument,
                               Strategy, StrategyDeployment, User)
    from app.services.brokers import factory
    from app.services.funded_backtest.profile_versioning import reset_profile_version_schema_cache_for_tests
    from app.services.live import execution_engine as ee
    from app.services.live import funded_account_state_service as svc
    from app.services.live import funded_copy_service as fcs
    from app.services.live import funded_execution_service as fes
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(DB_URL, pool_size=20, max_overflow=20, connect_args={"server_settings": {"search_path": SCHEMA}})
    async with engine.begin() as conn:
        if not (await conn.execute(text("SELECT to_regnamespace(:s)"), {"s": SCHEMA})).scalar():
            await conn.execute(text(f'CREATE SCHEMA "{SCHEMA}"'))
            await conn.run_sync(_create_tables, Base.metadata)
        await conn.execute(text("TRUNCATE users, instruments, strategies CASCADE"))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    svc._SCHEMA_CACHE.update(ready=False, checked=0.0)
    fcs._SCHEMA.update(ready=False, checked=0.0)
    reset_profile_version_schema_cache_for_tests()

    accounts = {}
    ids = {k: uuid.uuid4() for k in "PABC"}
    labels = dict(zip("PABC", "1234"))

    def adapter(broker, db=None):
        return accounts[str(broker.id)]

    for module in list(sys.modules.values()):
        if getattr(module, "__name__", "").startswith("app.") and "get_broker_adapter" in vars(module):
            monkeypatch.setattr(module, "get_broker_adapter", adapter)
    monkeypatch.setattr(factory, "get_broker_adapter", adapter)
    monkeypatch.setattr(ee, "async_session", Session)
    monkeypatch.setattr(fes, "redis_manager", SimpleNamespace(is_available=False, client=None))

    user = uuid.uuid4()
    async with Session() as db:
        db.add(User(id=user, email=f"u{user.hex[:8]}@t.io", role="admin"))   # admin: subscription gate is not under test
        db.add(Strategy(id="s1", name="S", created_by=user))
        await db.flush()
        for key, acc in ids.items():
            accounts[str(acc)] = FakeTradeLocker(Account(), labels[key])
            db.add(BrokerAccount(id=acc, user_id=user, account_label=f"X{key}", broker_code="TRADELOCKER",
                                 broker_name="TRADELOCKER", status="CONNECTED", mode="DEMO"))

        def profile(name, size, tier, daily="0.05", phases=2):
            row = FundedAccountProfile(id=uuid.uuid4(), user_id=user, name=name, challenge_type="TWO_STEP",
                                       account_size=D(size), account_currency="USD", rules_json={
                                           "rule_timezone": "UTC", "daily_reset_time": "00:00", "profit_target_metric": "BALANCE"})
            for n in range(1, phases + 1):
                row.phases.append(FundedAccountPhase(
                    phase_number=n, phase_name=f"Phase {n}", sequence=n, profit_target_pct=D("0.08"), minimum_trading_days=3,
                    daily_drawdown_pct=D(daily), daily_drawdown_mode="START_OF_DAY_EQUITY",
                    max_drawdown_pct=D("0.10"), max_drawdown_mode="STATIC_INITIAL_BALANCE"))
            row.risk_tiers.append(FundedRiskTier(name="Base", sort_order=1, risk_percent=D(tier)))
            db.add(row)
            return row
        big, small = profile("Big 100k", "100000", "0.01"), profile("Small 25k", "25000", "0.005", daily="0.04")
        db.add(Instrument(symbol="EURUSD", broker_symbol="EURUSD", name="EURUSD", exchange="FX", market="FOREX",
                          quantity_mode="LOTS", tick_size=D("0.0001"), tick_value_per_lot=D("10"), contract_size=D("100000"),
                          price_precision=5, lot_step=D("0.01"), min_lot=D("0.01"), max_lot=D("50"), lot_size=1,
                          account_currency="USD", quote_currency="USD", is_active=True, is_tradeable_live=True,
                          instrument_type="FOREX"))
        await db.flush()
        dep = StrategyDeployment(id=uuid.uuid4(), user_id=user, strategy_id="s1", name="primary", instrument="EURUSD",
                                 broker_symbol="EURUSD", timeframe="5m", mode="DEMO", broker_account_id=ids["P"],
                                 account_policy_type="FUNDED", funded_profile_id=big.id, funded_phase_number=1,
                                 funded_risk_mode="FIXED", funded_fixed_risk_pct=D("0.02"), funded_safety_buffer_pct=D("0"),
                                 status="RUNNING", auto_trade_enabled=True, auto_runner_enabled=True, allow_short=True,
                                 max_open_positions=1, quantity_mode="RISK_BASED",
                                 funded_initialization_json={"status": "READY"})
        from app.services.funded_backtest.snapshots import build_profile_snapshot
        dep.funded_profile_snapshot = build_profile_snapshot(big, big.phases, big.risk_tiers)
        dep.funded_risk_plan_snapshot = dep.funded_profile_snapshot["risk_tiers"]
        db.add(dep)
        await db.commit()
        await svc.ensure_account_state_for_deployment(db, dep)
        await db.commit()
    world = SimpleNamespace(Session=Session, user=user, ids=ids, dep=dep.id, big=big.id, small=small.id, ee=ee, fcs=fcs, svc=svc,
                            broker={k: accounts[str(v)].a for k, v in ids.items()})
    await activate(world, "P")
    try:
        yield world
    finally:
        await engine.dispose()


async def activate(w, key, balance="100000"):
    """The broker-history worker's job: verify the account, then mark its deployment/follower READY."""
    from app.services.live import funded_initialization_worker as iw
    w.broker[key].balance = w.broker[key].equity = D(balance)
    async with w.Session() as db:
        res = await w.svc.record_verified_broker_snapshot(db, broker_account_id=w.ids[key], balance=balance, equity=balance,
                                                          snapshot_at=now(), currency="USD",
                                                          initialization=verified_initialization(balance))
        assert res.outcome == "ACTIVATED", res
        state = await w.svc._lock_state(db, w.ids[key])
        await iw._write_init_for_assignment(db, state, {"status": "READY"})
        await db.commit()
    await _reconcile(w.Session, w.ids[key])


def spec(w, key, profile=None, *, phase=1, mode="DYNAMIC", fixed=None, buffer="0", cap=None):
    return dict(broker_account_id=w.ids[key], funded_profile_id=profile or w.big, funded_phase_number=phase,
                funded_risk_mode=mode, funded_fixed_risk_pct=D(fixed) if fixed else None,
                funded_safety_buffer_pct=D(buffer), funded_configured_max_risk_pct=D(cap) if cap else None)


async def save(w, *specs):
    from app.db.models import StrategyDeployment
    from app.services.live.funded_follower_setup import save_followers
    async with w.Session() as db:
        rows = await save_followers(db, await db.get(StrategyDeployment, w.dep), list(specs))
        await db.commit()
        return rows


async def signal(w, kind="BUY", *, minutes_ago=5):
    from app.db.models import LiveSignal
    sl, tp = ("1.0950", "1.1100") if kind == "BUY" else ("1.1050", "1.0900")
    async with w.Session() as db:
        row = LiveSignal(id=uuid.uuid4(), deployment_id=w.dep, user_id=w.user, strategy_id="s1", source="ENGINE", symbol="EURUSD",
                         timeframe="5m", signal_type=kind, price=D("1.1000"), status="RECEIVED",
                         candle_time=now() - timedelta(minutes=minutes_ago),
                         raw_payload={"strategy_stop_loss": sl, "strategy_target": tp})
        db.add(row)
        await db.commit()
        return row.id


async def execute(w, signal_id):
    """What the strategy runner does with a saved signal."""
    from app.db.models import LiveSignal, StrategyDeployment
    async with w.Session() as db:
        dep, sig = await db.get(StrategyDeployment, w.dep), await db.get(LiveSignal, signal_id)
        order = await w.ee.execute_signal(db, dep, sig)
        await db.commit()
        return order, sig


async def dispatches(w):
    from app.db.models import FundedCopyDispatch
    names = {v: k for k, v in w.ids.items()}
    async with w.Session() as db:
        return {names[r.target_broker_account_id]: r for r in (await db.execute(select(FundedCopyDispatch))).scalars().all()}


async def dispatches_for(w, key):
    from app.db.models import FundedCopyDispatch
    async with w.Session() as db:
        return (await db.execute(select(FundedCopyDispatch).where(FundedCopyDispatch.target_broker_account_id == w.ids[key])
                                 .order_by(FundedCopyDispatch.created_at))).scalars().all()


async def history(w):
    async with w.Session() as db:
        return {r["broker_label"][-1]: r for r in await w.fcs.dispatch_history(db, w.dep)}


async def count(w, model):
    async with w.Session() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar()


async def two_followers(w):
    """A: own 100k profile, DYNAMIC 1%. B: own 25k profile, FIXED 0.4%."""
    await save(w, spec(w, "A"), spec(w, "B", w.small, mode="FIXED", fixed="0.004"))
    await activate(w, "A")
    await activate(w, "B", "25000")


# --------------------------------------------------------------------------- saving


async def test_saving_followers_creates_configuration_only(w):
    from app.db.models import FundedBrokerAccountState, FundedCopyFollower, StrategyDeployment
    rows = await save(w, spec(w, "A"), spec(w, "B", w.small, phase=2, mode="FIXED", fixed="0.004", buffer="0.1", cap="0.01"))
    assert len(rows) == 2
    assert await count(w, StrategyDeployment) == 1 and await count(w, FundedCopyFollower) == 2
    async with w.Session() as db:
        dep = await db.get(StrategyDeployment, w.dep)
        assert (dep.status, dep.auto_trade_enabled, dep.auto_runner_enabled) == ("RUNNING", True, True)   # untouched
        states = {s.broker_account_id: s for s in (await db.execute(select(FundedBrokerAccountState))).unique().scalars()}
        a, b = states[w.ids["A"]], states[w.ids["B"]]
        assert (a.profile_id, a.phase_number, b.profile_id, b.phase_number) == (w.big, 1, w.small, 2)
        assert a.status == b.status == "PENDING_VERIFICATION"        # entries blocked until broker history is verified
        views = {v["broker_label"]: v for v in await w.fcs.follower_views(db, dep)}
        assert views["XB"]["risk_mode"] == "FIXED" and D(views["XB"]["fixed_risk_pct"]) == D("0.004")
        assert views["XA"]["verification_pending"] and views["XA"]["eligible"]


async def test_saving_never_turns_auto_trade_on(w):
    from app.db.models import StrategyDeployment
    async with w.Session() as db:
        (await db.get(StrategyDeployment, w.dep)).auto_trade_enabled = False
        await db.commit()
    await save(w, spec(w, "A"))
    async with w.Session() as db:
        assert (await db.get(StrategyDeployment, w.dep)).auto_trade_enabled is False


async def test_matching_assignment_is_reused_even_with_open_positions(w):
    """Verified account state, its frozen snapshot and its open exposure survive; nothing is duplicated."""
    from app.db.models import FundedBrokerAccountState, LivePosition
    await save(w, spec(w, "A"))
    await activate(w, "A")
    await save(w)                                              # removed: the account keeps its assignment
    async with w.Session() as db:
        db.add(LivePosition(deployment_id=w.dep, user_id=w.user, broker_account_id=w.ids["A"], symbol="EURUSD", side="LONG",
                            qty=D("1"), avg_entry_price=D("1.1"), status="OPEN", broker_position_id="900"))
        before = (await w.svc._lock_state(db, w.ids["A"])).state_version
        await db.commit()
    row, = await save(w, spec(w, "A", mode="FIXED", fixed="0.005"))
    assert row.enabled and row.funded_initialization_json["status"] == "READY"
    async with w.Session() as db:
        state = await w.svc._lock_state(db, w.ids["A"])
        assert state.status == "ACTIVE" and state.state_version == before
        assert (await db.execute(select(func.count()).select_from(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == w.ids["A"]))).scalar() == 1


async def test_released_account_with_stale_or_real_open_positions_can_be_saved_again(w):
    """Production 2026-12-13: a released account's frozen snapshot still said "1 open position"."""
    from app.db.models import BrokerAccount, FundedBrokerAccountState, LivePosition
    from app.services.live.account_snapshot_service import tradelocker_snapshot_targets
    await save(w, spec(w, "A"))
    await activate(w, "A")
    await save(w)

    async def snapshot(at):
        async with w.Session() as db:
            (await db.get(BrokerAccount, w.ids["A"])).metadata_json = {"account_snapshot": {
                "snapshot_at": at.isoformat(), "positions_count": "1", "balance": "100000"}}
            await db.commit()

    async def release():
        async with w.Session() as db:
            await w.svc.release_funded_assignment(db, broker_account_id=w.ids["A"], user_id=w.user, reason="test")
            await db.commit()
    await snapshot(now())
    with pytest.raises(w.svc.FundedAccountStateError, match="1 open position"):      # a current read still protects release
        await release()
    await snapshot(now() - timedelta(days=3))
    await release()                                                                   # an old one is not evidence
    async with w.Session() as db:
        assert w.ids["A"] in {a.id for a in await tradelocker_snapshot_targets(db)}    # and it keeps being refreshed
        db.add(LivePosition(deployment_id=w.dep, user_id=w.user, broker_account_id=w.ids["A"], symbol="EURUSD", side="LONG",
                            qty=D("1"), avg_entry_price=D("1.1"), status="OPEN", broker_position_id="900"))
        (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == w.ids["A"]))).unique().scalar_one().open_exposure_risk = D("500")
        await db.commit()
    await snapshot(now())
    row, = await save(w, spec(w, "A", w.small))                                        # really open: saved all the same
    assert row.enabled
    async with w.Session() as db:
        state = await w.svc._lock_state(db, w.ids["A"])
        assert (state.status, state.profile_id, state.open_exposure_risk) == ("PENDING_VERIFICATION", w.small, D("500"))
    await execute(w, await signal(w))
    assert not w.broker["A"].orders                                                    # unverified: saved, never traded


async def test_save_is_atomic_and_reports_each_follower(w):
    from app.db.models import BrokerAccount, FundedCopyFollower
    from app.services.live.funded_follower_setup import FollowerConfigError
    await save(w, spec(w, "A"))
    await activate(w, "A")
    with pytest.raises(FollowerConfigError) as err:              # C is offline; B is fine
        async with w.Session() as db:
            (await db.get(BrokerAccount, w.ids["C"])).status = "DISCONNECTED"
            await db.commit()
        await save(w, spec(w, "C"), spec(w, "B"))
    assert [bool(r["reasons"]) for r in err.value.results] == [True, False]
    assert "not CONNECTED" in err.value.results[0]["reasons"][0]
    assert await count(w, FundedCopyFollower) == 1
    for bad in (spec(w, "P"), spec(w, "B", mode="FIXED", fixed="0.0201"), spec(w, "B", cap="0.03")):
        with pytest.raises(FollowerConfigError):
            await save(w, bad)
    with pytest.raises(FollowerConfigError):
        await save(w, spec(w, "B"), spec(w, "B"))


async def test_a_broken_existing_follower_never_blocks_saving_another(w):
    from app.db.models import BrokerAccount
    await save(w, spec(w, "A"))
    async with w.Session() as db:
        (await db.get(BrokerAccount, w.ids["A"])).status = "DISCONNECTED"
        await db.commit()
    assert len(await save(w, spec(w, "A"), spec(w, "B"))) == 2


async def test_one_account_can_follow_two_primaries_with_one_state(w):
    from app.db.models import FundedBrokerAccountState, StrategyDeployment
    from app.services.live.funded_follower_setup import save_followers
    await save(w, spec(w, "A"))
    async with w.Session() as db:
        second = StrategyDeployment(id=uuid.uuid4(), user_id=w.user, strategy_id="s1", name="p2", instrument="EURUSD", timeframe="5m",
                                    mode="DEMO", broker_account_id=w.ids["C"], account_policy_type="FUNDED",
                                    funded_profile_id=w.big, funded_phase_number=1)
        db.add(second)
        await db.commit()
        await save_followers(db, second, [spec(w, "A")])
        await db.commit()
        row, = await save_followers(db, second, [spec(w, "A", w.small)])   # in use: the account keeps its one profile
        assert row.funded_profile_id == w.big
        await db.commit()
    assert await count(w, FundedBrokerAccountState) == 2          # P and A
    row, = await save(w, spec(w, "A", w.small))                    # also from the first primary, while the second uses it
    assert row.funded_profile_id == w.big


async def test_unused_unverified_account_takes_the_newly_selected_profile(w):
    await save(w, spec(w, "A"))
    row, = await save(w, spec(w, "A", w.small))
    assert row.funded_profile_id == w.small
    async with w.Session() as db:
        assert (await w.svc._lock_state(db, w.ids["A"])).profile_id == w.small


@pytest.fixture
def _allowed(monkeypatch):
    from app.api.v1 import live_deployments as ld

    async def allowed(*a, **k):
        return None
    monkeypatch.setattr(ld, "require_active_paid_subscription_for_funded_live_trading", allowed)
    return ld


async def test_primary_account_of_another_deployment_can_follow_with_any_selected_profile(worker_session, _allowed):
    """X479: NAS100's primary on one profile, added as a follower of the other market with another profile."""
    from app.db.models import FundedRiskReservation, Instrument, LivePosition, StrategyDeployment
    from app.schemas.live_trading import FundedFollowerSpec, FundedFollowersUpdate
    from app.services.funded_backtest.snapshots import build_profile_snapshot
    from app.services.live.broker_sync_service import sync_deployment_broker_state
    from app.services.live.funded_guard_service import validate_funded_profile_for_user
    w, user = worker_session, {"id": str(worker_session.user), "user_id": str(worker_session.user), "sub": str(worker_session.user), "role": "admin"}
    async with w.Session() as db:
        db.add(Instrument(symbol="NAS100", broker_symbol="NAS100", name="NAS100", exchange="CFD", market="INDEX", quantity_mode="LOTS",
                          tick_size=D("0.1"), tick_value_per_lot=D("0.1"), contract_size=D("1"), price_precision=1, lot_step=D("0.01"),
                          min_lot=D("0.01"), max_lot=D("50"), lot_size=1, account_currency="USD", quote_currency="USD",
                          is_active=True, is_tradeable_live=True, instrument_type="INDEX"))
        nas = StrategyDeployment(id=uuid.uuid4(), user_id=w.user, strategy_id="s1", name="nas", instrument="NAS100", broker_symbol="NAS100",
                                 timeframe="5m", mode="DEMO", broker_account_id=w.ids["A"], account_policy_type="FUNDED",
                                 funded_profile_id=w.small, funded_phase_number=1, funded_risk_mode="DYNAMIC", status="RUNNING",
                                 auto_trade_enabled=True, funded_initialization_json={"status": "READY"})
        nas.funded_profile_snapshot = build_profile_snapshot(*await validate_funded_profile_for_user(db, w.small, w.user))
        db.add(nas)
        await db.flush()
        await w.svc.ensure_account_state_for_deployment(db, nas)
        await db.commit()
    w.broker["A"].positions.append({"id": "900", "broker_position_id": "900", "tradableInstrumentId": 88, "side": "buy", "qty": "1",
                                    "avgPrice": "20000", "unrealizedPl": "0", "symbol": "NAS100", "strategyId": None,
                                    "openDate": str(int(now().timestamp() * 1000)),
                                    "protection": {"status": "VERIFIED", "stop_loss": "19950", "target": None}})
    await activate(w, "A", "25000")
    async with w.Session() as db:
        check = (await _allowed.check_funded_follower(w.dep, FundedFollowerSpec(**spec(w, "A")), db=db, current_user=user))["data"]
        assert check["ready"] and check["existing_assignment"] == {"profile_name": "Small 25k", "phase_number": 1}
        same = (await _allowed.check_funded_follower(w.dep, FundedFollowerSpec(**spec(w, "A", w.small)), db=db, current_user=user))["data"]
        assert same["ready"] and same["existing_assignment"] is None
        out = await _allowed.save_deployment_funded_followers(
            w.dep, FundedFollowersUpdate(followers=[spec(w, "A"), spec(w, "B")]), db=db, current_user=user)
        view = out["data"]["followers"][0]
        assert (view["profile_name"], view["account_status"], view["eligible"]) == ("Small 25k", "ACTIVE", True)
        state = await w.svc._lock_state(db, w.ids["A"])
        assert (state.status, state.profile_id) == ("ACTIVE", w.small)        # the other deployment's limits are untouched
    await _fill(w)
    await execute(w, await signal(w))
    order, = w.broker["A"].orders
    assert (await dispatches(w))["A"].status == "SUBMITTED"
    # 0.5% of 25,000 (the account's own profile tier) over a 50-pip stop; not the selected profile's 1%.
    assert D(str(order.qty)) == D("0.25")
    await _fill(w)
    async with w.Session() as db:
        await sync_deployment_broker_state(db, nas.id)
        await db.commit()
        owner = {p.symbol: p.deployment_id for p in (await db.execute(select(LivePosition).where(
            LivePosition.broker_account_id == w.ids["A"], LivePosition.status == "OPEN"))).scalars().all()}
        assert owner == {"EURUSD": w.dep, "NAS100": nas.id}                   # each market stays on its own deployment
        assert (await db.execute(select(FundedRiskReservation.deployment_id).where(
            FundedRiskReservation.broker_account_id == w.ids["A"]))).scalars().all() == [w.dep]
    await execute(w, await signal(w, "EXIT", minutes_ago=4))
    assert [p["symbol"] for p in w.broker["A"].positions] == ["NAS100"]       # the exit closes only its own market


# --------------------------------------------------------------------------- execution


async def test_one_signal_reaches_every_account_with_its_own_risk_and_lot(w):
    from app.db.models import FundedLiveState, LiveOrder, LiveSignal, StrategyDeployment
    await two_followers(w)
    order, sig = await execute(w, await signal(w))
    assert order is not None and order.status == "PLACED", sig.rejection_reason
    # 50 pips = $500/lot. Primary 2% of 100k = 4 lots, A 1% of 100k = 2 lots, B 0.4% of 25k = 0.2 lots.
    lots = {k: [D(str(o.qty)) for o in w.broker[k].orders] for k in "PAB"}
    assert lots == {"P": [D("4")], "A": [D("2")], "B": [D("0.2")]}
    assert {k: r.status for k, r in (await dispatches(w)).items()} == {"A": "SUBMITTED", "B": "SUBMITTED"}
    async with w.Session() as db:
        rows = (await db.execute(select(LiveOrder))).scalars().all()
        assert {r.deployment_id for r in rows} == {w.dep} and len({r.broker_account_id for r in rows}) == 3
        assert len({r.client_order_id for r in rows}) == len({r.broker_order_id for r in rows}) == 3
        # The primary's own guard row is not overwritten by a follower's balance.
        state = (await db.execute(select(FundedLiveState))).scalar_one()
        assert state.last_balance == D("100000")
    assert await count(w, StrategyDeployment) == 1 and await count(w, LiveSignal) == 1
    view = await history(w)
    assert (view["B"]["risk_mode"], D(view["B"]["risk_pct"]), D(view["B"]["quantity"])) == ("FIXED", D("0.004"), D("0.2"))
    assert (view["A"]["risk_mode"], D(view["A"]["risk_pct"])) == ("DYNAMIC", D("0.01"))
    assert view["A"]["broker_order_id"] and view["A"]["broker_order_id"] != view["B"]["broker_order_id"]


async def test_configured_cap_and_drawdown_budget_shrink_only_that_follower(w):
    await save(w, spec(w, "A", mode="FIXED", fixed="0.02", cap="0.003"), spec(w, "B", mode="FIXED", fixed="0.02", buffer="0.5"))
    await activate(w, "A")
    await activate(w, "B")
    w.broker["B"].equity = D("96000")      # $1,000 above its daily floor; the 50% buffer leaves $500
    await execute(w, await signal(w))
    assert [D(str(o.qty)) for o in w.broker["A"].orders] == [D("0.6")]
    assert [D(str(o.qty)) for o in w.broker["B"].orders] == [D("1")]


@pytest.mark.parametrize("failure", ["offline", "broker_reject", "volume", "disconnected", "breach", "uncertain"])
async def test_one_follower_failure_never_stops_the_others(w, failure):
    from app.db.models import BrokerAccount
    await two_followers(w)
    a = w.broker["A"]
    if failure == "offline":
        a.fail_reads = True
    elif failure == "broker_reject":
        a.reject = "Not enough margin to open the position"
    elif failure == "volume":
        a.max_lot = 1
    elif failure == "breach":
        a.equity = D("94000")               # below the 95,000 daily floor
    elif failure == "uncertain":
        a.uncertain = True
    elif failure == "disconnected":
        async with w.Session() as db:
            (await db.get(BrokerAccount, w.ids["A"])).status = "DISCONNECTED"
            await db.commit()
    order, _ = await execute(w, await signal(w))
    assert order.status == "PLACED" and len(w.broker["B"].orders) == 1
    rows = await dispatches(w)
    assert rows["B"].status == "SUBMITTED"
    expected = {"offline": "RETRY", "broker_reject": "REJECTED", "volume": "REJECTED", "disconnected": "SKIPPED",
                "breach": "REJECTED", "uncertain": "UNKNOWN"}[failure]
    assert rows["A"].status == expected, rows["A"].reason
    needle = {"offline": "temporarily unavailable", "broker_reject": "Not enough margin", "volume": "outside TradeLocker limits",
              "disconnected": "not CONNECTED", "breach": "", "uncertain": "reconcile"}[failure]
    assert needle in rows["A"].reason
    assert len(a.orders) == (1 if failure in ("broker_reject", "uncertain") else 0)
    if failure == "breach":
        async with w.Session() as db:
            assert (await w.svc._lock_state(db, w.ids["A"])).status in ("BREACHED", "DAY_PAUSED")
            assert (await w.svc._lock_state(db, w.ids["P"])).status == "ACTIVE"


async def test_offline_follower_is_retried_and_then_trades_once(w):
    from app.db.models import FundedCopyDispatch
    await two_followers(w)
    w.broker["A"].fail_reads = True
    await execute(w, await signal(w))
    assert (await dispatches(w))["A"].status == "RETRY" and not w.broker["A"].orders
    w.broker["A"].fail_reads = False
    async with w.Session() as db:
        await db.execute(FundedCopyDispatch.__table__.update().values(next_attempt_at=now() - timedelta(seconds=1)))
        await db.commit()
    for _ in range(2):                                  # the reconcile worker's loop
        await w.fcs.run_due_dispatches(w.Session, owner="worker")
    assert (await dispatches(w))["A"].status == "SUBMITTED"
    assert [len(w.broker[k].orders) for k in "PAB"] == [1, 1, 1]


@pytest.mark.parametrize("failure", ["reject", "offline", "breach"])
async def test_primary_failure_does_not_gate_followers(w, failure):
    """Policy: a follower acts on the strategy signal, never on the primary's fill."""
    await two_followers(w)
    p = w.broker["P"]
    if failure == "reject":
        p.reject = "Market closed for this account"
    elif failure == "offline":
        p.fail_reads = True
    else:
        p.equity = D("94000")
    await execute(w, await signal(w))
    assert [len(w.broker[k].orders) for k in "AB"] == [1, 1]
    assert {r.status for r in (await dispatches(w)).values()} == {"SUBMITTED"}


async def test_target_reached_and_unverified_followers_are_not_traded(w):
    await save(w, spec(w, "A"), spec(w, "B"), spec(w, "C"))
    await activate(w, "A")
    await activate(w, "B")                              # C stays PENDING_VERIFICATION
    async with w.Session() as db:
        state = await w.svc._lock_state(db, w.ids["A"])
        state.status, state.target_reached_at = "TARGET_REACHED", now()
        await db.commit()
    await execute(w, await signal(w))
    rows = await dispatches(w)
    assert {k: r.status for k, r in rows.items()} == {"A": "SKIPPED", "B": "SUBMITTED", "C": "SKIPPED"}
    assert "TARGET_REACHED" in rows["A"].reason and "synchronizing" in rows["C"].reason


@pytest.mark.parametrize("change,reason", [({"auto_trade_enabled": False}, "Auto Trade"), ({"status": "STOPPED"}, "STOPPED")])
async def test_auto_trade_off_or_stopped_primary_sends_nothing_to_followers(w, change, reason):
    from app.db.models import StrategyDeployment
    await two_followers(w)
    async with w.Session() as db:
        dep = await db.get(StrategyDeployment, w.dep)
        for k, v in change.items():
            setattr(dep, k, v)
        await db.commit()
    await execute(w, await signal(w))
    assert not any(w.broker[k].orders for k in "PAB")
    assert all(r.status == "SKIPPED" and reason in r.reason for r in (await dispatches(w)).values())


async def test_duplicate_signal_restart_and_concurrent_workers_send_one_order(w):
    from app.db.models import FundedCopyDispatch
    await two_followers(w)
    sig = await signal(w)
    await execute(w, sig)
    await execute(w, sig)                               # reclaimed candle / duplicate delivery
    async with w.Session() as db:                       # a worker died after sending: its row is still RUNNING
        await db.execute(FundedCopyDispatch.__table__.update().values(
            status="RUNNING", lease_owner="dead", lease_until=now() - timedelta(minutes=1)))
        await db.commit()
    await asyncio.gather(*(w.fcs.run_due_dispatches(w.Session, owner=f"w{i}") for i in range(3)))
    assert [len(w.broker[k].orders) for k in "PAB"] == [1, 1, 1]
    rows = await dispatches(w)
    assert len(rows) == 2 and {r.status for r in rows.values()} == {"SUBMITTED"}


async def test_crash_before_any_order_is_retried_exactly_once(w):
    """Dispatch rows committed, process died before executing: recovery executes them once."""
    from app.db.models import LiveSignal, StrategyDeployment
    await two_followers(w)
    sig = await signal(w)
    async with w.Session() as db:
        await w.fcs.prepare_dispatches(db, await db.get(StrategyDeployment, w.dep), await db.get(LiveSignal, sig))
        await db.commit()
    await asyncio.gather(*(w.fcs.run_due_dispatches(w.Session, owner=f"w{i}") for i in range(3)))
    assert [len(w.broker[k].orders) for k in "AB"] == [1, 1]


async def test_expired_signal_is_never_sent_late(w):
    from app.db.models import LiveSignal, StrategyDeployment
    await two_followers(w)
    sig = await signal(w, minutes_ago=30)
    async with w.Session() as db:
        await w.fcs.prepare_dispatches(db, await db.get(StrategyDeployment, w.dep), await db.get(LiveSignal, sig))
        await db.commit()
    await w.fcs.run_due_dispatches(w.Session, owner="w")
    assert {r.status for r in (await dispatches(w)).values()} == {"EXPIRED"} and not w.broker["A"].orders


async def test_accounts_execute_at_the_same_time(w):
    """All three orders are inside the broker together; a sequential fan-out would never get there."""
    await two_followers(w)
    release = asyncio.Event()
    for key in "PAB":
        w.broker[key].gate = (asyncio.Event(), release)
    task = asyncio.create_task(execute(w, await signal(w)))
    await asyncio.wait_for(asyncio.gather(*(w.broker[k].gate[0].wait() for k in "PAB")), timeout=20)
    release.set()
    await task
    assert [len(w.broker[k].orders) for k in "PAB"] == [1, 1, 1]


# --------------------------------------------------------------------------- positions, exits, reconciliation


async def _fill(w):
    """Broker fills become positions through the reconcile worker, for the primary and each follower."""
    from app.services.live import live_reconcile_worker as lrw
    from app.services.live.broker_sync_service import sync_deployment_broker_state
    async with w.Session() as db:
        await sync_deployment_broker_state(db, w.dep)
    worker = object.__new__(lrw.LiveReconcileWorker)
    worker._semaphore, worker._tl_next_poll, worker._tl_error_count = asyncio.Semaphore(4), {}, {}
    return await worker._sync_funded_followers()


@pytest.fixture
def worker_session(w, monkeypatch):
    from app.services.live import live_reconcile_worker as lrw
    monkeypatch.setattr(lrw, "async_session", w.Session)
    monkeypatch.setattr(lrw, "redis_manager", SimpleNamespace(client=None))
    return w


async def test_follower_positions_show_on_the_primary_and_exit_closes_each_account(worker_session):
    from app.db.models import FundedAccountExposure, LivePosition, StrategyDeployment
    w = worker_session
    await two_followers(w)
    await execute(w, await signal(w))
    w.broker["A"].positions[0]["unrealizedPl"] = "125.50"
    async with w.Session() as db:                       # a stopped primary must not freeze follower truth
        (await db.get(StrategyDeployment, w.dep)).status = "PAUSED"
        await db.commit()
    assert await _fill(w) == 2
    async with w.Session() as db:
        positions = (await db.execute(select(LivePosition))).scalars().all()
        assert {p.deployment_id for p in positions} == {w.dep} and {p.broker_account_id for p in positions} == {w.ids[k] for k in "PAB"}
        exposure = (await db.execute(select(FundedAccountExposure.broker_account_id).where(FundedAccountExposure.status == "OPEN"))).scalars().all()
        assert set(exposure) == {w.ids[k] for k in "PAB"}   # each account's own funded exposure
        dep = await db.get(StrategyDeployment, w.dep)
        views = {v["broker_label"]: v for v in await w.fcs.follower_views(db, dep)}
        assert (views["XA"]["open_positions"], D(views["XA"]["open_pnl"])) == (1, D("125.50"))
        dep.status = "RUNNING"
        await db.commit()
    view = await history(w)
    assert view["A"]["order_status"] == "FILLED" and view["A"]["broker_position_id"] == w.broker["A"].positions[0]["id"]
    assert view["A"]["position_status"] == "OPEN" and D(view["A"]["pnl"]) == D("125.50")

    await save(w, spec(w, "B", w.small, mode="FIXED", fixed="0.004"))      # A removed while its position is open
    await execute(w, await signal(w, "EXIT"))
    assert [len(w.broker[k].closed) for k in "PAB"] == [1, 1, 1]           # the strategy's exit still reaches A
    await execute(w, await signal(w, "BUY", minutes_ago=4))
    assert len(w.broker["A"].orders) == 1                                   # but no new entry


async def test_follower_breach_closes_only_that_account(worker_session):
    """The account protection worker covers followers: a breach flattens that account, never the primary's."""
    from app.db.models import FundedAccountProtection, StrategyDeployment
    from app.services.live import funded_protection_service as prot
    w = worker_session
    await two_followers(w)
    await execute(w, await signal(w))
    w.broker["A"].equity = D("94000")
    await _fill(w)
    async with w.Session() as db:
        runs = (await db.execute(select(FundedAccountProtection))).scalars().all()
        assert {r.broker_account_id for r in runs} == {w.ids["A"]}
        assert (await w.svc._lock_state(db, w.ids["P"])).status == "ACTIVE"
        assert (await db.get(StrategyDeployment, w.dep)).status == "RUNNING"
    await prot.run_due_once(w.Session, owner="t")
    assert [len(w.broker[k].closed) for k in "PAB"] == [0, 1, 0]
    await execute(w, await signal(w, minutes_ago=4))
    assert len(w.broker["A"].orders) == 1 and (await dispatches_for(w, "A"))[-1].status == "SKIPPED"


async def test_pre_existing_exposure_is_valued_when_ordering_not_when_saving(worker_session):
    w = worker_session
    w.broker["A"].positions.append({"id": "555", "broker_position_id": "555", "tradableInstrumentId": 77, "side": "buy", "qty": "9",
                                    "avgPrice": "1.1000", "unrealizedPl": "0", "symbol": "EURUSD", "strategyId": None,
                                    "openDate": str(int(now().timestamp() * 1000)),
                                    "protection": {"status": "VERIFIED", "stop_loss": "1.0950", "target": None}})
    await save(w, spec(w, "A"), spec(w, "B"))            # saved although A holds 9 lots ($4,500 at risk)
    await activate(w, "A")
    await activate(w, "B")
    await execute(w, await signal(w))
    assert not w.broker["A"].orders and len(w.broker["B"].orders) == 1
    assert (await dispatches(w))["A"].status == "REJECTED"


# --------------------------------------------------------------------------- broker-history worker


async def test_initialization_worker_finds_follower_accounts(w):
    from app.services.live import funded_initialization_worker as iw
    await save(w, spec(w, "A"))
    async with w.Session() as db:
        state, follower, broker = await iw._pending_candidate(db, now())
        assert state.broker_account_id == w.ids["A"] == broker.id and follower.source_deployment_id == w.dep
        await iw._mark_initialization(db, state, "SYNC_PENDING", "rate limit", "TRADELOCKER", 1, now(), retry=True)
        await db.commit()
        assert (await iw._pending_candidate(db, now()))[0] is None       # backoff respected
    await activate(w, "A")
    async with w.Session() as db:
        state = await w.svc._lock_state(db, w.ids["A"])
        blockers = await w.svc.assignment_release_blockers(db, state)
        assert any("follower" in b for b in blockers)                      # in use: cannot be released underneath
        await iw._mark_daily_status(db, state, "READY", "ok", "TRADELOCKER", 1, now(), retry=False)
        await db.commit()
        follower = await iw._assignment(db, state)
        assert follower.funded_initialization_json["status"] == "READY" and follower.funded_initialization_json["daily_sync"]


# --------------------------------------------------------------------------- API


async def test_api_save_list_and_legacy_clone_guard(w, monkeypatch):
    from fastapi import HTTPException
    from app.api.v1 import live_deployments as ld
    from app.db.models import FundedCopyFollower, StrategyDeployment
    from app.schemas.live_trading import FundedFollowersUpdate
    async def allowed(*a, **k):
        return None
    for gate in ("require_active_paid_subscription_for_funded_live_trading", "require_active_subscription_for_live_trading"):
        monkeypatch.setattr(ld, gate, allowed)      # billing is not under test
    user = {"id": str(w.user), "user_id": str(w.user), "sub": str(w.user), "role": "admin"}
    async with w.Session() as db:
        body = FundedFollowersUpdate(followers=[spec(w, "A"), spec(w, "B", mode="FIXED", fixed="0.005")])
        out = await ld.save_deployment_funded_followers(w.dep, body, db=db, current_user=user)
        assert [f["broker_label"] for f in out["data"]["followers"]] == ["XA", "XB"]
        with pytest.raises(HTTPException) as err:
            await ld.save_deployment_funded_followers(w.dep, FundedFollowersUpdate(followers=[spec(w, "P")]), db=db, current_user=user)
        assert err.value.status_code == 400 and err.value.detail["results"][0]["reasons"]
        assert len((await ld.get_deployment_funded_followers(w.dep, db=db, current_user=user))["data"]["followers"]) == 2
        # A follower deployment left over from the old workflow must not start its own strategy.
        clone = StrategyDeployment(id=uuid.uuid4(), user_id=w.user, strategy_id="s1", name="old clone", instrument="EURUSD",
                                   timeframe="5m", mode="DEMO", broker_account_id=w.ids["A"], account_policy_type="FUNDED")
        db.add(clone)
        await db.flush()
        (await db.execute(select(FundedCopyFollower).where(FundedCopyFollower.broker_account_id == w.ids["A"]))).scalar_one().target_deployment_id = clone.id
        await db.commit()
        with pytest.raises(HTTPException, match="follower"):
            await ld.enable_deployment_auto_runner(clone.id, db=db, current_user=user)
        # Deleting that clone keeps the follower.
        await db.execute(text("DELETE FROM strategy_deployments WHERE id = :i"), {"i": clone.id})
        await db.commit()
    assert await count(w, FundedCopyFollower) == 2


# --------------------------------------------------------------------------- migration


def _migration():
    path = API_ROOT / "alembic" / "versions" / "20270107_funded_copy_follower_accounts.py"
    module = importlib.util.module_from_spec(importlib.util.spec_from_file_location("m20270107", path))
    module.__spec__.loader.exec_module(module)
    return module


async def _migrate(w, direction):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    module = _migration()

    def run(conn):
        with Operations.context(MigrationContext.configure(conn)):
            getattr(module, direction)()
    async with w.Session.kw["bind"].begin() as conn:
        await conn.run_sync(run)


@pytest.mark.parametrize("armed", [True, False])
async def test_migration_converts_legacy_clones_and_round_trips(w, armed):
    from app.db.models import FundedCopyDispatch, FundedCopyFollower, StrategyDeployment
    await _migrate(w, "downgrade")
    sig, clone = await signal(w), uuid.uuid4()
    async with w.Session() as db:
        src = await db.get(StrategyDeployment, w.dep)
        db.add(StrategyDeployment(id=clone, user_id=w.user, strategy_id="s1", name="primary -> XA", instrument="EURUSD", timeframe="5m",
                                  mode="DEMO", broker_account_id=w.ids["A"], account_policy_type="FUNDED", funded_profile_id=w.big,
                                  funded_phase_number=1, funded_profile_snapshot=src.funded_profile_snapshot, funded_risk_mode="FIXED",
                                  funded_fixed_risk_pct=D("0.006"), funded_safety_buffer_pct=D("0.05"),
                                  status="RUNNING", auto_trade_enabled=armed, funded_initialization_json={"status": "READY"}))
        await db.flush()
        await db.execute(text("INSERT INTO funded_copy_followers (user_id, source_deployment_id, target_deployment_id) VALUES (:u, :s, :t)"),
                         {"u": w.user, "s": w.dep, "t": clone})
        await db.execute(text("INSERT INTO funded_copy_dispatches (user_id, signal_id, source_deployment_id, target_deployment_id, signal_type, "
                              "status) VALUES (:u, :g, :s, :t, 'BUY', 'SUBMITTED')"), {"u": w.user, "g": sig, "s": w.dep, "t": clone})
        await db.commit()
    await _migrate(w, "upgrade")
    async with w.Session() as db:
        row = (await db.execute(select(FundedCopyFollower))).scalar_one()
        assert (row.broker_account_id, row.funded_profile_id, row.funded_risk_mode, row.funded_fixed_risk_pct, row.target_deployment_id) == (
            w.ids["A"], w.big, "FIXED", D("0.006"), clone)
        assert row.funded_initialization_json == {"status": "READY"} and row.funded_profile_snapshot
        assert row.enabled is armed          # the upgrade never lets an account trade that could not before
        assert (await db.execute(select(FundedCopyDispatch))).scalar_one().target_broker_account_id == w.ids["A"]
        assert (await db.get(StrategyDeployment, clone)) is not None       # the clone itself is left alone
        await db.execute(text("DELETE FROM strategy_deployments WHERE id = :i"), {"i": clone})
        await db.commit()
        assert (await db.execute(select(func.count()).select_from(FundedCopyFollower))).scalar() == 1   # follower + history survive
        assert (await db.execute(select(func.count()).select_from(FundedCopyDispatch))).scalar() == 1
    await _migrate(w, "downgrade")
    await _migrate(w, "upgrade")


async def test_migration_schema_equals_models(w):
    """upgrade() must produce exactly the columns, constraints and indexes the models declare."""
    from sqlalchemy import inspect as sa_inspect

    def describe(conn):
        out, insp = {}, sa_inspect(conn)
        schema = conn.execute(text("SELECT current_schema()")).scalar()
        for table in ("funded_copy_followers", "funded_copy_dispatches"):
            out[table] = (
                {c["name"]: (str(c["type"]), c["nullable"]) for c in insp.get_columns(table, schema=schema)},
                {(u["name"], tuple(u["column_names"])) for u in insp.get_unique_constraints(table, schema=schema)},
                {c["name"] for c in insp.get_check_constraints(table, schema=schema)},
                {(i["name"], tuple(i["column_names"])) for i in insp.get_indexes(table, schema=schema)},
                {(tuple(f["constrained_columns"]), f["referred_table"], f["options"].get("ondelete")) for f in insp.get_foreign_keys(table, schema=schema)})
        return out
    engine = w.Session.kw["bind"]
    async with engine.connect() as conn:
        declared = await conn.run_sync(describe)
    await _migrate(w, "downgrade")
    await _migrate(w, "upgrade")
    async with engine.connect() as conn:
        assert await conn.run_sync(describe) == declared
