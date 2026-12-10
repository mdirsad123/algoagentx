"""Funded V1 Phase 6: profile ownership, template lineage, versioning, validation and assignment.

DB-free tests always run. PostgreSQL tests reuse the disposable Phase 1C schema-per-test world and need
FUNDED_STATE_TEST_DATABASE_URL (a dedicated disposable database; never development or production).
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.services.funded_backtest.v1_rules import (RULES_INCOMPLETE, profile_rule_validation, snapshot_version)

API_ROOT = Path(__file__).resolve().parents[1]
REVISION = "20270105_funded_profile_versions"
PARENT = "20270104_funded_copy_trading"


def _phase(n, target="0.08", **kw):
    base = {"phase_number": n, "phase_name": f"Phase {n}", "profit_target_pct": target, "daily_drawdown_pct": "0.05",
            "daily_drawdown_mode": "START_OF_DAY_BALANCE", "max_drawdown_pct": "0.10",
            "max_drawdown_mode": "STATIC_INITIAL_BALANCE", "minimum_trading_days": 4, "sequence": n}
    base.update(kw)
    return base


RULES = {"rule_timezone": "Europe/Prague", "daily_reset_time": "00:00", "profit_target_metric": "BALANCE"}


def _profile(**kw):
    base = {"name": "P", "provider_name": "Firm", "challenge_type": "TWO_STEP", "account_size": "100000",
            "account_currency": "USD", "is_template": False, "rules_json": dict(RULES),
            "phases": [_phase(1), _phase(2, "0.05")], "risk_tiers": []}
    base.update(kw)
    return base


# --------------------------------------------------------------------------- migration


def test_alembic_parent_and_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(API_ROOT / "alembic.ini")))
    assert script.get_heads() == [REVISION]
    assert script.get_revision(REVISION).down_revision == PARENT


def test_migration_is_additive_and_matches_models():
    spec = importlib.util.spec_from_file_location("p6", API_ROOT / "alembic" / "versions" / f"{REVISION}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    upgrade = inspect.getsource(module.upgrade)
    for forbidden in ("drop_table", "drop_column", "DELETE", "UPDATE ", "alter_column"):
        assert forbidden not in upgrade, forbidden
    from app.db.models import FundedAccountProfile, FundedAccountProfileVersion

    cols = set(FundedAccountProfile.__table__.columns.keys())
    assert {"version", "source_template_id", "source_template_version", "metadata_json"} <= cols
    names = {c.name for c in FundedAccountProfileVersion.__table__.constraints if c.name}
    assert {"uq_funded_profile_versions_profile_version", "ck_funded_profile_versions_version",
            "ck_funded_profile_versions_rule_status"} <= names
    for name in names | {"funded_account_profile_versions", "metadata_json", "source_template_version"}:
        assert name in inspect.getsource(module), name


# --------------------------------------------------------------------------- rule validation (no DB)


def test_complete_profile_validates():
    v = profile_rule_validation(_profile(), [_phase(1), _phase(2, "0.05")])
    assert v["status"] == "COMPLETE" and v["issues"] == [] and set(v["phases"]) == {"1", "2"}


@pytest.mark.parametrize("missing", ["rule_timezone", "daily_reset_time", "profit_target_metric"])
def test_missing_firm_rule_is_rules_incomplete_never_defaulted(missing):
    rules = {k: v for k, v in RULES.items() if k != missing}
    v = profile_rule_validation(_profile(rules_json=rules), [_phase(1)])
    assert v["status"] == RULES_INCOMPLETE
    assert any(i["field"] == f"rules_json.{missing}" for i in v["issues"])


def test_phase_specific_validation_and_selected_phase():
    phases = [_phase(1), _phase(2, target=None)]  # phase 2 target required but missing
    whole = profile_rule_validation(_profile(), phases)
    assert whole["status"] == RULES_INCOMPLETE
    assert whole["phases"]["1"]["status"] == "COMPLETE" and whole["phases"]["2"]["status"] == RULES_INCOMPLETE
    assert profile_rule_validation(_profile(), phases, 1)["status"] == "COMPLETE"
    assert profile_rule_validation(_profile(), phases, 2)["status"] == RULES_INCOMPLETE
    assert profile_rule_validation(_profile(), phases, 3)["status"] == RULES_INCOMPLETE


@pytest.mark.parametrize("change,field", [
    ({"challenge_type": "WEIRD"}, "challenge_type"),
    ({"account_currency": "US"}, "account_currency"),
    ({"account_size": "0"}, "account_size"),
    ({"metadata_json": {"risk_defaults": {"risk_mode": "FIXED", "fixed_risk_pct": "0.5"}}}, "metadata_json.risk_defaults.fixed_risk_pct"),
    ({"metadata_json": {"risk_defaults": {"risk_mode": "FIXED", "fixed_risk_pct": "0.01", "safety_buffer_pct": "1.2"}}},
     "metadata_json.risk_defaults.safety_buffer_pct"),
])
def test_profile_level_critical_fields(change, field):
    v = profile_rule_validation(_profile(**change), [_phase(1), _phase(2, "0.05")])
    assert v["status"] == RULES_INCOMPLETE and any(i["field"] == field for i in v["issues"]), v["issues"]


def test_qualifying_day_mode_and_dd_modes():
    v = profile_rule_validation(_profile(), [_phase(1, qualifying_day_mode="MIN_PROFIT_DAY")], 1)
    assert any("minimum_qualifying_day_profit_pct" in i["field"] for i in v["issues"])
    v = profile_rule_validation(_profile(), [_phase(1, max_drawdown_mode="GUESS")], 1)
    assert any(i["field"].endswith("max_drawdown_mode") for i in v["issues"])


def test_instant_requires_its_own_firm_rules():
    v = profile_rule_validation({"challenge_type": "INSTANT", "account_size": "50000", "account_currency": "USD",
                                 "rules_json": {"daily_drawdown_pct": "0.04"}}, [])
    fields = {i["field"] for i in v["issues"]}
    assert v["status"] == RULES_INCOMPLETE
    assert {"rules_json.rule_timezone", "rules_json.daily_reset_time", "rules_json.daily_drawdown_mode",
            "rules_json.max_drawdown_pct", "rules_json.max_drawdown_mode"} <= fields
    ok = profile_rule_validation({"challenge_type": "INSTANT", "account_size": "50000", "account_currency": "USD",
                                  "rules_json": {"rule_timezone": "UTC", "daily_reset_time": "00:00",
                                                 "daily_drawdown_pct": "0.04", "daily_drawdown_mode": "START_OF_DAY_EQUITY",
                                                 "max_drawdown_pct": "0.08", "max_drawdown_mode": "STATIC_INITIAL_BALANCE"}}, [])
    assert ok["status"] == "COMPLETE"


def test_informational_metadata_is_not_a_rule():
    from app.schemas.funded_backtests import FundedProfileCreate

    payload = FundedProfileCreate(**_profile(metadata_json={"purchase_date": "2026-11-01", "add_ons": ["Refundable fee", " "]}))
    assert payload.metadata_json.add_ons == ["Refundable fee"]
    v = profile_rule_validation({**_profile(), "metadata_json": payload.metadata_json.model_dump(mode="json")},
                                [_phase(1), _phase(2, "0.05")])
    assert v["status"] == "COMPLETE"   # purchase date / add-ons never make a profile (in)complete


def test_snapshot_version_defaults_to_one_for_pre_versioning_snapshots():
    assert snapshot_version(None) == 1 and snapshot_version({"profile": {}}) == 1
    assert snapshot_version({"profile": {"version": 3}}) == 3


# --------------------------------------------------------------------------- backtest / live loading (no DB)


def test_backtest_run_gate_includes_profile_level_rules():
    from app.api.v1.funded_backtests import _rules_validation
    from app.schemas.funded_backtests import FundedRunRequest

    payload = FundedRunRequest(profile_id=uuid.uuid4(), strategy_id="s", instrument_id=1, timeframe="5m",
                               start_date=date(2026, 1, 1), end_date=date(2026, 1, 31), risk_mode="FIXED",
                               fixed_risk_pct="0.01", phase_number=1)
    good = {"profile": _profile(), "phases": [_phase(1), _phase(2, "0.05")]}
    assert _rules_validation(good, payload)["complete"] is True
    bad = {"profile": _profile(account_currency=""), "phases": good["phases"]}
    out = _rules_validation(bad, payload)
    assert out["complete"] is False and any(i["field"] == "account_currency" for i in out["issues"])


def test_live_creation_rejects_incomplete_rules_inside_funded_branch_only():
    from app.api.v1 import live_deployments

    code = inspect.getsource(live_deployments._create_deployment_impl)  # create_deployment delegates here
    funded_branch = code[code.index("    else:\n        try:\n            profile, phases, risk_tiers"):]
    assert "profile_rule_validation" in funded_branch and "RULES_INCOMPLETE" in funded_branch
    standard_branch = code[code.index('    if policy == "STANDARD":'):code.index("    else:\n        try:\n            profile, phases, risk_tiers")]
    assert "profile_rule_validation" not in standard_branch


def test_standard_paths_have_no_profile_versioning():
    for rel in ("app/services/live/execution_engine.py", "app/services/backtest_service.py"):
        text = (API_ROOT / rel).read_text(encoding="utf-8")
        for needle in ("profile_version", "snapshot_version", "FundedAccountProfileVersion", "apply_profile_version"):
            assert needle not in text, (rel, needle)


def test_follower_must_match_account_profile_version():
    from app.services.live import funded_copy_service as fcs

    user, profile = uuid.uuid4(), uuid.uuid4()
    source = SimpleNamespace(id=uuid.uuid4(), user_id=user, account_policy_type="FUNDED", broker_account_id=uuid.uuid4(),
                             mode="DEMO", instrument="EURUSD", timeframe="5m")

    def target(version):
        return SimpleNamespace(id=uuid.uuid4(), user_id=user, account_policy_type="FUNDED", broker_account_id=uuid.uuid4(),
                               mode="DEMO", instrument="EURUSD", timeframe="5m", funded_risk_mode="FIXED",
                               funded_fixed_risk_pct=Decimal("0.005"), auto_runner_enabled=False, status="RUNNING",
                               auto_trade_enabled=True, funded_profile_id=profile, funded_phase_number=1,
                               funded_profile_snapshot={"profile": {"version": version}})

    class Db:
        def __init__(self, t):
            self.t = t

        async def get(self, model, key):
            return SimpleNamespace(id=key, user_id=user, status="CONNECTED", mode="DEMO", broker_code="TRADELOCKER",
                                   broker_name="TRADELOCKER")

        async def execute(self, stmt):
            if "funded_broker_account_states" in str(stmt):
                state = SimpleNamespace(status="ACTIVE", profile_id=profile, phase_number=1,
                                        profile_snapshot={"profile": {"version": 2}})
                return SimpleNamespace(one_or_none=lambda: state)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    same, older = target(2), target(1)
    assert asyncio.run(fcs.follower_block_reasons(Db(same), source, same, at_dispatch=True)) == []
    reasons = asyncio.run(fcs.follower_block_reasons(Db(older), source, older, at_dispatch=True))
    assert any("profile version" in r for r in reasons)


# --------------------------------------------------------------------------- PostgreSQL

from tests.test_funded_reservations_phase1c import DB_URL, TABLES as P1C_TABLES, _world, requires_pg  # noqa: E402

P6_TABLES = P1C_TABLES   # Phase 1C subset already includes funded_account_profile_versions
assert "funded_account_profile_versions" in P6_TABLES


@pytest_asyncio.fixture
async def pg(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import tests.test_funded_reservations_phase1c as p1c
    from app.services.live import funded_account_state_service as svc

    monkeypatch.setattr(p1c, "TABLES", P6_TABLES)
    schema = f"funded6_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, pool_size=10, max_overflow=5,
                                 connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(p1c._subset_metadata().create_all)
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


async def _users(Session):
    from app.db.models import User

    admin, alice, bob = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with Session() as db:
        for uid in (admin, alice, bob):
            db.add(User(id=uid, email=f"u{uid.hex[:8]}@t.io"))
        await db.commit()
    return ({"user_id": str(admin), "role": "ADMIN"}, {"user_id": str(alice), "role": "USER"},
            {"user_id": str(bob), "role": "USER"})


async def _api(Session, fn, *args, **kwargs):
    async with Session() as db:
        out = await fn(*args, db=db, **kwargs)
        return out["data"] if isinstance(out, dict) and "data" in out else out


def _create(**kw):
    from app.schemas.funded_backtests import FundedProfileCreate
    return FundedProfileCreate(**_profile(**kw))


def _update(expected_version, **kw):
    from app.schemas.funded_backtests import FundedProfileUpdate
    return FundedProfileUpdate(expected_version=expected_version, **_profile(**kw))


def _d(value):
    return Decimal(str(value))


@requires_pg
@pytest.mark.asyncio
async def test_pg_admin_only_templates_and_private_ownership(pg):
    from app.api.v1 import funded_backtests as api

    admin, alice, bob = await _users(pg)
    with pytest.raises(HTTPException) as denied:
        await _api(pg, api.create_profile, _create(is_template=True), current_user=alice)
    assert denied.value.status_code == 403
    template = await _api(pg, api.create_profile, _create(name="T", is_template=True), current_user=admin)
    assert template["is_template"] and template["user_id"] is None and template["version"] == 1
    assert template["rule_validation"]["status"] == "COMPLETE"
    async with pg() as db:
        with pytest.raises(HTTPException) as exc:
            await api.update_profile(uuid.UUID(template["id"]), _update(1, name="hack", is_template=True), current_user=alice, db=db)
        assert exc.value.status_code in (403, 404)
    async with pg() as db:
        with pytest.raises(HTTPException) as exc:
            await api.deactivate_profile(uuid.UUID(template["id"]), current_user=alice, db=db)
        assert exc.value.status_code == 404
    mine = await _api(pg, api.create_profile, _create(name="Mine"), current_user=alice)
    assert mine["user_id"] == alice["user_id"] and mine["ownership"] == "PRIVATE"
    async with pg() as db:   # another user can neither read nor edit a private profile
        with pytest.raises(HTTPException):
            await api.get_profile(uuid.UUID(mine["id"]), current_user=bob, db=db)
        with pytest.raises(HTTPException):
            await api.update_profile(uuid.UUID(mine["id"]), _update(1, name="x"), current_user=bob, db=db)
    listed = await _api(pg, api.list_profiles, current_user=bob)
    assert {p["id"] for p in listed} == {template["id"]}
    async with pg() as db:   # a private profile can never be flipped into a shared template
        with pytest.raises(HTTPException):
            await api.update_profile(uuid.UUID(mine["id"]), _update(1, name="Mine", is_template=True), current_user=alice, db=db)


@requires_pg
@pytest.mark.asyncio
async def test_pg_template_duplicate_is_independent_and_records_lineage(pg):
    from app.api.v1 import funded_backtests as api

    admin, alice, _ = await _users(pg)
    template = await _api(pg, api.create_profile, _create(name="T", is_template=True), current_user=admin)
    copy = await _api(pg, api.duplicate_profile, uuid.UUID(template["id"]), None, current_user=alice)
    assert copy["user_id"] == alice["user_id"] and not copy["is_template"] and copy["version"] == 1
    assert copy["source_template_id"] == template["id"] and copy["source_template_version"] == 1
    # The admin edits the template: the user's copy is untouched.
    edited = _update(1, name="T", is_template=True, phases=[_phase(1, "0.10"), _phase(2, "0.05")])
    updated = await _api(pg, api.update_profile, uuid.UUID(template["id"]), edited, current_user=admin)
    assert updated["version"] == 2
    again = await _api(pg, api.get_profile, uuid.UUID(copy["id"]), current_user=alice)
    assert _d(again["phases"][0]["profit_target_pct"]) == Decimal("0.08") and again["version"] == 1
    assert again["source_template_version"] == 1
    # The template version the copy came from is preserved as an immutable snapshot.
    versions = await _api(pg, api.list_profile_versions, uuid.UUID(template["id"]), current_user=alice)
    v1 = next(v for v in versions if v["version"] == 1)
    assert v1["recorded"] and _d(v1["snapshot"]["phases"][0]["profit_target_pct"]) == Decimal("0.08")
    with pytest.raises(HTTPException) as stale:   # optimistic version token: a stale editor cannot overwrite v2
        await _api(pg, api.update_profile, uuid.UUID(template["id"]), edited, current_user=admin)
    assert stale.value.status_code == 409


@requires_pg
@pytest.mark.asyncio
async def test_pg_edits_preserve_version_history(pg):
    from sqlalchemy import select

    from app.api.v1 import funded_backtests as api
    from app.db.models import FundedAccountProfileVersion

    _, alice, _ = await _users(pg)
    mine = await _api(pg, api.create_profile, _create(name="Mine"), current_user=alice)
    pid = uuid.UUID(mine["id"])
    for expected, target in ((1, "0.09"), (2, "0.10")):
        await _api(pg, api.update_profile, pid, _update(expected, name="Mine", phases=[_phase(1, target), _phase(2, "0.05")]),
                   current_user=alice)
    async with pg() as db:
        rows = (await db.execute(select(FundedAccountProfileVersion).where(FundedAccountProfileVersion.profile_id == pid)
                                 .order_by(FundedAccountProfileVersion.version))).scalars().all()
    assert [r.version for r in rows] == [1, 2, 3]
    assert [_d(r.snapshot["phases"][0]["profit_target_pct"]) for r in rows] == [Decimal("0.08"), Decimal("0.09"), Decimal("0.10")]
    assert [r.snapshot["profile"]["version"] for r in rows] == [1, 2, 3]
    assert all(r.rule_status == "COMPLETE" for r in rows)


@requires_pg
@pytest.mark.asyncio
async def test_pg_rules_incomplete_on_template_activation_and_private_draft(pg):
    from app.api.v1 import funded_backtests as api

    admin, alice, _ = await _users(pg)
    with pytest.raises(HTTPException) as exc:
        await _api(pg, api.create_profile, _create(is_template=True, rules_json={"rule_timezone": "UTC"}), current_user=admin)
    assert exc.value.status_code == 400 and exc.value.detail["code"] == RULES_INCOMPLETE
    draft = await _api(pg, api.create_profile, _create(name="Draft", rules_json={"rule_timezone": "UTC"}), current_user=alice)
    assert draft["rule_validation"]["status"] == RULES_INCOMPLETE   # saved as a draft, never defaulted
    await _api(pg, api.deactivate_profile, uuid.UUID(draft["id"]), current_user=alice)
    with pytest.raises(HTTPException) as exc:
        await _api(pg, api.activate_profile, uuid.UUID(draft["id"]), current_user=alice)
    assert exc.value.detail["code"] == RULES_INCOMPLETE


async def _complete_world_profile(Session, w):
    """Give the Phase 1C world's profile complete firm rules (rules_json keys) and return its id."""
    from app.db.models import FundedAccountProfile, StrategyDeployment

    async with Session() as db:
        dep = await db.get(StrategyDeployment, w.deps["a1"])
        profile = await db.get(FundedAccountProfile, dep.funded_profile_id)
        profile.rules_json = {"rule_timezone": "UTC", "daily_reset_time": "00:00", "profit_target_metric": "BALANCE"}
        phase = (await db.run_sync(lambda s: list(profile.phases)))[0]
        phase.profit_target_pct = Decimal("0.08")
        await db.commit()
        return profile.id


