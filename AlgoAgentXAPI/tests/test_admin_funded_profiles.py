"""Admin -> Funded Profiles: global templates, read-only oversight of user profiles, isolation rules.

DB-free tests always run. PostgreSQL tests reuse the disposable Phase 1C/6 schema-per-test world and need
FUNDED_STATE_TEST_DATABASE_URL (a dedicated, EMPTY disposable database; never development or production).
"""
from __future__ import annotations

import asyncio
import inspect
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import HTTPException

API_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = API_ROOT.parent / "AlgoAgentXApp"


# --------------------------------------------------------------------------- DB-free


def test_every_admin_funded_profile_route_requires_admin_session():
    from app.api.v1 import admin_funded_profiles as mod
    from app.core.dependencies import get_admin_user

    routes = [r for r in mod.router.routes]
    assert len(routes) == 8
    for route in routes:
        deps = {d.call for d in route.dependant.dependencies}
        assert get_admin_user in deps, route.path


def test_admin_router_is_mounted_under_admin_prefix():
    from app.main import app

    paths = {r.path for r in app.routes}
    assert "/api/v1/admin/funded-profiles/templates" in paths
    assert "/api/v1/admin/funded-profiles/profiles/{profile_id}" in paths


def test_normal_user_is_denied_by_admin_dependency():
    from app.core.dependencies import get_admin_user

    with pytest.raises(HTTPException) as exc:
        asyncio.run(get_admin_user(current_user={"user_id": str(uuid.uuid4()), "role": "user", "mfa": False}, db=None))
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException):   # an admin role without an MFA session is refused too
        asyncio.run(get_admin_user(current_user={"user_id": str(uuid.uuid4()), "role": "admin", "mfa": False}, db=None))


def test_account_numbers_are_masked():
    from app.api.v1.admin_funded_profiles import mask_account_number

    assert mask_account_number("123456789") == "****6789"
    assert mask_account_number("12") == "****"
    assert mask_account_number(None) is None and mask_account_number("") is None


def test_oversight_never_selects_broker_credentials():
    from app.api.v1 import admin_funded_profiles as mod

    source = inspect.getsource(mod)
    for secret in ("encrypted_password", "encrypted_token", "encrypted_api_key", "encrypted_api_secret",
                   "encrypted_refresh_token", "encrypted_client_secret", "encrypted_api_passphrase"):
        assert secret not in source


def test_frontend_admin_route_sidebar_and_backtest_shortcut():
    sidebar = (APP_ROOT / "components/layout/Sidebar.tsx").read_text(encoding="utf-8")
    brokers, profiles, live = (sidebar.index('href: "/admin/brokers"'), sidebar.index('href: "/admin/funded-profiles"'),
                               sidebar.index('href: "/admin/live-trading"'))
    assert brokers < profiles < live
    assert (APP_ROOT / "app/(admin)/admin/funded-profiles/page.tsx").exists()
    backtests = (APP_ROOT / "app/(admin)/admin/backtests/page.tsx").read_text(encoding="utf-8")
    assert "/admin/funded-profiles" in backtests and "Manage Funded Profiles" in backtests


# --------------------------------------------------------------------------- PostgreSQL

from tests.test_funded_reservations_phase1c import DB_URL, TABLES as P1C_TABLES, requires_pg  # noqa: E402
from tests.test_funded_profiles_phase6 import _api, _create, _phase, _update  # noqa: E402

TABLES = tuple(P1C_TABLES) + tuple(t for t in ("admin_audit_log",) if t not in P1C_TABLES)


@pytest_asyncio.fixture
async def pg(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import tests.test_funded_reservations_phase1c as p1c
    from app.services.live import funded_account_state_service as svc
    from app.services.funded_backtest.profile_versioning import reset_profile_version_schema_cache_for_tests

    monkeypatch.setattr(p1c, "TABLES", TABLES)
    schema = f"adminfp_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, pool_size=10, max_overflow=5,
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


async def _people(Session):
    from app.db.models import User

    ids = {k: uuid.uuid4() for k in ("admin", "alice", "bob")}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}-{uid.hex[:6]}@t.io", fullname=name.title(), role="admin" if name == "admin" else "user"))
        await db.commit()
    admin = {"user_id": str(ids["admin"]), "role": "admin", "mfa": True}
    return admin, {"user_id": str(ids["alice"]), "role": "user"}, {"user_id": str(ids["bob"]), "role": "user"}


