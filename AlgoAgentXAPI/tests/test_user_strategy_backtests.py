"""Phase D: user-authored strategies through the standard backtest pipeline.

Static tests always run. PostgreSQL tests run only when USER_STRATEGY_TEST_DATABASE_URL
points at a DISPOSABLE database (postgresql+asyncpg://...). Each test gets its own
random schema built from the project's ORM models (foreign keys stripped: the models
and the production schema disagree on some FK column types) plus the durable
``backtest_execution`` table, seeded with controlled candles, users and credits.

The real code paths run end to end:
  POST /api/v1/backtests/cost-preview  ->  POST /api/v1/backtests/run (durable job row)
  -> app.tasks._run_backtest_v2_async(job_id)   (the Celery task body, real worker code:
     PostgreSQL ownership claim, re-authorization, credits, engine, persistence)
  -> /api/v1/jobs/{id}, /backtests/history, /backtests/{id}/detail, /export/excel.
User code executes in the real sandbox child process (local verification executor).
Only Redis delivery (dispatch_job) is replaced by a recorder.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest
import pytest_asyncio

DB_URL = os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="USER_STRATEGY_TEST_DATABASE_URL not set")

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "user_strategies"
BUILDER = json.loads((FIXTURES / "builder_default.json").read_text(encoding="utf-8"))
BUILDER_SOURCE = (FIXTURES / "builder_default.py").read_text(encoding="utf-8")
PHASE_D_MIGRATION = ROOT / "alembic" / "versions" / "20261206_strategy_version_snapshot.py"
SECRET_MARK = "SECRET_BETA_51ad"  # embedded in every private source; must never leak

PY_BREAKOUT = f'''# {SECRET_MARK}
import numpy as np
import pandas as pd


class Strategy:
    def __init__(self, df, lookback=20, **kwargs):
        self.df = df.copy()
        self.lookback = int(lookback)

    def generate(self):
        df = self.df.copy()
        upper = df["High"].rolling(self.lookback, min_periods=self.lookback).max().shift(1)
        lower = df["Low"].rolling(self.lookback, min_periods=self.lookback).min().shift(1)
        df["Position"] = 0
        df.loc[(df["Close"] > upper).fillna(False), "Position"] = 1
        df.loc[(df["Close"] < lower).fillna(False), "Position"] = -1
        return df
'''
# A later edit that never trades: if a queued backtest silently picked it up, it would show 0 trades.
PY_SILENT = f'''# {SECRET_MARK} v2
import pandas as pd


class Strategy:
    def __init__(self, df, **kwargs):
        self.df = df.copy()

    def generate(self):
        df = self.df.copy()
        df["Position"] = 0
        return df
'''
# Passes verification (<= 2,000 synthetic candles) but fails on the real, longer history.
PY_FAILS_ON_LONG_HISTORY = f'''# {SECRET_MARK} fails
import pandas as pd


class Strategy:
    def __init__(self, df, **kwargs):
        self.df = df.copy()

    def generate(self):
        if len(self.df) > 2500:
            raise ValueError("history too long for this strategy")
        df = self.df.copy()
        df["Position"] = 0
        df.loc[df.index % 50 == 10, "Position"] = 1
        return df
'''

CANDLES = 3200  # 15m candles, ~33 days
START = datetime(2025, 3, 3, tzinfo=timezone.utc)
RUN_START = date(2025, 3, 5)
RUN_END = date(2025, 4, 4)
TIMEFRAME = "15m"


# =========================================================================== static

def test_snapshot_hash_is_the_verified_content_hash():
    from app.services.strategy_sandbox.contract import content_sha256_for_row
    from app.services.user_strategy_service import content_snapshot, snapshot_sha256

    class Row:
        creation_method = "INDICATOR_BUILDER"
        default_runtime_config = BUILDER["default_runtime_config"]
        parameters = {"source_code": BUILDER_SOURCE, "strategy_params": BUILDER["strategy_params"],
                      "authoring": {"builder": BUILDER["builder"]}, "market": "FX"}

    snap = content_snapshot(Row)
    assert snapshot_sha256(snap) == content_sha256_for_row(Row.parameters, Row.default_runtime_config)
    assert snap["creation_method"] == "INDICATOR_BUILDER" and "market" not in snap
    tampered = dict(snap, source_code=snap["source_code"] + "\n# x")
    assert snapshot_sha256(tampered) != snapshot_sha256(snap)


def test_browser_cannot_supply_a_strategy_pin():
    from app.schemas.backtests import BacktestRunRequest

    body = {"strategy_id": "usr-x", "instrument_id": 1, "timeframe": "15m", "start_date": "2025-01-01",
            "end_date": "2025-01-31", "capital": 1000,
            "_strategy_pin": {"strategy_id": "usr-y", "verification_id": str(uuid.uuid4()), "content_sha256": "0" * 64}}
    dumped = BacktestRunRequest.model_validate(body).model_dump(mode="json")
    assert "_strategy_pin" not in dumped and dumped["strategy_version"] is None
    with pytest.raises(Exception):
        BacktestRunRequest.model_validate({**body, "strategy_version": "x" * 65})


def test_celery_task_uses_only_the_job_id():
    """Task arguments beyond job_id (legacy user_id/payload) are ignored by the worker."""
    import inspect

    from app import backtest_tasks

    source = inspect.getsource(backtest_tasks.run_backtest)
    assert "_run_backtest_v2_async(str(job_id))" in source


def paid_export_plan(monkeypatch, code: str = "PRO") -> None:
    """Report exports are plan-gated (AC-3: export_results). These end-to-end tests exercise the
    export itself, so the plan-gate lookup sees an eligible paid plan; nothing else changes."""
    from app.services.subscriptions import entitlements as ent

    async def _paid(db, user_id):
        return ent.PlanEntitlements(plan_code=code, billing_period="MONTHLY", plan_id=None, subscription_id=None, subscription_active=True,
                                    subscription_status="ACTIVE", end_at=None, features=ent.resolve_plan_features(code))

    monkeypatch.setattr(ent, "get_user_entitlements", _paid)


# =========================================================================== PostgreSQL fixture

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


BACKTEST_EXECUTION_DDL = """
CREATE TABLE backtest_execution (
    job_id varchar PRIMARY KEY REFERENCES job_status(id),
    fence bigint NOT NULL DEFAULT 0,
    attempts integer NOT NULL DEFAULT 0,
    max_attempts integer NOT NULL DEFAULT 3,
    owner varchar(128),
    heartbeat_at timestamptz,
    dispatched_at timestamptz,
    cancel_requested boolean NOT NULL DEFAULT false,
    stage varchar(64) NOT NULL DEFAULT 'queued',
    failure_reason text,
    telemetry json NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_backtest_attempts CHECK (attempts >= 0 AND max_attempts > 0)
)
"""


def _candles(instrument_id: int):
    """Deterministic 15m OHLCV with trending and ranging regimes (controlled market data)."""
    rng = np.random.default_rng(20250303)
    drift = np.repeat([0.06, 0.0, -0.06, 0.0, 0.05], int(np.ceil(CANDLES / 5)))[:CANDLES]
    close = 1000 + np.cumsum(drift + rng.normal(0, 0.8, CANDLES))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) + rng.uniform(0.1, 1.2, CANDLES)
    low = np.minimum(open_, close) - rng.uniform(0.1, 1.2, CANDLES)
    for i in range(CANDLES):
        yield {
            "instrument_id": instrument_id, "timeframe": TIMEFRAME, "timestamp": START + timedelta(minutes=15 * i),
            "open": Decimal(f"{open_[i]:.4f}"), "high": Decimal(f"{high[i]:.4f}"), "low": Decimal(f"{low[i]:.4f}"),
            "close": Decimal(f"{close[i]:.4f}"), "volume": Decimal("1000"),
        }


@pytest_asyncio.fixture
async def bt(monkeypatch):
    import httpx
    from sqlalchemy import insert, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    import app.main  # noqa: F401 - registers every model
    from app import tasks as tasks_module
    from app.api.v1 import auth as auth_module
    from app.api.v1 import backtests as backtests_module
    from app.api.v1 import user_strategies as us_module
    from app.core.dependencies import get_db
    from app.db.models import Instrument, MarketData, Strategy, Timeframe, User, UserCredit
    from app.main import app as fastapi_app
    from app.services import backtest_jobs

    schema = f"usb_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    connect_args = {"server_settings": {"search_path": schema}}
    engine = create_async_engine(DB_URL, connect_args=connect_args)
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
        await conn.execute(text(BACKTEST_EXECUTION_DDL))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))

    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "admin")}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.com", password_hash="x", fullname=name.title(),
                        role="admin" if name == "admin" else "user"))
            db.add(UserCredit(user_id=uid, balance=1_000_000))
        db.add(Instrument(id=1, symbol="PHDTEST", name="Phase D Test Coin", exchange="GLOBAL", market="CRYPTO",
                          asset_class="CRYPTO", account_currency="USD", currency_symbol="$", quantity_mode="UNITS",
                          tick_size=Decimal("0.01"), pip_size=Decimal("0.01"), min_quantity=Decimal("0.001"),
                          quantity_step=Decimal("0.001"), max_quantity=Decimal("1000"), price_precision=2,
                          quantity_precision=3))
        db.add(Timeframe(id=1, code=TIMEFRAME, label="15 Minutes", minutes=15, is_intraday=True, display_order=1))
        # Existing platform template: static engine strategy (no source), public.
        db.add(Strategy(id="tpl-ema-crossover", name="EMA Crossover", visibility="PUBLIC", lifecycle_status="PUBLISHED",
                        parameters={"market": "CRYPTO", "timeframe": TIMEFRAME}))
        await db.commit()
        await db.execute(insert(MarketData), list(_candles(1)))
        await db.commit()

    async def _get_db():
        session = Session()
        try:
            yield session
        finally:
            await session.close()

    dispatched: list[str] = []

    async def record_dispatch(job_id):
        dispatched.append(str(job_id))

    def worker_engine_and_factory():
        worker = create_async_engine(DB_URL, connect_args=connect_args)
        return worker, async_sessionmaker(worker, expire_on_commit=False)

    fastapi_app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(us_module, "async_session", Session)
    monkeypatch.setattr(backtests_module, "dispatch_job", record_dispatch)
    monkeypatch.setattr(backtest_jobs, "execution_engine",
                        lambda: create_async_engine(DB_URL, poolclass=NullPool, connect_args=connect_args))
    monkeypatch.setattr(tasks_module, "_fresh_async_engine_and_sessionmaker", worker_engine_and_factory)
    monkeypatch.setenv("STRATEGY_VERIFY_EXECUTOR", "local")

    transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=300) as client:
        tokens = {}
        async with Session() as db:
            for name in ids:
                tokens[name] = auth_module._create_access_token(await db.get(User, ids[name]), mfa_verified=True)
        yield {"client": client, "Session": Session, "ids": ids, "tokens": tokens, "engine": engine,
               "dispatched": dispatched, "tasks": tasks_module, "worker_errors": []}

    fastapi_app.dependency_overrides.pop(get_db, None)
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


# =========================================================================== helpers

def H(bt, who):
    return {"Authorization": f"Bearer {bt['tokens'][who]}"}


def python_body(source=PY_BREAKOUT, name="Range Breakout", params=None):
    return {"name": name, "market": "CRYPTO", "timeframe": TIMEFRAME, "creation_method": "PYTHON_EDITOR",
            "source_code": source, "strategy_params": {"lookback": 20} if params is None else params}


def builder_body():
    return {"name": "EMA RSI Builder", "creation_method": "INDICATOR_BUILDER",
            "source_code": f"# {SECRET_MARK}\n" + BUILDER_SOURCE, "builder": BUILDER["builder"],
            "strategy_params": BUILDER["strategy_params"], "default_runtime_config": BUILDER["default_runtime_config"]}


async def create_verified(bt, who, body, *, publish=False):
    c = bt["client"]
    res = await c.post("/api/v1/user-strategies", json=body, headers=H(bt, who))
    assert res.status_code == 201, res.text
    sid = res.json()["data"]["id"]
    await verify(bt, who, sid)
    if publish:
        assert (await c.post(f"/api/v1/user-strategies/{sid}/publish", headers=H(bt, who))).status_code == 200
    return (await c.get(f"/api/v1/user-strategies/{sid}", headers=H(bt, who))).json()["data"]


async def verify(bt, who, sid):
    c = bt["client"]
    res = await c.post(f"/api/v1/user-strategies/{sid}/verify", headers=H(bt, who))
    assert res.status_code == 202, res.text
    for _ in range(800):
        await asyncio.sleep(0.25)
        data = (await c.get(f"/api/v1/user-strategies/{sid}/verification", headers=H(bt, who))).json()["data"]
        if not data["inProgress"]:
            assert data["latest"]["status"] == "PASSED", data["latest"]
            return data
    raise AssertionError("verification did not finish")


def run_body(strategy_id, **extra):
    body = {"strategy_id": strategy_id, "instrument_id": 1, "timeframe": TIMEFRAME, "timeframe_id": 1,
            "start_date": RUN_START.isoformat(), "end_date": RUN_END.isoformat(), "capital": 10000}
    body.update(extra)
    return body


async def preview(bt, who, strategy_id):
    body = {k: v for k, v in run_body(strategy_id).items() if k in {"strategy_id", "instrument_id", "timeframe", "start_date", "end_date", "capital"}}
    return await bt["client"].post("/api/v1/backtests/cost-preview", json=body, headers=H(bt, who))


async def submit(bt, who, strategy_id, **extra):
    return await bt["client"].post("/api/v1/backtests/run", json=run_body(strategy_id, **extra), headers=H(bt, who))


async def run_worker(bt, job_id):
    """Execute exactly what the Celery task executes. Failures are recorded on the job."""
    try:
        await bt["tasks"]._run_backtest_v2_async(job_id)
    except Exception as exc:  # noqa: BLE001 - execute_job persists the terminal state, then re-raises
        bt.setdefault("worker_errors", []).append(f"{type(exc).__name__}: {getattr(exc, 'detail', None) or exc}")


async def job(bt, who, job_id):
    res = await bt["client"].get(f"/api/v1/jobs/{job_id}", headers=H(bt, who))
    return res.status_code, (res.json() if res.status_code == 200 else None)


async def balance(bt, who):
    from app.db.models import UserCredit

    async with bt["Session"]() as db:
        return (await db.get(UserCredit, bt["ids"][who])).balance


async def counts(bt):
    from sqlalchemy import text

    async with bt["engine"].connect() as conn:
        pm = (await conn.execute(text("SELECT count(*) FROM performance_metrics"))).scalar()
        tx = (await conn.execute(text("SELECT count(*) FROM credit_transactions"))).scalar()
        return pm, tx


async def run_to_completion(bt, who, strategy_id, **extra):
    res = await submit(bt, who, strategy_id, **extra)
    assert res.status_code == 202, res.text
    job_id = res.json()["data"]["job_id"]
    assert job_id in bt["dispatched"]
    await run_worker(bt, job_id)
    code, data = await job(bt, who, job_id)
    assert code == 200
    status = data.get("status") if isinstance(data, dict) else None
    return job_id, res.json()["data"], data, status


def result_of(job_payload):
    result = job_payload.get("result") or job_payload.get("result_data")
    return json.loads(result) if isinstance(result, str) else result


async def detail(bt, who, backtest_id):
    return await bt["client"].get(f"/api/v1/backtests/{backtest_id}/detail", headers=H(bt, who))


def assert_full_report(report):
    """Same report structure as any existing standard backtest."""
    data = report["data"]
    assert {"summary", "trades", "equity_curve", "pnl_calendar"} <= set(data)
    summary = data["summary"]
    for key in ("net_profit", "max_drawdown", "sharpe_ratio", "win_rate", "total_trades", "profit_factor",
                "initial_capital", "final_capital", "runtime_config_snapshot", "instrument_spec_snapshot"):
        assert key in summary, key
    assert summary["total_trades"] == len(data["trades"]) > 0
    assert len(data["equity_curve"]) > 0
    trade = data["trades"][0]
    for key in ("entry_time", "exit_time", "side", "entry_price", "exit_price", "pnl"):
        assert key in trade, key
    return summary


# =========================================================================== PostgreSQL tests

@requires_pg
@pytest.mark.asyncio
async def test_existing_template_strategy_backtest_regression(bt, monkeypatch):
    c = bt["client"]
    config = (await c.get("/api/v1/backtests/config", headers=H(bt, "bob"))).json()["data"]
    tpl = next(s for s in config["strategies"] if s["id"] == "tpl-ema-crossover")
    assert tpl["strategySource"] == "TEMPLATE" and tpl["userAuthored"] is False and "strategyVersion" not in tpl

    quote = await preview(bt, "bob", "tpl-ema-crossover")
    assert quote.status_code == 200, quote.text
    quoted = quote.json()["data"]
    assert quoted["strategy"]["strategy_version"] is None and quoted["total_cost"] >= 0

    before = await balance(bt, "bob")
    job_id, queued, job_payload, status = await run_to_completion(bt, "bob", "tpl-ema-crossover")
    assert status == "completed", (bt["worker_errors"], job_payload)
    assert queued["strategy_version"] is None
    result = result_of(job_payload)
    assert result["strategy_version"] is None and result["total_trades"] > 0
    assert before - await balance(bt, "bob") == int(quoted["total_cost"])  # same pricing as the preview

    report = await detail(bt, "bob", result["backtest_id"])
    assert report.status_code == 200
    summary = assert_full_report(report.json())
    assert summary["strategy_version"] is None
    history = (await c.get("/api/v1/backtests/history", headers=H(bt, "bob"))).json()["data"]["backtests"]
    assert [h["id"] for h in history] == [result["backtest_id"]]
    paid_export_plan(monkeypatch)  # AC-3: exports follow the plan's export_results flag
    excel = await c.get(f"/api/v1/backtests/{result['backtest_id']}/export/excel", headers=H(bt, "bob"))
    assert excel.status_code == 200 and len(excel.content) > 1000


@requires_pg
@pytest.mark.asyncio
async def test_private_python_strategy_backtest_end_to_end(bt, monkeypatch):
    c = bt["client"]
    s = await create_verified(bt, "alice", python_body())
    sid, sha = s["id"], s["contentSha256"]

    config = (await c.get("/api/v1/backtests/config", headers=H(bt, "alice"))).json()["data"]
    mine = next(o for o in config["strategies"] if o["id"] == sid)
    assert mine["strategySource"] == "MINE" and mine["isMine"] is True and mine["isPublic"] is False
    assert mine["creationMethod"] == "PYTHON_EDITOR" and mine["strategyVersion"] == sha
    eligible = (await c.get("/api/v1/strategies/backtest-eligible", headers=H(bt, "alice"))).json()["data"]
    assert next(o for o in eligible if o["id"] == sid)["strategySource"] == "MINE"

    quote = (await preview(bt, "alice", sid)).json()["data"]
    tpl_quote = (await preview(bt, "alice", "tpl-ema-crossover")).json()["data"]
    assert quote["total_cost"] == tpl_quote["total_cost"]  # one credit engine, no strategy-based bypass
    assert quote["strategy"]["strategy_version"]["content_sha256"] == sha

    before = await balance(bt, "alice")
    job_id, queued, job_payload, status = await run_to_completion(bt, "alice", sid, strategy_version=sha)
    assert status == "completed", job_payload
    pin = queued["strategy_version"]
    assert pin["strategy_id"] == sid and pin["content_sha256"] == sha and pin["verification_id"] == s["verification"]["id"]
    assert pin["contract_version"] == "backtest-compat-v1" and pin["creation_method"] == "PYTHON_EDITOR"
    result = result_of(job_payload)
    assert result["strategy_version"] == pin and result["total_trades"] > 0
    assert before - await balance(bt, "alice") == int(quote["total_cost"])

    report = await detail(bt, "alice", result["backtest_id"])
    summary = assert_full_report(report.json())
    assert summary["strategy_version"] == pin and SECRET_MARK not in report.text
    history = (await c.get("/api/v1/backtests/history", headers=H(bt, "alice"))).json()["data"]["backtests"]
    assert history[0]["strategy_version"] == pin and history[0]["strategy_name"] == "Range Breakout"
    paid_export_plan(monkeypatch)  # AC-3: exports follow the plan's export_results flag
    excel = await c.get(f"/api/v1/backtests/{result['backtest_id']}/export/excel", headers=H(bt, "alice"))
    assert excel.status_code == 200
    import io

    import pandas as pd

    sheets = pd.read_excel(io.BytesIO(excel.content), sheet_name=None)
    flat = " ".join(str(v) for frame in sheets.values() for v in frame.astype(str).values.ravel())
    assert sha in flat and pin["verification_id"] in flat and SECRET_MARK not in flat

    # Report ownership: guessing another user's backtest id reveals nothing.
    for path in (f"/api/v1/backtests/{result['backtest_id']}", f"/api/v1/backtests/{result['backtest_id']}/detail",
                 f"/api/v1/backtests/{result['backtest_id']}/export/excel", f"/api/v1/jobs/{job_id}"):
        res = await c.get(path, headers=H(bt, "bob"))
        assert res.status_code == 404, (path, res.status_code)
    assert (await c.get("/api/v1/backtests/history", headers=H(bt, "bob"))).json()["data"]["backtests"] == []


@requires_pg
@pytest.mark.asyncio
async def test_private_indicator_builder_strategy_backtest(bt):
    s = await create_verified(bt, "alice", builder_body())
    job_id, queued, job_payload, status = await run_to_completion(bt, "alice", s["id"], strategy_version=s["contentSha256"])
    assert status == "completed", job_payload
    assert queued["strategy_version"]["creation_method"] == "INDICATOR_BUILDER"
    result = result_of(job_payload)
    summary = assert_full_report((await detail(bt, "alice", result["backtest_id"])).json())
    # The builder's own default risk/exit settings (pinned with the version) were applied.
    rc = summary["runtime_config_snapshot"]
    assert rc["sl_tp"]["rr_ratio"] == BUILDER["default_runtime_config"]["sl_tp"]["rr_ratio"]


@requires_pg
@pytest.mark.asyncio
async def test_public_strategy_backtest_by_another_user(bt):
    c = bt["client"]
    s = await create_verified(bt, "alice", python_body(name="Alice Public Breakout"), publish=True)
    sid = s["id"]

    config = await c.get("/api/v1/backtests/config", headers=H(bt, "bob"))
    option = next(o for o in config.json()["data"]["strategies"] if o["id"] == sid)
    assert option["strategySource"] == "COMMUNITY" and option["isMine"] is False and option["isPublic"] is True
    assert option["authorName"] == "Alice" and "alice@example.com" not in config.text
    eligible = await c.get("/api/v1/strategies/backtest-eligible", headers=H(bt, "bob"))
    assert "alice@example.com" not in eligible.text and SECRET_MARK not in eligible.text

    job_id, queued, job_payload, status = await run_to_completion(bt, "bob", sid, strategy_version=s["contentSha256"])
    assert status == "completed", job_payload
    result = result_of(job_payload)
    report = await detail(bt, "bob", result["backtest_id"])
    assert_full_report(report.json())
    assert SECRET_MARK not in report.text and SECRET_MARK not in json.dumps(job_payload)
    # The author cannot read the other user's report of her strategy.
    assert (await detail(bt, "alice", result["backtest_id"])).status_code == 404


@requires_pg
@pytest.mark.asyncio
async def test_unauthorized_private_strategy_execution_is_rejected(bt):
    c = bt["client"]
    s = await create_verified(bt, "alice", python_body())
    sid = s["id"]
    pm_before, tx_before = await counts(bt)
    bob_before = await balance(bt, "bob")

    config = (await c.get("/api/v1/backtests/config", headers=H(bt, "bob"))).json()["data"]
    assert sid not in {o["id"] for o in config["strategies"]}
    for res in (await submit(bt, "bob", sid), await submit(bt, "bob", sid, strategy_version=s["contentSha256"]),
                await preview(bt, "bob", sid)):
        assert res.status_code == 404, res.text
        assert SECRET_MARK not in res.text
    assert bt["dispatched"] == []
    assert await counts(bt) == (pm_before, tx_before) and await balance(bt, "bob") == bob_before

    # Unverified / draft versions are refused for the owner too (before any job exists).
    draft = (await c.post("/api/v1/user-strategies", json=python_body(name="Draft"), headers=H(bt, "alice"))).json()["data"]
    assert (await submit(bt, "alice", draft["id"])).status_code == 409
    assert (await preview(bt, "alice", draft["id"])).status_code == 409
    assert bt["dispatched"] == []


@requires_pg
@pytest.mark.asyncio
async def test_worker_level_authorization(bt):
    from sqlalchemy import text

    c = bt["client"]
    public = await create_verified(bt, "alice", python_body(name="Public"), publish=True)
    private = await create_verified(bt, "alice", python_body(name="Private", params={"lookback": 30}))

    async def queue(who, sid):
        res = await submit(bt, who, sid)
        assert res.status_code == 202, res.text
        return res.json()["data"]["job_id"]

    async def tamper(job_id, fn):
        async with bt["engine"].begin() as conn:
            raw = (await conn.execute(text("SELECT job_data FROM job_status WHERE id=:j"), {"j": job_id})).scalar()
            data = json.loads(raw)
            fn(data)
            await conn.execute(text("UPDATE job_status SET job_data=:d WHERE id=:j"), {"d": json.dumps(data), "j": job_id})

    async def assert_failed_uncharged(job_id, who, needle):
        before = await balance(bt, who)
        pm_before, _ = await counts(bt)
        await run_worker(bt, job_id)
        code, data = await job(bt, who, job_id)
        assert data["status"] == "failed", data
        assert needle in (data.get("message") or ""), data.get("message")
        assert await balance(bt, who) == before and (await counts(bt))[0] == pm_before
        assert SECRET_MARK not in json.dumps(data)

    # 1. Authorized at submission, revoked before execution (author unpublishes).
    job_1 = await queue("bob", public["id"])
    await c.post(f"/api/v1/user-strategies/{public['id']}/unpublish", headers=H(bt, "alice"))
    await assert_failed_uncharged(job_1, "bob", "Strategy not found")
    await c.post(f"/api/v1/user-strategies/{public['id']}/publish", headers=H(bt, "alice"))

    # 2. Queued job retargeted at another user's private strategy (job row tampered).
    job_2 = await queue("bob", public["id"])
    await tamper(job_2, lambda d: d.update(strategy_id=private["id"]))
    await assert_failed_uncharged(job_2, "bob", "Strategy not found")

    # 3. Pin swapped to the private strategy's verification while the id stays public.
    job_3 = await queue("bob", public["id"])
    await tamper(job_3, lambda d: d["_strategy_pin"].update(
        verification_id=private["verification"]["id"], content_sha256=private["contentSha256"]))
    await assert_failed_uncharged(job_3, "bob", "changed after the backtest was requested")

    # 4. Owner's own job with a pin pointing at a verification of a different strategy.
    job_4 = await queue("alice", public["id"])
    await tamper(job_4, lambda d: d["_strategy_pin"].update(verification_id=private["verification"]["id"]))
    await assert_failed_uncharged(job_4, "alice", "not a passed verification of this strategy")

    # 5. Pinned hash altered (outdated/invalid verification hash) on the owner's job.
    job_5 = await queue("alice", private["id"])
    await tamper(job_5, lambda d: d["_strategy_pin"].update(content_sha256="f" * 64))
    await assert_failed_uncharged(job_5, "alice", "not a passed verification of this strategy")

    # 6. The worker uses the durable job owner: bob cannot see alice's jobs at all.
    assert (await job(bt, "bob", job_4))[0] == 404


@requires_pg
@pytest.mark.asyncio
async def test_strategy_version_pinning_and_outdated_hash(bt):
    from sqlalchemy import text

    from app.db.models import StrategyVerification

    c = bt["client"]
    s = await create_verified(bt, "alice", python_body())
    sid, v1 = s["id"], s["contentSha256"]

    # Queue v1, then edit the strategy before the worker runs (v2 never trades).
    res = await submit(bt, "alice", sid, strategy_version=v1)
    job_id = res.json()["data"]["job_id"]
    edit = await c.patch(f"/api/v1/user-strategies/{sid}", headers=H(bt, "alice"),
                         json={"content": {"creation_method": "PYTHON_EDITOR", "source_code": PY_SILENT, "strategy_params": {}}})
    v2 = edit.json()["data"]["contentSha256"]
    assert v2 != v1 and edit.json()["data"]["lifecycleStatus"] == "DRAFT"

    # Draft v2 cannot be backtested, and a stale version token is rejected.
    assert (await submit(bt, "alice", sid)).status_code == 409
    await verify(bt, "alice", sid)
    stale = await submit(bt, "alice", sid, strategy_version=v1)
    assert stale.status_code == 409 and "changed" in stale.text
    assert (await submit(bt, "alice", sid, strategy_version="0" * 64)).status_code == 409

    # The queued job still executes exactly v1 (trades), not the edited v2 (no trades).
    await run_worker(bt, job_id)
    _, data = await job(bt, "alice", job_id)
    assert data["status"] == "completed", data
    result = result_of(data)
    assert result["strategy_version"]["content_sha256"] == v1 and result["total_trades"] > 0

    # A run of the current version uses v2.
    _, queued_v2, data_v2, status_v2 = await run_to_completion(bt, "alice", sid, strategy_version=None)
    assert status_v2 == "completed" and queued_v2["strategy_version"]["content_sha256"] == v2
    assert result_of(data_v2)["total_trades"] == 0

    # The completed v1 report is unchanged and still names v1.
    summary = (await detail(bt, "alice", result["backtest_id"])).json()["data"]["summary"]
    assert summary["strategy_version"]["content_sha256"] == v1 and summary["total_trades"] == result["total_trades"]

    # Reproducibility: the v1 verification record holds the exact source that ran.
    async with bt["Session"]() as db:
        run = await db.get(StrategyVerification, uuid.UUID(result["strategy_version"]["verification_id"]))
        assert run.content_snapshot["source_code"] == PY_BREAKOUT and run.content_sha256 == v1

    # Tampering with the stored snapshot is detected (integrity check) and nothing runs.
    res = await submit(bt, "alice", sid)
    job_tampered = res.json()["data"]["job_id"]
    pin = res.json()["data"]["strategy_version"]
    async with bt["engine"].begin() as conn:
        await conn.execute(text("""UPDATE strategy_verifications SET content_snapshot =
            jsonb_set(content_snapshot, '{source_code}', to_jsonb('# injected'::text)) WHERE id = :id"""),
                           {"id": pin["verification_id"]})
    before = await balance(bt, "alice")
    await run_worker(bt, job_tampered)
    _, data = await job(bt, "alice", job_tampered)
    assert data["status"] == "failed" and "integrity" in data["message"]
    assert await balance(bt, "alice") == before


@requires_pg
@pytest.mark.asyncio
async def test_failed_backtest_state_is_recorded_without_charge(bt):
    s = await create_verified(bt, "alice", python_body(PY_FAILS_ON_LONG_HISTORY, name="Fragile", params={}))
    before = await balance(bt, "alice")
    pm_before, tx_before = await counts(bt)
    job_id, queued, data, status = await run_to_completion(bt, "alice", s["id"])
    assert status == "failed", data
    assert "history too long for this strategy" in data["message"]
    assert "sandbox" in data["message"].lower()
    assert await balance(bt, "alice") == before and await counts(bt) == (pm_before, tx_before)


@requires_pg
@pytest.mark.asyncio
async def test_phase_d_migration_is_reversible(bt):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    s = await create_verified(bt, "alice", python_body())
    spec = importlib.util.spec_from_file_location("phase_d_migration", PHASE_D_MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "20261205_user_strategy_verification"

    def run(fn):
        def inner(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                fn()
        return inner

    async def has_column():
        async with bt["engine"].connect() as conn:
            return bool((await conn.execute(text("""SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema()
                AND table_name='strategy_verifications' AND column_name='content_snapshot'"""))).scalar())

    assert await has_column()
    async with bt["engine"].begin() as conn:
        await conn.run_sync(run(migration.downgrade))
    assert not await has_column()
    async with bt["engine"].connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM strategy_verifications WHERE strategy_id=:s"), {"s": s["id"]})).scalar() == 1
    async with bt["engine"].begin() as conn:
        await conn.run_sync(run(migration.upgrade))
    assert await has_column()
