"""Funded V1 Phase 1A: persistent account-level funded state (schema only).

Static tests always run: Alembic graph/parent, model <-> migration parity, ownership FK shape.
PostgreSQL tests run only when FUNDED_STATE_TEST_DATABASE_URL (or FEATURE_ACCESS_TEST_DATABASE_URL)
points at a DISPOSABLE database. Each test builds the relevant tables (real foreign keys and
check constraints) in its own schema and drops the schema afterwards.
"""
from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio

API_ROOT = Path(__file__).resolve().parents[1]
REVISION = "20261231_funded_broker_account_state"
PARENT = "20261230_funded_trade_fill_prices"
TABLE = "funded_broker_account_states"
DB_URL = os.getenv("FUNDED_STATE_TEST_DATABASE_URL") or os.getenv("FEATURE_ACCESS_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FUNDED_STATE_TEST_DATABASE_URL not set")
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _model():
    import app.main  # noqa: F401  (registers every model)
    from app.db.models import FundedBrokerAccountState

    return FundedBrokerAccountState


def _migration_module():
    import importlib.util

    path = API_ROOT / "alembic" / "versions" / f"{REVISION}.py"
    spec = importlib.util.spec_from_file_location("phase1a_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _migration_table():
    """Run the migration's upgrade() against a recording op to capture its create_table call."""
    import sqlalchemy as sa

    module = _migration_module()
    captured: dict = {"indexes": [], "unique": []}

    class RecordingOp:
        def execute(self, *_a, **_k):
            pass

        def create_unique_constraint(self, name, table, cols):
            captured["unique"].append((name, table, tuple(cols)))

        def create_table(self, name, *items):
            captured["table"] = sa.Table(name, sa.MetaData(), *items)

        def create_index(self, name, table, cols, **_k):
            captured["indexes"].append((name, table, tuple(cols)))

    original = module.op
    module.op = RecordingOp()
    try:
        module.upgrade()
    finally:
        module.op = original
    return module, captured


# --------------------------------------------------------------------------- static


def test_alembic_graph_has_single_head_and_expected_parent():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(API_ROOT / "alembic.ini")))
    assert len(script.get_heads()) == 1  # linear graph; later phases build on this revision
    rev = script.get_revision(REVISION)
    assert rev.down_revision == PARENT
    assert [r.revision for r in script.walk_revisions() if r.down_revision == PARENT] == [REVISION]


def test_migration_matches_model_columns_constraints_and_indexes():
    from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

    model_table = _model().__table__
    module, cap = _migration_table()
    mig = cap["table"]

    assert mig.name == model_table.name == TABLE
    # Columns added by the Phase 1C migration (verified in test_funded_reservations_phase1c.py).
    later = {"exposure_synced_at", "exposure_complete", "exposure_incomplete_reason", "reserved_risk",
             "open_exposure_risk", "unknown_exposure_count"}
    # Columns/checks added by the Phase 4 migration (verified in test_funded_protection_phase4.py).
    import importlib.util
    from pathlib import Path as _P
    spec4 = importlib.util.spec_from_file_location(
        "p4", _P(__file__).resolve().parents[1] / "alembic" / "versions" / "20270103_funded_account_protection.py")
    p4 = importlib.util.module_from_spec(spec4)
    spec4.loader.exec_module(p4)
    added4 = []

    class _Op4:
        def __getattr__(self, name):
            return (lambda table, column: added4.append(column.name)) if name == "add_column" else (lambda *a, **k: None)
    p4.op = _Op4()
    p4.upgrade()
    later |= set(added4)
    later_checks = set(p4.STATE_CHECKS)
    assert set(mig.c.keys()) == set(model_table.c.keys()) - later
    for col in (c for c in model_table.columns if c.name not in later):
        assert mig.c[col.name].nullable == col.nullable, col.name
        assert type(mig.c[col.name].type).__name__ == type(col.type).__name__, col.name

    def names(table, kind):
        return {c.name for c in table.constraints if isinstance(c, kind)}

    for kind in (CheckConstraint, UniqueConstraint, ForeignKeyConstraint):
        assert names(mig, kind) - {None} == names(model_table, kind) - {None} - later_checks, kind.__name__
    assert {n for n, _, _ in cap["indexes"]} == {i.name for i in model_table.indexes}
    assert cap["unique"] == [("uq_broker_accounts_id_user", "broker_accounts", ("id", "user_id"))]

    from app.db.models.funded_live import FUNDED_ACCOUNT_STATUSES

    assert tuple(module.STATUSES) == tuple(p4.OLD_STATUSES)
    assert tuple(p4.NEW_STATUSES) == FUNDED_ACCOUNT_STATUSES


