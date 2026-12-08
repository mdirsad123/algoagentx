"""Phase 1: Standard backtest history analytics (full-history stats + PnL calendar).

Static tests always run: pure aggregation, Asia/Kolkata bucketing, currency
separation, ownership scoping of the SQL, and endpoint wiring with a fake DB.

PostgreSQL tests run only when BACKTEST_ANALYTICS_TEST_DATABASE_URL (or
USER_STRATEGY_TEST_DATABASE_URL) points at a DISPOSABLE database
(postgresql+asyncpg://...). Each test builds its own random schema and drops it.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio

from app.api.v1 import backtest_history_analytics as a
from app.api.v1.backtests import history_filter_clauses

DB_URL = os.getenv("BACKTEST_ANALYTICS_TEST_DATABASE_URL") or os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="BACKTEST_ANALYTICS_TEST_DATABASE_URL not set")


def _run(i, *, status="completed", currency="INR", symbol="₹", pnl=100.0, initial=10000.0, final=None,
         dd=0.1, win_rate=0.5, trades=10, wins=5, losses=5):
    return {
        "id": f"run-{i}", "status": status, "timeframe": "15m", "strategy_name": f"S{i}", "instrument_symbol": "NIFTY",
        "initial_capital": initial, "final_capital": final if final is not None else initial + pnl, "net_profit": pnl,
        "max_drawdown": dd, "win_rate": win_rate, "total_trades": trades, "winning_trades": wins,
        "losing_trades": losses, "currency": currency, "currency_symbol": symbol,
    }


# =========================================================================== timezone grouping

def test_fallback_trades_group_by_kolkata_day_not_utc_day():
    trades = {"run-1": [
        {"exit_time": "2026-03-01T18:29:00Z", "pnl": 10},   # 23:59 IST -> 1 Mar
        {"exit_time": "2026-03-01T18:30:00Z", "pnl": -4},   # 00:00 IST -> 2 Mar
        {"exit_time": "2026-03-01T20:00:00+00:00", "pnl": 6},  # 01:30 IST -> 2 Mar
        {"exit_time": "2026-03-01T19:00:00", "pnl": 1},     # naive = canonical UTC -> 00:30 IST 2 Mar
        {"exit_time": None, "entry_time": "2026-02-28T19:00:00Z", "pnl": 3},  # entry fallback -> 1 Mar
    ]}
    rows = {r["date"]: r for r in a.bucket_fallback_trades(trades, {"run-1": "INR"})}
    assert set(rows) == {"2026-03-01", "2026-03-02"}
    assert rows["2026-03-01"]["pnl"] == Decimal("13") and rows["2026-03-01"]["trades"] == 2
    assert rows["2026-03-02"]["pnl"] == Decimal("3") and rows["2026-03-02"]["trades"] == 3
    assert rows["2026-03-02"]["winning_trades"] == 2 and rows["2026-03-02"]["losing_trades"] == 1


def test_kolkata_day_sql_treats_naive_timestamps_as_utc():
    assert a.kolkata_day_sql("t.exit_time", "timestamptz") == "((t.exit_time) AT TIME ZONE 'Asia/Kolkata')::date"
    # Legacy naive columns hold UTC: pin to UTC first, then convert to IST.
    assert a.kolkata_day_sql("t.exit_time", "timestamp") == (
        "(((t.exit_time) AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')::date"
    )


def test_day_expression_prefers_exit_then_entry():
    expr = a._trade_day_expr({"exit_time": "timestamptz", "entry_time": "timestamp"})
    assert expr.startswith("COALESCE(((t.exit_time) AT TIME ZONE 'Asia/Kolkata')::date, ")
    assert "t.entry_time) AT TIME ZONE 'UTC'" in expr
    assert a._trade_day_expr({}) is None


# =========================================================================== currencies

def test_currency_resolution_precedence():
    # Run's own column wins over everything.
    assert a.resolve_run_currency(pm_account_currency="USD", instrument_account_currency="INR")[0] == "USD"
    # Immutable snapshot beats the (possibly edited) instrument master.
    assert a.resolve_run_currency(instrument_spec_snapshot={"account_currency": "USD"}, instrument_account_currency="INR")[0] == "USD"
    assert a.resolve_run_currency(instrument_spec_snapshot='{"account_currency": "usd"}')[0] == "USD"
    assert a.resolve_run_currency(instrument_account_currency="INR", instrument_symbol="XAUUSD")[0] == "INR"
    # Legacy inference from symbol / asset class, same as the report.
    assert a.resolve_run_currency(instrument_symbol="XAUUSD") == ("USD", "$")
    assert a.resolve_run_currency(instrument_asset_class="FOREX")[0] == "USD"
    assert a.resolve_run_currency(instrument_symbol="NIFTY") == ("INR", "₹")


def test_calendar_never_combines_currencies():
    rows = [
        {"currency": "INR", "date": date(2026, 3, 2), "pnl": Decimal("500"), "trades": 2, "winning_trades": 1, "losing_trades": 1, "backtests": 1},
        {"currency": "USD", "date": date(2026, 3, 2), "pnl": Decimal("-20"), "trades": 1, "winning_trades": 0, "losing_trades": 1, "backtests": 1},
        {"currency": "usd", "date": "2026-03-03", "pnl": 50, "trades": 1, "winning_trades": 1, "losing_trades": 0, "backtests": 1},
    ]
    meta = {"INR": {"currency_symbol": "₹", "completed_runs": 1}, "USD": {"currency_symbol": "$", "completed_runs": 2}}
    cals = {c["currency"]: c for c in a.build_calendar(rows, meta)}
    assert set(cals) == {"INR", "USD"}
    assert cals["INR"]["summary"]["total_pnl"] == 500.0
    assert cals["USD"]["summary"]["total_pnl"] == 30.0
    assert [d["date"] for d in cals["USD"]["days"]] == ["2026-03-02", "2026-03-03"]
    assert cals["USD"]["currency_symbol"] == "$" and cals["USD"]["completed_runs"] == 2


def test_history_aggregate_reports_pnl_per_currency_only():
    agg = a.build_history_aggregate([
        _run(1, pnl=1000.0), _run(2, pnl=-300.0),
        _run(3, currency="USD", symbol="$", pnl=40.0), _run(4, currency="USD", symbol="$", pnl=-15.0),
    ])
    groups = {g["currency"]: g for g in agg["by_currency"]}
    assert groups["INR"]["net_profit"] == 700.0 and groups["USD"]["net_profit"] == 25.0
    assert groups["INR"]["best_run"]["id"] == "run-1" and groups["INR"]["worst_run"]["id"] == "run-2"
    assert groups["USD"]["best_run"]["id"] == "run-3"
    assert "net_profit" not in agg and "total_pnl" not in agg  # no cross-currency total exists


# =========================================================================== summary statistics

def test_calendar_summary_statistics_and_overlap():
    rows = [
        {"currency": "INR", "date": "2026-03-02", "pnl": 300, "trades": 3, "winning_trades": 2, "losing_trades": 1, "backtests": 2},
        {"currency": "INR", "date": "2026-03-03", "pnl": -120, "trades": 2, "winning_trades": 0, "losing_trades": 2, "backtests": 1},
        {"currency": "INR", "date": "2026-03-04", "pnl": 0, "trades": 1, "winning_trades": 0, "losing_trades": 0, "backtests": 1},
        {"currency": "INR", "date": "2026-03-05", "pnl": 60, "trades": 1, "winning_trades": 1, "losing_trades": 0, "backtests": 1},
    ]
    s = a.build_calendar(rows, {"INR": {"currency_symbol": "₹", "completed_runs": 2}})[0]["summary"]
    assert s["total_pnl"] == 240.0
    assert (s["trading_days"], s["profitable_days"], s["losing_days"], s["flat_days"]) == (4, 2, 1, 1)
    assert s["avg_daily_pnl"] == 60.0
    assert s["best_day"] == {"date": "2026-03-02", "pnl": 300.0}
    assert s["worst_day"] == {"date": "2026-03-03", "pnl": -120.0}
    assert (s["total_trades"], s["winning_trades"], s["losing_trades"]) == (7, 3, 3)
    assert s["overlapping_days"] == 1


def test_calendar_merges_sql_and_fallback_rows_and_applies_range():
    rows = [
        {"currency": "INR", "date": date(2026, 3, 2), "pnl": Decimal("10"), "trades": 1, "winning_trades": 1, "losing_trades": 0, "backtests": 1},
        {"currency": "INR", "date": "2026-03-02", "pnl": Decimal("-4"), "trades": 1, "winning_trades": 0, "losing_trades": 1, "backtests": 1},
        {"currency": "INR", "date": "2026-02-27", "pnl": 99, "trades": 1, "winning_trades": 1, "losing_trades": 0, "backtests": 1},
    ]
    cal = a.build_calendar(rows, {}, date_from=date(2026, 3, 1), date_to=date(2026, 3, 31))[0]
    assert cal["days"] == [{"date": "2026-03-02", "pnl": 6.0, "trades": 2, "winning_trades": 1, "losing_trades": 1, "backtests": 2}]
    assert cal["summary"]["overlapping_days"] == 1


def test_empty_calendar_has_no_fake_best_or_worst_day():
    cal = a.build_calendar([], {"USD": {"currency_symbol": "$", "completed_runs": 3}})
    assert cal[0]["days"] == []
    assert cal[0]["summary"]["best_day"] is None and cal[0]["summary"]["avg_daily_pnl"] is None


# =========================================================================== full-history aggregation

def test_history_aggregate_covers_every_filtered_run_not_one_page():
    runs = [_run(i, pnl=10.0) for i in range(45)] + [_run(99, status="failed", pnl=0.0, trades=0)]
    agg = a.build_history_aggregate(runs)
    assert agg["total_runs"] == 46 and agg["completed_runs"] == 45
    assert agg["status_counts"] == {"completed": 45, "failed": 1}
    assert agg["profitable_runs"] == 45
    assert agg["by_currency"][0]["net_profit"] == pytest.approx(450.0)
    assert agg["total_trades"] == 450
    assert agg["avg_return_pct"] == pytest.approx(0.1)


def test_runs_statement_is_owner_scoped_and_unpaginated():
    uid = uuid.uuid4()
    stmt = a.runs_statement(history_filter_clauses(uid, timeframe="15m"), ["account_currency", "trade_details"])
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert f"'{uid}'" in sql and "performance_metrics.user_id" in sql
    assert "LIMIT" not in sql.upper() and "OFFSET" not in sql.upper()
    assert "performance_metrics.account_currency" in sql
    assert "trade_details" not in sql  # heavy JSON stays out of the scan


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _RecordingDB:
    """Answers SQL in order and records every statement + params."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    async def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params or {}))
        return _Result(self.answers.pop(0) if self.answers else [])


