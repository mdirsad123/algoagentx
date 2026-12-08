"""MD-2: Market Master specs/validation/uniqueness and instrument availability gating.

DB-free. An in-memory instrument table, seeded with the 12 production instruments
exactly as stored, backs a fake session that answers the statements the API issues.
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.api.v1 import admin_market_data_sync as sync_api
from app.api.v1 import backtests as backtests_api
from app.api.v1 import funded_backtests as funded_api
from app.api.v1 import market_master as mm
from app.schemas.market_master import InstrumentCreate, InstrumentUpdate, instrument_spec_errors
from app.services import instrument_eligibility as elig
from app.services.market_data import daily_tasks
from app.services.trading.guardrails import validate_instrument_spec

ASSET_CLASSES = ["INDIAN_EQUITY", "INDIAN_INDEX", "FOREX", "METAL", "CRYPTO", "US_STOCK", "COMMODITY"]
COLS = ("id symbol exchange asset_class quantity_mode contract_size tick_size tick_value_per_lot pip_size lot_size "
        "min_quantity max_quantity quantity_step min_lot max_lot lot_step price_precision quantity_precision "
        "is_active is_tradeable_backtest is_tradeable_live").split()
N = None
# Snapshot of the 12 existing instruments (values as stored in production).
EXISTING = [
    (1, "BTCUSD", "MT5", "CRYPTO", "LOTS", D("1"), D("0.01"), D("0.01"), D("0.01"), 1, D("0.001"), D("100"), D("0.001"), D("0.01"), N, D("0.01"), 2, 2, True, True, True),
    (2, "NIFTY", "NSE", "INDIAN_INDEX", "CONTRACTS", N, D("0.05"), N, N, 1, N, N, N, N, N, N, 2, 0, True, True, False),
    (3, "XAUUSD", "MT5", "METAL", "LOTS", D("100"), D("0.01"), D("1"), D("0.01"), 1, N, N, N, D("0.01"), D("100"), D("0.01"), 2, 2, True, True, True),
    (4, "HDFCBANK", "NSE", "INDIAN_EQUITY", "SHARES", D("1"), D("1"), D("1"), D("1"), N, D("1"), N, D("1"), D("1"), D("100"), D("1"), 1, 1, True, True, True),
    (5, "GBPUSD", "MT5", "FOREX", "LOTS", D("100000"), D("0.00001"), D("1"), D("0.0001"), N, D("1"), N, D("1"), D("0.01"), D("1000"), D("0.01"), 5, 2, True, True, True),
    (6, "XAGUSD", "MT5", "METAL", "LOTS", D("5000"), D("0.001"), D("5"), D("0.001"), N, N, N, N, D("0.01"), N, D("0.01"), 3, 2, True, True, True),
    (7, "GBPJPY", "MT5", "FOREX", "LOTS", D("100000"), D("0.001"), D("1"), D("0.01"), N, N, N, N, D("0.01"), N, D("0.01"), 3, 2, True, True, True),
    (8, "USDJPY", "MT5", "FOREX", "LOTS", D("100000"), D("0.001"), D("1"), D("0.01"), N, N, N, N, D("0.01"), N, D("0.01"), 3, 2, True, True, True),
    (9, "EURUSD", "MT5", "FOREX", "LOTS", D("100000"), D("0.00001"), D("1"), D("0.0001"), N, N, N, N, D("0.01"), N, D("0.01"), 5, 2, True, True, True),
    (10, "EURCAD", "MT5", "FOREX", "LOTS", D("100000"), D("0.00001"), D("1"), D("0.0001"), N, N, N, N, D("0.01"), N, D("0.01"), 5, 2, True, True, True),
    (11, "US30_X10", "MT5", "FOREX", "LOTS", D("100"), D("0.01"), D("1"), D("0.01"), N, N, N, N, D("0.01"), N, D("0.01"), 2, 2, True, True, True),
    (12, "NAS100", "GLOBAL", "FUTURES", "LOTS", D("10"), D("0.01"), D("0.1"), D("0.01"), N, N, N, N, D("0.01"), D("10"), D("0.01"), 2, 2, True, True, True),
]


def instrument(**values):
    row = SimpleNamespace(**{f: None for f in mm.SPEC_FIELDS}, id=None, created_at=None, updated_at=None)
    for k, v in values.items():
        setattr(row, k, v)
    return row


def seed():
    return [instrument(**dict(zip(COLS, r)), name=r[1], market=r[3], instrument_type=r[3]) for r in EXISTING]


def run(coro):
    return asyncio.run(coro)


def params(stmt):
    return stmt.compile(dialect=postgresql.dialect()).params


class R:
    def __init__(self, value=None, rows=()):
        self.value, self.rows = value, list(rows)

    def scalar_one(self):
        return self.value

    def scalar_one_or_none(self):
        return self.value

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self.rows))

    def all(self):
        return list(self.rows)


class InstrumentDB:
    """Answers the Market Master API's queries against an in-memory table."""

    def __init__(self, rows=None, deployments=()):
        self.rows = rows if rows is not None else seed()
        self.deployments = [s.upper() for s in deployments]
        self.commits = 0

    async def execute(self, stmt):
        text = str(stmt.compile(dialect=postgresql.dialect()))
        p = params(stmt)
        if "FROM asset_classes" in text:
            return R(rows=ASSET_CLASSES)
        if "DISTINCT instruments.asset_class" in text:
            return R(rows=sorted({r.asset_class for r in self.rows if r.asset_class}))
        if "strategy_deployments" in text:
            sym = next(v for v in p.values() if isinstance(v, str))
            return R(self.deployments.count(sym.upper()))
        if "upper(instruments.symbol) =" in text:
            sym = next(v for k, v in p.items() if k.startswith("upper"))
            exclude = next((v for k, v in p.items() if k.startswith("id")), None)
            return R(rows=[r for r in self.rows if r.symbol.upper() == sym and r.id != exclude])
        raise AssertionError(f"unexpected statement: {text}")

    async def get(self, _model, key):
        return next((r for r in self.rows if r.id == key), None)

    def add(self, obj):
        obj.id = max(r.id for r in self.rows) + 1
        self.rows.append(obj)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def refresh(self, _obj):
        pass