def test_ownership_is_a_composite_fk_to_broker_account_owner_pair():
    from sqlalchemy import ForeignKeyConstraint, UniqueConstraint

    from app.db.models import BrokerAccount

    table = _model().__table__
    owner_fk = next(c for c in table.constraints if c.name == "fk_funded_broker_account_states_account_owner")
    assert isinstance(owner_fk, ForeignKeyConstraint)
    assert [c.name for c in owner_fk.columns] == ["broker_account_id", "user_id"]
    assert [e.target_fullname for e in owner_fk.elements] == ["broker_accounts.id", "broker_accounts.user_id"]
    assert any(isinstance(c, UniqueConstraint) and c.name == "uq_broker_accounts_id_user"
               and [x.name for x in c.columns] == ["id", "user_id"] for c in BrokerAccount.__table__.constraints)
    assert any(isinstance(c, UniqueConstraint) and [x.name for x in c.columns] == ["broker_account_id"]
               for c in table.constraints)
    profile_fk = next(iter(table.c.profile_id.foreign_keys))
    assert profile_fk.target_fullname == "funded_account_profiles.id" and profile_fk.ondelete == "RESTRICT"
    assert _model().__mapper__.version_id_col is table.c.state_version


def test_execution_engine_does_not_reference_account_state():
    source = (API_ROOT / "app" / "services" / "live" / "execution_engine.py")
    if source.exists():
        assert "FundedBrokerAccountState" not in source.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- PostgreSQL

TABLES = ("users", "broker_providers", "broker_accounts", "funded_account_profiles",
          "funded_account_phases", "funded_risk_tiers", TABLE)


def _subset_metadata():
    """Copy only the tables this phase touches, keeping FKs between them (and their checks)."""
    from sqlalchemy import ForeignKeyConstraint, MetaData

    from app.db.base import Base

    _model()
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

    schema = f"funded1a_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_subset_metadata().create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


async def _seed(Session):
    """Two users, one broker account each, one profile with one phase and one risk tier."""
    from app.db.models import BrokerAccount, FundedAccountPhase, FundedAccountProfile, FundedRiskTier, User

    async with Session() as db:
        alice, bob = User(id=uuid.uuid4(), email=f"a{uuid.uuid4().hex[:6]}@t.io"), User(id=uuid.uuid4(), email=f"b{uuid.uuid4().hex[:6]}@t.io")
        db.add_all([alice, bob])
        await db.flush()
        acc_a = BrokerAccount(id=uuid.uuid4(), user_id=alice.id, account_label="A funded")
        acc_b = BrokerAccount(id=uuid.uuid4(), user_id=bob.id, account_label="B funded")
        profile = FundedAccountProfile(id=uuid.uuid4(), user_id=alice.id, name="Two-step 100k",
                                       challenge_type="TWO_STEP", account_size=Decimal("100000"))
        profile.phases.append(FundedAccountPhase(
            phase_number=1, phase_name="Challenge", sequence=1, profit_target_pct=Decimal("8"),
            daily_drawdown_pct=Decimal("5"), daily_drawdown_mode="BALANCE", max_drawdown_pct=Decimal("10"),
            max_drawdown_mode="STATIC"))
        profile.risk_tiers.append(FundedRiskTier(name="Base", sort_order=1, risk_percent=Decimal("0.5")))
        db.add_all([acc_a, acc_b, profile])
        await db.commit()
        return alice.id, bob.id, acc_a.id, acc_b.id, profile.id


async def _snapshots(Session, profile_id):
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.db.models import FundedAccountProfile
    from app.services.funded_backtest.snapshots import build_profile_snapshot

    async with Session() as db:
        profile = (await db.execute(select(FundedAccountProfile).where(FundedAccountProfile.id == profile_id)
                                    .options(selectinload(FundedAccountProfile.phases), selectinload(FundedAccountProfile.risk_tiers)))).unique().scalar_one()
        snap = build_profile_snapshot(profile, profile.phases, profile.risk_tiers)
    return snap, snap["phases"][0], snap["risk_tiers"], snap["rule_engine_version"]


