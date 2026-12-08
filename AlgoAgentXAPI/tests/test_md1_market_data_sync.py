"""MD-1: broker-history Auto Fetch scheduling, archive/restore and canonical safety.

DB-free: a recording fake session captures every SQLAlchemy statement, which is
compiled with the PostgreSQL dialect so the real WHERE / ON CONFLICT clauses
are asserted, not just mocked return values.
"""
from __future__ import annotations

import asyncio
import importlib
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.api.v1 import admin_market_data_sync as api
from app.services.market_data import daily_sync, daily_tasks, feed_publish


def sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False})).replace("\n", " ")


class Result:
    def __init__(self, value=None, rows=None, rowcount=0):
        self.value, self.rows, self.rowcount = value, rows if rows is not None else [], rowcount

    def scalar_one(self):
        return self.value

    def scalar_one_or_none(self):
        return self.value

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self.rows))

    def all(self):
        return list(self.rows)


class FakeDB:
    """Returns queued results in order; records statements and commits."""

    def __init__(self, results=(), objects=None):
        self.results = list(results)
        self.objects = objects or {}
        self.statements = []
        self.commits = 0
        self.added = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return self.results.pop(0) if self.results else Result()

    async def get(self, _model, key):
        return self.objects.get(key)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def refresh(self, _obj):
        pass

    def add(self, obj):
        self.added.append(obj)


def run(coro):
    return asyncio.run(coro)


def feed(**overrides):
    base = dict(id=uuid.uuid4(), broker_account_id=uuid.uuid4(), instrument_id=7, provider="TRADELOCKER",
                subaccount_id="123456", broker_symbol="XAUUSD", timeframe="5m", enabled=True,
                is_primary=False, publish_approved=False, is_archived=False, initial_start=None,
                checkpoint=None, last_status="UP_TO_DATE", last_error=None, last_synced_at=None)
    base.update(overrides)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------- selection

def test_scheduler_selects_only_enabled_non_archived_feeds():
    text = sql(daily_tasks.scheduled_configs_query())
    assert "market_data_sync_configs.enabled IS true" in text
    assert "market_data_sync_configs.is_archived IS false" in text


