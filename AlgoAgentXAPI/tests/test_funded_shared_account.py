"""Multiple strategies/deployments sharing one funded broker account.

* every funded deployment on one account uses the SAME account state, profile, daily limits and
  atomic reservation budget (no per-deployment budgets);
* simultaneous signals from different strategies are serialized by the account-state row lock;
* a different profile is still rejected while the account is assigned;
* an explicit release (flat, unused account only) closes the assignment without deleting history,
  and a later assignment reopens it as a fresh PENDING_VERIFICATION assignment.

PostgreSQL tests reuse the disposable Phase 1C schema-per-test world (FUNDED_STATE_TEST_DATABASE_URL;
never a development or production database). Nothing is sent to any broker.
"""
from __future__ import annotations

import asyncio
import inspect
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio

from tests.test_funded_reservations_phase1c import DB_URL, TABLES as P1C_TABLES, _reconcile, _reserve, _summary, _world, now, requires_pg  # noqa: E501

TABLES = tuple(P1C_TABLES) + tuple(t for t in ("live_positions",) if t not in P1C_TABLES)


# --------------------------------------------------------------------------- static


def test_frozen_rules_reopen_only_from_closed_to_pending():
    from app.db.models import funded_live

    code = inspect.getsource(funded_live._reject_frozen_rule_changes)
    assert 'previous == "CLOSED" and target.status == "PENDING_VERIFICATION"' in code
    assert 'if previous == "PENDING_VERIFICATION"' in code


def test_release_never_deletes_state_or_events():
    from app.services.live import funded_account_state_service as svc

    code = inspect.getsource(svc.release_funded_assignment) + inspect.getsource(svc.assignment_release_blockers)
    assert "db.delete" not in code and "DELETE" not in code.upper().replace("DELETED", "")
    assert "ACCOUNT_RELEASED" in code


def test_duplicate_order_prevention_kept():
    from app.services.live import execution_engine as ee

    pending = [SimpleNamespace(deployment_id="d1", symbol="XAUUSD")]
    assert ee._copy_pending_entry_conflicts(pending, "d1", "NAS100") is True       # same deployment pending
    assert ee._copy_pending_entry_conflicts(pending, "d2", "XAUUSD.c") is True     # same symbol, other strategy
    assert ee._copy_pending_entry_conflicts(pending, "d2", "NAS100") is False      # unrelated market proceeds
    assert "account_execution_lock" in inspect.getsource(ee._execute_with_account_lock)


# --------------------------------------------------------------------------- PostgreSQL


@pytest_asyncio.fixture
async def pg(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import tests.test_funded_reservations_phase1c as p1c
    from app.services.funded_backtest.profile_versioning import reset_profile_version_schema_cache_for_tests
    from app.services.live import funded_account_state_service as svc

    monkeypatch.setattr(p1c, "TABLES", TABLES)
    schema = f"sharedacc_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, pool_size=20, max_overflow=10,
                                 connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(p1c._subset_metadata().create_all)
    svc._SCHEMA_CACHE.update(ready=False, checked=0.0)
    reset_profile_version_schema_cache_for_tests()
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def _funded_world(Session):
    """Phase 1C world without its STANDARD deployment on account A (STANDARD/FUNDED isolation is tested there)."""
    from sqlalchemy import update
    from app.db.models import StrategyDeployment

    w = await _world(Session)
    async with Session() as db:
        await db.execute(update(StrategyDeployment).where(StrategyDeployment.id == w.deps["std"]).values(status="ARCHIVED"))
        await db.commit()
    return w


async def _profile(Session, owner, *, size="100000", name="Q"):
    from app.db.models import FundedAccountPhase, FundedAccountProfile, FundedRiskTier

    async with Session() as db:
        profile = FundedAccountProfile(id=uuid.uuid4(), user_id=owner, name=name, challenge_type="TWO_STEP",
                                       account_size=Decimal(size), rules_json={"rule_timezone": "UTC"})
        profile.phases.append(FundedAccountPhase(phase_number=1, phase_name="C", sequence=1, daily_drawdown_pct=Decimal("0.04"),
                                                 daily_drawdown_mode="STATIC_INITIAL_BALANCE", max_drawdown_pct=Decimal("0.10"),
                                                 max_drawdown_mode="STATIC_INITIAL_BALANCE"))
        profile.risk_tiers.append(FundedRiskTier(name="Base", sort_order=1, risk_percent=Decimal("0.005")))
        db.add(profile)
        await db.commit()
        return profile.id


async def _deployment(Session, w, *, strategy="s1", profile_id=None, account=None, status="DRAFT"):
    from app.db.models import StrategyDeployment

    async with Session() as db:
        if profile_id is None:
            profile_id = (await db.get(StrategyDeployment, w.deps["a1"])).funded_profile_id
        dep = StrategyDeployment(id=uuid.uuid4(), user_id=w.owner, strategy_id=strategy, name=f"dep-{strategy}",
                                 instrument="EURUSD", timeframe="5m", broker_account_id=account or w.a,
                                 account_policy_type="FUNDED", funded_profile_id=profile_id, funded_phase_number=1,
                                 status=status)
        db.add(dep)
        await db.commit()
        return dep.id


async def _ensure(Session, dep_id):
    from app.db.models import StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    async with Session() as db:
        dep = await db.get(StrategyDeployment, dep_id)
        state = await svc.ensure_account_state_for_deployment(db, dep)
        await db.commit()
        return state


async def _state(Session, account):
    from sqlalchemy import select
    from app.db.models import FundedBrokerAccountState

    async with Session() as db:
        return (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == account))).scalar_one()