async def _audit_actions(Session):
    from sqlalchemy import select
    from app.db.models import AdminAuditLog

    async with Session() as db:
        return [r.action for r in (await db.execute(select(AdminAuditLog).order_by(AdminAuditLog.id))).scalars()]


async def _account(Session, owner: dict, login="987654321"):
    from app.db.models import BrokerAccount

    async with Session() as db:
        acc = BrokerAccount(id=uuid.uuid4(), user_id=uuid.UUID(owner["user_id"]), account_label="GFT 100k", login_id=login,
                            encrypted_password="SECRET-CIPHERTEXT", broker_name="TRADELOCKER")
        db.add(acc)
        await db.commit()
        return acc.id


@requires_pg
@pytest.mark.asyncio
async def test_pg_admin_template_create_edit_activate_deactivate_is_audited(pg):
    from app.api.v1 import admin_funded_profiles as adm, funded_backtests as api

    admin, alice, bob = await _people(pg)
    created = await _api(pg, adm.create_template, _create(name="GFT 2-Step"), admin=admin)   # is_template forced
    tid = uuid.UUID(created["id"])
    assert created["is_template"] and created["user_id"] is None and created["version"] == 1
    updated = await _api(pg, adm.update_template, tid, _update(1, name="GFT 2-Step v2"), admin=admin)
    assert updated["version"] == 2 and updated["is_template"]
    await _api(pg, adm.deactivate_template, tid, admin=admin)
    templates = await _api(pg, adm.list_templates, admin=admin)
    assert [t["is_active"] for t in templates if t["id"] == created["id"]] == [False]
    await _api(pg, adm.activate_template, tid, admin=admin)
    versions = await _api(pg, adm.template_versions, tid, admin=admin)
    assert [v["version"] for v in versions] == [2, 1]
    assert await _audit_actions(pg) == ["funded_template.created", "funded_template.updated",
                                        "funded_template.deactivated", "funded_template.activated"]
    # Template endpoints refuse private profiles (no conversion, no edits of users' profiles through them).
    mine = await _api(pg, api.create_profile, _create(name="Mine"), current_user=alice)
    with pytest.raises(HTTPException) as exc:
        await _api(pg, adm.update_template, uuid.UUID(mine["id"]), _update(1, name="hijack"), admin=admin)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await _api(pg, adm.deactivate_template, uuid.UUID(mine["id"]), admin=admin)
    assert exc.value.status_code == 404


