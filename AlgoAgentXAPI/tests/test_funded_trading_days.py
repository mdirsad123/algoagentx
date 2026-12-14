"""Funded qualification without auto-pause: closed-trade day counting and the non-pausing guard.

The database tests run the real services on a *disposable* PostgreSQL (FUNDED_RECON_TEST_DATABASE_URL);
each creates and drops its own schema. The broker is always a fake adapter: no network, no orders.
"""
from __future__ import annotations

import os
import sys
import types
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

DB_URL = os.getenv("FUNDED_RECON_TEST_DATABASE_URL")
needs_pg = pytest.mark.skipif(not DB_URL, reason="FUNDED_RECON_TEST_DATABASE_URL not set")
UTC = timezone.utc


def trade(trade_id, closed: datetime, net="10.00", *, opened: datetime | None = None):
    opened = opened or closed - timedelta(minutes=5)
    return {"closeTradeId": trade_id, "positionId": f"p-{trade_id}", "openMilliseconds": int(opened.timestamp() * 1000),
            "closeMilliseconds": int(closed.timestamp() * 1000), "netProfit": net, "profit": net, "commission": "0", "swap": "0"}


def parsed(rows):
    from app.services.live.funded_in_progress_state import _parse_closed
    return _parse_closed(rows)


def cache(rows, *, tz="UTC", reset="03:30", base=None):
    from app.services.live.funded_trading_days import build_cache
    return build_cache(parsed(rows), tz_name=tz, reset=reset, base=base)


PHASE = {"id": "ph1", "phase_number": 1, "phase_name": "Phase 1", "profit_target_pct": "0.08", "profit_target_required": True,
         "daily_drawdown_pct": "0.04", "daily_drawdown_mode": "STATIC_INITIAL_BALANCE", "max_drawdown_pct": "0.10",
         "max_drawdown_mode": "STATIC_INITIAL_BALANCE", "minimum_trading_days": 3, "qualifying_day_mode": "MIN_PROFIT_DAY",
         "minimum_qualifying_day_profit_pct": "0.005"}
RULES = {"rule_timezone": "UTC", "daily_reset_time": "03:30", "profit_target_metric": "EQUITY"}


def state_double(**kw):
    base = dict(phase_rules_snapshot=dict(PHASE), initial_account_size=D("5000"), rule_timezone="UTC", daily_reset_time="03:30",
                qualification_json={}, trading_days=0, qualifying_days=0, last_trading_day=None)
    base.update(kw)
    return SimpleNamespace(**base)


# --------------------------------------------------------------------------- counting (pure)


def test_several_closed_trades_on_one_funded_date_are_one_trading_day():
    out = cache([trade(str(i), datetime(2026, 12, 8, 9 + i, tzinfo=UTC)) for i in range(4)])
    assert out["days"] == {"2026-12-08": {"trades": 4, "net": "40.00"}}


def test_different_funded_dates_are_counted_separately():
    out = cache([trade("a", datetime(2026, 12, 8, 9, tzinfo=UTC)), trade("b", datetime(2026, 12, 9, 9, tzinfo=UTC)),
                 trade("c", datetime(2026, 12, 11, 9, tzinfo=UTC))])
    assert list(out["days"]) == ["2026-12-08", "2026-12-09", "2026-12-11"]


@pytest.mark.parametrize("closed, expected", [
    (datetime(2026, 12, 9, 3, 29, 59, tzinfo=UTC), "2026-12-08"),   # one second before the 03:30 reset
    (datetime(2026, 12, 9, 3, 30, 0, tzinfo=UTC), "2026-12-09"),    # the reset itself starts the new day
])
def test_daily_reset_boundary_uses_the_exit_time(closed, expected):
    # Opened two days earlier: only the exit decides the day.
    assert list(cache([trade("x", closed, opened=datetime(2026, 12, 7, 10, tzinfo=UTC))])["days"]) == [expected]