async def _events(Session, state_id):
    from sqlalchemy import select
    from app.db.models import FundedAccountStateEvent

    async with Session() as db:
        rows = (await db.execute(select(FundedAccountStateEvent).where(FundedAccountStateEvent.account_state_id == state_id)
                                 .order_by(FundedAccountStateEvent.state_version))).scalars().all()
        return [(r.state_version, r.event_type, r.payload) for r in rows]


async def _archive_all(Session, account):
    from sqlalchemy import update
    from app.db.models import StrategyDeployment

    async with Session() as db:
        await db.execute(update(StrategyDeployment).where(StrategyDeployment.broker_account_id == account).values(status="ARCHIVED"))
        await db.commit()


async def _release(Session, w, account=None, user=None):
    from app.services.live import funded_account_state_service as svc

    async with Session() as db:
        try:
            state = await svc.release_funded_assignment(db, broker_account_id=account or w.a, user_id=user or w.owner,
                                                        reason="test release", released_by=w.owner)
            await db.commit()
            return state
        except Exception:
            await db.rollback()
            raise


@requires_pg
@pytest.mark.asyncio
async def test_multiple_strategies_share_one_account_state(pg):
    w = await _funded_world(pg)
    deps = [await _deployment(pg, w, strategy=s) for s in ("gold", "nas100", "eurusd")]
    states = {str((await _ensure(pg, d)).id) for d in [w.deps["a1"], w.deps["a2"], *deps]}
    assert len(states) == 1                                   # one state row, one budget, one profile
    st = await _state(pg, w.a)
    assert st.status == "ACTIVE"                              # reuse never re-freezes or resets the account


@requires_pg
@pytest.mark.asyncio
async def test_simultaneous_signals_from_different_strategies_share_one_atomic_budget(pg):
    w = await _funded_world(pg)                                      # $5,000 capacity on account A
    extra = await _deployment(pg, w, strategy="nas100")
    w.deps["n1"] = extra
    tasks = [_reserve(pg, w, ("a1", "a2", "n1")[i % 3], lots="1", locked=bool(i % 2)) for i in range(15)]
    results = await asyncio.gather(*tasks)
    reserved = [r for r in results if r.outcome == "RESERVED"]
    assert len(reserved) == 10 and sum(r.reservation.approved_risk for r in reserved) == Decimal("5000")
    assert {str(r.reservation.deployment_id) for r in reserved} == {str(w.deps[k]) for k in ("a1", "a2", "n1")}
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == Decimal("5000") and s["available_risk"] == Decimal("0")
    # Account B (separate budget) is unaffected by A being exhausted.
    assert (await _reserve(pg, w, "b1", lots="1", account=w.b)).outcome == "RESERVED"


@requires_pg
@pytest.mark.asyncio
async def test_different_profile_still_rejected_while_assigned(pg):
    from app.services.live.funded_account_state_service import FundedAccountStateError

    w = await _funded_world(pg)
    other = await _profile(pg, w.owner, name="Other")
    dep = await _deployment(pg, w, strategy="gold", profile_id=other)
    with pytest.raises(FundedAccountStateError, match="Conflicting funded assignment"):
        await _ensure(pg, dep)
    assert str((await _state(pg, w.a)).profile_id) != str(other)