def body(resp):
    return resp["data"] if isinstance(resp, dict) and "data" in resp else resp


def create(db, **values):
    base = dict(symbol="AUDUSD", name="Aussie", exchange="MT5", asset_class="FOREX", quantity_mode="LOTS",
                contract_size=100000, tick_size=0.00001, tick_value_per_lot=1, pip_size=0.0001,
                min_lot=0.01, max_lot=100, lot_step=0.01, price_precision=5, quantity_precision=2)
    base.update(values)
    return run(mm.admin_create_instrument(InstrumentCreate(**base), db=db, _={}))


def update(db, instrument_id, **values):
    return run(mm.admin_update_instrument(instrument_id, InstrumentUpdate(**values), db=db, _={}))


def status_of(fn):
    with pytest.raises(HTTPException) as exc:
        fn()
    return exc.value.status_code, str(exc.value.detail)


# ------------------------------------------------------------------ existing data

def test_existing_12_instruments_satisfy_new_rules():
    known = set(ASSET_CLASSES) | {r[3] for r in EXISTING}
    for row in seed():
        spec = {f: getattr(row, f) for f in mm.SPEC_FIELDS}
        assert instrument_spec_errors(spec, known_asset_classes=known) == [], row.symbol


@pytest.mark.parametrize("instrument_id", [r[0] for r in EXISTING])
def test_editing_unrelated_field_on_existing_instrument_succeeds_and_keeps_values(instrument_id):
    db = InstrumentDB()
    before = {f: getattr(db.rows[instrument_id - 1], f) for f in mm.SPEC_FIELDS}
    out = body(update(db, instrument_id, name="Renamed display"))
    after = {f: getattr(db.rows[instrument_id - 1], f) for f in mm.SPEC_FIELDS}
    assert out["id"] == instrument_id and out["name"] == "Renamed display"
    assert {k: v for k, v in after.items() if k != "name"} == {k: v for k, v in before.items() if k != "name"}
    assert len(db.rows) == 12


# ------------------------------------------------------------------ create / update