def _state(user_id, account_id, profile_id, snap, phase, tiers, engine_version, **over):
    model = _model()
    values = dict(broker_account_id=account_id, user_id=user_id, profile_id=profile_id, phase_number=1,
                  profile_snapshot=snap, phase_rules_snapshot=phase, risk_plan_snapshot=tiers,
                  rule_engine_version=engine_version, initial_account_size=Decimal("100000"))
    values.update(over)
    return model(**values)


async def _expect_integrity_error(Session, obj, constraint):
    from sqlalchemy.exc import IntegrityError

    async with Session() as db:
        db.add(obj)
        with pytest.raises(IntegrityError) as err:
            await db.commit()
        assert constraint in str(err.value)


@requires_pg
@pytest.mark.asyncio
async def test_pg_account_ownership_enforced_and_cascades_with_account(pg):
    from sqlalchemy import delete, func, select

    from app.db.models import BrokerAccount

    alice, bob, acc_a, acc_b, profile_id = await _seed(pg)
    snap, phase, tiers, ver = await _snapshots(pg, profile_id)

    # Bob cannot own state for Alice's account, nor Alice for Bob's.
    await _expect_integrity_error(pg, _state(bob, acc_a, profile_id, snap, phase, tiers, ver),
                                  "fk_funded_broker_account_states_account_owner")
    await _expect_integrity_error(pg, _state(alice, acc_b, profile_id, snap, phase, tiers, ver),
                                  "fk_funded_broker_account_states_account_owner")

    async with pg() as db:
        db.add(_state(alice, acc_a, profile_id, snap, phase, tiers, ver))
        await db.commit()
    async with pg() as db:
        row = (await db.execute(select(_model()))).unique().scalar_one()
        assert row.broker_account.id == acc_a and row.broker_account.user_id == alice == row.user_id
        assert row.status == "PENDING_VERIFICATION" and row.state_version == 1

    async with pg() as db:  # deleting the broker account removes its funded state
        await db.execute(delete(BrokerAccount).where(BrokerAccount.id == acc_a))
        await db.commit()
        assert (await db.execute(select(func.count()).select_from(_model()))).scalar_one() == 0


@requires_pg
@pytest.mark.asyncio
async def test_pg_one_state_per_broker_account(pg):
    alice, _bob, acc_a, _acc_b, profile_id = await _seed(pg)
    snap, phase, tiers, ver = await _snapshots(pg, profile_id)
    async with pg() as db:
        db.add(_state(alice, acc_a, profile_id, snap, phase, tiers, ver))
        await db.commit()
    await _expect_integrity_error(pg, _state(alice, acc_a, profile_id, snap, phase, tiers, ver, phase_number=2),
                                  "uq_funded_broker_account_states_account")


@requires_pg
@pytest.mark.asyncio
async def test_pg_profile_and_phase_snapshot_survive_profile_edit_and_block_delete(pg):
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import selectinload

    from app.db.models import FundedAccountPhase, FundedAccountProfile

    alice, _bob, acc_a, _acc_b, profile_id = await _seed(pg)
    snap, phase, tiers, ver = await _snapshots(pg, profile_id)
    async with pg() as db:
        db.add(_state(alice, acc_a, profile_id, snap, phase, tiers, ver))
        await db.commit()

    # Edit the live profile the way the profile API does: clear and recreate phases, change rules.
    async with pg() as db:
        profile = (await db.execute(select(FundedAccountProfile).where(FundedAccountProfile.id == profile_id)
                                    .options(selectinload(FundedAccountProfile.phases)))).unique().scalar_one()
        profile.name = "Edited"
        profile.phases.clear()
        await db.flush()
        profile.phases.append(FundedAccountPhase(
            phase_number=1, phase_name="Harder", sequence=1, profit_target_pct=Decimal("12"),
            daily_drawdown_pct=Decimal("3"), daily_drawdown_mode="EQUITY", max_drawdown_pct=Decimal("6"),
            max_drawdown_mode="TRAILING"))
        await db.commit()

    async with pg() as db:
        row = (await db.execute(select(_model()))).unique().scalar_one()
        assert row.profile_id == profile_id and row.phase_number == 1
        assert row.profile_snapshot == snap and row.profile_snapshot["profile"]["name"] == "Two-step 100k"
        assert row.phase_rules_snapshot == phase
        assert Decimal(row.phase_rules_snapshot["max_drawdown_pct"]) == Decimal("10")
        assert row.phase_rules_snapshot["max_drawdown_mode"] == "STATIC"
        assert row.risk_plan_snapshot == tiers and row.rule_engine_version == ver
        assert row.snapshot_taken_at is not None

    async with pg() as db:  # a profile in use by an account cannot be deleted
        profile = await db.get(FundedAccountProfile, profile_id)
        await db.delete(profile)
        with pytest.raises(IntegrityError):
            await db.commit()

    # Snapshot shape is enforced (object/object/array) and phase numbers start at 1.
    await _expect_integrity_error(pg, _state(alice, acc_a, profile_id, snap, [phase], tiers, ver),
                                  "ck_funded_account_state_snapshots")
    await _expect_integrity_error(pg, _state(alice, acc_a, profile_id, snap, phase, tiers, ver, phase_number=0),
                                  "ck_funded_account_state_phase")