def _patch_columns(monkeypatch, trades=None, pm=None):
    trades = trades if trades is not None else {"id": "int8", "backtest_id": "uuid", "entry_time": "timestamptz", "exit_time": "timestamptz", "pnl": "numeric"}
    pm = pm if pm is not None else ["id", "trade_details"]

    async def fake_columns(db, table):
        if table == "trades":
            return [{"column_name": k, "udt_name": v} for k, v in trades.items()]
        return [{"column_name": k, "udt_name": "text"} for k in pm]

    monkeypatch.setattr(a, "_table_columns_meta", fake_columns)


def test_trade_day_query_is_one_grouped_statement_over_owned_ids(monkeypatch):
    _patch_columns(monkeypatch)
    owned = [_run(1), _run(2, currency="USD", symbol="$")]
    owned[0]["id"], owned[1]["id"] = str(uuid.uuid4()), str(uuid.uuid4())
    db = _RecordingDB([[{"currency": "INR", "date": date(2026, 3, 2), "pnl": Decimal("5"), "trades": 1,
                         "winning_trades": 1, "losing_trades": 0, "backtests": 1}],
                       [(owned[0]["id"],)]])
    rows, with_rows = asyncio.run(a.load_trade_day_rows(db, owned, date_from=date(2026, 3, 1), date_to=None))
    assert len(db.calls) == 2  # one grouped aggregate + one existence probe, regardless of run count
    sql, params = db.calls[0]
    assert "GROUP BY b.currency, b.trade_day" in sql and "AT TIME ZONE 'Asia/Kolkata'" in sql
    assert params["scope_ids"] == [owned[0]["id"], owned[1]["id"]]
    assert params["scope_currencies"] == ["INR", "USD"]
    assert params["date_from"] == date(2026, 3, 1) and "date_to" not in params
    assert with_rows == {owned[0]["id"]} and rows[0]["pnl"] == Decimal("5")