def test_create_instrument():
    db = InstrumentDB()
    out = body(create(db))
    assert out["id"] == 13 and out["symbol"] == "AUDUSD" and out["exchange"] == "MT5"
    assert db.commits == 1 and len(db.rows) == 13


def test_update_all_editable_specifications():
    db = InstrumentDB()
    patch = dict(symbol="XAUUSD", name="Gold", exchange="MT5", asset_class="METAL", quantity_mode="LOTS",
                 base_currency="xau", quote_currency="usd", account_currency="usd", currency_symbol="$",
                 contract_size=100, tick_size=0.01, tick_value_per_lot=1, pip_size=0.1, lot_size=1,
                 min_quantity=0.01, max_quantity=50, quantity_step=0.01, min_lot=0.01, max_lot=50, lot_step=0.01,
                 price_precision=2, quantity_precision=2, broker_symbol="XAUUSDm", is_active=True,
                 is_tradeable_backtest=True, is_tradeable_live=True)
    out = body(update(db, 3, **patch))
    assert out["max_quantity"] == 50 and out["lot_size"] == 1 and out["max_lot"] == 50 and out["pip_size"] == 0.1
    assert out["base_currency"] == "XAU" and out["broker_symbol"] == "XAUUSDm"


@pytest.mark.parametrize("field,value", [
    ("tick_size", 0), ("tick_size", -0.01), ("contract_size", 0), ("lot_step", 0), ("quantity_step", -1),
    ("min_lot", 0), ("max_quantity", -5), ("price_precision", -1), ("quantity_precision", 2.5),
    ("price_precision", 11), ("lot_size", 0), ("quantity_mode", "BARRELS"),
])
def test_field_level_rejections(field, value):
    with pytest.raises(ValidationError):
        InstrumentUpdate(**{field: value})


@pytest.mark.parametrize("patch,needle", [
    (dict(min_lot=5, max_lot=1), "Minimum lot"),
    (dict(min_quantity=10, max_quantity=1), "Minimum quantity"),
    (dict(max_lot=0.001), "Minimum lot"),                 # merged with stored min_lot 0.01
    (dict(pip_size=0.001), "Pip size"),                   # below stored tick 0.01
    (dict(tick_size=None), "Tick size is required"),
    (dict(contract_size=None), "LOTS instruments require contract size"),
    (dict(quantity_mode="SHARES"), "METAL instruments must use quantity mode LOTS"),
    (dict(asset_class="SPACE_ROCKS"), "Unknown asset class"),
])
def test_cross_field_rejections_on_update_write_nothing(patch, needle):
    db = InstrumentDB()
    before = {f: getattr(db.rows[2], f) for f in mm.SPEC_FIELDS}
    code, detail = status_of(lambda: update(db, 3, **patch))
    assert code == 422 and needle in detail
    assert {f: getattr(db.rows[2], f) for f in mm.SPEC_FIELDS} == before and db.commits == 0


def test_create_rejects_invalid_specs():
    code, detail = status_of(lambda: create(InstrumentDB(), min_lot=10, max_lot=1))
    assert code == 422 and "Minimum lot" in detail
    code, detail = status_of(lambda: create(InstrumentDB(), asset_class="INDIAN_EQUITY", quantity_mode="LOTS"))
    assert code == 422 and "INDIAN_EQUITY" in detail


# ------------------------------------------------------------------ uniqueness

def test_duplicate_symbol_same_exchange_rejected_case_insensitively_on_create():
    code, detail = status_of(lambda: create(InstrumentDB(), symbol="xauusd", exchange="mt5", asset_class="METAL",
                                            contract_size=100, tick_size=0.01, pip_size=0.01))
    assert code == 409 and "XAUUSD already exists on exchange MT5" in detail


def test_same_symbol_on_another_exchange_allowed_when_not_live():
    db = InstrumentDB()
    out = body(create(db, symbol="XAUUSD", exchange="GLOBAL", asset_class="METAL", contract_size=100,
                      tick_size=0.01, pip_size=0.01, is_tradeable_live=False))
    assert out["symbol"] == "XAUUSD" and out["exchange"] == "GLOBAL"