def test_funded_timezone_and_daylight_saving_are_respected():
    # 17:00 New York = 22:00 UTC in winter and 21:00 UTC in summer.
    ny = dict(tz="America/New_York", reset="17:00")
    assert list(cache([trade("w", datetime(2026, 12, 8, 21, 30, tzinfo=UTC))], **ny)["days"]) == ["2026-12-07"]
    assert list(cache([trade("s", datetime(2026, 7, 8, 21, 30, tzinfo=UTC))], **ny)["days"]) == ["2026-07-08"]


def test_repeated_rows_and_overlapping_delta_reads_never_double_count():
    t = datetime(2026, 12, 9, 10, tzinfo=UTC)
    first = [trade("1", t - timedelta(days=1)), trade("2", t), trade("2", t)]
    base = cache(first)
    assert base["days"]["2026-12-09"]["trades"] == 1
    # The delta overlaps: 2 is repeated, 1 is older than the window, 3 is new and 4 shares 2's exact close time.
    again = cache([trade("1", t - timedelta(days=1)), trade("2", t), trade("3", t + timedelta(minutes=1)), trade("4", t)], base=base)
    assert again["days"] == {"2026-12-08": {"trades": 1, "net": "10.00"}, "2026-12-09": {"trades": 3, "net": "30.00"}}
    assert cache([trade("3", t + timedelta(minutes=1))], base=again)["days"] == again["days"]


def test_qualifying_days_use_the_profile_threshold_and_only_finished_days():
    from app.services.live.funded_trading_days import apply_cache
    s = state_double()   # threshold 0.5% of 5000 = 25
    rows = [trade("a", datetime(2026, 12, 8, 9, tzinfo=UTC), "25.00"), trade("b", datetime(2026, 12, 9, 9, tzinfo=UTC), "24.99"),
            trade("c", datetime(2026, 12, 10, 9, tzinfo=UTC), "80.00")]
    apply_cache(s, cache(rows), current_day=date(2026, 12, 10), now=datetime(2026, 12, 10, 12, tzinfo=UTC), source="T")
    assert (s.trading_days, s.qualifying_days, s.last_trading_day) == (3, 1, date(2026, 12, 10))
    apply_cache(s, s.qualification_json["closed_trade_days"], current_day=date(2026, 12, 11),
                now=datetime(2026, 12, 11, 12, tzinfo=UTC), source="T")
    assert (s.trading_days, s.qualifying_days) == (3, 2)     # 12-10 is final after its reset


def test_changed_reset_rule_invalidates_the_cache():
    from app.services.live.funded_trading_days import cache_of
    s = state_double(qualification_json={"closed_trade_days": cache([])})
    assert cache_of(s) is not None
    s.daily_reset_time = "00:00"
    assert cache_of(s) is None


@pytest.mark.asyncio
async def test_pagination_feeds_the_count_and_duplicate_page_rows_are_ignored(monkeypatch):
    """The existing adapter walk over three pages, with a row repeated across a page boundary."""
    from app.services.brokers.tradelocker import TradeLockerAdapter
    t = datetime(2026, 12, 9, 10, tzinfo=UTC)
    rows = [trade(str(i), t - timedelta(hours=8 * i)) for i in range(6)]
    pages = [(rows[:2], "1"), ([rows[1], *rows[2:4]], "3"), (rows[4:], None)]
    adapter = object.__new__(TradeLockerAdapter)
    adapter.account_id, adapter.acc_num = "acct", "1"

    async def noop():
        return None

    async def page(params, _budget):
        data, cursor = pages.pop(0)
        return {"data": data, "links": {"next": {"params": {"lastTradeId": cursor}}} if cursor else {}}

    monkeypatch.setattr(adapter, "_config", noop)
    monkeypatch.setattr(adapter, "_close_history_page", page)
    history = await adapter._walk_closed_trades_history(250, None)
    assert history["complete"] is True and history["pages"] == 3 and pages == []
    out = cache(history["rows"])
    assert sum(d["trades"] for d in out["days"].values()) == 6 and list(out["days"]) == ["2026-12-07", "2026-12-08", "2026-12-09"]


# --------------------------------------------------------------------------- real services on PostgreSQL