def test_no_runs_means_no_trade_queries(monkeypatch):
    _patch_columns(monkeypatch)
    db = _RecordingDB([])
    assert asyncio.run(a.load_trade_day_rows(db, [], date_from=None, date_to=None)) == ([], set())
    assert asyncio.run(a.load_fallback_trades(db, [])) == {}
    assert db.calls == []


def test_analytics_endpoint_uses_only_completed_owned_runs(monkeypatch):
    seen = {}
    runs = [_run(1, pnl=50.0), _run(2, status="failed", pnl=0.0), _run(3, currency="USD", symbol="$", pnl=-5.0)]

    async def fake_runs(db, filters):
        seen["filters"] = filters
        return runs

    async def fake_days(db, completed, *, date_from, date_to):
        seen["day_scope"] = [r["id"] for r in completed]
        return [{"currency": "INR", "date": "2026-03-02", "pnl": 50, "trades": 1, "winning_trades": 1, "losing_trades": 0, "backtests": 1}], {"run-1"}

    async def fake_fallback(db, ids):
        seen["fallback_ids"] = ids
        return {"run-3": [{"exit_time": "2026-03-02T19:00:00Z", "pnl": -5}]}  # 00:30 IST on 3 Mar

    monkeypatch.setattr(a, "load_filtered_runs", fake_runs)
    monkeypatch.setattr(a, "load_trade_day_rows", fake_days)
    monkeypatch.setattr(a, "load_fallback_trades", fake_fallback)
    uid = uuid.uuid4()
    body = asyncio.run(a.get_backtest_history_analytics(
        strategy_id=None, instrument_id=None, timeframe=None, status_filter=None, start_date_from=None,
        start_date_to=None, min_profit=None, max_drawdown=None, calendar_from="2026-03-01", calendar_to="2026-03-31",
        db=None, current_user={"user_id": str(uid)},
    ))["data"]
    compiled = str(seen["filters"][0].compile(compile_kwargs={"literal_binds": True}))
    assert str(uid) in compiled
    assert seen["day_scope"] == ["run-1", "run-3"]  # failed run excluded
    assert seen["fallback_ids"] == ["run-3"]
    cals = {c["currency"]: c for c in body["calendars"]}
    assert cals["INR"]["summary"]["total_pnl"] == 50.0
    assert cals["USD"]["days"][0]["date"] == "2026-03-03"
    assert body["basis"] == "aggregated_backtest_results" and "not live account profit" in body["disclaimer"]
    assert body["history"]["total_runs"] == 3 and body["timezone"] == "Asia/Kolkata"