def test_second_live_tradeable_symbol_rejected():
    code, detail = status_of(lambda: create(InstrumentDB(), symbol="XAUUSD", exchange="GLOBAL", asset_class="METAL",
                                            contract_size=100, tick_size=0.01, pip_size=0.01, is_tradeable_live=True))
    assert code == 409 and "Live Tradeable" in detail


def test_duplicate_symbol_rejected_on_update():
    db = InstrumentDB()
    code, detail = status_of(lambda: update(db, 9, symbol="gbpusd"))  # EURUSD -> GBPUSD on MT5
    assert code == 409 and "GBPUSD already exists on exchange MT5" in detail
    assert db.rows[8].symbol == "EURUSD"


def test_symbol_rename_blocked_when_live_deployment_references_it():
    db = InstrumentDB(deployments=["EURUSD"])
    code, detail = status_of(lambda: update(db, 9, symbol="EURUSD_OLD"))
    assert code == 409 and "live deployment" in detail and db.rows[8].symbol == "EURUSD"
    db2 = InstrumentDB()
    assert body(update(db2, 9, symbol="EURUSD_OLD"))["symbol"] == "EURUSD_OLD"


# ------------------------------------------------------------------ activate / deactivate

def test_deactivate_and_reactivate_instrument():
    db = InstrumentDB()
    assert body(update(db, 3, is_active=False))["is_active"] is False
    assert body(update(db, 3, is_active=True))["is_active"] is True
    assert db.rows[2].tick_size == D("0.01")  # spec untouched


# ------------------------------------------------------------------ market data gating

def test_scheduler_requires_active_instrument():
    text = str(daily_tasks.scheduled_configs_query().compile(dialect=postgresql.dialect()))
    assert "JOIN instruments ON instruments.id = market_data_sync_configs.instrument_id" in text
    assert "instruments.is_active IS true" in text
    assert "market_data_sync_configs.enabled IS true" in text


class QueuedRunDB:
    def __init__(self, run_row, config, inst):
        self.run_row, self.objects, self.commits = run_row, {config.id: config, config.instrument_id: inst}, 0
        self.calls = 0

    async def execute(self, _stmt):
        # 1st query locks the run row; later ones (AC-4B feed lock / other-running count) see no other run.
        self.calls += 1
        return R(self.run_row) if self.calls == 1 else R(0)

    async def get(self, _model, key):
        return self.objects.get(key)

    async def commit(self):
        self.commits += 1


def _process(monkeypatch, *, active: bool):
    cfg = SimpleNamespace(id=uuid.uuid4(), instrument_id=3, enabled=True, is_archived=False,
                          last_status="QUEUED", last_error=None, provider="CTRADER")
    row = SimpleNamespace(id=uuid.uuid4(), status="QUEUED", scheduled_date="2026-12-05", feed_id=cfg.id,
                          error=None, finished_at=None, started_at=None)
    db = QueuedRunDB(row, cfg, SimpleNamespace(id=3, is_active=active))

    class Ctx:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    called = []

    async def fake_sync(_db, _cfg, _row):
        called.append(True)
        return "UP_TO_DATE"

    monkeypatch.setattr(daily_tasks, "async_session", lambda: Ctx())
    monkeypatch.setattr(daily_tasks, "run_sync", fake_sync)
    result = run(daily_tasks._process_one(str(uuid.uuid4())))
    return result, cfg, row, called


def test_queued_run_rechecks_inactive_instrument_and_keeps_auto_fetch(monkeypatch):
    result, cfg, row, called = _process(monkeypatch, active=False)
    assert result == "SKIPPED" and not called
    assert row.status == "SKIPPED" and row.error.startswith("INSTRUMENT_INACTIVE")
    assert cfg.last_status == "INSTRUMENT_INACTIVE" and cfg.enabled is True  # preference preserved


def test_enabled_feed_resumes_after_reactivation(monkeypatch):
    result, cfg, row, called = _process(monkeypatch, active=True)
    assert result == "UP_TO_DATE" and called and cfg.enabled is True


class SyncDB:
    def __init__(self, cfg, inst):
        self.objects, self.added, self.commits = {cfg.id: cfg, cfg.instrument_id: inst}, [], 0

    async def get(self, _model, key):
        return self.objects.get(key)

    async def execute(self, _stmt):
        return R(None)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


