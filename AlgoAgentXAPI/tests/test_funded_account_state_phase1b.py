"""Funded V1 Phase 1B: event-driven account state (service, outbox, Redis snapshot, sync hook).

Static tests always run. PostgreSQL tests need FUNDED_STATE_TEST_DATABASE_URL (or
FEATURE_ACCESS_TEST_DATABASE_URL) pointing at a DISPOSABLE database; each test builds its tables in
its own schema and drops it. Redis tests additionally need FUNDED_STATE_TEST_REDIS_URL (or
RECOVERY_TEST_REDIS_URL), e.g. redis://127.0.0.1:6379/15; every test uses unique key/stream names
and deletes them afterwards.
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
REVISION = "20270101_funded_account_state_events"
PARENT = "20261231_funded_broker_account_state"
DB_URL = os.getenv("FUNDED_STATE_TEST_DATABASE_URL") or os.getenv("FEATURE_ACCESS_TEST_DATABASE_URL")
REDIS_URL = os.getenv("FUNDED_STATE_TEST_REDIS_URL") or os.getenv("RECOVERY_TEST_REDIS_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FUNDED_STATE_TEST_DATABASE_URL not set")
requires_redis = pytest.mark.skipif(not (DB_URL and REDIS_URL), reason="PG and Redis test URLs not set")


def _svc():
    import app.main  # noqa: F401
    from app.services.live import funded_account_state_service as svc

    return svc


def _ev():
    import app.main  # noqa: F401
    from app.services.live import funded_account_state_events as ev

    return ev


# --------------------------------------------------------------------------- static


def test_alembic_single_head_and_parent():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(API_ROOT / "alembic.ini")))
    assert len(script.get_heads()) == 1  # linear graph; later phases build on this revision
    assert script.get_revision(REVISION).down_revision == PARENT


def test_outbox_migration_matches_model():
    import importlib.util

    import sqlalchemy as sa
    from app.db.models import FundedAccountStateEvent

    _svc()
    spec = importlib.util.spec_from_file_location("p1b", API_ROOT / "alembic" / "versions" / f"{REVISION}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cap = {"indexes": set()}

    class Op:
        def execute(self, *_a, **_k):
            pass

        def create_table(self, name, *items):
            cap["table"] = sa.Table(name, sa.MetaData(), *items)

        def create_index(self, name, *_a, **_k):
            cap["indexes"].add(name)

    module.op = Op()
    module.upgrade()
    model = FundedAccountStateEvent.__table__
    assert set(cap["table"].c.keys()) == set(model.c.keys())
    for col in model.columns:
        assert cap["table"].c[col.name].nullable == col.nullable, col.name
    names = lambda t: {c.name for c in t.constraints if c.name}  # noqa: E731
    assert names(cap["table"]) == names(model)
    assert cap["indexes"] == {i.name for i in model.indexes}


def test_standard_paths_untouched():
    svc = _svc()  # noqa: F841
    engine = (API_ROOT / "app" / "services" / "live" / "execution_engine.py").read_text(encoding="utf-8")
    # Only exception (Funded V1 Phase 5): the narrow cross-policy check, imported lazily inside the
    # non-FUNDED BUY/SELL gate. No other account-state work happens in the engine.
    allowed = "from .funded_account_state_service import funded_policy_blocks_account"
    assert engine.count(allowed) == 1
    assert "funded_account_state" not in engine.replace(allowed, "")
    sync = (API_ROOT / "app" / "services" / "live" / "broker_sync_service.py").read_text(encoding="utf-8")
    assert sync.count("await _record_funded_account_snapshot(") == 2


@pytest.mark.asyncio
async def test_standard_deployment_sync_does_no_funded_work():
    from app.services.live.broker_sync_service import _record_funded_account_snapshot

    class NoDb:
        def __getattr__(self, name):
            raise AssertionError(f"STANDARD sync must not touch the session ({name})")

    info = {"connected": True, "balance": "1000", "equity": "1000"}
    for policy in ("STANDARD", None):
        dep = SimpleNamespace(account_policy_type=policy)
        assert await _record_funded_account_snapshot(NoDb(), dep, uuid.uuid4(), info, datetime.now(timezone.utc), "X") is None
    funded = SimpleNamespace(account_policy_type="FUNDED")
    assert await _record_funded_account_snapshot(NoDb(), funded, uuid.uuid4(), {"connected": False}, datetime.now(timezone.utc), "X") is None


@pytest.mark.asyncio
async def test_malformed_stream_message_is_poison_not_retried():
    ev = _ev()
    assert await ev.handle_message(None, {"state_version": 2, "broker_account_id": "a", "snapshot": "x"}) == "POISON"
    assert await ev.handle_message(None, {"state_version": 2, "broker_account_id": "a",
                                          "snapshot": {"state_version": 3, "broker_account_id": "a"}}) == "POISON"


def test_event_ids_are_stable():
    svc = _svc()
    sid = uuid.uuid4()
    assert svc.event_id_for(sid, 3) == svc.event_id_for(str(sid), 3) != svc.event_id_for(sid, 4)


# --------------------------------------------------------------------------- PostgreSQL fixtures

TABLES = ("users", "broker_providers", "broker_accounts", "funded_account_profiles", "funded_account_phases",
          "funded_risk_tiers", "funded_broker_account_states", "funded_account_state_events",
          "funded_account_protections", "funded_protection_actions",  # Phase 4: part of account_state_schema_ready
          "funded_account_profile_versions")  # Phase 6 schema is required to load funded profiles


def _subset_metadata():
    from sqlalchemy import ForeignKeyConstraint, MetaData

    from app.db.base import Base

    _svc()
    metadata = MetaData()
    for name in TABLES:
        copy = Base.metadata.tables[name].to_metadata(metadata)
        for fk in [c for c in copy.constraints if isinstance(c, ForeignKeyConstraint)]:
            if fk.referred_table.name not in TABLES:
                copy.constraints.discard(fk)
                for column in fk.columns:
                    column.foreign_keys.difference_update({e for e in column.foreign_keys if e.constraint is fk})
    return metadata


@pytest_asyncio.fixture
async def pg():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    schema = f"funded1b_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_subset_metadata().create_all)
    _svc()._SCHEMA_CACHE.update(ready=False, checked=0.0)
    from app.services.funded_backtest.profile_versioning import reset_profile_version_schema_cache_for_tests
    reset_profile_version_schema_cache_for_tests()
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest_asyncio.fixture
async def rds(monkeypatch):
    import redis.asyncio as aioredis

    ev = _ev()
    tag = uuid.uuid4().hex[:8]
    monkeypatch.setattr(ev, "STREAM", f"test:{tag}:funded:events")
    monkeypatch.setattr(ev, "GROUP", f"test-{tag}")
    monkeypatch.setattr(ev, "KEY_PREFIX", f"test:{tag}:funded:account_state:")
    monkeypatch.setattr(ev, "META_KEY", f"test:{tag}:funded:account_state:_meta")
    client = aioredis.from_url(REDIS_URL, decode_responses=False)
    try:
        yield client
    finally:
        keys = [k async for k in client.scan_iter(match=f"test:{tag}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


DAILY, MAXDD = Decimal("0.05"), Decimal("0.10")


async def _seed(Session, *, n_accounts=2):
    """Owner with n broker accounts, another user, an owner profile, a private foreign profile,
    an admin template and an inactive profile."""
    from app.db.models import BrokerAccount, FundedAccountPhase, FundedAccountProfile, FundedRiskTier, User

    def profile(owner, name, *, template=False, active=True, dd_mode="STATIC_INITIAL_BALANCE"):
        p = FundedAccountProfile(id=uuid.uuid4(), user_id=owner, name=name, challenge_type="TWO_STEP",
                                 account_size=Decimal("100000"), is_template=template, is_active=active,
                                 rules_json={"rule_timezone": "UTC", "daily_reset_time": "00:00"})
        for n in (1, 2):
            p.phases.append(FundedAccountPhase(
                phase_number=n, phase_name=f"P{n}", sequence=n, profit_target_pct=Decimal("0.08"),
                daily_drawdown_pct=DAILY, daily_drawdown_mode="START_OF_DAY_EQUITY",
                max_drawdown_pct=MAXDD, max_drawdown_mode=dd_mode))
        p.risk_tiers.append(FundedRiskTier(name="Base", sort_order=1, risk_percent=Decimal("0.005")))
        return p

    async with Session() as db:
        owner, other = uuid.uuid4(), uuid.uuid4()
        db.add_all([User(id=owner, email=f"o{owner.hex[:8]}@t.io"), User(id=other, email=f"x{other.hex[:8]}@t.io")])
        await db.flush()
        accounts = [BrokerAccount(id=uuid.uuid4(), user_id=owner, account_label=f"acc{i}") for i in range(n_accounts)]
        foreign_account = BrokerAccount(id=uuid.uuid4(), user_id=other, account_label="foreign")
        mine = profile(owner, "Mine", dd_mode="TRAILING_EQUITY")
        foreign = profile(other, "Foreign private")
        template = profile(None, "Admin template", template=True)
        inactive = profile(owner, "Inactive", active=False)
        db.add_all([*accounts, foreign_account, mine, foreign, template, inactive])
        await db.commit()
    return SimpleNamespace(owner=owner, other=other, accounts=[a.id for a in accounts], foreign_account=foreign_account.id,
                           mine=mine.id, foreign=foreign.id, template=template.id, inactive=inactive.id)


async def _assign(Session, s, account=None, profile=None, phase=1, user=None):
    svc = _svc()
    async with Session() as db:
        state = await svc.assign_funded_profile(db, broker_account_id=account or s.accounts[0], user_id=user or s.owner,
                                                profile_id=profile or s.mine, phase_number=phase)
        await db.commit()
        return state


async def _snap(Session, account, balance="100000", equity="100000", at=None, currency="USD"):
    svc = _svc()
    async with Session() as db:
        res = await svc.record_verified_broker_snapshot(
            db, broker_account_id=account, balance=balance, equity=equity,
            snapshot_at=at or datetime.now(timezone.utc), currency=currency)
        await db.commit()
        return res


async def _state(Session, account):
    from sqlalchemy import select
    from app.db.models import FundedBrokerAccountState

    async with Session() as db:
        return (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == account))).unique().scalar_one_or_none()


async def _events(Session, account=None):
    from sqlalchemy import select
    from app.db.models import FundedAccountStateEvent

    async with Session() as db:
        stmt = select(FundedAccountStateEvent).order_by(FundedAccountStateEvent.created_at, FundedAccountStateEvent.state_version)
        if account is not None:
            stmt = stmt.where(FundedAccountStateEvent.broker_account_id == account)
        return (await db.execute(stmt)).scalars().all()


# --------------------------------------------------------------------------- PostgreSQL tests


@requires_pg
@pytest.mark.asyncio
async def test_pg_profile_ownership_and_cross_user_rejection(pg):
    svc = _svc()
    s = await _seed(pg)
    bad = [
        dict(account=s.foreign_account),                 # someone else's broker account
        dict(profile=s.foreign),                         # someone else's private profile
        dict(profile=s.inactive),                        # inactive profile
        dict(phase=3),                                   # phase not in profile
        dict(account=s.accounts[0], user=s.other),       # other user claiming owner's account
    ]
    for kwargs in bad:
        with pytest.raises(svc.FundedAccountStateError):
            await _assign(pg, s, **kwargs)
    assert await _events(pg) == []

    template_state = await _assign(pg, s, account=s.accounts[1], profile=s.template)  # admin shared template OK
    own_state = await _assign(pg, s, account=s.accounts[0], profile=s.mine, phase=2)
    assert template_state.profile_id == s.template and own_state.phase_number == 2
    assert own_state.status == "PENDING_VERIFICATION" and own_state.state_version == 1


@requires_pg
@pytest.mark.asyncio
async def test_pg_assignment_snapshots_are_immutable_and_emit_event(pg):
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.db.models import FundedAccountProfile, FundedBrokerAccountState

    svc = _svc()
    s = await _seed(pg)
    state = await _assign(pg, s)
    [event] = await _events(pg)
    assert event.id == svc.event_id_for(state.id, 1) and event.event_type == "ACCOUNT_ASSIGNED"
    assert event.payload["state_version"] == 1 and event.payload["profile_id"] == str(s.mine)
    assert state.phase_rules_snapshot["max_drawdown_mode"] == "TRAILING_EQUITY"
    assert state.risk_plan_snapshot[0]["name"] == "Base"

    async with pg() as db:  # edit the live profile
        profile = (await db.execute(select(FundedAccountProfile).where(FundedAccountProfile.id == s.mine)
                                    .options(selectinload(FundedAccountProfile.phases)))).unique().scalar_one()
        profile.phases[0].max_drawdown_pct = Decimal("0.20")
        profile.name = "Edited"
        await db.commit()
    fresh = await _state(pg, s.accounts[0])
    assert fresh.phase_rules_snapshot == state.phase_rules_snapshot
    assert fresh.profile_snapshot["profile"]["name"] == "Mine"

    # Re-assignment is allowed while still PENDING_VERIFICATION ...
    again = await _assign(pg, s, phase=2)
    assert again.state_version == 2 and again.phase_number == 2
    assert [e.event_type for e in await _events(pg)] == ["ACCOUNT_ASSIGNED", "ACCOUNT_REASSIGNED"]
    # ... but not once ACTIVE, neither through the service nor by direct ORM mutation.
    assert (await _snap(pg, s.accounts[0])).outcome == "ACTIVATED"
    with pytest.raises(svc.FundedAccountStateError):
        await _assign(pg, s, phase=1)
    async with pg() as db:
        row = (await db.execute(select(FundedBrokerAccountState))).unique().scalar_one()
        row.phase_rules_snapshot = {"max_drawdown_pct": "0.5"}
        with pytest.raises(ValueError, match="immutable"):
            await db.flush()


@requires_pg
@pytest.mark.asyncio
async def test_pg_activation_requires_verification_and_valid_drawdown(pg):
    s = await _seed(pg, n_accounts=1)
    await _assign(pg, s)
    now = datetime.now(timezone.utc)
    acc = s.accounts[0]

    stale = await _snap(pg, acc, at=now - timedelta(hours=2))
    assert stale.outcome == "UPDATED" and stale.status == "PENDING_VERIFICATION" and "stale" in stale.reason
    wrong_ccy = await _snap(pg, acc, at=now - timedelta(seconds=30), currency="EUR")
    assert wrong_ccy.status == "PENDING_VERIFICATION" and "currency" in wrong_ccy.reason
    # Trailing floor starts from max(initial, equity): 100000 * 0.9 = 90000.
    below = await _snap(pg, acc, balance="91000", equity="89000", at=now - timedelta(seconds=20))
    assert below.status == "PENDING_VERIFICATION" and "maximum-loss floor" in below.reason

    ok = await _snap(pg, acc, balance="100500", equity="100400", at=now - timedelta(seconds=10))
    assert ok.outcome == "ACTIVATED" and ok.status == "ACTIVE"
    st = await _state(pg, acc)
    assert st.last_verified_balance == Decimal("100500") and st.last_verified_equity == Decimal("100400")
    assert st.high_water_equity == Decimal("100400") and st.max_loss_floor == Decimal("100400") * Decimal("0.90")
    assert st.max_drawdown_reference == Decimal("100400") and st.daily_rule_date is not None
    assert st.phase_start_balance == Decimal("100000")  # first verified snapshot started the phase
    events = await _events(pg, acc)
    assert [e.state_version for e in events] == [1, 2, 3, 4, 5]
    assert events[-1].event_type == "ACCOUNT_ACTIVATED"
    assert events[1].payload["detail"]["activation_blocked_reason"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_state_change_and_event_commit_atomically(pg):
    from app.db.models import FundedAccountStateEvent

    svc = _svc()
    s = await _seed(pg, n_accounts=1)
    state = await _assign(pg, s)
    acc = s.accounts[0]

    async with pg() as db:  # rolled back: neither the state change nor the event survives
        await svc.record_verified_broker_snapshot(db, broker_account_id=acc, balance="100000", equity="100000",
                                                  snapshot_at=datetime.now(timezone.utc))
        await db.rollback()
    assert (await _state(pg, acc)).state_version == 1 and len(await _events(pg)) == 1

    async with pg() as db:  # outbox insert fails -> state change is not committed either
        db.add(FundedAccountStateEvent(id=uuid.uuid4(), account_state_id=state.id, broker_account_id=acc,
                                       user_id=s.owner, event_type="SQUATTER", state_version=2, payload={}))
        await db.commit()
    from sqlalchemy.exc import IntegrityError
    async with pg() as db:
        with pytest.raises(IntegrityError):
            await svc.record_verified_broker_snapshot(db, broker_account_id=acc, balance="100000", equity="100000",
                                                      snapshot_at=datetime.now(timezone.utc))
        await db.rollback()
    st = await _state(pg, acc)
    assert st.state_version == 1 and st.last_verified_balance is None


@requires_pg
@pytest.mark.asyncio
async def test_pg_duplicate_and_out_of_order_broker_snapshots_are_ignored(pg):
    s = await _seed(pg, n_accounts=1)
    await _assign(pg, s)
    acc, t = s.accounts[0], datetime.now(timezone.utc) - timedelta(seconds=5)
    assert (await _snap(pg, acc, equity="100000", at=t)).outcome == "ACTIVATED"
    assert (await _snap(pg, acc, equity="100000", at=t)).outcome == "STALE"            # duplicate
    assert (await _snap(pg, acc, equity="50", at=t - timedelta(seconds=1))).outcome == "STALE"  # older
    assert (await _snap(pg, acc, balance="0", at=t + timedelta(seconds=1))).outcome == "INVALID"
    st = await _state(pg, acc)
    assert st.state_version == 2 and st.last_verified_equity == Decimal("100000")
    assert len(await _events(pg)) == 2


@requires_pg
@pytest.mark.asyncio
async def test_pg_broker_snapshot_updates_only_its_funded_account(pg):
    from sqlalchemy import select
    from app.db.models import BrokerAccount

    s = await _seed(pg, n_accounts=2)
    await _assign(pg, s, account=s.accounts[0])
    await _assign(pg, s, account=s.accounts[1])
    async with pg() as db:  # a STANDARD broker account with no funded state
        std = BrokerAccount(id=uuid.uuid4(), user_id=s.owner, account_label="standard")
        db.add(std)
        await db.commit()

    assert (await _snap(pg, s.accounts[0], equity="100100")).outcome == "ACTIVATED"
    assert (await _snap(pg, std.id)).outcome == "NO_FUNDED_STATE"
    a, b = await _state(pg, s.accounts[0]), await _state(pg, s.accounts[1])
    assert a.state_version == 2 and a.last_verified_equity == Decimal("100100")
    assert b.state_version == 1 and b.last_verified_equity is None and b.status == "PENDING_VERIFICATION"
    assert len(await _events(pg, s.accounts[1])) == 1 and await _events(pg, std.id) == []
    async with pg() as db:
        assert (await db.execute(select(BrokerAccount.metadata_json).where(BrokerAccount.id == std.id))).scalar_one() == {}


@requires_pg
@pytest.mark.asyncio
async def test_pg_multiple_funded_deployments_sharing_one_account(pg):
    from app.services.live.broker_sync_service import _record_funded_account_snapshot

    s = await _seed(pg, n_accounts=1)
    await _assign(pg, s)
    acc = s.accounts[0]
    deployments = [SimpleNamespace(id=uuid.uuid4(), account_policy_type="FUNDED", broker_account_id=acc) for _ in range(3)]
    observed = datetime.now(timezone.utc)
    info = {"connected": True, "balance": "100000", "equity": "100050", "currency": "USD"}

    async def sync(dep):
        async with pg() as db:
            result = await _record_funded_account_snapshot(db, dep, acc, info, observed, "DEPLOYMENT_SYNC")
            await db.commit()
            return result["outcome"]

    outcomes = await asyncio.gather(*(sync(d) for d in deployments))  # concurrent syncs, one account
    assert sorted(outcomes) == ["ACTIVATED", "STALE", "STALE"]
    assert (await _state(pg, acc)).state_version == 2
    assert [e.state_version for e in await _events(pg, acc)] == [1, 2]

    # The safe hook never raises: a broken payload rolls back only its savepoint.
    async with pg() as db:
        bad = await _record_funded_account_snapshot(db, deployments[0], acc, {"connected": True, "balance": "x"},
                                                    observed + timedelta(seconds=1), "DEPLOYMENT_SYNC")
        assert bad["outcome"] == "INVALID"


# --------------------------------------------------------------------------- Redis + PostgreSQL tests


class DownRedis:
    def __getattr__(self, name):
        async def fail(*_a, **_k):
            raise ConnectionError("redis down")
        return fail


@requires_redis
@pytest.mark.asyncio
async def test_relay_consumer_duplicates_and_out_of_order(pg, rds):
    ev = _ev()
    from app.services.live.live_event_bus import LiveEventBus

    s = await _seed(pg, n_accounts=1)
    acc = s.accounts[0]
    await _assign(pg, s)
    await _snap(pg, acc, at=datetime.now(timezone.utc) - timedelta(seconds=9))
    await _snap(pg, acc, equity="100200", at=datetime.now(timezone.utc) - timedelta(seconds=5))
    assert (await ev.relay_once(pg, rds))["published"] == 3
    assert all(e.published_at is not None and e.stream_message_id for e in await _events(pg))

    bus = LiveEventBus(rds)
    stats = await ev.consume_once(bus, "c1", block_ms=50)
    assert stats["applied"] >= 1 and stats["applied"] + stats["ignored"] == 3
    snap = await ev.read_snapshot(rds, acc)
    assert snap["state_version"] == 3 and snap["status"] == "ACTIVE"
    assert snap["verified"]["equity"] == "100200.00000000" and snap["snapshot_cached_at"]

    events = await _events(pg)
    for e in (events[2], events[0], events[1]):  # duplicate + older events re-delivered
        await rds.xadd(ev.STREAM, {"data": __import__("json").dumps({
            "state_version": e.state_version, "broker_account_id": str(acc), "snapshot": e.payload})})
    stats = await ev.consume_once(bus, "c1", block_ms=50)
    assert stats == {"applied": 0, "ignored": 3, "poison": 0}
    assert (await ev.read_snapshot(rds, acc))["state_version"] == 3
    assert int((await rds.xpending(ev.STREAM, ev.GROUP))["pending"]) == 0


@requires_redis
@pytest.mark.asyncio
async def test_redis_unavailable_keeps_events_and_retries(pg, rds, monkeypatch):
    ev = _ev()
    s = await _seed(pg, n_accounts=1)
    acc = s.accounts[0]
    await _assign(pg, s)
    await _snap(pg, acc)

    stats = await ev.relay_once(pg, DownRedis())
    assert stats == {"published": 0, "failed": 1}
    first, second = await _events(pg)
    assert first.published_at is None and first.publish_attempts == 1 and first.last_error == "ConnectionError"
    assert first.next_attempt_at > datetime.now(timezone.utc)
    assert second.published_at is None and second.publish_attempts == 0  # not published ahead of v1

    assert (await ev.relay_once(pg, rds))["published"] == 0  # still backing off
    monkeypatch.setattr(ev, "_now", lambda: datetime.now(timezone.utc) + timedelta(minutes=10))
    assert (await ev.relay_once(pg, rds))["published"] == 2
    assert int(await rds.xlen(ev.STREAM)) == 2

    # Worker with no Redis client: nothing lost, rows simply wait.
    worker = ev.FundedAccountStateWorker(pg, lambda: None, consumer="w")
    assert await worker.run_once() == {"skipped": "redis_unavailable"}
    # Readers fall back to PostgreSQL when Redis is down.
    async with pg() as db:
        snap = await ev.load_account_snapshot(db, DownRedis(), acc)
    assert snap["state_version"] == 2 and snap["status"] == "ACTIVE"


@requires_redis
@pytest.mark.asyncio
async def test_crash_after_publish_and_before_ack_redelivers_safely(pg, rds, monkeypatch):
    ev = _ev()
    from app.core.config import settings
    monkeypatch.setattr(settings, "live_pending_reclaim_idle_ms", 1000)
    from app.services.live.live_event_bus import LiveEventBus

    s = await _seed(pg, n_accounts=1)
    acc = s.accounts[0]
    await _assign(pg, s)

    class CrashOnCommit:  # relay crashes after XADD, before marking the row published
        def __init__(self):
            self.session = pg()

        async def __aenter__(self):
            db = await self.session.__aenter__()

            async def boom():
                raise RuntimeError("worker crashed")
            db.commit = boom
            return db

        async def __aexit__(self, *exc):
            return await self.session.__aexit__(*exc)

    with pytest.raises(RuntimeError):
        await ev.relay_once(lambda: CrashOnCommit(), rds)
    assert (await _events(pg))[0].published_at is None
    assert (await ev.relay_once(pg, rds))["published"] == 1  # re-published: duplicate in stream
    assert int(await rds.xlen(ev.STREAM)) == 2

    class EvalDown:  # consumer reads but its snapshot write fails -> no ack
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        async def eval(self, *_a, **_k):
            raise ConnectionError("redis write failed")

    with pytest.raises(ConnectionError):
        await ev.consume_once(LiveEventBus(EvalDown(rds)), "dead", block_ms=50)
    assert int((await rds.xpending(ev.STREAM, ev.GROUP))["pending"]) >= 1
    await asyncio.sleep(1.2)  # pending idle > reclaim threshold
    stats = await ev.consume_once(LiveEventBus(rds), "alive", block_ms=50)
    assert stats["applied"] == 1 and stats["applied"] + stats["ignored"] == 2
    assert int((await rds.xpending(ev.STREAM, ev.GROUP))["pending"]) == 0
    assert (await ev.read_snapshot(rds, acc))["state_version"] == 1


@requires_redis
@pytest.mark.asyncio
async def test_redis_restart_rebuilds_snapshots_from_postgres(pg, rds):
    ev = _ev()
    s = await _seed(pg, n_accounts=2)
    for acc in s.accounts:
        await _assign(pg, s, account=acc)
    await _snap(pg, s.accounts[0])
    worker = ev.FundedAccountStateWorker(pg, lambda: rds, consumer="w1")
    first = await worker.run_once()
    assert first["rebuild"]["accounts"] == 2  # first start builds the cache
    assert (await ev.read_snapshot(rds, s.accounts[0]))["state_version"] == 2

    # Simulate Redis loss (restart without persistence) plus a stale orphan key.
    keys = [k async for k in rds.scan_iter(match=f"{ev.KEY_PREFIX}*")]
    await rds.delete(*keys)
    orphan = uuid.uuid4()
    await rds.hset(ev.snapshot_key(orphan), mapping={"v": 9, "data": "{}"})
    await _snap(pg, s.accounts[1], equity="100010")  # state moved on while Redis was gone

    result = await worker.run_once()
    assert result["rebuild"] == {"accounts": 2, "written": 2, "orphans_removed": 1}
    a, b = await ev.read_snapshot(rds, s.accounts[0]), await ev.read_snapshot(rds, s.accounts[1])
    assert a["state_version"] == 2 and b["state_version"] == 2 and b["verified"]["equity"] == "100010.00000000"
    assert b["broker_account_id"] == str(s.accounts[1]) and b["user_id"] == str(s.owner)
    assert b["profile_id"] == str(s.mine) and b["phase_number"] == 1 and b["phase_id"]
    assert b["daily"]["baseline_equity"] and b["max_drawdown"]["floor"] and b["status"] == "ACTIVE"
    assert await rds.exists(ev.snapshot_key(orphan)) == 0
    # A late old event after the rebuild cannot move the snapshot back.
    old = (await _events(pg, s.accounts[1]))[0]
    assert await ev.write_snapshot(rds, old.payload) is False
    assert (await worker.run_once())["rebuild"] is None  # marker present: no second rebuild