def test_calendar_range_validation():
    with pytest.raises(Exception) as exc:
        a._calendar_range("2026-03-10", "2026-03-01")
    assert getattr(exc.value, "status_code", None) == 422
    assert a._calendar_range(None, None) == (None, None)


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


UTC = timezone.utc


@pytest_asyncio.fixture
async def pg():
    import httpx
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.main  # noqa: F401 - registers every model
    from app.api.v1 import auth as auth_module
    from app.core.dependencies import get_db
    from app.db.models import Instrument, PerformanceMetric, Strategy, Trade, User
    from app.main import app as fastapi_app

    schema = f"bha_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))
        await conn.execute(text("ALTER TABLE performance_metrics ADD COLUMN IF NOT EXISTS trade_details jsonb"))

    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {name: uuid.uuid4() for name in ("alice", "bob")}
    runs = {}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.com", password_hash="x", fullname=name.title(), role="user"))
        db.add(Instrument(id=1, symbol="NIFTY", name="Nifty", exchange="NSE", market="INDIA", asset_class="INDEX",
                          account_currency="INR", currency_symbol="₹"))
        db.add(Instrument(id=2, symbol="XAUUSD", name="Gold", exchange="GLOBAL", market="METAL", asset_class="METAL",
                          account_currency="USD", currency_symbol="$"))
        db.add(Strategy(id="s-1", name="EMA", visibility="PUBLIC", lifecycle_status="PUBLISHED", parameters={}))

        def run(key, owner, instrument, status="completed", net=0, trade_details=None):
            rid = str(uuid.uuid4())
            runs[key] = rid
            db.add(PerformanceMetric(id=rid, user_id=ids[owner], strategy_id="s-1", instrument_id=instrument, timeframe="15m",
                                     start_date=date(2026, 3, 1), end_date=date(2026, 3, 31), initial_capital=Decimal("10000"),
                                     final_capital=Decimal("10000") + Decimal(str(net)), net_profit=Decimal(str(net)),
                                     max_drawdown=Decimal("0.05"), win_rate=Decimal("0.5"), total_trades=2, winning_trades=1,
                                     losing_trades=1, status=status,
                                     created_at=datetime(2026, 4, 1, tzinfo=UTC) + timedelta(minutes=len(runs))))
            return rid

        def trade(rid, instrument, exit_time, pnl):
            db.add(Trade(backtest_id=uuid.UUID(rid), instrument_id=instrument, entry_time=exit_time - timedelta(hours=1),
                         exit_time=exit_time, side="BUY", quantity=1, entry_price=Decimal("1"), exit_price=Decimal("1"),
                         pnl=Decimal(str(pnl))))

        a1 = run("alice_inr_1", "alice", 1, net=150)
        a2 = run("alice_inr_2", "alice", 1, net=-40)        # overlaps a1 on 2 Mar
        a3 = run("alice_usd", "alice", 2, net=25)
        run("alice_failed", "alice", 1, status="failed")
        b1 = run("bob_inr", "bob", 1, net=99999)
        legacy = run("alice_legacy", "alice", 1, net=7)
        await db.flush()
        trade(a1, 1, datetime(2026, 3, 1, 18, 29, tzinfo=UTC), 100)   # 23:59 IST 1 Mar
        trade(a1, 1, datetime(2026, 3, 1, 18, 30, tzinfo=UTC), 50)    # 00:00 IST 2 Mar
        trade(a2, 1, datetime(2026, 3, 2, 5, 0, tzinfo=UTC), -40)     # 2 Mar
        trade(a3, 2, datetime(2026, 3, 2, 20, 0, tzinfo=UTC), 25)     # 01:30 IST 3 Mar, USD
        trade(b1, 1, datetime(2026, 3, 2, 5, 0, tzinfo=UTC), 99999)   # another user's trade
        await db.commit()
        await db.execute(text("UPDATE performance_metrics SET trade_details = CAST(:td AS jsonb) WHERE id = :id"),
                         {"td": '[{"exit_time": "2026-03-04T19:00:00Z", "pnl": 7, "side": "SELL"}]', "id": legacy})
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
        yield {"client": client, "tokens": tokens, "runs": runs, "engine": engine}

    fastapi_app.dependency_overrides.pop(get_db, None)
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