def _feed():
    return SimpleNamespace(id=uuid.uuid4(), instrument_id=3, is_archived=False, enabled=True,
                           last_status="UP_TO_DATE", initial_start=None)


def test_run_now_rejects_inactive_instrument(monkeypatch):
    cfg = _feed()
    db = SyncDB(cfg, SimpleNamespace(id=3, is_active=False))
    monkeypatch.setattr(sync_api.process_market_history, "apply_async", lambda *a, **k: pytest.fail("queued"))
    code, detail = status_of(lambda: run(sync_api.run_now(cfg.id, None, db=db)))
    assert code == 409 and detail.startswith("INSTRUMENT_INACTIVE") and not db.added
    assert cfg.last_status == "UP_TO_DATE" and cfg.enabled is True


def test_manual_fetch_rejects_inactive_instrument():
    from datetime import datetime, timedelta, timezone
    cfg = _feed()
    db = SyncDB(cfg, SimpleNamespace(id=3, is_active=False))
    end = datetime.now(timezone.utc)
    code, _ = status_of(lambda: run(sync_api.manual_range(cfg.id, sync_api.ManualRange(start_date=end - timedelta(days=2), end_date=end), db=db)))
    assert code == 409 and not db.added


def test_feed_list_shows_paused_reason_for_inactive_instrument():
    row = SimpleNamespace(id=uuid.uuid4(), broker_account_id=uuid.uuid4(), instrument_id=3, provider="CTRADER",
                          subaccount_id="1", broker_symbol="XAUUSD", timeframe="5m", enabled=True, is_primary=False,
                          is_archived=False, publish_approved=False, initial_start=None, checkpoint=None,
                          last_status="INSTRUMENT_INACTIVE", last_error=None, last_synced_at=None)
    data = sync_api._config_data(row, instrument_active=False)
    assert data["enabled"] is True and data["instrument_active"] is False and "inactive" in data["paused_reason"]
    assert sync_api._config_data(row, instrument_active=True)["paused_reason"] is None


# ------------------------------------------------------------------ backtest / live flags

@pytest.mark.parametrize("flags,blocked", [
    (dict(is_active=True, is_tradeable_backtest=True), False),
    (dict(is_active=False, is_tradeable_backtest=True), True),
    (dict(is_active=True, is_tradeable_backtest=False), True),
])
def test_standard_backtest_enqueue_respects_flags(monkeypatch, flags, blocked):
    inst = SimpleNamespace(id=3, symbol="XAUUSD", **flags)
    strategy = SimpleNamespace(id="s1")

    class DB:
        async def get(self, model, key):
            return strategy if key == "s1" else inst

    async def no_access_check(*a, **k):
        return None

    class Stop(Exception):
        pass

    async def stop_capacity(*a, **k):
        raise Stop()

    async def no_plan_limits(*a, **k):
        return {}

    monkeypatch.setattr(backtests_api, "assert_strategy_backtest_access", no_access_check)
    monkeypatch.setattr(backtests_api, "enforce_backtest_plan_limits", no_plan_limits)
    monkeypatch.setattr(backtests_api.CreditManagementService, "get_credit_capacity", stop_capacity)
    payload = SimpleNamespace(strategy_id="s1", instrument_id=3, strategy_version=None, start_date="2026-01-01", end_date="2026-01-02")
    with pytest.raises((HTTPException, Stop)) as exc:
        run(backtests_api.run_backtest(payload, None, db=DB(), current_user={"user_id": "u"}, entitlements={}))
    if blocked:
        assert isinstance(exc.value, HTTPException) and exc.value.status_code == 409
    else:
        assert isinstance(exc.value, Stop)  # passed the eligibility gate, reached credit check


