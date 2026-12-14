"""Regression tests: shared-account execution lock, TradeLocker candle
reliability, Telegram exactly-once across workers, Run Once timeout policy and
MT5/trading-day boundaries.

PostgreSQL-backed tests run only with LIVE_TEST_DATABASE_URL pointing at a
DISPOSABLE database (they create a throwaway table there).
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

PG_URL = os.getenv("LIVE_TEST_DATABASE_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="LIVE_TEST_DATABASE_URL (disposable PostgreSQL) not set")


def utc(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# 1. Shared broker-account execution serialization (real PostgreSQL locks)
# --------------------------------------------------------------------------
def _overlap_probe():
    state = {"active": {}, "max": {}, "order": []}

    async def inner(db, deployment, signal):
        account = str(deployment.broker_account_id)
        state["active"][account] = state["active"].get(account, 0) + 1
        state["max"][account] = max(state["max"].get(account, 0), state["active"][account])
        state["order"].append(("start", account))
        await asyncio.sleep(0.3)  # account risk checks + reservation + broker submit
        state["order"].append(("end", account))
        state["active"][account] -= 1
        signal.status = "EXECUTED"
        return SimpleNamespace(id=uuid4(), status="PLACED")

    return state, inner


@needs_pg
@pytest.mark.asyncio
async def test_primary_and_copy_on_same_account_never_pass_checks_concurrently(monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from app.services.brokers.request_context import OrderRequestContext, order_request_context
    from app.services.live import execution_engine as engine_mod

    state, inner = _overlap_probe()
    monkeypatch.setattr(engine_mod, "_execute_signal_for_account_inner", inner)
    monkeypatch.setattr(engine_mod, "_log", AsyncMock())
    monkeypatch.setattr(engine_mod.settings, "live_account_execution_lock_wait_seconds", 5.0)
    shared, other = uuid4(), uuid4()
    engine = create_async_engine(PG_URL)
    try:
        async def primary(dep_account):
            async with AsyncSession(bind=engine) as db:
                deployment = SimpleNamespace(id=uuid4(), broker_account_id=dep_account, mode="DEMO", timeframe="M5")
                signal = SimpleNamespace(id=uuid4(), signal_type="BUY", source="MANUAL", status="RECEIVED",
                                         rejection_reason=None)
                return await engine_mod._execute_signal_for_account(db, deployment, signal), signal

        async def copy(dep_account):
            # Copy path: context is set by the copy dispatcher before the call.
            async with AsyncSession(bind=engine) as db:
                target = SimpleNamespace(id=uuid4(), broker_account_id=dep_account, mode="DEMO", timeframe="M5",
                                         _copy_execution_target=True)
                signal = SimpleNamespace(id=uuid4(), signal_type="SELL", status="RECEIVED", rejection_reason=None)
                token = order_request_context.set(OrderRequestContext(time.time() + 30, str(signal.id),
                                                                      str(dep_account), time.time()))
                try:
                    return await engine_mod._execute_signal_for_account(db, target, signal), signal
                finally:
                    order_request_context.reset(token)

        results = await asyncio.gather(primary(shared), copy(shared), primary(shared), primary(other))
    finally:
        await engine.dispose()
    assert all(order is not None and sig.status == "EXECUTED" for order, sig in results)
    assert state["max"][str(shared)] == 1          # serialized on the shared account
    assert state["max"][str(other)] == 1
    # The other account was NOT serialized behind the shared one: it started
    # before the second shared-account execution could start.
    order = state["order"]
    shared_starts = [i for i, (kind, acc) in enumerate(order) if kind == "start" and acc == str(shared)]
    other_start = order.index(("start", str(other)))
    assert other_start < shared_starts[1]


@needs_pg
@pytest.mark.asyncio
async def test_busy_account_blocks_new_entry_before_reservation_but_not_exit(monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from app.services.live import execution_engine as engine_mod
    from app.services.live.deployment_lock import account_execution_lock

    calls = []

    async def inner(db, deployment, signal):
        calls.append(signal.signal_type)
        return SimpleNamespace(id=uuid4(), status="PLACED")

    monkeypatch.setattr(engine_mod, "_execute_signal_for_account_inner", inner)
    log = AsyncMock()
    monkeypatch.setattr(engine_mod, "_log", log)
    monkeypatch.setattr(engine_mod.settings, "live_account_execution_lock_wait_seconds", 0.3)
    account = uuid4()
    engine = create_async_engine(PG_URL)
    try:
        async with AsyncSession(bind=engine) as holder_db, AsyncSession(bind=engine) as db:
            async with account_execution_lock(holder_db, account, wait_seconds=0) as held:
                assert held
                deployment = SimpleNamespace(id=uuid4(), broker_account_id=account, mode="LIVE")
                entry = SimpleNamespace(id=uuid4(), signal_type="BUY", source="MANUAL", status="RECEIVED",
                                        rejection_reason=None)
                assert await engine_mod._execute_signal_for_account(db, deployment, entry) is None
                assert entry.status == "REJECTED" and "broker account" in entry.rejection_reason
                exit_signal = SimpleNamespace(id=uuid4(), signal_type="EXIT", source="MANUAL",
                                              status="RECEIVED", rejection_reason=None)
                assert await engine_mod._execute_signal_for_account(db, deployment, exit_signal) is not None
            # Released: the next entry acquires immediately.
            again = SimpleNamespace(id=uuid4(), signal_type="BUY", source="MANUAL", status="RECEIVED",
                                    rejection_reason=None)
            assert await engine_mod._execute_signal_for_account(db, deployment, again) is not None
    finally:
        await engine.dispose()
    assert calls == ["EXIT", "BUY"]  # the blocked entry never reached reservation/submission
    assert log.await_args_list[0].args[2] == "ACCOUNT_EXECUTION_LOCK_BUSY"


def test_paper_and_unbound_deployments_skip_account_lock(monkeypatch):
    from app.services.live import execution_engine as engine_mod

    inner = AsyncMock(return_value="ok")
    monkeypatch.setattr(engine_mod, "_execute_signal_for_account_inner", inner)

    def boom(*a, **k):
        raise AssertionError("lock must not be taken")

    import app.services.live.deployment_lock as lock_mod
    monkeypatch.setattr(lock_mod, "account_execution_lock", boom)
    sig = SimpleNamespace(id=uuid4(), signal_type="BUY", source="MANUAL")
    assert asyncio.run(engine_mod._execute_with_account_lock(
        None, SimpleNamespace(broker_account_id=None, mode="DEMO"), sig)) == "ok"
    assert asyncio.run(engine_mod._execute_with_account_lock(
        None, SimpleNamespace(broker_account_id=uuid4(), mode="PAPER"), sig)) == "ok"


# --------------------------------------------------------------------------
# 2. TradeLocker candle reliability
# --------------------------------------------------------------------------
class _ClockAdapter:
    def __init__(self):
        self.calls = 0

    async def get_rates(self, symbol, timeframe, count):
        self.calls += 1
        await asyncio.sleep(0.01)
        return [{"candle_time": "2026-12-03T10:00:00+00:00", "open": 1, "high": 2, "low": 0.5, "close": 1.5}]


def test_pre_close_response_is_never_reused_after_close(monkeypatch):
    from app.services.live import broker_candle_service as svc

    svc.reset_shared_rates_cache()
    adapter = _ClockAdapter()
    clock = {"now": utc("2026-12-03T10:04:59")}

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(svc, "datetime", FakeDateTime)
    monkeypatch.setattr(svc.settings, "live_tradelocker_rates_reuse_seconds", 10.0)

    async def fetch():
        return await svc.fetch_rates_shared(adapter, source="TRADELOCKER", broker_account_id="a",
                                            symbol="XAUUSD", timeframe="M5", count=12)

    _, shared, requested_at = asyncio.run(fetch())
    assert not shared and requested_at == utc("2026-12-03T10:04:59")
    clock["now"] = utc("2026-12-03T10:05:03")  # 10:00 candle closed (+2s grace) since then
    _, shared, requested_at = asyncio.run(fetch())
    assert not shared and adapter.calls == 2 and requested_at == utc("2026-12-03T10:05:03")
    clock["now"] = utc("2026-12-03T10:05:04")  # same closed bucket -> safe to reuse
    _, shared, requested_at = asyncio.run(fetch())
    assert shared and adapter.calls == 2 and requested_at == utc("2026-12-03T10:05:03")


def test_forming_bar_at_request_time_is_not_closed():
    from app.services.live.broker_candle_service import _is_candle_closed

    requested_at = utc("2026-12-03T10:05:01")  # before 10:00 bar's close + 2s
    assert _is_candle_closed(utc("2026-12-03T10:00"), "M5", now=requested_at, grace_seconds=2) is False
    assert _is_candle_closed(utc("2026-12-03T09:55"), "M5", now=requested_at, grace_seconds=2) is True


def test_gap_backfill_pages_beyond_120_bars_and_stays_bounded(monkeypatch):
    from app.services.live import live_tradelocker_candle_worker as worker

    monkeypatch.setattr(worker.settings, "live_tradelocker_gap_backfill_max_bars", 6000)
    previous = utc("2026-12-01T00:00")
    assert worker.gap_backfill_bars(previous=previous, first_pending=previous + timedelta(minutes=5 * 500),
                                    timeframe_seconds=300) == 500 + worker.GAP_BACKFILL_MARGIN_BARS
    assert worker.gap_backfill_bars(previous=previous, first_pending=previous + timedelta(days=30),
                                    timeframe_seconds=300) is None  # > bound: fail-closed, no cursor change


def test_gap_repair_refetches_whole_hole_with_pagination_and_never_moves_cursor(monkeypatch):
    from app.services.live import live_tradelocker_candle_worker as worker

    previous = utc("2026-12-01T00:00")
    first_pending = previous + timedelta(minutes=5 * 300)  # 299 missing bars (> old 120 cap)
    newest = first_pending + timedelta(minutes=10)
    deployment = SimpleNamespace(id=uuid4(), last_processed_candle_time=previous, timeframe="M5",
                                 broker_account_id=uuid4(), broker_symbol="NAS100", instrument="NAS100")
    results = iter([deployment, newest, first_pending, 1])

    class DB:
        async def execute(self, *_a, **_k):
            value = next(results)
            return SimpleNamespace(scalar_one_or_none=lambda: value, scalar_one=lambda: value)

        async def rollback(self):
            pass

    class Session:
        async def __aenter__(self):
            return DB()

        async def __aexit__(self, *a):
            return False

    refresh = AsyncMock(return_value={"upserted_count": 299})
    monkeypatch.setattr(worker, "async_session", lambda: Session())
    monkeypatch.setattr(worker, "refresh_deployment_candles", refresh)
    monkeypatch.setattr(worker, "_broker_calendar", AsyncMock(return_value=None))
    result = asyncio.run(worker._repair_pending_gap(deployment.id))
    assert result["status"] == "recovered"
    kwargs = refresh.await_args.kwargs
    assert kwargs["before"] == first_pending and kwargs["count"] >= 299
    assert deployment.last_processed_candle_time == previous  # collector never advances the cursor


def test_three_total_checks_then_boundary_backoff():
    from app.services.live.candle_poll_schedule import next_poll_delay

    now = utc("2026-12-03T10:05:03")
    delays = [next_poll_delay(now, "M5", empty_streak=k, fast_retries=2, fast_retry_seconds=8,
                              grace_seconds=2, idle_grace_seconds=10) for k in (1, 2, 3)]
    assert delays[0] == 8 and delays[1] == 8      # initial check + 2 fast empty retries
    assert delays[2] > 200                        # third empty result: next close (+idle grace)


def test_closed_session_sleep_is_revalidated_and_backfill_enabled():
    from app.services.live import live_tradelocker_candle_worker as worker

    # A verified closure is re-probed every 15 min (calendar re-read hourly),
    # never slept through blindly for six hours.
    assert worker.session_max_sleep_seconds() == 900
    assert worker.session_calendar_ttl_seconds() == 3600
    assert worker.settings.live_tradelocker_gap_backfill_enabled is True
    assert worker.settings.live_tradelocker_fast_empty_retries == 2


# --------------------------------------------------------------------------
# 3. Telegram: one message per signal across concurrent alert workers
# --------------------------------------------------------------------------
@needs_pg
@pytest.mark.asyncio
async def test_concurrent_alert_workers_claim_a_signal_exactly_once():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from app.services.alerts import live_trade_notifications as notes

    engine = create_async_engine(PG_URL)
    signal_id = uuid4()
    events = [SimpleNamespace(id=uuid4(), signal_id=signal_id, kind="SUMMARY") for _ in range(3)]
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS live_trade_notification_events"))
            await conn.execute(text("CREATE TABLE live_trade_notification_events "
                                    "(id uuid PRIMARY KEY, signal_id uuid, status text)"))
            for ev in events:
                await conn.execute(text("INSERT INTO live_trade_notification_events VALUES (:i, :s, 'PENDING')"),
                                   {"i": ev.id, "s": signal_id})

        async def worker(event):
            async with AsyncSession(bind=engine) as db:
                if await notes._already_notified(db, event):
                    await db.execute(text("UPDATE live_trade_notification_events SET status='SUPPRESSED' "
                                          "WHERE id=:i"), {"i": event.id})
                    await db.commit()
                    return "SUPPRESSED"
                await asyncio.sleep(0.2)  # widen the race window before the claim commits
                await db.execute(text("UPDATE live_trade_notification_events SET status='SENDING' WHERE id=:i"),
                                 {"i": event.id})
                await db.commit()
                return "SENDING"

        outcomes = await asyncio.gather(*(worker(ev) for ev in events))
        legacy_update = SimpleNamespace(id=uuid4(), signal_id=signal_id, kind="UPDATE")
        async with AsyncSession(bind=engine) as db:
            assert await notes._already_notified(db, legacy_update) is True
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS live_trade_notification_events"))
        await engine.dispose()
    assert sorted(outcomes) == ["SENDING", "SUPPRESSED", "SUPPRESSED"]


def test_notification_uses_fresh_persisted_snapshot_without_broker_rest(monkeypatch):
    from app.services.alerts import live_trade_notifications as notes
    from app.services.brokers import factory

    def no_rest(*a, **k):
        raise AssertionError("broker REST request made for a fresh snapshot")

    monkeypatch.setattr(factory, "get_broker_adapter", no_rest)
    now = datetime.now(timezone.utc)
    broker_id = uuid4()
    broker = SimpleNamespace(id=broker_id, status="CONNECTED", broker_code="TRADELOCKER", broker_name="TRADELOCKER",
                             metadata_json={"account_snapshot": {
                                 "balance": "4811.52", "account_equity": "4806.62", "currency": "USD",
                                 "source": "TRADELOCKER_ACCOUNT_STATE", "snapshot_at": now.isoformat()}})

    class DB:
        async def execute(self, *_a, **_k):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [broker]))

    payload = {"user_id": str(uuid4()), "accounts": [{"broker_account_id": str(broker_id), "status": "FILLED"}]}
    snaps = asyncio.run(notes._balances(DB(), payload))
    assert snaps[str(broker_id)]["equity"] == "4806.62" and snaps[str(broker_id)]["balance"] == "4811.52"
    stale = dict(broker.metadata_json["account_snapshot"], snapshot_at=(now - timedelta(hours=1)).isoformat())
    assert notes._fresh_persisted_snapshot(SimpleNamespace(metadata_json={"account_snapshot": stale})) is None


# --------------------------------------------------------------------------
# 4. Run Once: own queue, never hard-killed mid-order
# --------------------------------------------------------------------------
def test_run_once_has_own_queue_and_no_hard_time_limit():
    from app import tasks
    from app.services.live import dry_test_jobs

    task = tasks.run_live_auto_runner_once_task
    assert dry_test_jobs.QUEUES["runonce"] == "live_runonce"
    assert dry_test_jobs.QUEUES["compatibility"] == "live_dry_test"
    assert not task.time_limit and not task.soft_time_limit
    assert task.acks_late is False  # at-most-once: a crash never silently re-runs it


def test_run_once_watchdog_reports_overdue_without_interrupting(monkeypatch):
    from app import tasks

    monkeypatch.setattr(tasks, "RUN_ONCE_OVERDUE_SECONDS", 0.05)
    states = []
    fake = SimpleNamespace(request=SimpleNamespace(id="job-1"),
                           update_state=lambda **kw: states.append(kw))
    done = threading.Event()
    thread = tasks._run_once_overdue_watchdog(fake, "dep-1", done)
    time.sleep(0.3)                      # the "order" is still in flight
    assert states and states[0]["meta"]["overdue"] is True
    assert thread.is_alive() is False    # watchdog only observes; nothing was cancelled
    done.set()

    finished = threading.Event()
    finished.set()
    states.clear()
    tasks._run_once_overdue_watchdog(fake, "dep-2", finished).join(1)
    assert states == []


# --------------------------------------------------------------------------
# 5. MT5 freshness and trading-day boundaries
# --------------------------------------------------------------------------
def test_trading_day_labels_utc_fallback_when_broker_timezone_unknown(monkeypatch):
    from app.services.live import pnl_service

    now = utc("2026-12-03T23:30")
    start, label = pnl_service.trading_day_start(SimpleNamespace(metadata_json={}), now)
    assert start == utc("2026-12-03T00:00") and label == "UTC:UTC_FALLBACK_BROKER_TIMEZONE_UNKNOWN"
    start, label = pnl_service.trading_day_start(
        SimpleNamespace(metadata_json={"trading_day_timezone": "America/New_York"}), now)
    assert start == utc("2026-12-03T05:00") and label == "America/New_York:ACCOUNT_SETTING"
    start, label = pnl_service.trading_day_start(SimpleNamespace(metadata_json={"trading_day_timezone": "Bad/Zone"}), now)
    assert label == "UTC:INVALID_TIMEZONE_FALLBACK_UTC"


def test_mt5_funded_freshness_guard_is_not_weakened():
    from app.services.live.funded_guard_service import broker_funded_state

    now = datetime.now(timezone.utc)
    stale = SimpleNamespace(metadata_json={"last_test": {"balance": "1000", "equity": "990",
                                                         "synced_at": (now - timedelta(minutes=30)).isoformat()}},
                            last_connected_at=now)
    fresh = SimpleNamespace(metadata_json={"last_test": {"balance": "1000", "equity": "990",
                                                         "synced_at": now.isoformat()}},
                            last_connected_at=None)
    assert broker_funded_state(stale, max_age_seconds=120)["fresh"] is False
    assert broker_funded_state(fresh, max_age_seconds=120)["fresh"] is True


def test_mt5_account_info_reports_heartbeat_time_as_snapshot():
    from app.services.brokers import mt5_agent

    beat = datetime.now(timezone.utc) - timedelta(seconds=40)
    agent = SimpleNamespace(last_heartbeat_at=beat)
    assert mt5_agent._heartbeat_iso(agent) == beat.isoformat()
    assert mt5_agent._heartbeat_iso(None) is None


def test_funded_guard_reads_trade_locker_account_snapshot_pair_and_time():
    from app.services.live.funded_guard_service import broker_funded_state

    now = datetime.now(timezone.utc)
    broker = SimpleNamespace(
        metadata_json={"account_snapshot": {
            "balance": "4628.51",
            "account_equity": "4628.51",
            "currency": "USD",
            "snapshot_at": now.isoformat(),
            "source": "TRADELOCKER_ACCOUNT_STATE",
            "account_equity_source": "TRADELOCKER_PROJECTED_BALANCE",
        }},
        # Connectivity is deliberately recent but is not part of financial freshness.
        last_connected_at=now,
    )
    state = broker_funded_state(broker, max_age_seconds=120)
    assert state["fresh"] is True
    from decimal import Decimal
    assert state["balance"] == Decimal("4628.51")
    assert state["equity"] == Decimal("4628.51")
    assert state["source"] == "TRADELOCKER_ACCOUNT_STATE"


def test_funded_guard_does_not_treat_connection_timestamp_as_financial_freshness():
    from app.services.live.funded_guard_service import broker_funded_state

    broker = SimpleNamespace(metadata_json={}, last_connected_at=datetime.now(timezone.utc))
    state = broker_funded_state(broker, max_age_seconds=120)
    assert state["fresh"] is False
    assert state["balance"] is None and state["equity"] is None


def test_funded_guard_rejects_incomplete_or_spliced_financial_sources():
    from app.services.live.funded_guard_service import broker_funded_state

    now = datetime.now(timezone.utc)
    broker = SimpleNamespace(metadata_json={
        "account_snapshot": {"balance": "4628.51", "currency": "USD", "snapshot_at": now.isoformat()},
        "last_test": {"equity": "4628.51", "currency": "USD", "synced_at": now.isoformat()},
    }, last_connected_at=now)
    state = broker_funded_state(broker, max_age_seconds=120)
    assert state["fresh"] is False
    assert state["balance"] is None and state["equity"] is None