class Broker:
    """Fake TradeLocker adapter; counts requests."""
    def __init__(self):
        self.rows, self.open, self.balance, self.equity = [], [], "4628.51", "4628.51"
        self.error, self.history_calls = None, []

    async def get_closed_trades_history(self, *, since_ms=None):
        self.history_calls.append(since_ms)
        if self.error:
            raise self.error
        return {"complete": True, "pages": 1, "rows": [r for r in self.rows if since_ms is None or r["closeMilliseconds"] >= since_ms]}

    async def get_open_positions_raw(self):
        return self.open

    async def get_account_info(self):
        return {"connected": True, "balance": self.balance, "equity": self.equity, "currency": "USD",
                "snapshot_at": datetime.now(UTC).isoformat()}


@asynccontextmanager
async def env(monkeypatch, *, phase=None, account=None, deployment=None, equity="4628.51", baseline="4628.51", days_behind=0):
    from sqlalchemy import Column, MetaData, Table, insert, select, text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.db.models import BrokerAccount, FundedBrokerAccountState, StrategyDeployment
    from app.services.live import funded_account_state_service as service
    from app.services.live import funded_initialization_worker as worker
    from app.services.live import funded_trading_days as days

    schema = f"days_test_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    meta, tables = MetaData(), {}

    def default(c):
        arg = getattr(c.server_default, "arg", None)
        return text("gen_random_uuid()") if arg is None and c.primary_key and "UUID" in str(c.type).upper() else arg

    for source in FundedBrokerAccountState.metadata.sorted_tables:
        tables[source.name] = Table(source.name, meta, *[
            Column(c.name, c.type, primary_key=c.primary_key, server_default=default(c)) for c in source.columns])
    async with engine.begin() as conn:
        await conn.run_sync(meta.create_all)
    now = datetime.now(UTC)
    ids = SimpleNamespace(user=uuid.uuid4(), account=uuid.uuid4(), profile=uuid.uuid4(), deployment=uuid.uuid4())
    rules = {**PHASE, **(phase or {})}
    profile = {"profile": {"name": "P", "challenge_type": "TWO_STEP", "account_size": "5000", "account_currency": "USD",
                           "rules_json": dict(RULES)}, "phases": [rules]}
    rule_day = service.rule_date_for(now, "UTC", "03:30") - timedelta(days=days_behind)
    at = now - timedelta(seconds=20)
    async with engine.begin() as conn:
        await conn.execute(insert(tables["broker_accounts"]).values(
            id=ids.account, user_id=ids.user, status="CONNECTED", broker_code="TRADELOCKER",
            metadata_json={"account_snapshot": {"balance": "4628.51", "account_equity": equity, "currency": "USD",
                                                "snapshot_at": at.isoformat(), "source": "TRADELOCKER_ACCOUNT_STATE"}}))
        await conn.execute(insert(tables["funded_broker_account_states"]).values(**{**dict(
            id=uuid.uuid4(), broker_account_id=ids.account, user_id=ids.user, profile_id=ids.profile, phase_number=1,
            status="ACTIVE", state_version=1, rule_timezone="UTC", daily_reset_time="03:30", account_currency="USD",
            initial_account_size=D("5000"), phase_rules_snapshot=rules, profile_snapshot=profile, max_drawdown_mode=rules["max_drawdown_mode"],
            daily_rule_date=rule_day, daily_baseline_balance=D(baseline), daily_baseline_equity=D(baseline), daily_baseline_at=at,
            high_water_balance=D("5000"), high_water_equity=D("5000"), max_loss_floor=D("4500"), max_drawdown_reference=D("5000"),
            last_verified_balance=D("4628.51"), last_verified_equity=D(equity), broker_snapshot_at=at, phase_started_at=at,
            phase_start_balance=D("5000"), phase_start_equity=D("5000"), trading_days=0, qualifying_days=0,
            reserved_risk=D("0"), open_exposure_risk=D("0"), unknown_exposure_count=0, exposure_complete=True,
            qualification_json={}, updated_at=now), **(account or {})}))
        await conn.execute(insert(tables["strategy_deployments"]).values(**{**dict(
            id=ids.deployment, user_id=ids.user, broker_account_id=ids.account, name="d", instrument="NAS100", timeframe="M5", mode="DEMO",
            status="RUNNING", auto_trade_enabled=True, auto_runner_enabled=True, account_policy_type="FUNDED", created_at=now,
            funded_profile_id=ids.profile, funded_phase_number=1, funded_profile_snapshot=profile, funded_risk_mode="FIXED",
            funded_fixed_risk_pct=D("0.01"), funded_safety_buffer_pct=D("0.05"), funded_configured_max_risk_pct=D("0.02"),
            funded_risk_plan_snapshot=[], funded_initialization_json={"status": "READY"}), **(deployment or {})}))
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    broker = Broker()

    async def ready(_db, **_k):
        return True

    factory = types.ModuleType("app.services.brokers.factory")
    factory.get_broker_code = lambda _b: "TRADELOCKER"
    factory.get_broker_adapter = lambda _b, _db: broker
    monkeypatch.setitem(sys.modules, "app.services.brokers.factory", factory)
    for module in (days, worker):
        monkeypatch.setattr(module, "async_session", sessions)
        monkeypatch.setattr(module, "get_broker_code", factory.get_broker_code)
        monkeypatch.setattr(module, "get_broker_adapter", factory.get_broker_adapter)
    monkeypatch.setattr(service, "account_state_schema_ready", ready)
    monkeypatch.setattr(worker, "account_state_schema_ready", ready)

    async def account_state():
        async with sessions() as db:
            return (await db.execute(select(FundedBrokerAccountState).where(
                FundedBrokerAccountState.broker_account_id == ids.account))).unique().scalar_one()

    async def deployment_row():
        async with sessions() as db:
            return (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == ids.deployment))).unique().scalar_one()

    async def guard(purpose="SYNC"):
        from app.services.live.funded_guard_service import evaluate_funded_guard
        async with sessions() as db:
            row = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == ids.deployment))).unique().scalar_one()
            decision = await evaluate_funded_guard(db, row, purpose=purpose, persist_decision=False, auto_pause_on_breach=True)
            await db.commit()
            return decision

    try:
        yield SimpleNamespace(ids=ids, broker=broker, sessions=sessions, days=days, worker=worker, service=service,
                              account=account_state, deployment=deployment_row, guard=guard, now=now)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def status_view(e):
    async with e.sessions() as db:
        return (await e.service.funded_account_status(db, e.ids.account))["qualification"]