async def _bump_profile_version(Session, profile_id, **phase_changes):
    from app.db.models import FundedAccountProfile

    async with Session() as db:
        profile = await db.get(FundedAccountProfile, profile_id)
        phase = (await db.run_sync(lambda s: list(profile.phases)))[0]
        for key, value in phase_changes.items():
            setattr(phase, key, value)
        profile.version = int(profile.version or 1) + 1
        await db.commit()


@requires_pg
@pytest.mark.asyncio
async def test_pg_assignment_version_conflicts_and_shared_account(pg):
    from app.db.models import StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    w = await _world(pg)
    async with pg() as db:   # the world's STANDARD deployment on account A is retired: funded accounts are dedicated
        (await db.get(StrategyDeployment, w.deps["std"])).status = "ARCHIVED"
        await db.commit()
    async with pg() as db:   # a second deployment on the same account reuses the one assignment
        dep = await db.get(StrategyDeployment, w.deps["a2"])
        state = await svc.ensure_account_state_for_deployment(db, dep)
        assert state.status == "ACTIVE" and snapshot_version(state.profile_snapshot) == 1
        dep.funded_profile_snapshot = {"profile": {"version": 2}}
        with pytest.raises(svc.FundedAccountStateError, match="version"):
            await svc.ensure_account_state_for_deployment(db, dep)   # same profile/phase, other version
        await db.rollback()


