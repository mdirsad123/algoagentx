"""AC-3: funded-backtest plan limits, advanced-export plan enforcement and admin aggregates.

Static tests always run. PostgreSQL tests run only when FUNDED_CALENDAR_TEST_DATABASE_URL (or
USER_STRATEGY_TEST_DATABASE_URL) points at a DISPOSABLE database; each test builds and drops its
own schema. Credits are never touched by these checks (charging stays in the funded worker).
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.api.v1 import funded_backtests as fb
from app.api.v1.admin_pricing import STRUCTURED_FEATURE_KEYS, PlanUpdateRequest, _build_features_payload
from app.services.subscriptions import entitlements as ent

DB_URL = os.getenv("FUNDED_CALENDAR_TEST_DATABASE_URL") or os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FUNDED_CALENDAR_TEST_DATABASE_URL not set")


def _state(**kw):
    base = dict(plan_code="PRO", daily_funded_backtests=0, max_concurrent_funded_backtests=0, max_funded_date_range_days=0,
                used_today=0, active_runs=0, requested_days=30)
    base.update(kw)
    return base


# ---------------------------------------------------------------- static

def test_zero_limits_mean_no_funded_limit():
    assert fb.funded_limit_violation(_state(used_today=10_000, active_runs=500, requested_days=36_000)) is None


@pytest.mark.parametrize("kw,status,code", [
    (dict(max_funded_date_range_days=90, requested_days=91), 402, "PLAN_FUNDED_DATE_RANGE_LIMIT"),
    (dict(daily_funded_backtests=3, used_today=3), 429, "PLAN_DAILY_FUNDED_BACKTEST_LIMIT"),
    (dict(max_concurrent_funded_backtests=1, active_runs=1), 429, "PLAN_CONCURRENT_FUNDED_BACKTEST_LIMIT"),
])
def test_each_limit_blocks_with_clear_message(kw, status, code):
    got = fb.funded_limit_violation(_state(**kw))
    assert got is not None and got[0] == status and got[1]["code"] == code
    assert got[1]["upgrade_url"] == "/pricing" and "Pro plan" in got[1]["message"]


def test_limits_just_below_the_cap_pass():
    assert fb.funded_limit_violation(_state(max_funded_date_range_days=90, requested_days=90, daily_funded_backtests=3, used_today=2,
                                            max_concurrent_funded_backtests=2, active_runs=1)) is None


def test_pricing_master_accepts_funded_limits():
    for key in ent.FUNDED_LIMIT_KEYS:
        assert key in STRUCTURED_FEATURE_KEYS
    req = PlanUpdateRequest(daily_funded_backtests=5, max_concurrent_funded_backtests=2, max_funded_date_range_days=180)
    features = _build_features_payload(request_payload=req, fields_set=req.model_fields_set, existing_features={"daily_backtests": 50}, plan_code="PRO")
    assert (features["daily_funded_backtests"], features["max_concurrent_funded_backtests"], features["max_funded_date_range_days"]) == (5, 2, 180)
    assert features["daily_backtests"] == 50  # untouched keys keep their value
    with pytest.raises(Exception):
        PlanUpdateRequest(daily_funded_backtests=-1)


def test_run_and_preview_routes_still_charge_through_unchanged_paths():
    import inspect

    run_src = inspect.getsource(fb.run_funded_backtest)
    preview_src = inspect.getsource(fb.preview_funded_backtest)
    assert "enforce_funded_limits" in run_src and "consume_credits" not in run_src  # credits are charged in the worker, as before
    assert "funded_limit_state" in preview_src and "enforce_funded_limits" not in preview_src  # preview never consumes
    assert "build_funded_credit_quote" in preview_src


# ---------------------------------------------------------------- PostgreSQL

def _no_fk_metadata():
    from sqlalchemy import ForeignKeyConstraint, MetaData

    from app.db.base import Base

    metadata = MetaData()
    for table in Base.metadata.sorted_tables:
        copy = table.to_metadata(metadata)
        for fk in [c for c in copy.constraints if isinstance(c, ForeignKeyConstraint)]:
            copy.constraints.discard(fk)
        for column in copy.columns:
            column.foreign_keys.clear()
    return metadata


def _ent(code="PRO", **limits):
    features = ent.resolve_plan_features(code, limits)
    return ent.PlanEntitlements(plan_code=code, billing_period="MONTHLY", plan_id=None, subscription_id=None,
                                subscription_active=code != "FREE", subscription_status="ACTIVE", end_at=None, features=features)


@pytest_asyncio.fixture
async def pg(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.main  # noqa: F401
    from app.db.models import User

    schema = f"ac3_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "admin")}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.com", password_hash="x", fullname=name.title(), role="admin" if name == "admin" else "user"))
        await db.commit()

    plans: dict[str, object] = {}

    async def fake_entitlements(db, user_id):
        return plans.get(str(user_id)) or _ent("PRO")

    monkeypatch.setattr(ent, "get_user_entitlements", fake_entitlements)
    yield {"Session": Session, "ids": ids, "plans": plans}
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


def _run(user_id, status, *, created=None, currency="USD", final=None, ret=None, dd=None, start=date(2026, 1, 1), end=date(2026, 3, 1)):
    from app.db.models import FundedBacktestRun

    return FundedBacktestRun(
        id=uuid.uuid4(), user_id=user_id, profile_id=uuid.uuid4(), strategy_id="s-1", instrument_id=1, timeframe="15m",
        start_date=start, end_date=end, initial_capital=Decimal("10000"), final_balance=final, status=status,
        runtime_config_snapshot={}, instrument_spec_snapshot={}, risk_plan_snapshot={}, rule_engine_version="test",
        funded_profile_snapshot={"profile": {"name": "10K", "account_currency": currency}} if currency else {"profile": {"name": "10K"}},
        summary_json={k: v for k, v in (("return_pct", ret), ("max_drawdown_pct", dd)) if v is not None},
        created_at=created or datetime.now(timezone.utc),
    )


def _payload(days=30):
    return SimpleNamespace(start_date=date(2026, 1, 1), end_date=date(2026, 1, 1) + timedelta(days=days))


@requires_pg
@pytest.mark.asyncio
async def test_pg_daily_counts_accepted_runs_and_excludes_technical_failures(pg):
    uid = pg["ids"]["alice"]
    pg["plans"][str(uid)] = _ent("PRO", daily_funded_backtests=3)
    async with pg["Session"]() as db:
        for status in ("PASSED", "FAILED_MAX_DD", "SIMULATION_ERROR", "CANCELLED"):
            db.add(_run(uid, status))
        db.add(_run(uid, "PASSED", created=datetime.now(timezone.utc) - timedelta(days=1)))  # yesterday
        db.add(_run(pg["ids"]["bob"], "PASSED"))  # other user
        await db.commit()
        state = await fb.funded_limit_state(db, uid, _payload())
        assert state["used_today"] == 2 and state["remaining_today"] == 1
        # Preview is read-only: asking again does not consume anything.
        assert (await fb.funded_limit_state(db, uid, _payload()))["used_today"] == 2
        await fb.enforce_funded_limits(db, uid, _payload())  # 3rd run allowed
        db.add(_run(uid, "RUNNING"))
        await db.commit()
        with pytest.raises(HTTPException) as exc:
            await fb.enforce_funded_limits(db, uid, _payload())
    assert exc.value.status_code == 429 and exc.value.detail["code"] == "PLAN_DAILY_FUNDED_BACKTEST_LIMIT"


@requires_pg
@pytest.mark.asyncio
async def test_pg_concurrent_and_date_range_limits(pg):
    uid = pg["ids"]["alice"]
    pg["plans"][str(uid)] = _ent("BASIC", max_concurrent_funded_backtests=1, max_funded_date_range_days=90)
    async with pg["Session"]() as db:
        with pytest.raises(HTTPException) as exc:
            await fb.enforce_funded_limits(db, uid, _payload(days=120))
        assert exc.value.status_code == 402 and exc.value.detail["code"] == "PLAN_FUNDED_DATE_RANGE_LIMIT"
        db.add(_run(uid, "RUNNING"))
        db.add(_run(uid, "PENDING", created=datetime.now(timezone.utc) - timedelta(days=3)))  # stale: not counted
        await db.commit()
        with pytest.raises(HTTPException) as exc:
            await fb.enforce_funded_limits(db, uid, _payload(days=60))
        assert exc.value.detail["code"] == "PLAN_CONCURRENT_FUNDED_BACKTEST_LIMIT"


@requires_pg
@pytest.mark.asyncio
async def test_pg_zero_limits_preserve_existing_behaviour(pg):
    uid = pg["ids"]["alice"]
    async with pg["Session"]() as db:
        for _ in range(5):
            db.add(_run(uid, "RUNNING"))
        await db.commit()
        state = await fb.enforce_funded_limits(db, uid, _payload(days=3650))
    assert state["remaining_today"] is None and state["remaining_concurrent"] is None


@requires_pg
@pytest.mark.asyncio
async def test_pg_parallel_run_requests_cannot_bypass_the_quota(pg):
    uid = pg["ids"]["alice"]
    pg["plans"][str(uid)] = _ent("PRO", max_concurrent_funded_backtests=1, daily_funded_backtests=1)

    async def attempt():
        async with pg["Session"]() as db:
            try:
                await fb.enforce_funded_limits(db, uid, _payload())
            except HTTPException as exc:
                return exc.status_code
            await asyncio.sleep(0.2)  # hold the advisory lock while "creating" the run
            db.add(_run(uid, "RUNNING"))
            await db.commit()
            return 202

    results = await asyncio.gather(*(attempt() for _ in range(5)))
    assert sorted(results) == [202, 429, 429, 429, 429]


@requires_pg
@pytest.mark.asyncio
async def test_pg_funded_list_summary_covers_all_filtered_runs_and_separates_currencies(pg):
    uid = pg["ids"]["alice"]
    async with pg["Session"]() as db:
        db.add(_run(uid, "PASSED", final=Decimal("11000"), ret=10.0, dd=2.0))
        db.add(_run(uid, "FAILED_MAX_DD", final=Decimal("9000"), ret=-10.0, dd=6.0))
        db.add(_run(uid, "PASSED", currency="INR", final=Decimal("10500"), ret=5.0, dd="bad"))
        db.add(_run(uid, "PASSED", currency=None, final=Decimal("12000"), ret=20.0))
        db.add(_run(uid, "RUNNING"))
        await db.commit()
        admin = {"user_id": str(pg["ids"]["admin"]), "role": "admin"}
        res = await fb.list_runs(current_user=admin, db=db, page=1, page_size=1, status_filter=None, profile_id=None, strategy_id=None,
                                 instrument_id=None, start_date_from=None, start_date_to=None)
        data = res["data"]
        summary = data["summary"]
        assert len(data["items"]) == 1 and summary["total_runs"] == 5  # whole dataset, not the page
        assert summary["status_breakdown"] == {"PASSED": 3, "FAILED_MAX_DD": 1, "RUNNING": 1}
        assert summary["avg_return_pct"] == pytest.approx(6.25) and summary["avg_max_drawdown_pct"] == pytest.approx(4.0)
        assert {r["currency"]: r["net_profit"] for r in summary["pnl_by_currency"]} == {"INR": 500.0, "USD": 0.0}
        assert summary["unknown_currency_runs"] == 1
        filtered = (await fb.list_runs(current_user=admin, db=db, page=1, page_size=25, status_filter="passed", profile_id=None, strategy_id=None,
                                       instrument_id=None, start_date_from=None, start_date_to=None))["data"]["summary"]
        assert filtered["total_runs"] == 3 and filtered["status_breakdown"] == {"PASSED": 3}


@requires_pg
@pytest.mark.asyncio
async def test_pg_admin_backtest_summary_uses_full_filtered_dataset(pg):
    from app.api.v1.admin import get_admin_backtests
    from app.db.models import Instrument, PerformanceMetric

    async with pg["Session"]() as db:
        db.add(Instrument(id=1, symbol="EURUSD", account_currency="usd"))
        db.add(Instrument(id=2, symbol="RELIANCE", account_currency="INR"))
        db.add(Instrument(id=3, symbol="MYSTERY"))
        rows = [
            (1, "completed", 10000, 1000, 5),
            (1, "completed", 10000, -500, 10),
            (2, "completed", 100000, 2000, 3),
            (3, "failed", 10000, 300, 1),
        ] + [(1, "completed", 10000, 100, 2)] * 25
        for i, (inst, status, cap, pnl, dd) in enumerate(rows):
            db.add(PerformanceMetric(id=str(uuid.uuid4()), user_id=pg["ids"]["alice"], strategy_id="s", instrument_id=inst, timeframe="1h",
                                     initial_capital=cap, final_capital=cap + pnl, net_profit=pnl, max_drawdown=dd, win_rate=50, total_trades=2,
                                     status=status, created_at=datetime.now(timezone.utc) - timedelta(minutes=i)))
        await db.commit()
        kwargs = dict(search=None, from_date=None, to_date=None, strategy_id=None, instrument_id=None, timeframe=None, user_id=None, db=db, current_user={})
        res = await get_admin_backtests(page=1, page_size=20, status=None, **kwargs)
        summary = res["summary"]
        assert len(res["items"]) == 20 and res["total"] == 29 and summary["total_runs"] == 29
        assert summary["status_breakdown"] == {"completed": 28, "failed": 1}
        assert summary["profitable_runs"] == 28 and summary["losing_runs"] == 1
        assert {r["currency"]: r["net_profit"] for r in summary["pnl_by_currency"]} == {"INR": 2000.0, "USD": 3000.0}  # never mixed
        assert summary["unknown_currency_runs"] == 1
        expected_return = (10 - 5 + 2 + 3 + 25 * 1) / 29
        assert summary["avg_return_pct"] == pytest.approx(expected_return, abs=1e-4)
        failed = await get_admin_backtests(page=1, page_size=20, status="failed", **kwargs)
        assert failed["summary"]["total_runs"] == 1 and failed["summary"]["unknown_currency_runs"] == 1


@requires_pg
@pytest.mark.asyncio
async def test_pg_exports_follow_plan_but_reports_stay_viewable(pg):
    import httpx

    from app.api.v1 import auth as auth_module
    from app.core.dependencies import get_db
    from app.db.models import User
    from app.main import app as fastapi_app

    uid = pg["ids"]["alice"]
    async with pg["Session"]() as db:
        run = _run(uid, "PASSED", final=Decimal("11000"))
        db.add(run)
        await db.commit()
        token = auth_module._create_access_token(await db.get(User, uid), mfa_verified=True)

    async def _get_db():
        async with pg["Session"]() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _get_db
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False), base_url="http://test") as client:
            # Expired / FREE subscription: report viewing works, exports are plan-gated.
            pg["plans"][str(uid)] = _ent("FREE")
            assert (await client.get(f"/api/v1/funded-backtests/{run.id}", headers=headers)).status_code == 200
            for path in ("export/trades.csv", "export/excel", "export/pdf"):
                res = await client.get(f"/api/v1/funded-backtests/{run.id}/{path}", headers=headers)
                assert res.status_code == 402 and res.json()["detail"]["code"] == "UPGRADE_REQUIRED", res.text
            res = await client.get("/api/v1/backtests/missing/export/excel", headers=headers)
            assert res.status_code == 402
            pg["plans"][str(uid)] = _ent("BASIC")
            assert (await client.get(f"/api/v1/funded-backtests/{run.id}/export/trades.csv", headers=headers)).status_code == 402
            # Eligible paid plan: the gate passes and the existing export API runs.
            pg["plans"][str(uid)] = _ent("PRO")
            res = await client.get(f"/api/v1/funded-backtests/{run.id}/export/trades.csv", headers=headers)
            assert res.status_code == 200, res.text
            # Admin global disable still takes precedence over a paid plan.
            from app.db.models.user_feature_access import FeatureAccessGlobalSetting

            async with pg["Session"]() as db:
                db.add(FeatureAccessGlobalSetting(feature_key="advanced_exports", mode="disabled"))
                await db.commit()
            res = await client.get(f"/api/v1/funded-backtests/{run.id}/export/trades.csv", headers=headers)
            assert res.status_code == 403 and res.json()["detail"]["code"] == "FEATURE_DISABLED"
            assert (await client.get(f"/api/v1/funded-backtests/{run.id}", headers=headers)).status_code == 200
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)