async def _analytics(pg, who="alice", **params):
    res = await pg["client"].get("/api/v1/backtests/history/analytics", params=params,
                                 headers={"Authorization": f"Bearer {pg['tokens'][who]}"})
    assert res.status_code == 200, res.text
    return res.json()["data"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_calendar_groups_ist_days_per_currency_and_owner(pg):
    data = await _analytics(pg, calendar_from="2026-03-01", calendar_to="2026-03-31")
    cals = {c["currency"]: c for c in data["calendars"]}
    inr = {d["date"]: d for d in cals["INR"]["days"]}
    assert inr["2026-03-01"]["pnl"] == 100.0
    assert inr["2026-03-02"] == {"date": "2026-03-02", "pnl": 10.0, "trades": 2, "winning_trades": 1, "losing_trades": 1, "backtests": 2}
    assert inr["2026-03-05"]["pnl"] == 7.0  # legacy trade_details JSON, 00:30 IST
    assert cals["INR"]["summary"]["total_pnl"] == 117.0  # bob's 99999 never appears
    assert cals["INR"]["summary"]["overlapping_days"] == 1
    assert [d["date"] for d in cals["USD"]["days"]] == ["2026-03-03"]
    assert cals["USD"]["summary"]["total_pnl"] == 25.0
    history = data["history"]
    assert history["total_runs"] == 5 and history["completed_runs"] == 4
    assert {g["currency"]: g["net_profit"] for g in history["by_currency"]} == {"INR": 117.0, "USD": 25.0}


@requires_pg
@pytest.mark.asyncio
async def test_pg_existing_filters_and_range_apply(pg):
    usd_only = await _analytics(pg, instrument_id=2)
    assert [c["currency"] for c in usd_only["calendars"]] == ["USD"]
    narrow = await _analytics(pg, calendar_from="2026-03-02", calendar_to="2026-03-02")
    inr = next(c for c in narrow["calendars"] if c["currency"] == "INR")
    assert [d["date"] for d in inr["days"]] == ["2026-03-02"]
    assert narrow["history"]["total_runs"] == 5  # history stats ignore the calendar range


@requires_pg
@pytest.mark.asyncio
async def test_pg_naive_legacy_timestamp_columns_are_utc(pg):
    from sqlalchemy import text

    async with pg["engine"].begin() as conn:
        await conn.execute(text("ALTER TABLE trades ALTER COLUMN exit_time TYPE timestamp USING exit_time AT TIME ZONE 'UTC'"))
        await conn.execute(text("ALTER TABLE trades ALTER COLUMN entry_time TYPE timestamp USING entry_time AT TIME ZONE 'UTC'"))
    data = await _analytics(pg)
    inr = {d["date"]: d["pnl"] for d in next(c for c in data["calendars"] if c["currency"] == "INR")["days"]}
    assert inr["2026-03-01"] == 100.0 and inr["2026-03-02"] == 10.0


@requires_pg
@pytest.mark.asyncio
async def test_pg_day_breakdown_is_owner_scoped(pg):
    headers = {"Authorization": f"Bearer {pg['tokens']['alice']}"}
    res = await pg["client"].get("/api/v1/backtests/history/analytics/day",
                                 params={"date": "2026-03-02", "currency": "INR"}, headers=headers)
    assert res.status_code == 200, res.text
    day = res.json()["data"]
    assert day["summary"] == {"pnl": 10.0, "trades": 2, "winning_trades": 1, "losing_trades": 1, "backtests": 2}
    assert {t["backtest_id"] for t in day["trades"]} == {pg["runs"]["alice_inr_1"], pg["runs"]["alice_inr_2"]}
    assert pg["runs"]["bob_inr"] not in {b["backtest_id"] for b in day["backtests"]}

    bob = await pg["client"].get("/api/v1/backtests/history/analytics/day", params={"date": "2026-03-02", "currency": "INR"},
                                 headers={"Authorization": f"Bearer {pg['tokens']['bob']}"})
    assert bob.json()["data"]["summary"]["pnl"] == 99999.0