def test_dispatch_enqueues_only_selected_feeds(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DAILY_SYNC_ENABLED", "true")
    monkeypatch.setenv("MARKET_DATA_SYNC_STAGGER_SECONDS", "0")
    selected = [uuid.uuid4(), uuid.uuid4()]
    day = datetime(2026, 12, 5).date()
    batch = SimpleNamespace(dispatched_at=None)
    sessions = [FakeDB([Result(day), Result(rows=selected)]), FakeDB(objects={day: batch})]

    class Ctx:
        async def __aenter__(self):
            self.db = sessions.pop(0)
            return self.db

        async def __aexit__(self, *a):
            return False

    queued, sent = [], []
    monkeypatch.setattr(daily_tasks, "async_session", lambda: Ctx())

    async def fake_enqueue(config_id, run_key, *, scheduled_date=None):
        queued.append(config_id)
        return f"run-{config_id}"

    monkeypatch.setattr(daily_tasks, "_enqueue_run", fake_enqueue)
    monkeypatch.setattr(daily_tasks.process_market_history, "apply_async",
                        lambda args, queue, countdown: sent.append((args[0], queue)))
    first = sessions[0]
    out = run(daily_tasks.dispatch_for_date(day))
    assert out == {"status": "DISPATCHED", "count": 2, "scheduled_date": str(day)}
    assert queued == [str(x) for x in selected]  # nothing outside the filtered query
    assert all(q == "market_data_daily" for _, q in sent)
    assert "is_archived IS false" in sql(first.statements[1]) and "enabled IS true" in sql(first.statements[1])
    assert batch.dispatched_at is not None


def test_dispatch_is_noop_when_globally_disabled(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DAILY_SYNC_ENABLED", "false")
    monkeypatch.setattr(daily_tasks, "async_session", lambda: pytest.fail("must not touch DB"))
    assert run(daily_tasks.dispatch_for_date(datetime(2026, 12, 5).date()))["status"] == "DISABLED"


# ---------------------------------------------------------------- midnight schedule

def test_midnight_ist_schedule_and_next_run(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_SYNC_TIMEZONE", "Asia/Kolkata")
    monkeypatch.setenv("MARKET_DATA_SYNC_LOCAL_TIME", "00:00")
    assert daily_sync.sync_schedule() == ("Asia/Kolkata", 0, 0)
    # 17:00 UTC = 22:30 IST -> next run is 00:00 IST next day = 18:30 UTC same day.
    nxt = datetime.fromisoformat(daily_sync.next_daily_run(datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)))
    assert nxt.isoformat() == "2026-12-05T00:00:00+05:30"
    assert nxt.astimezone(timezone.utc) == datetime(2026, 12, 4, 18, 30, tzinfo=timezone.utc)
    # Exactly at midnight IST the next run is the following midnight.
    at = datetime(2026, 12, 4, 18, 30, tzinfo=timezone.utc)
    assert daily_sync.next_daily_run(at) == "2026-12-06T00:00:00+05:30"


def test_default_schedule_is_midnight_and_invalid_rejected(monkeypatch):
    monkeypatch.delenv("MARKET_DATA_SYNC_LOCAL_TIME", raising=False)
    monkeypatch.delenv("MARKET_DATA_SYNC_TIMEZONE", raising=False)
    assert daily_sync.sync_schedule() == ("Asia/Kolkata", 0, 0)
    monkeypatch.setenv("MARKET_DATA_SYNC_LOCAL_TIME", "24:00")
    with pytest.raises(ValueError):
        daily_sync.sync_schedule()


def test_beat_crontab_uses_ist_midnight(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_SYNC_TIMEZONE", "Asia/Kolkata")
    monkeypatch.setenv("MARKET_DATA_SYNC_LOCAL_TIME", "00:00")
    mod = importlib.reload(daily_tasks)
    try:
        assert mod.celery_app.conf.timezone == "Asia/Kolkata"
        entries = mod.celery_app.conf.beat_schedule
        assert list(entries) == ["market-history-once-daily"]  # exactly one schedule
        entry = entries["market-history-once-daily"]
        assert entry["task"] == "market_data_daily.dispatch"
        assert entry["options"]["queue"] == "market_data_daily"
        assert entry["schedule"].hour == {0} and entry["schedule"].minute == {0}
    finally:
        importlib.reload(daily_tasks)


# ---------------------------------------------------------------- list / archive / restore

def test_list_configs_excludes_archived_with_matching_count():
    db = FakeDB([Result(2), Result(rows=[(feed(), None, 0, None, True), (feed(), None, 0, None, True)])])
    body = run(api.list_configs(page=1, page_size=30, include_archived=False, db=db))
    count_sql, rows_sql = sql(db.statements[0]), sql(db.statements[1])
    assert "is_archived IS false" in count_sql and "is_archived IS false" in rows_sql
    payload = body["data"] if isinstance(body, dict) and "data" in body else body
    assert payload["total"] == 2 and len(payload["items"]) == 2
    assert all(item["is_archived"] is False for item in payload["items"])


def test_list_configs_include_archived():
    db = FakeDB([Result(1), Result(rows=[(feed(is_archived=True, enabled=False), None, 5, None, True)])])
    run(api.list_configs(page=1, page_size=30, include_archived=True, db=db))
    assert "is_archived" not in sql(db.statements[0])
    assert "is_archived" not in sql(db.statements[1]).split("FROM", 1)[1]


def test_archive_preserves_data_and_disables_everything():
    cfg = feed(is_primary=True, publish_approved=True)
    db = FakeDB([Result(cfg), Result(0)])
    run(api.archive_config(cfg.id, db=db))
    assert (cfg.is_archived, cfg.enabled, cfg.is_primary, cfg.publish_approved) == (True, False, False, False)
    # Only SELECTs were issued: no DELETE of feed candles or audit runs.
    assert not any(sql(s).lstrip().upper().startswith("DELETE") for s in db.statements)
    assert db.commits == 1


@pytest.mark.parametrize("last_status,active_runs", [("RUNNING", 0), ("QUEUED", 0), ("UP_TO_DATE", 1)])
def test_archive_rejected_with_active_job(last_status, active_runs):
    cfg = feed(last_status=last_status)
    db = FakeDB([Result(cfg), Result(active_runs)])
    with pytest.raises(HTTPException) as exc:
        run(api.archive_config(cfg.id, db=db))
    assert exc.value.status_code == 409
    assert cfg.is_archived is False and cfg.enabled is True and db.commits == 0


def test_restore_returns_feed_fully_opted_out():
    cfg = feed(is_archived=True, enabled=True, is_primary=True, publish_approved=True)
    db = FakeDB([Result(cfg)])
    body = run(api.restore_config(cfg.id, db=db))
    assert (cfg.is_archived, cfg.enabled, cfg.is_primary, cfg.publish_approved) == (False, False, False, False)
    payload = body["data"] if isinstance(body, dict) and "data" in body else body
    assert payload["status"] == "RESTORED" and payload["enabled"] is False and payload["publish_approved"] is False
    assert db.commits == 1


def test_restore_rejects_active_feed():
    cfg = feed()
    with pytest.raises(HTTPException) as exc:
        run(api.restore_config(cfg.id, db=FakeDB([Result(cfg)])))
    assert exc.value.status_code == 409


def test_archived_feed_cannot_run_or_be_edited():
    cfg = feed(is_archived=True, enabled=False)
    db = FakeDB(objects={cfg.id: cfg})
    with pytest.raises(HTTPException) as exc:
        run(api.run_now(cfg.id, None, db=db))
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException):
        run(api.edit_config(cfg.id, api.EditConfig(enabled=True), db=db))
    assert cfg.enabled is False and not db.added


# ---------------------------------------------------------------- bootstrap / incremental

def test_run_now_bootstraps_new_feed_with_bounded_window(monkeypatch):
    cfg = feed(last_status="NEEDS_INITIAL_IMPORT")
    db = FakeDB([Result(None)], objects={cfg.id: cfg, cfg.instrument_id: SimpleNamespace(id=7, is_active=True)})
    sent = []
    monkeypatch.setattr(api.process_market_history, "apply_async", lambda args, queue: sent.append(queue))
    run(api.run_now(cfg.id, api.RunNowRequest(bootstrap_days=7), db=db))
    r = db.added[0]
    assert r.requested_end - r.requested_start == timedelta(days=7)
    assert sent == ["market_data_daily"] and cfg.last_status == "QUEUED"


def test_scheduled_run_on_new_feed_without_start_needs_initial_import(monkeypatch):
    cfg = feed()
    account = SimpleNamespace(broker_code="TRADELOCKER", broker_provider=None, broker_name="TRADELOCKER")
    monkeypatch.setattr(daily_sync, "verify_source", lambda *a, **k: None)
    monkeypatch.setattr(daily_sync, "fetch_window", lambda *a, **k: pytest.fail("must not fetch"))
    db = FakeDB([Result(account), Result(None)])
    row = SimpleNamespace(requested_start=None, requested_end=None, dry_run=False, last_before=None,
                          fetched=0, inserted=0, updated=0, invalid=0, skipped=0, last_after=None)
    assert run(daily_sync.run_sync(db, cfg, row)) == "NEEDS_INITIAL_IMPORT"


def _incremental(monkeypatch, cfg, *, existing_rowcount=None):
    """Drive one incremental window; returns (final_status, run_row, db, windows, published)."""
    monkeypatch.setenv("MARKET_DATA_SYNC_PAGE_DELAY_SECONDS", "0")
    interval = timedelta(minutes=5)
    expected = daily_sync.last_expected_closed(datetime.now(timezone.utc), "5m")
    latest = expected - interval * 3
    new_times = [latest + interval * i for i in (1, 2, 3)]
    candles = [SimpleNamespace(timestamp=t, open=1.0, high=2.0, low=0.5, close=1.5, volume=1) for t in new_times]
    windows, published = [], []

    async def fake_fetch(db, account, config, *, start, end):
        windows.append((start, end))
        return [{"timestamp": t} for t in new_times]

    async def fake_publish(db, config, timestamps):
        published.append(list(timestamps))
        return len(timestamps)

    monkeypatch.setattr(daily_sync, "verify_source", lambda *a, **k: None)
    monkeypatch.setattr(daily_sync, "fetch_window", fake_fetch)
    monkeypatch.setattr(daily_sync, "normalize_candles", lambda rows: (rows, [], len(rows)))
    monkeypatch.setattr(daily_sync, "validate_and_prepare_candles",
                        lambda rows, **k: (candles, SimpleNamespace(invalid_rows=0, duplicate_rows=0)))
    monkeypatch.setattr(feed_publish, "publish_selected_candles", fake_publish)
    account = SimpleNamespace(broker_code="TRADELOCKER", broker_provider=None, broker_name="TRADELOCKER")
    rowcount = len(new_times) if existing_rowcount is None else existing_rowcount
    db = FakeDB([Result(account), Result(latest), Result(rowcount=rowcount)])
    row = SimpleNamespace(requested_start=None, requested_end=None, dry_run=False, last_before=None,
                          fetched=0, inserted=0, updated=0, invalid=0, skipped=0, last_after=None)
    status = run(daily_sync.run_sync(db, cfg, row))
    return status, row, db, windows, published, latest, interval


def test_incremental_update_resumes_from_last_stored_candle(monkeypatch):
    cfg = feed()
    status, row, db, windows, published, latest, interval = _incremental(monkeypatch, cfg)
    assert windows[0][0] == latest - interval * 2  # small overlap, not a full refetch
    assert len(windows) == 1
    assert row.inserted == 3 and row.last_before == latest
    assert published == []  # secondary feed: isolated, never published
    insert_sql = sql(db.statements[2])
    assert "INSERT INTO market_data_feed_candles" in insert_sql
    assert "ON CONFLICT (feed_id, timestamp) DO NOTHING" in insert_sql
    assert status in {"UP_TO_DATE", "PARTIAL"}


def test_incremental_existing_source_candles_win(monkeypatch):
    cfg = feed()
    _, row, *_ = _incremental(monkeypatch, cfg, existing_rowcount=1)
    assert row.inserted == 1 and row.skipped == 2  # overlaps skipped, never updated


def test_primary_approved_feed_publishes_new_timestamps(monkeypatch):
    cfg = feed(is_primary=True, publish_approved=True)
    _, row, _, _, published, *_ = _incremental(monkeypatch, cfg)
    assert len(published) == 1 and len(published[0]) == 3 and row.updated == 3


# ---------------------------------------------------------------- insert-missing-only publication

def test_canonical_publication_is_insert_missing_only():
    cfg = feed(is_primary=True, publish_approved=True)
    ts = [datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc), datetime(2026, 12, 1, 0, 10, tzinfo=timezone.utc)]
    # Canonical already holds ts[0]: ON CONFLICT DO NOTHING returns only ts[1].
    db = FakeDB([Result(), Result(), Result(rows=[ts[1]]), Result()])
    inserted = run(feed_publish.publish_selected_candles(db, cfg, ts))
    assert inserted == 1
    texts = [sql(s) for s in db.statements]
    canonical = next(t for t in texts if t.startswith("INSERT INTO market_data "))
    assert "ON CONFLICT (instrument_id, timeframe, timestamp) DO NOTHING" in canonical
    assert "DO UPDATE" not in " ".join(texts) and not any(t.startswith("UPDATE") for t in texts)
    provenance = db.statements[-1]
    assert "market_data_canonical_provenance" in sql(provenance)
    params = provenance.compile(dialect=postgresql.dialect()).params
    assert ts[1] in params.values() and ts[0] not in params.values()  # provenance only for real inserts


@pytest.mark.parametrize("flags", [dict(is_primary=False, publish_approved=True),
                                   dict(is_primary=True, publish_approved=False),
                                   dict(is_primary=True, publish_approved=True, is_archived=True)])
def test_unapproved_or_secondary_feed_never_publishes(flags):
    db = FakeDB()
    assert run(feed_publish.publish_selected_candles(db, feed(**flags), [datetime.now(timezone.utc)])) == 0
    assert db.statements == []


# ---------------------------------------------------------------- production role validation

@pytest.mark.parametrize("role", ["market_data_history_worker", "market_data_history_scheduler"])
def test_history_roles_reject_payment_and_jwt_secrets(monkeypatch, role):
    from app.core.config import Settings
    monkeypatch.setenv("SECRET_KEY", "prod-credential-secret")
    base = dict(env="production", service_role=role, database_url="postgresql+asyncpg://u:p@postgres_prod:5432/db",
                redis_url="redis://redis:6379/0", razorpay_key_secret="", razorpay_webhook_secret="",
                jwt_secret_key="", jwt_refresh_token_key="")
    Settings(**base).validate_production_requirements()  # clean config passes
    with pytest.raises(SystemExit):
        Settings(**{**base, "razorpay_key_secret": "rzp_live_x"}).validate_production_requirements()
    with pytest.raises(SystemExit):
        Settings(**{**base, "jwt_secret_key": "real-jwt"}).validate_production_requirements()


def test_history_worker_requires_credential_secret(monkeypatch):
    from app.core.config import Settings
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("ALGOAGENTX_CREDENTIAL_SECRET", raising=False)
    with pytest.raises(SystemExit):
        Settings(env="production", service_role="market_data_history_worker",
                 database_url="postgresql+asyncpg://u:p@postgres_prod:5432/db", redis_url="redis://redis:6379/0",
                 razorpay_key_secret="", razorpay_webhook_secret="", jwt_secret_key="",
                 jwt_refresh_token_key="").validate_production_requirements()


# ---------------------------------------------------------------- AC-4B: concurrency, stale runs, validation

def test_run_now_rejects_when_a_live_run_exists(monkeypatch):
    cfg = feed(last_status="UP_TO_DATE")
    db = FakeDB([Result(None), Result(1)], objects={cfg.id: cfg, cfg.instrument_id: SimpleNamespace(id=7, is_active=True)})
    monkeypatch.setattr(api.process_market_history, "apply_async", lambda *a, **k: pytest.fail("queued"))
    with pytest.raises(HTTPException) as exc:
        run(api.run_now(cfg.id, None, db=db))
    assert exc.value.status_code == 409 and not db.added and db.commits == 0
    lock = sql(db.statements[0])
    assert "FOR UPDATE" in lock and "market_data_sync_configs" in lock


def test_stale_status_from_crashed_worker_no_longer_blocks_the_feed(monkeypatch):
    cfg = feed(last_status="RUNNING")  # left behind by a worker that died
    db = FakeDB([Result(None), Result(0), Result(), Result(None)],
                objects={cfg.id: cfg, cfg.instrument_id: SimpleNamespace(id=7, is_active=True)})
    sent = []
    monkeypatch.setattr(api.process_market_history, "apply_async", lambda args, queue: sent.append(queue))
    run(api.run_now(cfg.id, None, db=db))
    expire = sql(db.statements[2])
    assert expire.startswith("UPDATE market_data_sync_runs") and "status IN" in expire
    assert db.statements[2].compile().params.get("error", "").startswith("RUN_LEASE_EXPIRED")
    assert sent == ["market_data_daily"] and cfg.last_status == "QUEUED" and len(db.added) == 1


def test_manual_fetch_rejects_concurrent_request():
    cfg = feed()
    end = datetime.now(timezone.utc)
    db = FakeDB([Result(None), Result(1)], objects={cfg.id: cfg, cfg.instrument_id: SimpleNamespace(id=7, is_active=True)})
    with pytest.raises(HTTPException) as exc:
        run(api.manual_range(cfg.id, api.ManualRange(start_date=end - timedelta(days=2), end_date=end), db=db))
    assert exc.value.status_code == 409 and not db.added


def test_live_run_lease_condition(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_RUN_LEASE_HOURS", "6")
    assert daily_tasks.run_lease() == timedelta(hours=6)
    monkeypatch.setenv("MARKET_DATA_RUN_LEASE_HOURS", "0")
    assert daily_tasks.run_lease() == timedelta(hours=1)  # bounded, never zero
    text = sql(daily_tasks.live_run_condition())
    assert "market_data_sync_runs.created_at >=" in text and "coalesce(market_data_sync_runs.started_at" in text


def test_overview_reports_failed_and_stale_runs(monkeypatch):
    db = FakeDB([Result(3), Result(2), Result(1), Result(0), Result(1), Result(2)])
    body = run(api.overview(db=db))
    data = body["data"] if isinstance(body, dict) and "data" in body else body
    assert data["failed_count"] == 1 and data["stale_run_count"] == 2 and data["run_lease_hours"] >= 1
    assert "status IN" in sql(db.statements[4])


def test_publish_missing_rejects_inactive_instrument(monkeypatch):
    cfg = feed(is_primary=True)
    db = FakeDB([Result(cfg)], objects={cfg.instrument_id: SimpleNamespace(id=7, is_active=False)})
    monkeypatch.setattr(api.process_market_canonical_publish, "apply_async", lambda *a, **k: pytest.fail("queued"))
    with pytest.raises(HTTPException) as exc:
        run(api.publish_missing(cfg.id, api.PublishMissingRequest(confirm_insert_missing_only=True), db=db))
    assert exc.value.status_code == 409 and cfg.publish_approved is False and not db.added


def _candles(rows):
    from app.services.market_data.normalizer import normalize_candles
    from app.services.market_data.validator import validate_and_prepare_candles

    normalized, errors, total = normalize_candles(rows)
    return validate_and_prepare_candles(normalized, total_input_rows=total, normalize_errors=errors)


def test_import_validation_rejects_bad_ohlc_and_malformed_rows():
    ts = "2026-12-01T00:00:00Z"
    good = {"timestamp": ts, "open": "10", "high": "11", "low": "9", "close": "10.5", "volume": "5"}
    rows = [
        good,
        {**good, "timestamp": "2026-12-01T00:05:00Z", "high": "8"},           # high below low/open
        {**good, "timestamp": "2026-12-01T00:10:00Z", "open": "0"},           # zero price
        {**good, "timestamp": "2026-12-01T00:15:00Z", "low": "-1"},           # negative price
        {**good, "timestamp": "2026-12-01T00:20:00Z", "close": "NaN"},        # non-finite
        {**good, "timestamp": "2026-12-01T00:25:00Z", "open": "abc"},         # non-numeric
        {**good, "timestamp": "not-a-date"},                                  # malformed timestamp
        {**good, "timestamp": "2026-12-01T00:30:00Z", "volume": "-3"},        # negative volume
        {**good, "close": "10.7"},                                            # duplicate timestamp (last wins)
    ]
    prepared, summary = _candles(rows)
    assert summary.total_input_rows == 9 and summary.invalid_rows == 7
    assert summary.valid_rows == 1 and summary.duplicate_rows == 1 and str(prepared[0].close) == "10.7"
    reasons = " | ".join(e.reason for e in summary.errors_sample)
    assert "greater than 0" in reasons and "high must be" in reasons and "finite" in reasons and "volume" in reasons