async def _pending_account(Session, w, profile_id):
    """A third broker account assigned to the profile but never verified (PENDING_VERIFICATION) + two deployments."""
    from app.db.models import BrokerAccount, StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    async with Session() as db:
        acc = BrokerAccount(id=uuid.uuid4(), user_id=w.owner, account_label="pending")
        db.add(acc)
        await db.flush()
        deps = [StrategyDeployment(id=uuid.uuid4(), user_id=w.owner, strategy_id="s1", name=f"p{i}", instrument="EURUSD",
                                   timeframe="5m", broker_account_id=acc.id, account_policy_type="FUNDED",
                                   funded_profile_id=profile_id, funded_phase_number=1) for i in (1, 2)]
        db.add_all(deps)
        await db.commit()
    async with Session() as db:
        state = await svc.assign_funded_profile(db, broker_account_id=acc.id, user_id=w.owner, profile_id=profile_id)
        await db.commit()
        assert state.status == "PENDING_VERIFICATION" and snapshot_version(state.profile_snapshot) == 1
    return acc.id, [d.id for d in deps]


@requires_pg
@pytest.mark.asyncio
async def test_pg_verified_account_keeps_frozen_version(pg):
    """A profile edit never reaches a verified account, and an explicit apply is refused there (Phase 1 invariant)."""
    from app.db.models import StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    w = await _world(pg)
    profile_id = await _complete_world_profile(pg, w)
    async with pg() as db:
        before = await svc._lock_state(db, w.b)
        frozen_rules, frozen_status = dict(before.phase_rules_snapshot), before.status
        await db.rollback()
    await _bump_profile_version(pg, profile_id, daily_drawdown_pct=Decimal("0.04"))
    async with pg() as db:
        dep = await db.get(StrategyDeployment, w.deps["b1"])
        with pytest.raises(svc.FundedAccountStateError, match="immutable"):
            await svc.apply_profile_version(db, dep, user_id=w.owner)
        await db.rollback()
    async with pg() as db:
        state = await svc._lock_state(db, w.b)
        assert frozen_status == "ACTIVE" and state.status == "ACTIVE"
        assert snapshot_version(state.profile_snapshot) == 1 and dict(state.phase_rules_snapshot) == frozen_rules
        assert snapshot_version((await db.get(StrategyDeployment, w.deps["b1"])).funded_profile_snapshot) == 1
        await db.rollback()