@requires_pg
@pytest.mark.asyncio
async def test_pg_lifecycle_fields_are_validated(pg):
    from sqlalchemy import select, update
    from sqlalchemy.orm.exc import StaleDataError

    alice, _bob, acc_a, _acc_b, profile_id = await _seed(pg)
    snap, phase, tiers, ver = await _snapshots(pg, profile_id)
    base = (alice, acc_a, profile_id, snap, phase, tiers, ver)

    invalid = [
        ({"status": "RUNNING"}, "ck_funded_account_state_status"),
        ({"status": "ACTIVE"}, "ck_funded_account_state_active_ready"),
        ({"status": "LOCKED", "locked_at": NOW}, "ck_funded_account_state_locked"),
        ({"status": "BREACHED", "breached_at": NOW}, "ck_funded_account_state_breached"),
        ({"status": "TARGET_REACHED"}, "ck_funded_account_state_target"),
        ({"status": "PASSED"}, "ck_funded_account_state_passed"),
        ({"status": "PAYOUT_ELIGIBLE"}, "ck_funded_account_state_payout"),
        ({"status": "CLOSED"}, "ck_funded_account_state_closed"),
        ({"last_verified_balance": Decimal("1"), "last_verified_equity": Decimal("1")}, "ck_funded_account_state_verified_snapshot"),
        ({"daily_rule_date": date(2026, 12, 8)}, "ck_funded_account_state_daily_baseline"),
        ({"initial_account_size": Decimal("0")}, "ck_funded_account_state_size"),
    ]
    for over, constraint in invalid:
        await _expect_integrity_error(pg, _state(*base, **over), constraint)

    verified = dict(
        status="ACTIVE", last_verified_balance=Decimal("100000"), last_verified_equity=Decimal("99950.5"),
        broker_snapshot_at=NOW, phase_started_at=NOW, phase_start_balance=Decimal("100000"),
        phase_start_equity=Decimal("100000"), daily_rule_date=date(2026, 12, 8),
        daily_baseline_balance=Decimal("100000"), daily_baseline_equity=Decimal("100000"), daily_baseline_at=NOW,
        max_drawdown_mode="STATIC", max_drawdown_reference=Decimal("100000"), high_water_balance=Decimal("100000"),
        high_water_equity=Decimal("100000"), max_loss_floor=Decimal("90000"), max_drawdown_reference_at=NOW,
    )
    async with pg() as db:
        db.add(_state(*base, **verified))
        await db.commit()

    async with pg() as db:  # ACTIVE -> LOCKED -> BREACHED, each a new state_version
        row = (await db.execute(select(_model()))).unique().scalar_one()
        assert row.state_version == 1 and row.last_verified_equity == Decimal("99950.5")
        row.status, row.lock_reason, row.locked_at = "LOCKED", "Daily loss limit reached", NOW
        await db.commit()
        assert row.state_version == 2
        row.status, row.breached_at, row.breach_rule, row.breach_reason = "BREACHED", NOW, "MAX_DRAWDOWN", "Equity below floor"
        await db.commit()
        assert row.state_version == 3 and row.lock_reason == "Daily loss limit reached"

    async with pg() as stale_db:  # a writer holding an older version cannot overwrite newer state
        stale = (await stale_db.execute(select(_model()))).unique().scalar_one()
        async with pg() as other:
            await other.execute(update(_model()).values(state_version=_model().state_version + 1))
            await other.commit()
        stale.status, stale.closed_at = "CLOSED", NOW
        with pytest.raises(StaleDataError):
            await stale_db.commit()