def test_funded_backtest_respects_backtest_flag(monkeypatch):
    inst = SimpleNamespace(id=3, symbol="XAUUSD", is_active=True, is_tradeable_backtest=False)
    strategy = SimpleNamespace(id="s1", visibility="PUBLIC", created_by="u")
    results = [R(strategy), R(inst)]

    class DB:
        async def execute(self, _stmt):
            return results.pop(0)

    async def profile(*a, **k):
        return SimpleNamespace(is_active=True)

    async def no_access_check(*a, **k):
        return None

    monkeypatch.setattr(funded_api, "_load_profile", profile)
    monkeypatch.setattr(funded_api, "assert_strategy_backtest_access", no_access_check)
    payload = SimpleNamespace(profile_id=uuid.uuid4(), strategy_id="s1", instrument_id=3)
    code, detail = status_of(lambda: run(funded_api._validate_run_references(DB(), payload, {"user_id": "u", "role": "admin"})))
    assert code == 409 and "not enabled for backtesting" in detail


def test_live_tradeable_flag_enforced_by_guardrails():
    spec = dict(symbol="XAUUSD", quantity_mode="LOTS", contract_size=100, tick_size=0.01, lot_step=0.01,
                min_lot=0.01, account_currency="USD", broker_symbol="XAUUSDm")
    assert not any("live trading" in e for e in validate_instrument_spec({**spec, "is_tradeable_live": True}, live=True)["errors"])
    assert any("not enabled for live trading" in e for e in validate_instrument_spec({**spec, "is_tradeable_live": False}, live=True)["errors"])


def test_eligibility_helpers():
    assert elig.market_data_block_reason(None).startswith("INSTRUMENT_MISSING")
    assert elig.market_data_block_reason(SimpleNamespace(is_active=False)).startswith("INSTRUMENT_INACTIVE")
    assert elig.market_data_block_reason(SimpleNamespace(is_active=True)) is None


# ------------------------------------------------------------------ AC-4B regression

def test_worker_skips_run_while_another_run_for_the_feed_is_running(monkeypatch):
    cfg = SimpleNamespace(id=uuid.uuid4(), instrument_id=3, enabled=True, is_archived=False,
                          last_status="RUNNING", last_error=None, provider="CTRADER")
    row = SimpleNamespace(id=uuid.uuid4(), status="QUEUED", scheduled_date=None, feed_id=cfg.id,
                          error=None, finished_at=None, started_at=None)
    db = QueuedRunDB(row, cfg, SimpleNamespace(id=3, is_active=True))

    async def execute(_stmt):
        db.calls += 1
        return R(row) if db.calls == 1 else R(1)  # lock, feed lock, one other RUNNING run

    db.execute = execute

    class Ctx:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(daily_tasks, "async_session", lambda: Ctx())
    monkeypatch.setattr(daily_tasks, "run_sync", lambda *a: pytest.fail("must not sync concurrently"))
    assert run(daily_tasks._process_one(str(row.id))) == "SKIPPED"
    assert row.status == "SKIPPED" and row.error.startswith("RUN_IN_PROGRESS")
    assert cfg.last_status == "RUNNING"  # owned by the run in progress


@pytest.mark.parametrize("dry_run,blocked", [(False, True), (True, False)])
def test_direct_imports_respect_inactive_instrument(dry_run, blocked):
    from app.api.v1 import admin_market_data as md

    class DB:
        async def get(self, _model, _key):
            return SimpleNamespace(id=3, is_active=False)

    call = lambda: run(md._require_active_instrument_for_write(DB(), 3, dry_run=dry_run))
    if blocked:
        code, detail = status_of(call)
        assert code == 409 and detail.startswith("INSTRUMENT_INACTIVE")
    else:
        assert call() is None  # dry-run validation stays available


def test_every_write_import_route_checks_instrument_activity():
    import inspect
    from app.api.v1 import admin_market_data as md

    for fn in (md.upload_market_data_csv, md.fetch_market_data_import, md.refresh_missing_market_data,
               md.enqueue_market_data_import, md.enqueue_market_data_upload, md.enqueue_market_data_refresh):
        assert "_require_active_instrument_for_write" in inspect.getsource(fn), fn.__name__


def test_market_operations_routes_require_admin():
    from app.api.v1 import admin_market_data as md
    from app.core.dependencies import get_admin_user

    assert any(d.dependency is get_admin_user for d in sync_api.router.dependencies)
    for route in md.router.routes:
        assert get_admin_user in [d.call for d in route.dependant.dependencies], route.path
    for route in mm.admin_router.routes:
        assert get_admin_user in [d.call for d in route.dependant.dependencies], route.path
