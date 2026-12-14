"""Funded V1 Phase 1C: atomic account-wide risk reservations and exposure ledger.

Static tests always run. PostgreSQL tests need FUNDED_STATE_TEST_DATABASE_URL (or
FEATURE_ACCESS_TEST_DATABASE_URL) pointing at a DISPOSABLE database (own schema per test, dropped
afterwards). The Redis restart test also needs FUNDED_STATE_TEST_REDIS_URL / RECOVERY_TEST_REDIS_URL.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

API_ROOT = Path(__file__).resolve().parents[1]
REVISION = "20270102_funded_risk_reservations"
PARENT = "20270101_funded_account_state_events"
DB_URL = os.getenv("FUNDED_STATE_TEST_DATABASE_URL") or os.getenv("FEATURE_ACCESS_TEST_DATABASE_URL")
REDIS_URL = os.getenv("FUNDED_STATE_TEST_REDIS_URL") or os.getenv("RECOVERY_TEST_REDIS_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FUNDED_STATE_TEST_DATABASE_URL not set")
requires_redis = pytest.mark.skipif(not (DB_URL and REDIS_URL), reason="PG and Redis test URLs not set")

EURUSD = {"symbol": "EURUSD", "broker_symbol": "EURUSD", "quantity_mode": "LOTS", "tick_size": Decimal("0.0001"),
          "tick_value_per_lot": Decimal("10"), "account_currency": "USD", "quote_currency": "USD"}


def _rs():
    import app.main  # noqa: F401
    from app.services.live import funded_reservation_service as rs

    return rs


def _math():
    from app.services.live import funded_exposure_math as m

    return m


def now():
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- static


def test_alembic_single_head_and_parent():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(API_ROOT / "alembic.ini")))
    assert len(script.get_heads()) == 1  # linear graph; later phases build on this revision
    assert script.get_revision(REVISION) is not None
    assert script.get_revision(REVISION).down_revision == PARENT


def test_migration_matches_models():
    import importlib.util

    import sqlalchemy as sa
    from app.db.base import Base

    _rs()
    spec = importlib.util.spec_from_file_location("p1c", API_ROOT / "alembic" / "versions" / f"{REVISION}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cap = {"tables": {}, "indexes": {}, "added": set()}

    class Op:
        def execute(self, *_a, **_k):
            pass

        def add_column(self, table, column):
            cap["added"].add((table, column.name, column.nullable))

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
    state = Base.metadata.tables["funded_broker_account_states"]
    for table, col, nullable in cap["added"]:
        assert table == state.name and state.c[col].nullable == nullable


def test_standard_execution_untouched():
    # Phase 1D wires reservations into the FUNDED branch of execution_engine and FUNDED broker sync
    # (covered by test_funded_execution_phase1d); shared sizing/position modules stay untouched.
    for name in ("risk_manager.py", "position_service.py", "order_preview_service.py"):
        text = (API_ROOT / "app" / "services" / "live" / name).read_text(encoding="utf-8")
        assert "funded_reservation" not in text and "funded_exposure" not in text


def test_downside_math_does_not_double_count_floating_pnl():
    m = _math()
    kw = dict(side="LONG", qty="1", quantity_unit="LOTS", entry="1.1000", stop="1.0950", account_currency="USD")
    # 50 ticks * $10 = $500 from entry; price now 1.0980 => $200 already lost (in equity) => $300 left.
    assert m.position_downside(EURUSD, mark="1.0980", **kw).amount == Decimal("300")
    assert m.position_downside(EURUSD, unrealized_pnl="-200", **kw).amount == Decimal("300")
    # Profit locked by a stop above entry: remaining downside is mark -> stop only.
    locked = m.position_downside(EURUSD, **{**kw, "stop": "1.1050"}, mark="1.1100")
    assert locked.amount == Decimal("500")
    assert m.entry_risk(EURUSD, **{k: v for k, v in kw.items()}).amount == Decimal("500")


def test_unknown_inputs_are_never_zero_risk():
    m = _math()
    kw = dict(side="LONG", qty="1", quantity_unit="LOTS", entry="1.1000", account_currency="USD")
    assert not m.position_downside(EURUSD, stop=None, mark="1.1", **kw).known
    assert not m.position_downside(None, stop="1.09", mark="1.1", **kw).known
    assert not m.position_downside(EURUSD, stop="1.09", **kw).known                  # no mark, no P&L
    assert not m.position_downside({**EURUSD, "account_currency": "EUR"}, stop="1.09", mark="1.1", **kw).known
    assert not m.position_downside(EURUSD, stop="1.09", mark="1.1", **{**kw, "quantity_unit": None}).known
    assert not m.entry_risk(EURUSD, stop="1.1050", **kw).known                         # stop on wrong side
    costs = {**EURUSD, "default_spread_price": Decimal("0.0001"), "default_slippage_price": Decimal("0.0001"),
             "commission_per_lot_round_turn": Decimal("7")}
    priced = m.entry_risk(costs, stop="1.0950", **kw)
    assert priced.amount == Decimal("500") + Decimal("30") + Decimal("7") and priced.costs_included


# --------------------------------------------------------------------------- PostgreSQL fixtures

TABLES = ("users", "broker_providers", "broker_accounts", "funded_account_profiles", "funded_account_phases",
          "funded_risk_tiers", "funded_broker_account_states", "funded_account_state_events", "strategy_deployments",
          "instruments", "funded_risk_reservations", "funded_account_exposures", "funded_reservation_events",
          "live_orders", "funded_account_protections", "funded_protection_actions", "notifications",
          "funded_account_profile_versions",  # Phase 6 schema is required to load funded profiles
          "funded_copy_followers",  # a follower account draws on its own budget through the primary deployment
          "admin_audit_log")  # shared-template writes are recorded in the hash-chained admin audit log


# Created only so eager joins (StrategyDeployment.strategy is lazy="joined") resolve; FKs *to* these are
# dropped, so test deployments may reference strategy ids without seeding a strategy catalogue.
JOIN_ONLY_TABLES = ("strategies",)


def _subset_metadata():
    from sqlalchemy import ForeignKeyConstraint, MetaData

    from app.db.base import Base

    _rs()
    metadata = MetaData()
    keep = tuple(TABLES) + tuple(t for t in JOIN_ONLY_TABLES if t not in TABLES)
    for name in keep:
        copy = Base.metadata.tables[name].to_metadata(metadata)
        for fk in [c for c in copy.constraints if isinstance(c, ForeignKeyConstraint)]:
            if fk.elements[0].target_fullname.split(".")[0] not in TABLES:
                copy.constraints.discard(fk)
                for elem in list(fk.elements):
                    copy.foreign_keys.discard(elem)
                    elem.parent.foreign_keys.discard(elem)
    return metadata


@pytest_asyncio.fixture
async def pg():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    schema = f"funded1c_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, pool_size=20, max_overflow=10,
                                 connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_subset_metadata().create_all)
    from app.services.live import funded_account_state_service as svc
    svc._SCHEMA_CACHE.update(ready=False, checked=0.0)
    from app.services.funded_backtest.profile_versioning import reset_profile_version_schema_cache_for_tests
    reset_profile_version_schema_cache_for_tests()
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def verified_initialization(balance="100000"):
    """What the broker-history worker derives for an untouched account; a snapshot alone never activates one."""
    day = now().date().isoformat()   # test profiles use UTC with a 00:00 reset
    verified = {"status": "VERIFIED"}
    return {"today_start_balance": balance, "today_start_equity": balance,
            "existing_high_water_balance": balance, "existing_high_water_equity": balance,
            "auto_derivation": {"source": "TRADELOCKER_BROKER_HISTORY", "rule_date": day, "window_start": f"{day}T00:00:00+00:00",
                                "reconciliation": {"reconciled": True, "history_complete": True},
                                "fields": {"today_start_balance": verified, "today_start_equity": verified}}}


async def _world(Session, *, accounts=2):
    """User with funded accounts (ACTIVE, $100k, 5% daily / 10% static max => $5,000 capacity),
    two FUNDED deployments on account A, one on B, one STANDARD on A, and an EURUSD spec."""
    from app.db.models import (BrokerAccount, FundedAccountPhase, FundedAccountProfile, FundedRiskTier, Instrument,
                               StrategyDeployment, User)
    from app.services.live import funded_account_state_service as svc

    owner = uuid.uuid4()
    async with Session() as db:
        db.add(User(id=owner, email=f"u{owner.hex[:8]}@t.io"))
        await db.flush()
        accs = [BrokerAccount(id=uuid.uuid4(), user_id=owner, account_label=f"acc{i}") for i in range(accounts)]
        profile = FundedAccountProfile(id=uuid.uuid4(), user_id=owner, name="P", challenge_type="TWO_STEP",
                                       account_size=Decimal("100000"), rules_json={"rule_timezone": "UTC"})
        profile.phases.append(FundedAccountPhase(phase_number=1, phase_name="C", sequence=1, daily_drawdown_pct=Decimal("0.05"),
                                                 daily_drawdown_mode="START_OF_DAY_EQUITY", max_drawdown_pct=Decimal("0.10"),
                                                 max_drawdown_mode="STATIC_INITIAL_BALANCE"))
        profile.risk_tiers.append(FundedRiskTier(name="Base", sort_order=1, risk_percent=Decimal("0.005")))
        db.add_all([*accs, profile, Instrument(**{k: v for k, v in EURUSD.items()}, is_active=True, is_tradeable_live=True)])
        await db.flush()

        def dep(acc, policy="FUNDED"):
            funded = {"funded_profile_id": profile.id, "funded_phase_number": 1} if policy == "FUNDED" else {}
            return StrategyDeployment(id=uuid.uuid4(), user_id=owner, strategy_id="s1", name="d", instrument="EURUSD",
                                      timeframe="5m", broker_account_id=acc, account_policy_type=policy, **funded)
        deps = {"a1": dep(accs[0].id), "a2": dep(accs[0].id), "std": dep(accs[0].id, "STANDARD")}
        if accounts > 1:
            deps["b1"] = dep(accs[1].id)
        db.add_all(deps.values())
        await db.commit()
    for acc in accs:
        async with Session() as db:
            await svc.assign_funded_profile(db, broker_account_id=acc.id, user_id=owner, profile_id=profile.id)
            await db.commit()
        async with Session() as db:
            res = await svc.record_verified_broker_snapshot(db, broker_account_id=acc.id, balance="100000",
                                                            equity="100000", snapshot_at=now(), currency="USD",
                                                            initialization=verified_initialization())
            await db.commit()
            assert res.outcome == "ACTIVATED"
        await _reconcile(Session, acc.id)  # complete, empty broker book
    return SimpleNamespace(owner=owner, a=accs[0].id, b=accs[1].id if accounts > 1 else None,
                           deps={k: v.id for k, v in deps.items()})


async def _reconcile(Session, account, *, positions=(), orders=(), complete=True, at=None, reason=None):
    rs = _rs()
    async with Session() as db:
        out = await rs.reconcile_broker_snapshot(db, broker_account_id=account, observed_at=at or now(), complete=complete,
                                                 positions=positions, orders=orders, incomplete_reason=reason)
        await db.commit()
        return out


async def _reserve(Session, w, dep="a1", *, lots="1", key=None, account=None, locked=False, stop="1.0950", symbol="EURUSD"):
    rs = _rs()
    key = key or uuid.uuid4().hex
    async with Session() as db:
        fn = rs.reserve_risk_locked if locked else rs.reserve_risk
        res = await fn(db, broker_account_id=account or w.a, deployment_id=w.deps[dep], order_intent_key=f"intent-{key}",
                       idempotency_key=key, symbol=symbol, side="LONG", quantity=lots, quantity_unit="LOTS",
                       entry_price="1.1000", stop_loss=stop, currency="USD")
        await db.commit()
        return res


async def _summary(Session, account):
    rs = _rs()
    async with Session() as db:
        out = await rs.account_risk_summary(db, account)
        await db.rollback()
        return out


async def _event(Session, account, **event):
    rs = _rs()
    event.setdefault("event_key", uuid.uuid4().hex)
    event.setdefault("broker_event_at", now())
    async with Session() as db:
        res = await rs.apply_broker_event(db, broker_account_id=account, event=event)
        await db.commit()
        return res


async def _call(Session, fn, *args, **kwargs):
    async with Session() as db:
        out = await fn(db, *args, **kwargs)
        await db.commit()
        return out


# --------------------------------------------------------------------------- PostgreSQL tests


@requires_pg
@pytest.mark.asyncio
async def test_shared_budget_two_deployments_cannot_overspend(pg):
    w = await _world(pg)
    first = await _reserve(pg, w, "a1", lots="6")      # $3,000
    second = await _reserve(pg, w, "a2", lots="6")     # $3,000 > $2,000 left
    assert first.outcome == "RESERVED" and first.reservation.approved_risk == Decimal("3000")
    assert second.outcome == "REJECTED" and "Insufficient" in second.reason
    assert second.reservation.approved_risk == 0
    third = await _reserve(pg, w, "a2", lots="4")      # exactly the remaining $2,000
    assert third.outcome == "RESERVED" and third.available_risk == Decimal("0")
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == Decimal("5000") and s["available_risk"] == Decimal("0")


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_reservations_are_serialized(pg):
    w = await _world(pg)
    tasks = [_reserve(pg, w, "a1" if i % 2 else "a2", lots="1", locked=bool(i % 3 == 0)) for i in range(14)]
    results = await asyncio.gather(*tasks)
    outcomes = sorted(r.outcome for r in results)
    assert outcomes.count("RESERVED") == 10 and outcomes.count("REJECTED") == 4  # $5,000 / $500
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == Decimal("5000") and s["available_risk"] == Decimal("0")


@requires_pg
@pytest.mark.asyncio
async def test_duplicate_idempotency_keys(pg):
    rs = _rs()
    w = await _world(pg)
    a, b = await asyncio.gather(_reserve(pg, w, key="same"), _reserve(pg, w, key="same"))
    assert sorted([a.outcome, b.outcome]) == ["DUPLICATE", "RESERVED"]
    assert a.reservation.id == b.reservation.id
    assert (await _reserve(pg, w, key="same")).outcome == "DUPLICATE"
    with pytest.raises(rs.FundedReservationError, match="different order intent"):
        await _reserve(pg, w, key="same", lots="2")
    assert (await _summary(pg, w.a))["reserved_risk"] == Decimal("500")


@requires_pg
@pytest.mark.asyncio
async def test_broker_accounts_are_independent_and_standard_cannot_reserve(pg):
    rs = _rs()
    w = await _world(pg)
    assert (await _reserve(pg, w, "a1", lots="10")).outcome == "RESERVED"        # A exhausted
    assert (await _reserve(pg, w, "b1", lots="10", account=w.b)).outcome == "RESERVED"
    assert (await _summary(pg, w.b))["available_risk"] == Decimal("0")
    with pytest.raises(rs.FundedReservationError):                               # STANDARD deployment
        await _reserve(pg, w, "std")
    with pytest.raises(rs.FundedReservationError):                               # B's deployment on A
        await _reserve(pg, w, "b1", account=w.a)


@requires_pg
@pytest.mark.asyncio
async def test_partial_fill_then_full_fill_without_double_counting(pg):
    rs = _rs()
    w = await _world(pg)
    r = (await _reserve(pg, w, lots="2")).reservation                              # $1,000
    await _call(pg, rs.confirm_submission, r.id, broker_order_id="O1", acknowledged=True)
    res = await _event(pg, w.a, event_type="ORDER_FILLED", broker_order_id="O1", cumulative_filled_qty="1",
                       fill_price="1.1000", broker_position_id="P1")
    assert res.reservation_status == "PARTIALLY_FILLED"
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == Decimal("500") and s["open_exposure_risk"] == Decimal("500")
    res = await _event(pg, w.a, event_type="ORDER_FILLED", broker_order_id="O1", cumulative_filled_qty="2",
                       fill_price="1.1000", broker_position_id="P1")
    assert res.reservation_status == "FILLED"
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == Decimal("0") and s["open_exposure_risk"] == Decimal("1000")

    # The broker book now shows that position (the order is gone): still counted once.
    await _reconcile(pg, w.a, positions=[{"broker_position_id": "P1", "broker_order_id": "O1", "symbol": "EURUSD",
                                          "side": "BUY", "qty": "2", "quantity_unit": "LOTS", "entry_price": "1.1000",
                                          "mark_price": "1.1000", "stop_loss": "1.0950"}])
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] + s["open_exposure_risk"] == Decimal("1000")
    assert s["available_risk"] == Decimal("4000") and s["blocking_reasons"] == []


@requires_pg
@pytest.mark.asyncio
async def test_rejection_and_cancellation_release_risk(pg):
    rs = _rs()
    w = await _world(pg)
    r1 = (await _reserve(pg, w, lots="4")).reservation
    r2 = (await _reserve(pg, w, lots="4")).reservation
    await _call(pg, rs.confirm_submission, r1.id, broker_order_id="R1")
    await _call(pg, rs.confirm_submission, r2.id, broker_order_id="C2")
    with pytest.raises(rs.FundedReservationError):  # a sent order is never released by the caller
        await _call(pg, rs.release_unsubmitted, r1.id, reason="give up")
    assert (await _event(pg, w.a, event_type="ORDER_REJECTED", broker_order_id="R1")).reservation_status == "RELEASED"
    assert (await _event(pg, w.a, event_type="ORDER_CANCELLED", broker_order_id="C2")).reservation_status == "RELEASED"
    r3 = (await _reserve(pg, w, lots="1")).reservation
    released = await _call(pg, rs.release_unsubmitted, r3.id, reason="signal withdrawn before submission")
    assert released.status == "RELEASED"
    assert (await _summary(pg, w.a))["available_risk"] == Decimal("5000")


@requires_pg
@pytest.mark.asyncio
async def test_ambiguous_submission_stays_reserved_until_confirmed(pg):
    rs = _rs()
    w = await _world(pg)
    r = (await _reserve(pg, w, lots="4")).reservation
    await _call(pg, rs.confirm_submission, r.id, broker_order_id="T1")
    await _call(pg, rs.mark_submission_unknown, r.id, reason="broker timeout after submit")
    with pytest.raises(rs.FundedReservationError):
        await _call(pg, rs.release_unsubmitted, r.id, reason="timeout")
    # A complete broker snapshot without the order does not release it either.
    await _reconcile(pg, w.a)
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == Decimal("2000")
    async with pg() as db:
        from app.db.models import FundedRiskReservation
        assert (await db.get(FundedRiskReservation, r.id)).status == "UNKNOWN"
    assert (await _event(pg, w.a, event_type="ORDER_CANCELLED", broker_order_id="T1")).reservation_status == "RELEASED"
    assert (await _summary(pg, w.a))["reserved_risk"] == Decimal("0")


@requires_pg
@pytest.mark.asyncio
async def test_closed_positions_release_exposure(pg):
    rs = _rs()
    w = await _world(pg)
    for oid, pid in (("O1", "P1"), ("O2", "P2")):
        r = (await _reserve(pg, w, lots="2")).reservation
        await _call(pg, rs.confirm_submission, r.id, broker_order_id=oid)
        await _event(pg, w.a, event_type="ORDER_FILLED", broker_order_id=oid, cumulative_filled_qty="2",
                     fill_price="1.1000", broker_position_id=pid)
    assert (await _summary(pg, w.a))["open_exposure_risk"] == Decimal("2000")
    assert (await _event(pg, w.a, event_type="POSITION_CLOSED", broker_position_id="P1")).outcome == "APPLIED"
    assert (await _summary(pg, w.a))["open_exposure_risk"] == Decimal("1000")
    # P2 disappears from a complete broker snapshot => closed as well.
    await _reconcile(pg, w.a)
    assert (await _summary(pg, w.a))["open_exposure_risk"] == Decimal("0")
    async with pg() as db:
        from sqlalchemy import select
        from app.db.models import FundedRiskReservation
        assert set((await db.execute(select(FundedRiskReservation.status))).scalars()) == {"CLOSED"}


@requires_pg
@pytest.mark.asyncio
async def test_external_positions_orders_and_multiple_deployments_are_aggregated(pg):
    w = await _world(pg)
    await _reconcile(pg, w.a, positions=[
        # Opened outside the platform; floating -$200 is already in equity => $300 remaining.
        {"broker_position_id": "EXT1", "symbol": "EURUSD", "side": "SELL", "qty": "1", "quantity_unit": "LOTS",
         "entry_price": "1.1000", "mark_price": "1.1020", "stop_loss": "1.1050"}],
        orders=[{"broker_order_id": "EXTO", "symbol": "EURUSD", "side": "BUY", "qty": "1", "quantity_unit": "LOTS",
                 "entry_price": "1.0900", "stop_loss": "1.0880"}])  # pending entry: 20 ticks => $200
    s = await _summary(pg, w.a)
    assert s["open_exposure_risk"] == Decimal("500") and s["available_risk"] == Decimal("4500")
    assert (await _reserve(pg, w, "a1", lots="4")).outcome == "RESERVED"   # $2,000 -> $2,500 left
    assert (await _reserve(pg, w, "a2", lots="6")).outcome == "REJECTED"   # $3,000 > $2,500
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == Decimal("2000") and s["available_risk"] == Decimal("2500")
    assert (await _reserve(pg, w, "a2", lots="5")).outcome == "RESERVED"   # exactly $2,500
    assert (await _summary(pg, w.a))["available_risk"] == Decimal("0")


@requires_pg
@pytest.mark.asyncio
async def test_unknown_stop_or_contract_blocks_new_risk(pg):
    w = await _world(pg)
    await _reconcile(pg, w.a, positions=[{"broker_position_id": "NOSTOP", "symbol": "EURUSD", "side": "BUY", "qty": "1",
                                          "quantity_unit": "LOTS", "entry_price": "1.1", "mark_price": "1.1"}])
    s = await _summary(pg, w.a)
    assert s["unknown_exposure_count"] == 1 and any("unknown downside" in r for r in s["blocking_reasons"])
    res = await _reserve(pg, w, lots="1")
    assert res.outcome == "REJECTED" and "unknown downside" in res.reason

    # Stop added at the broker => known again; an unknown instrument then blocks.
    assert (await _event(pg, w.a, event_type="POSITION_MODIFIED", broker_position_id="NOSTOP",
                         stop_loss="1.0950")).outcome == "APPLIED"
    assert (await _reserve(pg, w, lots="1")).outcome == "RESERVED"
    await _reconcile(pg, w.a, positions=[
        {"broker_position_id": "NOSTOP", "symbol": "EURUSD", "side": "BUY", "qty": "1", "quantity_unit": "LOTS",
         "entry_price": "1.1", "mark_price": "1.1", "stop_loss": "1.0950"},
        {"broker_position_id": "XAU", "symbol": "XAUUSD", "side": "BUY", "qty": "1", "quantity_unit": "LOTS",
         "entry_price": "2000", "mark_price": "2000", "stop_loss": "1990"}])
    res = await _reserve(pg, w, lots="1")
    assert res.outcome == "REJECTED" and (await _summary(pg, w.a))["unknown_exposure_count"] == 1
    # Ordering an unknown instrument is refused too (no contract spec, never zero risk).
    res = await _reserve(pg, w, lots="1", symbol="XAUUSD")
    assert res.outcome == "REJECTED" and "cannot be valued" in res.reason


@requires_pg
@pytest.mark.asyncio
async def test_stale_or_incomplete_broker_snapshot_blocks_new_risk(pg):
    w = await _world(pg)
    await _reconcile(pg, w.a, complete=False, reason="orders endpoint failed")
    res = await _reserve(pg, w)
    assert res.outcome == "REJECTED" and "incomplete" in res.reason
    await _reconcile(pg, w.a)
    assert (await _reserve(pg, w)).outcome == "RESERVED"
    async with pg() as db:  # exposure snapshot ages past the stale window
        from sqlalchemy import update
        from app.db.models import FundedBrokerAccountState
        await db.execute(update(FundedBrokerAccountState).where(FundedBrokerAccountState.broker_account_id == w.a)
                         .values(exposure_synced_at=now() - timedelta(hours=1)))
        await db.commit()
    res = await _reserve(pg, w)
    assert res.outcome == "REJECTED" and "stale" in res.reason


@requires_pg
@pytest.mark.asyncio
async def test_duplicate_and_out_of_order_broker_events(pg):
    rs = _rs()
    w = await _world(pg)
    r = (await _reserve(pg, w, lots="2")).reservation
    await _call(pg, rs.confirm_submission, r.id, broker_order_id="O9")
    t = now()
    full = dict(event_type="ORDER_FILLED", broker_order_id="O9", fill_price="1.1000", broker_position_id="P9")
    assert (await _event(pg, w.a, event_key="f2", cumulative_filled_qty="2", broker_event_at=t, **full)).outcome == "APPLIED"
    assert (await _event(pg, w.a, event_key="f2", cumulative_filled_qty="2", broker_event_at=t, **full)).outcome == "DUPLICATE"
    late = await _event(pg, w.a, event_key="f1", cumulative_filled_qty="1", broker_event_at=t - timedelta(seconds=5), **full)
    assert late.outcome == "IGNORED"
    late_reject = await _event(pg, w.a, event_type="ORDER_REJECTED", broker_order_id="O9", broker_event_at=t - timedelta(seconds=9))
    assert late_reject.outcome == "IGNORED"
    old_modify = await _event(pg, w.a, event_type="POSITION_MODIFIED", broker_position_id="P9", stop_loss=None,
                              broker_event_at=t - timedelta(seconds=1))
    assert old_modify.outcome == "IGNORED"
    s = await _summary(pg, w.a)
    assert s["open_exposure_risk"] == Decimal("1000") and s["reserved_risk"] == 0 and s["unknown_exposure_count"] == 0
    # Old broker snapshots are ignored as a whole.
    assert (await _reconcile(pg, w.a, at=t - timedelta(minutes=1)))["outcome"] == "STALE"
    assert (await _summary(pg, w.a))["open_exposure_risk"] == Decimal("1000")


@requires_redis
@pytest.mark.asyncio
async def test_worker_and_redis_restart_recover_from_postgres(pg, monkeypatch):
    import redis.asyncio as aioredis
    from app.services.live import funded_account_state_events as ev

    tag = uuid.uuid4().hex[:8]
    for name, value in (("STREAM", f"t:{tag}:s"), ("GROUP", f"t-{tag}"), ("KEY_PREFIX", f"t:{tag}:k:"),
                        ("META_KEY", f"t:{tag}:k:_meta")):
        monkeypatch.setattr(ev, name, value)
    rds = aioredis.from_url(REDIS_URL)
    try:
        w = await _world(pg, accounts=1)
        await _reserve(pg, w, lots="3")
        worker = ev.FundedAccountStateWorker(pg, lambda: rds, consumer="c")
        await worker.run_once()
        snap = await ev.read_snapshot(rds, w.a)
        assert snap["exposure"]["reserved_risk"] == "1500.00000000" and snap["exposure"]["complete"] is True

        keys = [k async for k in rds.scan_iter(match=f"t:{tag}:k:*")]
        await rds.delete(*keys)  # Redis lost; the reservation must survive and still count
        assert (await _summary(pg, w.a))["reserved_risk"] == Decimal("1500")
        assert (await _reserve(pg, w, lots="8")).outcome == "REJECTED"     # 1500 + 4000 > 5000
        assert (await _reserve(pg, w, lots="7")).outcome == "RESERVED"     # exactly 5000
        await ev.FundedAccountStateWorker(pg, lambda: rds, consumer="c2").run_once()  # "restarted" worker
        snap = await ev.read_snapshot(rds, w.a)
        assert snap["exposure"]["reserved_risk"] == "5000.00000000"
    finally:
        keys = [k async for k in rds.scan_iter(match=f"t:{tag}:*")]
        if keys:
            await rds.delete(*keys)
        await rds.aclose()