def engine_untouched(row):
    return (row.status, row.auto_runner_enabled, row.auto_trade_enabled) == ("RUNNING", True, True)


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("required", [0, 3, 5, 10])
async def test_required_days_come_from_the_frozen_profile_even_without_history(monkeypatch, required):
    async with env(monkeypatch, phase={"minimum_trading_days": required}) as e:
        q = await status_view(e)
        assert q["status"] == "UNVERIFIED" and q["trading_days"] is None
        assert q["required_days"] == required and q["mode"] == "MIN_PROFIT_DAY"
        assert e.broker.history_calls == []       # a profile rule, never fetched from the broker


@needs_pg
@pytest.mark.asyncio
async def test_history_is_read_once_then_cached_and_updated_by_the_balance_delta(monkeypatch):
    async with env(monkeypatch) as e:
        t = e.now - timedelta(days=3)
        e.broker.rows = [trade("1", t, "30.00"), trade("2", t + timedelta(minutes=1), "5.00"), trade("3", t + timedelta(days=1), "-9.00")]
        e.broker.open = [{"id": "still-open", "openDate": str(int(e.now.timestamp() * 1000))}]
        assert await e.days.refresh_one() == "VERIFIED"
        s = await e.account()
        assert (s.trading_days, s.qualifying_days) == (2, 1)      # the open position is not a day
        assert e.broker.history_calls == [None]
        for _ in range(3):
            assert await e.days.refresh_one() == "IDLE"
        # Unchanged balance polls: no request and still VERIFIED.
        for i in range(3):
            async with e.sessions() as db:
                out = await e.service.record_broker_snapshot_safely(db, broker_account_id=e.ids.account,
                                                                    info=await e.broker.get_account_info(), source="ACCOUNT_SNAPSHOT")
                await db.commit()
                assert out.outcome == "UPDATED"
        assert e.broker.history_calls == [None] and (await status_view(e))["status"] == "VERIFIED"
        # A new close changes the balance: the financial delta read also updates the count.
        e.broker.rows.append(trade("4", datetime.now(UTC) - timedelta(milliseconds=5), "11.49"))
        e.broker.balance = e.broker.equity = "4640.00"
        async with e.sessions() as db:
            out = await e.service.record_broker_snapshot_safely(db, broker_account_id=e.ids.account,
                                                                info=await e.broker.get_account_info(), source="DEPLOYMENT_SYNC")
            await db.commit()
        assert out.outcome == "UPDATED", out.reason
        s = await e.account()
        assert len(e.broker.history_calls) == 2 and s.trading_days == 3 and s.last_verified_balance == D("4640.00")
        assert await e.days.refresh_one() == "IDLE"