@requires_pg
@pytest.mark.asyncio
async def test_pg_templates_visible_to_all_and_private_profiles_isolated(pg):
    from app.api.v1 import funded_backtests as api

    admin, alice, bob = await _people(pg)
    template = await _api(pg, api.create_profile, _create(name="T", is_template=True), current_user=admin)
    alice_p = await _api(pg, api.create_profile, _create(name="Alice private"), current_user=alice)
    bob_p = await _api(pg, api.create_profile, _create(name="Bob private"), current_user=bob)
    admin_p = await _api(pg, api.create_profile, _create(name="Admin private"), current_user=admin)

    assert {p["id"] for p in await _api(pg, api.list_profiles, current_user=alice)} == {template["id"], alice_p["id"]}
    assert {p["id"] for p in await _api(pg, api.list_profiles, current_user=bob)} == {template["id"], bob_p["id"]}
    # The admin's normal picker shows templates + own profiles only, never other users' private profiles.
    assert {p["id"] for p in await _api(pg, api.list_profiles, current_user=admin)} == {template["id"], admin_p["id"]}

    for fn in (api.get_profile, api.list_profile_versions):
        with pytest.raises(HTTPException) as exc:
            await _api(pg, fn, uuid.UUID(alice_p["id"]), current_user=bob)
        assert exc.value.status_code == 404
    with pytest.raises(HTTPException):
        await _api(pg, api.duplicate_profile, uuid.UUID(alice_p["id"]), None, current_user=bob)
    # Users cannot edit or deactivate global templates.
    with pytest.raises(HTTPException):
        await _api(pg, api.update_profile, uuid.UUID(template["id"]), _update(1, name="x", is_template=True), current_user=alice)
    with pytest.raises(HTTPException):
        await _api(pg, api.deactivate_profile, uuid.UUID(template["id"]), current_user=alice)
    # Admins cannot silently modify a user's private profile either.
    with pytest.raises(HTTPException) as exc:
        await _api(pg, api.update_profile, uuid.UUID(alice_p["id"]), _update(1, name="admin edit"), current_user=admin)
    assert exc.value.status_code == 404
    for fn in (api.deactivate_profile, api.activate_profile):
        with pytest.raises(HTTPException) as exc:
            await _api(pg, fn, uuid.UUID(alice_p["id"]), current_user=admin)
        assert exc.value.status_code == 404
    still = await _api(pg, api.get_profile, uuid.UUID(alice_p["id"]), current_user=alice)
    assert still["name"] == "Alice private" and still["version"] == 1 and still["is_active"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_duplicate_is_private_and_editing_it_never_changes_template(pg):
    from app.api.v1 import funded_backtests as api

    admin, alice, bob = await _people(pg)
    template = await _api(pg, api.create_profile, _create(name="T", is_template=True), current_user=admin)
    copy = await _api(pg, api.duplicate_profile, uuid.UUID(template["id"]), None, current_user=alice)
    assert copy["user_id"] == alice["user_id"] and copy["ownership"] == "PRIVATE"
    assert copy["source_template_id"] == template["id"] and copy["source_template_version"] == 1
    edited = await _api(pg, api.update_profile, uuid.UUID(copy["id"]),
                        _update(1, name="Mine", phases=[_phase(1, "0.12"), _phase(2, "0.06")]), current_user=alice)
    assert edited["version"] == 2
    tpl = await _api(pg, api.get_profile, uuid.UUID(template["id"]), current_user=bob)
    assert tpl["version"] == 1 and Decimal(str(tpl["phases"][0]["profit_target_pct"])) == Decimal("0.08")
    history = await _api(pg, api.list_profile_versions, uuid.UUID(copy["id"]), current_user=alice)
    assert [v["version"] for v in history] == [2, 1]
    assert copy["id"] not in {p["id"] for p in await _api(pg, api.list_profiles, current_user=bob)}


@requires_pg
@pytest.mark.asyncio
async def test_pg_deactivated_template_blocks_new_use_but_keeps_frozen_assignment(pg):
    from app.api.v1 import admin_funded_profiles as adm, funded_backtests as api
    from app.services.live import funded_account_state_service as svc
    from app.services.funded_backtest.v1_rules import snapshot_version

    admin, alice, bob = await _people(pg)
    template = await _api(pg, adm.create_template, _create(name="T"), admin=admin)
    tid = uuid.UUID(template["id"])
    acc = await _account(pg, alice)
    async with pg() as db:
        state = await svc.assign_funded_profile(db, broker_account_id=acc, user_id=uuid.UUID(alice["user_id"]), profile_id=tid)
        await db.commit()
        frozen_rules = dict(state.phase_rules_snapshot)
    # Admin edits then deactivates the template: the account's frozen snapshot does not move.
    await _api(pg, adm.update_template, tid, _update(1, name="T", phases=[_phase(1, "0.10", daily_drawdown_pct="0.03"), _phase(2, "0.05")]), admin=admin)
    await _api(pg, adm.deactivate_template, tid, admin=admin)
    async with pg() as db:
        state = await svc._lock_state(db, acc)
        assert snapshot_version(state.profile_snapshot) == 1 and dict(state.phase_rules_snapshot) == frozen_rules
        assert state.profile_id == tid
        await db.rollback()
    # Inactive templates are hidden from users, cannot be duplicated and cannot be newly assigned.
    assert template["id"] not in {p["id"] for p in await _api(pg, api.list_profiles, current_user=bob)}
    with pytest.raises(HTTPException):
        await _api(pg, api.duplicate_profile, tid, None, current_user=bob)
    acc_b = await _account(pg, bob, login="5555")
    async with pg() as db:
        with pytest.raises(svc.FundedAccountStateError, match="inactive"):
            await svc.assign_funded_profile(db, broker_account_id=acc_b, user_id=uuid.UUID(bob["user_id"]), profile_id=tid)
        await db.rollback()
    # Admins still see it (inactive) in template management.
    assert any(t["id"] == template["id"] and not t["is_active"] for t in await _api(pg, adm.list_templates, admin=admin))


@requires_pg
@pytest.mark.asyncio
async def test_pg_admin_oversight_lists_all_users_and_shows_frozen_accounts(pg):
    from app.api.v1 import admin_funded_profiles as adm, funded_backtests as api
    from app.services.live import funded_account_state_service as svc

    admin, alice, bob = await _people(pg)
    template = await _api(pg, adm.create_template, _create(name="Global T"), admin=admin)
    alice_p = await _api(pg, api.create_profile, _create(name="Alice FTMO", provider_name="FTMO"), current_user=alice)
    bob_p = await _api(pg, api.create_profile, _create(name="Bob 1-step", challenge_type="ONE_STEP", phases=[_phase(1)]), current_user=bob)
    acc = await _account(pg, alice, login="111122223333")
    async with pg() as db:
        await svc.assign_funded_profile(db, broker_account_id=acc, user_id=uuid.UUID(alice["user_id"]), profile_id=uuid.UUID(alice_p["id"]))
        await db.commit()
    # Alice edits her profile after assignment: the account stays on the frozen v1.
    await _api(pg, api.update_profile, uuid.UUID(alice_p["id"]), _update(1, name="Alice FTMO", provider_name="FTMO"), current_user=alice)

    page = await _api(pg, adm.list_all_profiles, q=None, profile_type="ALL", challenge_type=None, status="ALL", assignment="ALL",
                      user_id=None, page=1, page_size=25, admin=admin)
    ids = {i["id"] for i in page["items"]}
    assert {template["id"], alice_p["id"], bob_p["id"]} <= ids and page["totals"] == {"templates": 1, "private": 2}
    private = await _api(pg, adm.list_all_profiles, q="alice", profile_type="PRIVATE", challenge_type=None, status="ALL",
                         assignment="ASSIGNED", user_id=None, page=1, page_size=25, admin=admin)
    assert [i["id"] for i in private["items"]] == [alice_p["id"]]
    row = private["items"][0]
    assert row["owner"]["email"].startswith("alice-") and row["profile_type"] == "PRIVATE" and row["version"] == 2
    assert row["primary_assignment"]["account_number_masked"] == "****3333"
    assert row["primary_assignment"]["frozen_profile_version"] == 1 and row["primary_assignment"]["phase_number"] == 1
    one_step = await _api(pg, adm.list_all_profiles, q=None, profile_type="ALL", challenge_type="one_step", status="ALL",
                          assignment="UNASSIGNED", user_id=None, page=1, page_size=25, admin=admin)
    assert [i["id"] for i in one_step["items"]] == [bob_p["id"]]

    detail = await _api(pg, adm.get_profile_oversight, uuid.UUID(alice_p["id"]), admin=admin)
    assert detail["read_only"] is True and detail["owner"]["name"] == "Alice"
    assert [v["version"] for v in detail["versions"]] == [2, 1]
    account = detail["accounts"][0]
    assert account["frozen_profile_version"] == 1 and account["behind_current_version"] is True
    assert account["status"] == "PENDING_VERIFICATION" and account["account_number_masked"] == "****3333"
    flat = repr(detail)
    assert "111122223333" not in flat and "SECRET-CIPHERTEXT" not in flat
    # The admin view of a private profile is audited; the profile itself is unchanged.
    assert (await _audit_actions(pg))[-1] == "funded_profile.admin_viewed"
    assert (await _api(pg, api.get_profile, uuid.UUID(alice_p["id"]), current_user=alice))["version"] == 2
