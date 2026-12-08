"""Phase 2: Funded backtest history calendar (aggregate of persisted daily snapshots).

Static tests always run: ownership scoping and filters (compiled SQL), snapshot
aggregation, currency separation and endpoint wiring with a fake DB.

PostgreSQL tests run only when FUNDED_CALENDAR_TEST_DATABASE_URL (or
USER_STRATEGY_TEST_DATABASE_URL) points at a DISPOSABLE database; each test
builds and drops its own schema.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.dialects import postgresql

from app.api.v1 import funded_history_analytics as f
from app.db.models import FundedBacktestDailySnapshot, FundedBacktestRun

DB_URL = os.getenv("FUNDED_CALENDAR_TEST_DATABASE_URL") or os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FUNDED_CALENDAR_TEST_DATABASE_URL not set")

UID = uuid.uuid4()


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _day(currency="USD", d="2026-03-02", pnl="100", start="10000", trades=2, wins=1, losses=1, dd="0.01",
         dd_amt="100", accounts=1, trading=1, qualifying=1, failed=0):
    return {"currency": currency, "date": date.fromisoformat(d), "pnl": Decimal(pnl), "start_balance": Decimal(start),
            "trades": trades, "winning_trades": wins, "losing_trades": losses, "worst_daily_drawdown_pct": Decimal(dd),
            "worst_daily_drawdown_amount": Decimal(dd_amt), "accounts": accounts, "trading_accounts": trading,
            "qualifying_accounts": qualifying, "failed_accounts": failed}


# =========================================================================== ownership & filters

def test_every_statement_is_scoped_to_the_owner():
    filters = f.funded_run_filter_clauses(UID)
    for stmt in (f.day_aggregate_statement(filters), f.scope_statement(filters), f.day_detail_statement(filters, date(2026, 3, 2), "usd")):
        sql = _sql(stmt)
        assert f"funded_backtest_runs.user_id = '{UID}'" in sql


def test_filters_compile_into_the_aggregate():
    pid = uuid.uuid4()
    filters = f.funded_run_filter_clauses(
        str(UID), profile_id=pid, strategy_id="s-1", instrument_id=7, status_filter="passed",
        start_date_from=date(2026, 1, 1), start_date_to=date(2026, 6, 30),
    )
    sql = _sql(f.day_aggregate_statement(filters, date(2026, 3, 1), date(2026, 3, 31)))
    assert f"funded_backtest_runs.profile_id = '{pid}'" in sql
    assert "funded_backtest_runs.strategy_id = 's-1'" in sql
    assert "funded_backtest_runs.instrument_id = 7" in sql
    assert "funded_backtest_runs.status = 'PASSED'" in sql
    assert "funded_backtest_runs.start_date >= '2026-01-01'" in sql and "funded_backtest_runs.end_date <= '2026-06-30'" in sql
    assert "trading_date >= '2026-03-01'" in sql and "trading_date <= '2026-03-31'" in sql
    assert "GROUP BY upper(coalesce(nullif(trim" in sql and "LIMIT" not in sql.upper()


def test_day_detail_is_restricted_to_one_currency():
    sql = _sql(f.day_detail_statement(f.funded_run_filter_clauses(UID), date(2026, 3, 2), "inr"))
    assert "= 'INR'" in sql and "trading_date = '2026-03-02'" in sql


# =========================================================================== snapshot aggregation

def test_calendar_aggregates_snapshots_with_balance_weighted_return():
    rows = [
        _day(d="2026-03-02", pnl="300", start="30000", dd="0.02", accounts=2, trading=2, qualifying=2),  # 2 accounts
        _day(d="2026-03-03", pnl="-500", start="10000", dd="0.06", trading=1, qualifying=0, failed=1, wins=0, losses=2),
        _day(d="2026-03-04", pnl="0", start="9500", trades=0, wins=0, losses=0, dd="0", trading=0, qualifying=0),
        _day(d="2026-03-05", pnl="50", start="9500", trading=1, qualifying=0),
    ]
    cal = f.build_funded_calendars(rows, {"USD": {"runs": 2, "profiles": {}}})[0]
    days = {d["date"]: d for d in cal["days"]}
    assert days["2026-03-02"]["return_pct"] == pytest.approx(0.01)  # 300 / 30000, not mean of per-account %
    assert [days[k]["status"] for k in sorted(days)] == ["QUALIFYING", "FAILED", "NO_TRADES", "NOT_QUALIFYING"]
    s = cal["summary"]
    assert s["total_pnl"] == -150.0
    assert (s["calendar_days"], s["trading_days"]) == (4, 3)
    assert (s["profitable_days"], s["losing_days"], s["failed_days"], s["qualifying_days"]) == (2, 1, 1, 1)
    assert s["best_day"] == {"date": "2026-03-02", "pnl": 300.0, "return_pct": pytest.approx(0.01)}
    assert s["worst_day"]["date"] == "2026-03-03" and s["worst_day"]["return_pct"] == pytest.approx(-0.05)
    assert s["worst_daily_drawdown_pct"] == pytest.approx(0.06)
    assert s["avg_daily_pnl"] == pytest.approx(-50.0)  # over trading days only
    assert s["overlapping_days"] == 1


def test_partial_qualifying_status():
    cal = f.build_funded_calendars([_day(accounts=3, trading=3, qualifying=1)], {})[0]
    assert cal["days"][0]["status"] == "PARTIAL"


def test_currencies_are_never_combined():
    rows = [_day(currency="USD", pnl="100"), _day(currency="INR", pnl="5000", start="500000"), _day(currency="usd", d="2026-03-03", pnl="-40")]
    scope = {"USD": {"runs": 2, "profiles": {}}, "INR": {"runs": 1, "profiles": {}}, "EUR": {"runs": 1, "profiles": {}}}
    cals = {c["currency"]: c for c in f.build_funded_calendars(rows, scope)}
    assert set(cals) == {"USD", "INR", "EUR"}
    assert cals["USD"]["summary"]["total_pnl"] == 60.0 and cals["INR"]["summary"]["total_pnl"] == 5000.0
    assert cals["EUR"]["days"] == [] and cals["EUR"]["summary"]["best_day"] is None


def test_scope_keeps_profiles_per_currency():
    p1, p2 = uuid.uuid4(), uuid.uuid4()
    scope, counts, total = f.build_scope([
        {"currency": "USD", "profile_id": p1, "profile_name": "FTMO 100K", "provider_name": "FTMO", "challenge_type": "TWO_STEP", "account_size": "100000", "status": "PASSED", "runs": 2},
        {"currency": "USD", "profile_id": p1, "profile_name": "FTMO 100K", "provider_name": "FTMO", "challenge_type": "TWO_STEP", "account_size": "100000", "status": "FAILED_DAILY_DD", "runs": 1},
        {"currency": "INR", "profile_id": p2, "profile_name": "Desk 5L", "provider_name": None, "challenge_type": "ONE_STEP", "account_size": "500000", "status": "PASSED", "runs": 1},
    ])
    assert total == 4 and counts == {"PASSED": 3, "FAILED_DAILY_DD": 1}
    assert scope["USD"]["runs"] == 3 and scope["INR"]["runs"] == 1
    usd_profile = scope["USD"]["profiles"][str(p1)]
    assert usd_profile["runs"] == 3 and usd_profile["account_size"] == 100000.0
    assert str(p2) not in scope["USD"]["profiles"]


# =========================================================================== endpoints (fake DB)

class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _RecordingDB:
    def __init__(self, answers):
        self.answers = list(answers)
        self.statements = []

    async def execute(self, stmt, params=None):
        self.statements.append(stmt)
        return _Result(self.answers.pop(0) if self.answers else [])


def _call_calendar(db, user, **kw):
    params = dict(profile_id=None, strategy_id=None, instrument_id=None, status_filter=None, start_date_from=None,
                  start_date_to=None, calendar_from=None, calendar_to=None)
    params.update(kw)
    return asyncio.run(f.get_funded_history_calendar(current_user=user, db=db, **params))["data"]


def test_calendar_endpoint_uses_two_owner_scoped_queries_even_for_admin():
    db = _RecordingDB([
        [{"currency": "USD", "profile_id": None, "profile_name": "A", "provider_name": None, "challenge_type": None, "account_size": "10000", "status": "PASSED", "runs": 1}],
        [_day()],
    ])
    data = _call_calendar(db, {"user_id": str(UID), "role": "ADMIN"}, calendar_from=date(2026, 3, 1), calendar_to=date(2026, 3, 31))
    assert len(db.statements) == 2
    assert all(f"funded_backtest_runs.user_id = '{UID}'" in _sql(s) for s in db.statements)
    assert data["total_runs"] == 1 and data["calendars"][0]["summary"]["total_pnl"] == 100.0
    assert data["basis"] == "funded_account_simulation" and "separate from Standard" in data["disclaimer"]


def test_no_runs_skips_the_snapshot_query():
    db = _RecordingDB([[]])
    data = _call_calendar(db, {"user_id": str(UID)})
    assert len(db.statements) == 1 and data["calendars"] == [] and data["total_runs"] == 0


def test_calendar_range_validation():
    with pytest.raises(Exception) as exc:
        _call_calendar(_RecordingDB([]), {"user_id": str(UID)}, calendar_from=date(2026, 3, 9), calendar_to=date(2026, 3, 1))
    assert getattr(exc.value, "status_code", None) == 422


def test_day_endpoint_returns_snapshot_rows_in_days_endpoint_shape():
    run = FundedBacktestRun(id=uuid.uuid4(), user_id=UID, profile_id=uuid.uuid4(), strategy_id="s-1", instrument_id=1, timeframe="15m",
                            status="FAILED_DAILY_DD", funded_profile_snapshot={"profile": {"name": "FTMO 10K", "account_currency": "usd", "account_size": "10000"}},
                            summary_json={"source_strategy_name": "EMA", "source_instrument_symbol": "XAUUSD"})
    snap = FundedBacktestDailySnapshot(id=uuid.uuid4(), funded_backtest_id=run.id, trading_date=date(2026, 3, 3), start_balance=Decimal("10000"),
                                       start_equity=Decimal("10000"), end_balance=Decimal("9500"), end_equity=Decimal("9500"), day_pnl=Decimal("-500"),
                                       day_return_pct=Decimal("-0.05"), trades_count=2, winning_trades=0, losing_trades=2, qualifying_day=False,
                                       failure_reason="Daily drawdown breached")
    db = _RecordingDB([[(snap, run, "Phase 1", 1)]])
    data = asyncio.run(f.get_funded_history_calendar_day(
        day=date(2026, 3, 3), currency="usd", profile_id=None, strategy_id=None, instrument_id=None, status_filter=None,
        start_date_from=None, start_date_to=None, current_user={"user_id": str(UID)}, db=db,
    ))["data"]
    assert f"funded_backtest_runs.user_id = '{UID}'" in _sql(db.statements[0])
    account = data["accounts"][0]
    assert account["account_name"] == "FTMO 10K" and account["account_currency"] == "USD" and account["phase_name"] == "Phase 1"
    assert set(account["snapshot"]) == {c.name for c in FundedBacktestDailySnapshot.__table__.columns}
    assert data["summary"]["pnl"] == -500.0 and data["summary"]["failed_accounts"] == 1
    assert data["summary"]["return_pct"] == pytest.approx(-0.05)


# =========================================================================== PostgreSQL integration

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


@pytest_asyncio.fixture
async def pg():
    import httpx
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.main  # noqa: F401
    from app.api.v1 import auth as auth_module
    from app.core.dependencies import get_db
    from app.db.models import User
    from app.main import app as fastapi_app

    schema = f"fhc_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))

    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {name: uuid.uuid4() for name in ("alice", "bob")}
    profiles = {"usd": uuid.uuid4(), "inr": uuid.uuid4()}
    runs = {}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.com", password_hash="x", fullname=name.title(), role="user"))

        def run(key, owner, profile, currency, status, strategy="s-1", instrument=1):
            rid = uuid.uuid4()
            runs[key] = rid
            db.add(FundedBacktestRun(
                id=rid, user_id=ids[owner], profile_id=profiles[profile], strategy_id=strategy, instrument_id=instrument, timeframe="15m",
                start_date=date(2026, 3, 1), end_date=date(2026, 3, 31), initial_capital=Decimal("10000"), status=status,
                runtime_config_snapshot={}, instrument_spec_snapshot={}, risk_plan_snapshot={}, rule_engine_version="test",
                funded_profile_snapshot={"profile": {"name": f"{profile.upper()} 10K", "account_currency": currency, "account_size": "10000"}},
                created_at=datetime(2026, 4, 1, tzinfo=timezone.utc),
            ))
            return rid

        def snap(rid, d, pnl, *, trades=1, wins=None, losses=None, qualifying=True, failure=None, dd="0.01"):
            pnl = Decimal(str(pnl))
            db.add(FundedBacktestDailySnapshot(
                funded_backtest_id=rid, trading_date=date.fromisoformat(d), start_balance=Decimal("10000"), start_equity=Decimal("10000"),
                end_balance=Decimal("10000") + pnl, end_equity=Decimal("10000") + pnl, day_pnl=pnl, day_return_pct=pnl / Decimal("10000"),
                daily_drawdown_pct=Decimal(dd), daily_drawdown_amount=Decimal(dd) * 10000, trades_count=trades,
                winning_trades=wins if wins is not None else int(pnl > 0), losing_trades=losses if losses is not None else int(pnl < 0),
                qualifying_day=qualifying, failure_reason=failure,
            ))

        a1 = run("a_usd_pass", "alice", "usd", "USD", "PASSED")
        a2 = run("a_usd_fail", "alice", "usd", "USD", "FAILED_DAILY_DD", strategy="s-2")
        a3 = run("a_inr", "alice", "inr", "INR", "PASSED", instrument=2)
        b1 = run("b_usd", "bob", "usd", "USD", "PASSED")
        await db.flush()
        snap(a1, "2026-03-02", 200)
        snap(a2, "2026-03-02", -100, qualifying=False)
        snap(a2, "2026-03-03", -600, failure="Daily drawdown breached", qualifying=False, dd="0.06")
        snap(a1, "2026-03-04", 0, trades=0, qualifying=False)
        snap(a3, "2026-03-02", 4000)
        snap(b1, "2026-03-02", 99999)
        await db.commit()

    async def _get_db():
        session = Session()
        try:
            yield session
        finally:
            await session.close()

    fastapi_app.dependency_overrides[get_db] = _get_db
    transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        tokens = {}
        async with Session() as db:
            for name in ids:
                tokens[name] = auth_module._create_access_token(await db.get(User, ids[name]), mfa_verified=True)
        yield {"client": client, "tokens": tokens, "runs": runs, "profiles": profiles}

    fastapi_app.dependency_overrides.pop(get_db, None)
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


async def _get(pg, path, who="alice", **params):
    res = await pg["client"].get(f"/api/v1/funded-backtests{path}", params=params, headers={"Authorization": f"Bearer {pg['tokens'][who]}"})
    assert res.status_code == 200, res.text
    return res.json()["data"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_calendar_aggregates_owned_snapshots_per_currency(pg):
    data = await _get(pg, "/history/calendar", calendar_from="2026-03-01", calendar_to="2026-03-31")
    cals = {c["currency"]: c for c in data["calendars"]}
    assert set(cals) == {"USD", "INR"} and data["total_runs"] == 3  # bob's run excluded
    usd = {d["date"]: d for d in cals["USD"]["days"]}
    assert usd["2026-03-02"]["pnl"] == 100.0 and usd["2026-03-02"]["accounts"] == 2
    assert usd["2026-03-02"]["return_pct"] == pytest.approx(100 / 20000)
    assert usd["2026-03-02"]["status"] == "PARTIAL"
    assert usd["2026-03-03"]["status"] == "FAILED" and usd["2026-03-04"]["status"] == "NO_TRADES"
    s = cals["USD"]["summary"]
    assert s["total_pnl"] == -500.0 and s["failed_days"] == 1 and (s["calendar_days"], s["trading_days"]) == (3, 2)
    assert s["worst_daily_drawdown_pct"] == pytest.approx(0.06)
    assert cals["INR"]["summary"]["total_pnl"] == 4000.0
    assert cals["USD"]["profiles"][0]["name"] == "USD 10K"


@requires_pg
@pytest.mark.asyncio
async def test_pg_filters(pg):
    passed = await _get(pg, "/history/calendar", status="passed")
    usd = next(c for c in passed["calendars"] if c["currency"] == "USD")
    assert usd["summary"]["total_pnl"] == 200.0 and usd["summary"]["failed_days"] == 0
    by_profile = await _get(pg, "/history/calendar", profile_id=str(pg["profiles"]["inr"]))
    assert [c["currency"] for c in by_profile["calendars"]] == ["INR"]
    by_strategy = await _get(pg, "/history/calendar", strategy_id="s-2")
    assert by_strategy["total_runs"] == 1
    by_instrument = await _get(pg, "/history/calendar", instrument_id=2)
    assert [c["currency"] for c in by_instrument["calendars"]] == ["INR"]
    narrow = await _get(pg, "/history/calendar", calendar_from="2026-03-03", calendar_to="2026-03-03")
    assert [d["date"] for d in next(c for c in narrow["calendars"] if c["currency"] == "USD")["days"]] == ["2026-03-03"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_day_breakdown_ownership(pg):
    alice = await _get(pg, "/history/calendar/day", date="2026-03-02", currency="USD")
    assert {a["funded_backtest_id"] for a in alice["accounts"]} == {str(pg["runs"]["a_usd_pass"]), str(pg["runs"]["a_usd_fail"])}
    assert alice["summary"]["pnl"] == 100.0
    bob = await _get(pg, "/history/calendar/day", who="bob", date="2026-03-02", currency="USD")
    assert [a["funded_backtest_id"] for a in bob["accounts"]] == [str(pg["runs"]["b_usd"])]
    # The existing per-run endpoint still answers with the same snapshot shape.
    days = await _get(pg, f"/{pg['runs']['a_usd_fail']}/days")
    assert set(days[0]) == set(alice["accounts"][0]["snapshot"])