@needs_pg
@pytest.mark.asyncio
async def test_unavailable_history_is_unverified_backs_off_and_never_touches_the_engine(monkeypatch):
    async with env(monkeypatch) as e:
        e.broker.error = RuntimeError("HTTP 503")
        before = await e.account()
        assert await e.days.refresh_one() == "UNVERIFIED"
        assert await e.days.refresh_one() == "IDLE" and len(e.broker.history_calls) == 1      # retry is not due
        q = await status_view(e)
        assert q["status"] == "UNVERIFIED" and "temporarily unavailable" in q["issue"] and q["required_days"] == 3
        after = await e.account()
        for field in ("status", "daily_rule_date", "daily_baseline_equity", "last_verified_balance", "last_verified_equity",
                      "broker_snapshot_at", "high_water_balance", "high_water_equity", "max_loss_floor"):
            assert getattr(after, field) == getattr(before, field), field
        for purpose in ("SYNC", "ENTRY", "START"):
            assert (await e.guard(purpose)).allowed_new_entry is True
        assert engine_untouched(await e.deployment())
        # History returns: the next due attempt verifies by itself.
        e.broker.error = None
        assert await e.days.refresh_one(now=datetime.now(UTC) + timedelta(minutes=2)) == "VERIFIED"
        assert (await status_view(e))["trading_days"] == 0


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("account, expected", [
    ({"broker_snapshot_at": datetime.now(UTC) - timedelta(days=1)}, "reconcil"),
    ({"qualification_json": {"broker_sync_pending": "deposit"}}, "delta-history"),
    ({"daily_rule_date": date(2020, 1, 1)}, "daily baseline"),
    ({"status": "DAY_PAUSED"}, "DAY_PAUSED"),
])
async def test_unverified_financial_reference_blocks_entries_but_keeps_the_engine_running(monkeypatch, account, expected):
    async with env(monkeypatch, account=account) as e:
        for purpose in ("SYNC", "ENTRY", "START"):
            decision = await e.guard(purpose)
            assert decision.allowed_new_entry is False and decision.recoverable is True and expected in decision.reason
        assert engine_untouched(await e.deployment())


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("account", [{}, {"daily_rule_date": date(2020, 1, 1)}])
async def test_candle_polling_still_selects_the_deployment_after_failed_syncs(monkeypatch, account):
    """Candles, the incremental runner and signals are driven by RUNNING + Auto Runner only."""
    from app.services.live import live_tradelocker_candle_worker as candles
    async with env(monkeypatch, account=account) as e:
        monkeypatch.setattr(candles, "async_session", e.sessions)
        e.broker.error = RuntimeError("history down")
        await e.days.refresh_one()
        for _ in range(3):
            await e.guard("SYNC")
        assert await candles._deployment_ids() == [e.ids.deployment]