@requires_pg
@pytest.mark.asyncio
async def test_pg_apply_profile_version_is_explicit_and_requires_revalidation(pg):
    from sqlalchemy import select

    from app.db.models import FundedAccountProfile, FundedAccountStateEvent, StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    w = await _world(pg)
    profile_id = await _complete_world_profile(pg, w)
    account, (p1, p2) = await _pending_account(pg, w, profile_id)
    await _bump_profile_version(pg, profile_id, daily_drawdown_pct=Decimal("0.04"))
    async with pg() as db:   # a plain edit changes nothing on the assigned account
        state = await svc._lock_state(db, account)
        assert snapshot_version(state.profile_snapshot) == 1
        assert Decimal(str(state.phase_rules_snapshot["daily_drawdown_pct"])) == Decimal("0.05")
        await db.rollback()
    async with pg() as db:   # a RUNNING deployment on the account blocks the apply
        (await db.get(StrategyDeployment, p2)).status = "RUNNING"
        await db.commit()
    async with pg() as db:
        dep = await db.get(StrategyDeployment, p1)
        with pytest.raises(svc.FundedAccountStateError, match="Stop every funded deployment"):
            await svc.apply_profile_version(db, dep, user_id=w.owner)
        await db.rollback()
    async with pg() as db:
        (await db.get(StrategyDeployment, p2)).status = "STOPPED"
        await db.commit()
    async with pg() as db:   # another user can never apply on this account
        dep = await db.get(StrategyDeployment, p1)
        with pytest.raises(svc.FundedAccountStateError, match="not found"):
            await svc.apply_profile_version(db, dep, user_id=uuid.uuid4())
        await db.rollback()
    async with pg() as db:   # a day-boundary change is fine before verification
        profile = await db.get(FundedAccountProfile, profile_id)
        profile.rules_json = {**profile.rules_json, "rule_timezone": "America/New_York"}
        await db.commit()
    async with pg() as db:
        dep = await db.get(StrategyDeployment, p1)
        result = await svc.apply_profile_version(db, dep, user_id=w.owner)
        await db.commit()
    assert result["from_version"] == 1 and result["to_version"] == 2
    assert result["account_status"] == "PENDING_VERIFICATION" and result["revalidation_required"] is True
    async with pg() as db:
        state = await svc._lock_state(db, account)
        assert snapshot_version(state.profile_snapshot) == 2 and state.status == "PENDING_VERIFICATION"
        assert Decimal(str(state.phase_rules_snapshot["daily_drawdown_pct"])) == Decimal("0.04")
        assert state.rule_timezone == "America/New_York"
        for dep_id in (p1, p2):   # every funded deployment on the account moved together
            assert snapshot_version((await db.get(StrategyDeployment, dep_id)).funded_profile_snapshot) == 2
        events = (await db.execute(select(FundedAccountStateEvent.event_type).where(
            FundedAccountStateEvent.account_state_id == state.id))).scalars().all()
        assert "PROFILE_VERSION_APPLIED" in events
        for other in (w.a, w.b):   # verified accounts on the same profile are untouched
            assert snapshot_version((await svc._lock_state(db, other)).profile_snapshot) == 1
        await db.rollback()
    async with pg() as db:   # applying the same version again is refused (no silent re-freeze)
        dep = await db.get(StrategyDeployment, p1)
        with pytest.raises(svc.FundedAccountStateError, match="already uses profile version 2"):
            await svc.apply_profile_version(db, dep, user_id=w.owner)
        await db.rollback()


@requires_pg
@pytest.mark.asyncio
async def test_pg_deactivated_profile_keeps_running_assignment(pg):
    from app.db.models import FundedAccountProfile, StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    w = await _world(pg)
    async with pg() as db:
        dep = await db.get(StrategyDeployment, w.deps["b1"])
        profile = await db.get(FundedAccountProfile, dep.funded_profile_id)
        profile.is_active = False
        dep.status = "RUNNING"
        await db.commit()
    async with pg() as db:   # start/restart of an existing assignment needs no active profile
        dep = await db.get(StrategyDeployment, w.deps["b1"])
        state = await svc.ensure_account_state_for_deployment(db, dep)
        assert state is not None and state.status == "ACTIVE" and snapshot_version(state.profile_snapshot) == 1
        dep.status = "STOPPED"
        with pytest.raises(svc.FundedAccountStateError, match="inactive"):   # but nothing can be applied from it
            await svc.apply_profile_version(db, dep, user_id=w.owner)
        await db.rollback()