@requires_pg
@pytest.mark.asyncio
async def test_release_requires_flat_unused_account_and_keeps_history(pg):
    from app.services.live.funded_account_state_service import FundedAccountStateError

    w = await _funded_world(pg)
    with pytest.raises(FundedAccountStateError, match="deployment"):
        await _release(pg, w)                                 # deployments still use it
    await _archive_all(pg, w.a)
    held = await _reserve(pg, w, "a1", lots="1")
    assert held.outcome == "RESERVED"
    with pytest.raises(FundedAccountStateError, match="active risk reservation"):
        await _release(pg, w)
    from app.services.live import funded_reservation_service as rs
    async with pg() as db:                                    # never submitted: budget released
        await rs.release_unsubmitted(db, held.reservation.id, reason="never submitted")
        await db.commit()
    with pytest.raises(FundedAccountStateError, match="Broker account not found"):
        await _release(pg, w, user=uuid.uuid4())              # foreign user: no existence leak
    before = await _events(pg, (await _state(pg, w.a)).id)
    state = await _release(pg, w)
    assert state.status == "CLOSED" and state.closed_at is not None
    after = await _events(pg, state.id)
    assert after[:len(before)] == before                      # nothing deleted or rewritten
    assert after[-1][1] == "ACCOUNT_RELEASED" and after[-1][2]["detail"]["previous_status"] == "ACTIVE"
    with pytest.raises(FundedAccountStateError, match="already released"):
        await _release(pg, w)
    refused = await _reserve(pg, w, "a1", lots="1")           # CLOSED account: no new risk
    assert refused.outcome == "REJECTED"


@requires_pg
@pytest.mark.asyncio
async def test_released_account_reassigns_fresh_and_shares_again(pg):
    w = await _funded_world(pg)
    old = await _state(pg, w.a)
    old_profile, old_version = str(old.profile_id), int(old.state_version)
    await _archive_all(pg, w.a)
    await _release(pg, w)
    new_profile = await _profile(pg, w.owner, size="5000", name="GFT")
    d1 = await _deployment(pg, w, strategy="gold", profile_id=new_profile)
    d2 = await _deployment(pg, w, strategy="nas100", profile_id=new_profile)
    s1, s2 = await _ensure(pg, d1), await _ensure(pg, d2)
    assert s1.id == s2.id == old.id                           # same row: history continuous
    st = await _state(pg, w.a)
    assert str(st.profile_id) == str(new_profile) and st.status == "PENDING_VERIFICATION"
    assert st.initial_account_size == Decimal("5000") and st.trading_days == 0 and st.max_loss_floor is None
    assert st.reserved_risk == 0 and st.last_verified_equity is None and st.closed_at is None
    assert int(st.state_version) > old_version
    events = await _events(pg, st.id)
    assert any(e[1] == "ACCOUNT_RELEASED" for e in events) and events[0][1] == "ACCOUNT_ASSIGNED"
    reassigned = [e for e in events if e[1] == "ACCOUNT_REASSIGNED"][-1]
    assert reassigned[2]["detail"]["previous_profile_id"] == old_profile
    # A pending (unverified) account still blocks new risk until a fresh broker snapshot verifies it.
    w.deps["g1"] = d1
    assert (await _reserve(pg, w, "g1", lots="0.01")).outcome == "REJECTED"
    from app.services.live import funded_account_state_service as svc
    async with pg() as db:
        res = await svc.record_verified_broker_snapshot(db, broker_account_id=w.a, balance="5000", equity="5000",
                                                        snapshot_at=now(), currency="USD")
        await db.commit()
    assert res.outcome == "ACTIVATED"
    await _reconcile(pg, w.a)
    assert (await _reserve(pg, w, "g1", lots="0.01")).outcome == "RESERVED"


@requires_pg
@pytest.mark.asyncio
async def test_verified_rules_remain_immutable(pg):
    w = await _funded_world(pg)
    other = await _profile(pg, w.owner, name="Other")
    from app.db.models import FundedBrokerAccountState

    async with pg() as db:
        st = await db.get(FundedBrokerAccountState, (await _state(pg, w.a)).id)
        st.profile_id = other                                 # ACTIVE: frozen
        with pytest.raises(Exception, match="immutable"):
            await db.flush()
        await db.rollback()
    async with pg() as db:
        st = await db.get(FundedBrokerAccountState, (await _state(pg, w.a)).id)
        st.status, st.profile_id = "CLOSED", other            # closing and re-binding in one step is still refused
        with pytest.raises(Exception, match="immutable"):
            await db.flush()
        await db.rollback()