@needs_pg
@pytest.mark.asyncio
async def test_auto_trade_off_is_never_switched_on(monkeypatch):
    async with env(monkeypatch, deployment={"auto_trade_enabled": False}) as e:
        assert (await e.guard()).allowed_new_entry is True
        assert (await e.deployment()).auto_trade_enabled is False


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("equity, baseline, rule", [("4428.51", "4628.51", "DAILY_DD"), ("4499.00", "4600.00", "MAX_DD")])
async def test_genuine_drawdown_breach_still_blocks_and_stops_trading(monkeypatch, equity, baseline, rule):
    async with env(monkeypatch, equity=equity, baseline=baseline) as e:
        decision = await e.guard("ENTRY")
        assert decision.allowed_new_entry is False and decision.guard_status == "FAILED" and decision.recoverable is False
        assert rule in decision.reason
        row = await e.deployment()
        assert row.status == "PAUSED" and row.auto_trade_enabled is False


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["BREACHED", "LOCKED", "PASS_READY", "TARGET_REACHED"])
async def test_finished_or_locked_account_still_stops_the_deployment(monkeypatch, status):
    async with env(monkeypatch, account={"status": status}) as e:
        decision = await e.guard("SYNC")
        assert decision.allowed_new_entry is False and decision.recoverable is False
        assert (await e.deployment()).status == "PAUSED"


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("risk, expected", [
    (dict(funded_risk_mode="FIXED", funded_fixed_risk_pct=D("0.01")), "0.01"),
    (dict(funded_risk_mode="FIXED", funded_fixed_risk_pct=D("0.02")), "0.02"),
    (dict(funded_risk_mode="DYNAMIC", funded_risk_plan_snapshot=[
        {"name": "Recovery", "sort_order": 1, "min_account_return_pct": None, "max_account_return_pct": "0", "risk_percent": "0.0025", "is_active": True},
        {"name": "Normal", "sort_order": 2, "min_account_return_pct": "0", "max_account_return_pct": None, "risk_percent": "0.005", "is_active": True}]), "0.0025"),
])
async def test_fixed_and_dynamic_risk_and_floors_are_unchanged(monkeypatch, risk, expected):
    async with env(monkeypatch, deployment=risk) as e:
        d = await e.guard("ENTRY")
        assert d.allowed_new_entry is True and d.requested_risk_pct == D(expected)
        assert d.effective_risk_amount == D("4628.51") * D(expected)
        assert d.daily_floor == D("4428.51") and d.max_floor == D("4500")


@needs_pg
@pytest.mark.asyncio
async def test_static_daily_floor_needs_no_history_when_the_account_stayed_flat(monkeypatch):
    async with env(monkeypatch, days_behind=1) as e:
        e.broker.error = RuntimeError("history down")
        assert await e.worker.reconcile_daily_before_sync(e.ids.account) == "DAILY_RECONCILED"
        s = await e.account()
        assert s.daily_rule_date == e.service.rule_date_for(datetime.now(UTC), "UTC", "03:30")
        assert s.daily_baseline_equity == D("4628.51") and e.service.daily_floor_of(s) == D("4428.51")
        assert s.qualification_json["history_verified"] is False      # days are re-read separately
        assert (await e.guard("ENTRY")).allowed_new_entry is True


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["start_of_day_equity", "start_of_day_balance", "open_position", "balance_moved", "equity_moved", "old_snapshot"])
async def test_unprovable_daily_baseline_stays_blocked_while_the_engine_runs(monkeypatch, case):
    phase = {"start_of_day_equity": {"daily_drawdown_mode": "START_OF_DAY_EQUITY"},
             "start_of_day_balance": {"daily_drawdown_mode": "START_OF_DAY_BALANCE"}}.get(case)
    account = {"broker_snapshot_at": datetime.now(UTC) - timedelta(minutes=20)} if case == "old_snapshot" else None
    async with env(monkeypatch, days_behind=1, phase=phase, account=account) as e:
        e.broker.error = RuntimeError("history down")
        if case == "open_position":
            e.broker.open = [{"id": "1", "openDate": str(int(datetime.now(UTC).timestamp() * 1000))}]
        if case == "balance_moved":
            e.broker.balance = e.broker.equity = "4700.00"
        if case == "equity_moved":
            e.broker.equity = "4600.00"
        assert await e.worker.reconcile_daily_before_sync(e.ids.account) in {"ERROR", "SYNC_PENDING"}
        decision = await e.guard("ENTRY")
        assert decision.allowed_new_entry is False and decision.recoverable is True
        assert engine_untouched(await e.deployment())


