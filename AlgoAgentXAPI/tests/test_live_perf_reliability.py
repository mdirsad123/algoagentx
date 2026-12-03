"""Offline regression tests for live-trading performance/reliability fixes.

No broker, database or Telegram network calls. No candles are fabricated and
no orders are placed: broker/DB boundaries are replaced with in-memory fakes.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- retries ---

def test_fetch_error_retry_is_bounded_then_defers_to_next_boundary():
    from app.services.live import live_tradelocker_candle_worker as worker

    state = worker.PollState()
    dep = uuid4()
    state.timeframe[dep] = "M5"
    now = utc("2026-12-03T10:05:03")  # just after the 10:00 M5 candle closed
    delays = [worker.error_retry_delay(state, dep, now, max_attempts=3, idle_grace_seconds=10) for _ in range(4)]
    assert [d[1] for d in delays] == [1, 2, 3, 4]
    assert delays[0][2] is False and delays[1][2] is False
    assert delays[0][0] == pytest.approx(5.0) and delays[1][0] == pytest.approx(10.0)
    # Exhausted: no further fast retries in this bucket, next poll at next close + grace.
    assert delays[2][2] is True
    assert delays[2][0] == pytest.approx((utc("2026-12-03T10:10:10") - now).total_seconds())


def test_fetch_error_retry_budget_renews_for_a_new_candle_bucket():
    from app.services.live import live_tradelocker_candle_worker as worker

    state = worker.PollState()
    dep = uuid4()
    for _ in range(3):
        worker.error_retry_delay(state, dep, utc("2026-12-03T10:05:03"), max_attempts=3, idle_grace_seconds=10)
    _, attempts, exhausted = worker.error_retry_delay(state, dep, utc("2026-12-03T10:10:03"),
                                                      max_attempts=3, idle_grace_seconds=10)
    assert attempts == 1 and exhausted is False


# --------------------------------------------------------- session closure ---

def weekday_calendar():
    weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday")
    return {
        "timeZone": "UTC", "blockTrading": False,
        "session_regular": {day: [{"start": "00:00", "end": "22:00"}, {"start": "23:00", "end": "24:00"}]
                            for day in weekdays},
        "holidays": [],
    }


def test_verified_closed_slot_resumes_at_first_real_candle_close():
    from app.services.live.broker_session_gap import verified_closed_resume_at

    # Monday 2026-11-16 22:00-23:00 UTC is a broker-declared daily break.
    resume = verified_closed_resume_at(calendar=weekday_calendar(), expected_open=utc("2026-11-16T22:00:00"),
                                       now=utc("2026-11-16T22:05:30"), timeframe_seconds=300,
                                       poll_grace_seconds=10)
    # First OPEN minute is 23:00 -> first real candle 23:00 closes 23:05 (+10s grace).
    assert resume == utc("2026-11-16T23:05:10")


def test_weekend_closure_sleeps_until_monday_open():
    from app.services.live.broker_session_gap import verified_closed_resume_at

    # Saturday 2026-11-21: no sessions until Monday 00:00 UTC.
    resume = verified_closed_resume_at(calendar=weekday_calendar(), expected_open=utc("2026-11-21T10:00:00"),
                                       now=utc("2026-11-21T10:05:20"), timeframe_seconds=300)
    assert resume == utc("2026-11-23T00:05:10")


def test_open_or_unknown_session_never_extends_polling_gap():
    from app.services.live.broker_session_gap import verified_closed_resume_at

    assert verified_closed_resume_at(calendar=weekday_calendar(), expected_open=utc("2026-11-16T21:55:00"),
                                     now=utc("2026-11-16T22:00:30"), timeframe_seconds=300) is None
    unknown = {**weekday_calendar(), "timeZone": "Not/AZone"}
    assert verified_closed_resume_at(calendar=unknown, expected_open=utc("2026-11-16T22:00:00"),
                                     now=utc("2026-11-16T22:05:30"), timeframe_seconds=300) is None
    blocked = {**weekday_calendar(), "blockTrading": True}
    assert verified_closed_resume_at(calendar=blocked, expected_open=utc("2026-11-16T22:00:00"),
                                     now=utc("2026-11-16T22:05:30"), timeframe_seconds=300) is None


def test_collector_stays_owner_only_during_verified_closure():
    from app.services.live.candle_worker_health import collector_owns_broker_ingestion, collector_status

    now = utc("2026-11-21T12:00:00")
    stats = {"deployments": 1, "last_poll_completed_at": (now - timedelta(hours=2)).isoformat(),
             "started_at": (now - timedelta(days=1)).isoformat()}
    assert collector_status(stats, now) == "DEGRADED"
    stats["all_sessions_closed_until"] = utc("2026-11-23T00:05:10").isoformat()
    assert collector_status(stats, now) == "HEALTHY"
    heartbeat = {"status": "HEALTHY", "heartbeat_at": now.isoformat(), **stats}
    assert collector_owns_broker_ingestion(heartbeat, now) is True
    heartbeat["all_sessions_closed_until"] = (now - timedelta(minutes=1)).isoformat()
    assert collector_owns_broker_ingestion(heartbeat, now) is False


# ------------------------------------------------------ request concurrency ---

class CountingAdapter:
    def __init__(self, delay=0.05, fail=False):
        self.calls = 0
        self.delay = delay
        self.fail = fail

    async def get_rates(self, symbol, timeframe, count):
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("HTTP 503")
        return [{"candle_time": "2026-12-03T10:00:00+00:00", "open": 1, "high": 2, "low": 0.5, "close": 1.5}]


def test_identical_concurrent_tradelocker_requests_hit_broker_once():
    from app.services.live import broker_candle_service as svc

    svc.reset_shared_rates_cache()
    adapter = CountingAdapter()

    async def scenario():
        return await asyncio.gather(*[
            svc.fetch_rates_shared(adapter, source="TRADELOCKER", broker_account_id="acc-1",
                                   symbol="XAUUSD", timeframe="M5", count=12)
            for _ in range(5)
        ])

    results = run(scenario())
    assert adapter.calls == 1
    assert [shared for _, shared, _ in results].count(False) == 1
    assert all(rates == results[0][0] for rates, _, _ in results)


def test_different_accounts_and_non_tradelocker_are_not_shared():
    from app.services.live import broker_candle_service as svc

    svc.reset_shared_rates_cache()
    adapter = CountingAdapter()

    async def scenario():
        await asyncio.gather(
            svc.fetch_rates_shared(adapter, source="TRADELOCKER", broker_account_id="a", symbol="XAUUSD", timeframe="M5", count=12),
            svc.fetch_rates_shared(adapter, source="TRADELOCKER", broker_account_id="b", symbol="XAUUSD", timeframe="M5", count=12),
            svc.fetch_rates_shared(adapter, source="MT5", broker_account_id="a", symbol="XAUUSD", timeframe="M5", count=12),
            svc.fetch_rates_shared(adapter, source="MT5", broker_account_id="a", symbol="XAUUSD", timeframe="M5", count=12),
        )

    run(scenario())
    assert adapter.calls == 4


def test_shared_request_failure_propagates_and_is_not_cached():
    from app.services.live import broker_candle_service as svc

    svc.reset_shared_rates_cache()
    adapter = CountingAdapter(fail=True)

    async def scenario():
        return await asyncio.gather(*[
            svc.fetch_rates_shared(adapter, source="TRADELOCKER", broker_account_id="a", symbol="X", timeframe="M5", count=12)
            for _ in range(3)
        ], return_exceptions=True)

    results = run(scenario())
    assert all(isinstance(item, RuntimeError) for item in results)
    assert adapter.calls == 1
    adapter.fail = False
    run(svc.fetch_rates_shared(adapter, source="TRADELOCKER", broker_account_id="a", symbol="X", timeframe="M5", count=12))
    assert adapter.calls == 2  # failure never served from cache


def test_slow_deployment_poll_does_not_delay_other_deployments(monkeypatch):
    from app.services.live import live_tradelocker_candle_worker as worker

    slow, fast = uuid4(), uuid4()
    active: dict = {}
    max_parallel_same: dict = {}
    events: list = []

    async def fake_ids():
        return [slow, fast]

    async def fake_poll(deployment_id, now):
        active[deployment_id] = active.get(deployment_id, 0) + 1
        max_parallel_same[deployment_id] = max(max_parallel_same.get(deployment_id, 0), active[deployment_id])
        events.append(("start", deployment_id, time.monotonic()))
        await asyncio.sleep(1.0 if deployment_id == slow else 0.01)
        events.append(("end", deployment_id, time.monotonic()))
        active[deployment_id] -= 1
        return {"skip": "already_stored", "open": "2026-12-03T10:00:00+00:00", "timeframe": "M5"}

    monkeypatch.setattr(worker, "_deployment_ids", fake_ids)
    monkeypatch.setattr(worker, "_poll_one", fake_poll)
    monkeypatch.setattr(worker, "next_poll_delay", lambda *a, **k: 0.05)
    monkeypatch.setattr(worker.settings, "live_tradelocker_gap_backfill_enabled", False, raising=False)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(worker._run(stop, {}))
        await asyncio.sleep(0.6)
        stop.set()
        await asyncio.wait_for(task, 3)

    run(scenario())
    fast_ends = [t for kind, d, t in events if kind == "end" and d == fast]
    slow_start = next(t for kind, d, t in events if kind == "start" and d == slow)
    assert len(fast_ends) >= 3, "fast deployment kept polling while slow poll was in flight"
    assert fast_ends[0] - slow_start < 0.3
    assert max_parallel_same[slow] == 1 and max_parallel_same[fast] == 1


def test_runner_dispatch_isolates_slow_deployment(monkeypatch):
    from app.services.live import auto_runner_service as runner

    slow, fast = uuid4(), uuid4()
    finished: list = []

    class DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_run(session, deployment_id, claimed=False, force=False):
        await asyncio.sleep(0.5 if deployment_id == slow else 0.01)
        finished.append(deployment_id)
        return {"ran": True}

    monkeypatch.setattr(runner, "run_deployment_if_due", fake_run)
    monkeypatch.setattr(runner, "async_session", DummySession)

    async def scenario():
        launched = runner._launch_isolated_dispatch([slow, fast], 4)
        assert launched == 2
        await asyncio.sleep(0.1)
        assert finished == [fast]
        # Next scan: slow deployment still in flight -> not relaunched (chronological).
        assert runner._launch_isolated_dispatch([slow, fast], 4) == 1
        await asyncio.sleep(0.6)
        await runner.cancel_inflight_dispatch()

    run(scenario())
    assert finished.count(slow) == 1


def test_generate_offload_keeps_event_loop_responsive(monkeypatch):
    from app.services.live import strategy_runner

    monkeypatch.setattr(strategy_runner.settings, "live_strategy_generate_offload_enabled", True, raising=False)
    threads = []

    def cpu_generate(instance):
        threads.append(threading.current_thread().name)
        end = time.monotonic() + 0.4
        while time.monotonic() < end:
            pass
        return instance

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02)
                ticks += 1

        tick_task = asyncio.create_task(ticker())
        result = await strategy_runner.run_generate_off_loop(cpu_generate, "frame")
        tick_task.cancel()
        return result, ticks

    result, ticks = run(scenario())
    assert result == "frame"
    assert threads and threads[0].startswith("strategy-generate")
    assert ticks >= 5


# ----------------------------------------------------- financial snapshots ---

VERIFIED_STATE = {  # values observed in a stored TradeLocker /state response
    "balance": "4811.52", "projectedBalance": "4806.62", "openNetPnL": "-5.25", "openGrossPnL": "-4.9",
    "todayNet": "-0.35", "todayGross": "0.0", "todayFees": "0.35", "positionsCount": "1",
    "availableFunds": "3528.0805", "todayTradesCount": "1",
}


def test_tradelocker_snapshot_maps_verified_fields_without_double_counting_fees():
    from app.services.brokers.tradelocker import TradeLockerAdapter

    snap = TradeLockerAdapter.financial_snapshot(VERIFIED_STATE)
    assert snap["account_equity"] == Decimal("4806.62")
    assert Decimal(VERIFIED_STATE["balance"]) + snap["open_gross_pnl"] == snap["account_equity"]
    # todayNet already includes the 0.35 fee; open gross excludes it -> counted once.
    assert snap["today_pnl"] == Decimal("-5.25")
    assert snap["today_fees"] == Decimal("0.35")
    assert snap["pnl_day_boundary"] == "BROKER_TRADING_DAY"


def test_risk_equity_input_is_unchanged_for_tradelocker():
    from app.services.brokers.tradelocker import TradeLockerAdapter

    # No 'equity' column exists in TradeLocker accountDetailsConfig -> still None,
    # so capital_service keeps sizing from balance exactly as before.
    assert TradeLockerAdapter._account_value(VERIFIED_STATE, "equity", "accountEquity") is None


def test_account_snapshot_is_timestamped_and_staleness_labelled():
    from app.services.live.account_snapshot_service import build_account_snapshot, snapshot_freshness

    now = utc("2026-12-03T12:00:00")
    info = {"connected": True, "balance": Decimal("4811.52"), "account_equity": Decimal("4806.62"),
            "account_equity_source": "TRADELOCKER_PROJECTED_BALANCE", "today_pnl": Decimal("-5.25"),
            "currency": "USD", "snapshot_at": now.isoformat()}
    snap = build_account_snapshot(info, provider="TRADELOCKER", now=now)
    assert snap["account_equity"] == "4806.62" and snap["source"] == "TRADELOCKER_ACCOUNT_STATE"
    assert snap["snapshot_at"] == now.isoformat()
    assert build_account_snapshot({"connected": False}, provider="TRADELOCKER") is None
    assert snapshot_freshness(snap, now + timedelta(seconds=30), 300)["snapshot_stale"] is False
    assert snapshot_freshness(snap, now + timedelta(seconds=301), 300)["snapshot_stale"] is True
    assert snapshot_freshness({}, now)["snapshot_stale"] is True


def test_financial_view_prefers_fresh_snapshot_and_never_uses_balance_as_equity():
    from app.api.v1.live_deployments import _account_financial_view

    now = datetime.now(timezone.utc)
    row = SimpleNamespace(broker_provider=None, broker_code="TRADELOCKER", broker_name="TRADELOCKER")
    last_test = {"balance": "4700", "equity": None, "synced_at": (now - timedelta(minutes=30)).isoformat()}
    meta = {"account_snapshot": {"balance": "4811.52", "account_equity": "4806.62", "today_pnl": "-5.25",
                                 "snapshot_at": now.isoformat(), "source": "TRADELOCKER_ACCOUNT_STATE",
                                 "account_equity_source": "TRADELOCKER_PROJECTED_BALANCE"}}
    view = _account_financial_view(row, meta, last_test)
    assert view["equity"] == Decimal("4806.62") and view["balance"] == Decimal("4811.52")
    assert view["equity_source"] == "BROKER_EQUITY" and view["snapshot_stale"] is False

    without_equity = _account_financial_view(row, {}, last_test)
    assert without_equity["equity"] is None and without_equity["equity_source"] is None
    assert without_equity["snapshot_stale"] is True


def test_mt5_view_uses_heartbeat_time_not_read_time():
    from app.api.v1.live_deployments import _account_financial_view

    beat = datetime.now(timezone.utc) - timedelta(minutes=20)
    row = SimpleNamespace(broker_provider=None, broker_code="MT5", broker_name="MT5")
    meta = {"mt5_agent": {"balance": "1000", "equity": "990", "last_heartbeat_at": beat.isoformat()}}
    view = _account_financial_view(row, meta, {})
    assert view["snapshot_source"] == "MT5_AGENT_HEARTBEAT"
    assert view["snapshot_stale"] is True and view["equity"] == Decimal("990")


def test_trading_day_boundary_uses_account_timezone_not_unconditional_utc():
    from app.services.live.pnl_service import trading_day_start

    now = utc("2026-12-03T21:30:00")
    utc_start, label = trading_day_start(SimpleNamespace(metadata_json={}), now)
    assert utc_start == utc("2026-12-03T00:00:00") and label.startswith("UTC")
    athens = SimpleNamespace(metadata_json={"trading_day_timezone": "Europe/Athens"})
    start, label = trading_day_start(athens, now)
    # 21:30 UTC is 23:30 in Athens (EET, UTC+2): its trading day began 22:00 UTC the day before.
    assert start == utc("2026-12-02T22:00:00")
    assert label == "Europe/Athens:ACCOUNT_SETTING"
    bad = SimpleNamespace(metadata_json={"trading_day_timezone": "Mars/Base"})
    assert trading_day_start(bad, now)[1] == "UTC:INVALID_TIMEZONE_FALLBACK_UTC"


# ---------------------------------------------------------------- controls ---

def test_run_once_endpoint_queues_job_instead_of_running_strategy(monkeypatch):
    from app.api.v1 import live_deployments as api

    called = {}

    async def fake_get(db, deployment_id, user):
        return SimpleNamespace(id=deployment_id)

    async def fake_enqueue(deployment_id, kind="drytest"):
        called["kind"] = kind
        return {"job_id": "job-1", "status": "PENDING", "deduplicated": False}

    async def forbidden(*a, **k):
        raise AssertionError("strategy must not run inside the HTTP request")

    monkeypatch.setattr(api, "get_deployment_or_404", fake_get)
    monkeypatch.setattr(api, "enqueue_dry_test", fake_enqueue)
    monkeypatch.setattr(api, "run_deployment_if_due", forbidden)
    response = run(api.run_deployment_auto_runner_now(uuid4(), db=None, current_user={}))
    body = response if isinstance(response, dict) else json.loads(response.body)
    assert called["kind"] == "runonce"
    assert body["data"]["job_id"] == "job-1"


def test_run_once_job_kind_has_short_lock_and_dedicated_task():
    from app.services.live.dry_test_jobs import KINDS

    task, ttl = KINDS["runonce"]
    assert task == "app.tasks.run_live_auto_runner_once_task" and ttl <= 900


class FakeRedis:
    def __init__(self, values):
        self.values = values

    async def get(self, key):
        return self.values.get(key)

    async def set(self, *a, **k):
        return True


def test_auto_trade_evidence_freshness(monkeypatch):
    from app.services.live import settings_validation as sv

    row = SimpleNamespace(id=uuid4())

    async def fingerprint(db, row, values=None):
        return "fp"

    monkeypatch.setattr(sv, "configuration_fingerprint", fingerprint)
    monkeypatch.setattr(sv.redis_manager, "_is_connected", True, raising=False)
    key = f"live:compatibility:approved:{row.id}"
    monkeypatch.setattr(sv.redis_manager, "_redis_client",
                        FakeRedis({key: json.dumps({"fingerprint": "fp", "status": "PASS", "approved_at": time.time()})}),
                        raising=False)
    assert run(sv.require_compatibility_evidence(None, row, {})) == "FRESH"
    monkeypatch.setattr(sv.redis_manager, "_redis_client",
                        FakeRedis({key: json.dumps({"fingerprint": "fp", "status": "PASS", "approved_at": time.time() - 600})}),
                        raising=False)
    assert run(sv.require_compatibility_evidence(None, row, {})) == "APPROVED"
    monkeypatch.setattr(sv.redis_manager, "_redis_client", FakeRedis({key: json.dumps({"fingerprint": "fp", "status": "PASS"})}), raising=False)
    assert run(sv.require_compatibility_evidence(None, row, {})) == "APPROVED"


# ---------------------------------------------------------------- telegram ---

class ScriptedResult:
    def __init__(self, value):
        self.value = value

    def scalars(self):
        return self

    def all(self):
        return self.value

    def scalar_one_or_none(self):
        return self.value

    def first(self):
        return self.value


class ScriptedDB:
    def __init__(self, results):
        self.results = list(results)
        self.added = []
        self.commits = 0

    async def execute(self, *_a, **_k):
        return ScriptedResult(self.results.pop(0))

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1


def test_no_update_notification_after_summary_sent(monkeypatch):
    from app.services.alerts import live_trade_notifications as notes

    state = SimpleNamespace(signal_id=uuid4(), deployment_id=uuid4(), user_id=uuid4(),
                            first_order_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                            last_sent_signature="old", revision=0, next_check_at=None,
                            monitor_until=datetime.now(timezone.utc) + timedelta(hours=48))
    summary = SimpleNamespace(status="SENT", payload={}, signature="old")

    async def fake_payload(db, st, kind):
        return {"kind": kind, "accounts": []}, "new-signature", True

    monkeypatch.setattr(notes, "_build_payload", fake_payload)
    db = ScriptedDB([[state], summary])
    created = run(notes.schedule_trade_events(db))
    assert created == 0 and db.added == []
    assert state.monitor_until <= datetime.now(timezone.utc)


def test_pending_summary_coalesces_primary_and_copy_status(monkeypatch):
    from app.services.alerts import live_trade_notifications as notes

    state = SimpleNamespace(signal_id=uuid4(), deployment_id=uuid4(), user_id=uuid4(),
                            first_order_at=datetime.now(timezone.utc) - timedelta(seconds=30),
                            last_sent_signature=None, revision=0, next_check_at=None,
                            monitor_until=datetime.now(timezone.utc) + timedelta(hours=48))
    summary = SimpleNamespace(status="PENDING", payload={"accounts": ["primary-only"]}, signature="s1")

    async def fake_payload(db, st, kind):
        return {"kind": kind, "accounts": ["primary", "copy"]}, "s2", True

    monkeypatch.setattr(notes, "_build_payload", fake_payload)
    db = ScriptedDB([[state], summary])
    run(notes.schedule_trade_events(db))
    assert db.added == [] and summary.payload["accounts"] == ["primary", "copy"] and summary.signature == "s2"


def test_legacy_update_events_are_suppressed_not_sent():
    from app.services.alerts import live_trade_notifications as notes

    event = SimpleNamespace(kind="UPDATE", signal_id=uuid4(), id=uuid4())
    assert run(notes._already_notified(None, event)) is True


def test_second_summary_for_already_sent_signal_is_suppressed():
    from app.services.alerts import live_trade_notifications as notes

    event = SimpleNamespace(kind="SUMMARY", signal_id=uuid4(), id=uuid4())
    # first execute = per-signal advisory claim lock, second = the lookup
    assert run(notes._already_notified(ScriptedDB([None, uuid4()]), event)) is True
    assert run(notes._already_notified(ScriptedDB([None, None]), event)) is False