@needs_pg
@pytest.mark.asyncio
async def test_daily_reset_counts_closed_days_from_the_same_history_read(monkeypatch):
    async with env(monkeypatch, days_behind=1) as e:
        old = trade("1", e.now - timedelta(days=4), "40.00")
        e.broker.rows = [old]
        assert await e.days.refresh_one() == "VERIFIED"
        closed = datetime.now(UTC) - timedelta(seconds=2)
        e.broker.rows.append(trade("2", closed, "5.00"))
        e.broker.balance = e.broker.equity = "4633.51"
        assert await e.worker.reconcile_daily_before_sync(e.ids.account) == "DAILY_RECONCILED"
        s = await e.account()
        assert (s.trading_days, s.qualifying_days) == (2, 1) and s.qualification_json["history_verified"] is True
        assert len(e.broker.history_calls) == 2


@needs_pg
@pytest.mark.asyncio
async def test_start_of_day_balance_rule_does_not_need_reset_time_equity(monkeypatch):
    async with env(monkeypatch, phase={"daily_drawdown_mode": "START_OF_DAY_BALANCE"}, account={"daily_baseline_equity": None}) as e:
        d = await e.guard("ENTRY")
        assert d.allowed_new_entry is True and d.daily_floor == D("4628.51") * D("0.96")


@needs_pg
@pytest.mark.asyncio
async def test_later_phase_with_earlier_trades_is_not_guessed(monkeypatch):
    async with env(monkeypatch, account={"phase_number": 2}, deployment={"funded_phase_number": 2},
                   phase={"phase_number": 2}) as e:
        e.broker.rows = [trade("1", e.now - timedelta(days=2))]
        assert await e.days.refresh_one() == "UNVERIFIED"
        assert "phase 2" in (await status_view(e))["issue"]
        assert (await e.guard("ENTRY")).allowed_new_entry is True


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("account, starts", [({}, True), ({"daily_rule_date": date(2020, 1, 1)}, True), ({"status": "LOCKED"}, False)])
async def test_start_runs_the_engine_without_authorizing_entries(monkeypatch, account, starts):
    from fastapi import HTTPException
    from app.api.v1 import live_deployments as api
    from app.db.models import StrategyDeployment
    from app.services.live import funded_account_state_service as service

    async def ok(*_a, **_k):
        return SimpleNamespace(allowed=True, reason=None)

    async def load(db, deployment_id, _user):
        return await db.get(StrategyDeployment, deployment_id)

    for name in ("require_active_paid_subscription_for_funded_live_trading", "check_platform_mode_allowed",
                 "get_deployable_strategy_or_400", "sync_deployment_broker_state"):
        monkeypatch.setattr(api, name, ok)
    monkeypatch.setattr(service, "ensure_account_state_for_deployment", ok)
    monkeypatch.setattr(api, "get_deployment_or_404", load)
    monkeypatch.setattr(api, "user_id_from", lambda _u: "u")
    monkeypatch.setattr(api, "dump_one", lambda _schema, row: {"status": row.status})
    async with env(monkeypatch, account=account, deployment={"status": "PAUSED", "auto_trade_enabled": False}) as e:
        async with e.sessions() as db:
            if starts:
                await api.start_deployment(e.ids.deployment, db=db, current_user={})
            else:
                with pytest.raises(HTTPException):
                    await api.start_deployment(e.ids.deployment, db=db, current_user={})
        row = await e.deployment()
        assert row.status == ("RUNNING" if starts else "PAUSED") and row.auto_trade_enabled is False
        assert (await e.guard("ENTRY")).allowed_new_entry is (account == {})
