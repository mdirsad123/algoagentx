"""AC-6: read-only platform monitoring and deduplicated admin alerts.

Unit tests fake the Redis client and the Celery ping, so they need no services. PostgreSQL tests
run only when FEATURE_ACCESS_TEST_DATABASE_URL (or USER_STRATEGY_TEST_DATABASE_URL) points at a
DISPOSABLE database; each builds and drops its own schema.
"""
from __future__ import annotations

import inspect
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.services import platform_monitoring as pm

DB_URL = os.getenv("FEATURE_ACCESS_TEST_DATABASE_URL") or os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FEATURE_ACCESS_TEST_DATABASE_URL not set")

SECRET_URL = "redis://:S3cretPass@redis.internal:6379/0"


# ---------------------------------------------------------------- fakes

class FakeRedis:
    def __init__(self, *, keys=None, lists=None, fail=False, info=None):
        self.keys = keys or {}
        self.lists = lists or {}
        self.fail = fail
        self._info = info or {"used_memory": 50, "used_memory_human": "50B", "used_memory_peak": 60, "maxmemory": 0}

    async def ping(self):
        if self.fail:
            raise ConnectionError(SECRET_URL)  # a driver message that carries the URL
        return True

    async def info(self, section=None):
        if self.fail:
            raise ConnectionError(SECRET_URL)
        return self._info

    async def mget(self, keys):
        return [self.keys.get(k) for k in keys]

    async def get(self, key):
        return self.keys.get(key)

    async def llen(self, key):
        return len(self.lists.get(key, []))


class FakeManager:
    def __init__(self, client):
        self.client = client
        self.is_available = client is not None


@pytest.fixture
def redis(monkeypatch):
    def install(client):
        import app.core.redis_manager as rm

        monkeypatch.setattr(rm, "redis_manager", FakeManager(client))
        return client
    return install


def _beat(role, seconds_ago, status="OK"):
    at = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return f"live:worker_health:{role}", json.dumps({"heartbeat_at": at.isoformat(), "status": status})


def _workers_by_name(result):
    return {w["name"]: w for w in result["workers"]}


# ---------------------------------------------------------------- database / redis

class OkDB:
    def __init__(self):
        self.rolled_back = False

    async def execute(self, *a, **k):
        return None

    async def rollback(self):
        self.rolled_back = True


class DeadDB(OkDB):
    async def execute(self, *a, **k):
        raise OSError("connection to postgresql://app:dbpass@db:5432 refused")


@pytest.mark.asyncio
async def test_database_healthy_and_unavailable_without_leaking_dsn():
    ok = await pm.check_database(OkDB())
    assert ok["status"] == pm.HEALTHY and ok["latency_ms"] >= 0 and ok["checked_at"]
    dead_db = DeadDB()
    dead = await pm.check_database(dead_db)
    assert dead["status"] == pm.UNAVAILABLE and dead["error"] == "OSError"
    assert "dbpass" not in repr(dead) and dead_db.rolled_back  # later sections can still run


@pytest.mark.asyncio
async def test_redis_healthy_with_memory_and_unavailable_states(redis):
    redis(FakeRedis(info={"used_memory": 95, "used_memory_human": "95B", "used_memory_peak": 95, "maxmemory": 100}))
    high = await pm.check_redis()
    assert high["status"] == pm.DEGRADED and high["memory_used_pct"] == 95.0 and high["latency_ms"] >= 0

    redis(FakeRedis())
    assert (await pm.check_redis())["status"] == pm.HEALTHY

    redis(FakeRedis(fail=True))
    failing = await pm.check_redis()
    assert failing["status"] == pm.UNAVAILABLE and failing["error"] == "ConnectionError"
    assert "S3cretPass" not in repr(failing)

    redis(None)
    assert (await pm.check_redis())["status"] == pm.UNAVAILABLE  # not connected: never reported healthy


# ---------------------------------------------------------------- workers

@pytest.mark.asyncio
async def test_worker_ping_confirms_health_despite_missing_heartbeat(redis, monkeypatch):
    redis(FakeRedis())  # no heartbeat keys at all
    monkeypatch.setattr(pm, "_ping_celery", lambda timeout: {"backtest@host1": {"ok": "pong"},
                                                             "live_market_worker@h": {"ok": "pong"}})
    monkeypatch.setenv("PLATFORM_EXPECTED_CELERY_WORKERS", "backtest,celery")
    res = _workers_by_name(await pm.check_workers({"status": pm.HEALTHY}))
    assert res["backtest"]["status"] == pm.HEALTHY
    assert res["celery"]["status"] == pm.NOT_REPORTING  # expected, no reply
    # A missing heartbeat is NOT unhealthy when another reliable check (ping) confirms the worker.
    assert res["live_market_worker"]["status"] == pm.HEALTHY and res["live_market_worker"]["responding"]
    assert res["live_strategy_worker"]["status"] == pm.NOT_REPORTING


@pytest.mark.asyncio
async def test_stale_and_fresh_heartbeats(redis, monkeypatch):
    fresh_key, fresh = _beat("live_market_worker", 5)
    stale_key, stale = _beat("live_strategy_worker", 3600)
    deg_key, deg = _beat("live_reconcile_worker", 5, status="DEGRADED")
    redis(FakeRedis(keys={fresh_key: fresh, stale_key: stale, deg_key: deg,
                          pm.ALERT_WORKER_KEY: datetime.now(timezone.utc).isoformat()}))
    monkeypatch.setattr(pm, "_ping_celery", lambda timeout: {})
    res = _workers_by_name(await pm.check_workers({"status": pm.HEALTHY}))
    assert res["live_market_worker"]["status"] == pm.HEALTHY and res["live_market_worker"]["last_heartbeat_at"]
    assert res["live_strategy_worker"]["status"] == pm.STALE
    assert res["live_reconcile_worker"]["status"] == pm.DEGRADED
    assert res["alert_worker"]["status"] == pm.HEALTHY


@pytest.mark.asyncio
async def test_workers_unavailable_when_no_source_can_be_read(redis, monkeypatch):
    redis(None)

    def broken(timeout):
        raise ConnectionError(SECRET_URL)

    monkeypatch.setattr(pm, "_ping_celery", broken)
    res = await pm.check_workers({"status": pm.UNAVAILABLE})
    assert not res["ping_available"] and not res["heartbeats_available"]
    assert {w["status"] for w in res["workers"]} == {pm.UNAVAILABLE}  # unknown, never "healthy"
    assert "S3cretPass" not in repr(res)


# ---------------------------------------------------------------- queues / server / alerts

@pytest.mark.asyncio
async def test_queue_depth_and_backlog(redis, monkeypatch):
    monkeypatch.setenv("PLATFORM_MONITORED_QUEUES", "backtest,celery")
    monkeypatch.setenv("PLATFORM_ALERT_QUEUE_BACKLOG", "3")
    redis(FakeRedis(lists={"backtest": [1, 2, 3, 4], "celery": [1]}))
    res = await pm.check_queues({"status": pm.HEALTHY})
    assert res["queues"] == {"backtest": 4, "celery": 1} and res["backlogged"] == ["backtest"]
    assert res["status"] == pm.DEGRADED and res["total"] == 5
    assert (await pm.check_queues({"status": pm.UNAVAILABLE}))["status"] == pm.UNAVAILABLE


def test_server_check_reports_disk_and_threshold(monkeypatch):
    res = pm.check_server()
    assert res["disk"]["used_pct"] is not None and res["status"] in (pm.HEALTHY, pm.UNHEALTHY)
    monkeypatch.setenv("PLATFORM_ALERT_DISK_USED_PCT", "0")
    assert pm.check_server()["status"] == pm.UNHEALTHY


def test_alert_conditions_cover_each_required_condition():
    snapshot = {
        "database": {"status": pm.UNAVAILABLE}, "redis": {"status": pm.UNAVAILABLE},
        "workers": {"workers": [{"name": "backtest", "status": pm.NOT_REPORTING, "source": "inspect ping"},
                                {"name": "live_market_worker", "status": pm.STALE, "source": "redis heartbeat"},
                                {"name": "celery", "status": pm.HEALTHY, "source": "inspect ping"}]},
        "queues": {"backlogged": ["backtest"], "queues": {"backtest": 500}},
        "jobs": {"status": pm.UNHEALTHY, "failed_last_hour": 9},
        "ai": {"status": pm.UNHEALTHY, "last_hour": {"failed": 7}},
        "market_data": {"status": pm.DEGRADED, "failing_feeds": 1},
        "server": {"status": pm.UNHEALTHY, "disk": {"used_pct": 97}, "memory": {}},
    }
    keys = {c["key"] for c in pm.alert_conditions(snapshot)}
    assert keys == {"database_unavailable", "redis_unavailable", "worker:backtest", "worker:live_market_worker",
                    "queue_backlog:backtest", "job_failures", "ai_provider_unavailable", "market_sync_failed",
                    "storage_threshold"}
    assert pm.alert_conditions({"market_data": {"status": pm.STALE}})[0]["key"] == "market_sync_stale"
    assert pm.alert_conditions({"database": {"status": pm.HEALTHY}}) == []


# ---------------------------------------------------------------- access, read-only, no leakage

def test_route_is_admin_only_get_and_never_alerts():
    from app.api.v1 import admin as admin_api
    from app.core.dependencies import get_admin_user

    route = next(r for r in admin_api.router.routes if getattr(r, "path", "") == "/platform-operations")
    assert route.methods == {"GET"}
    assert get_admin_user in [d.call for d in route.dependant.dependencies]
    src = inspect.getsource(admin_api.get_platform_operations)
    assert "build_snapshot" in src and "dispatch_alerts" not in src and "evaluate_and_alert" not in src


def test_jobs_system_status_requires_admin():
    from app.api.v1 import jobs
    from app.core.dependencies import get_admin_user

    route = next(r for r in jobs.router.routes if getattr(r, "path", "") == "/system/status")
    assert get_admin_user in [d.call for d in route.dependant.dependencies]
    assert "2026-02-06" not in inspect.getsource(jobs.get_system_status)


def test_monitoring_has_no_control_actions():
    src = inspect.getsource(pm)
    for forbidden in ("subprocess", "os.system", "docker", "restart", "control.shutdown", "pool_restart",
                      "settings.redis_url", "os.environ[", "getenv(\"DATABASE", "api_key"):
        assert forbidden not in src, forbidden


@pytest.mark.asyncio
async def test_redis_health_check_masks_password(monkeypatch):
    from app.core.redis_manager import RedisManager

    manager = RedisManager()
    monkeypatch.setattr(manager, "_get_redis_url", lambda: SECRET_URL)
    status = await manager.health_check()
    assert "S3cretPass" not in repr(status)
    assert status["redis_url"] == "redis://***@redis.internal:6379/0"


@pytest.mark.asyncio
async def test_ai_section_lists_providers_without_keys():
    class P:
        name, model = "anthropic", "claude-x"
        api_key = "sk-SECRET"

        def is_configured(self):
            return True

    class Router:
        providers = [P()]

        def plan(self):
            return self.providers

    class Rows:
        def all(self):
            return []

    class AIDB(OkDB):
        async def execute(self, *a, **k):
            return Rows()

    res = await pm.check_ai(AIDB(), Router())
    assert res["status"] == pm.HEALTHY and res["providers"][0]["default_primary"] is True
    assert "sk-SECRET" not in repr(res)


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


@pytest_asyncio.fixture
async def pg():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.main  # noqa: F401

    schema = f"ac6_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield Session
    finally:
        await engine.dispose()
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


_JOB_USER: dict = {}


async def _job(db, status, *, minutes_ago=1, retries=0, started_hours_ago=None):
    from sqlalchemy import text

    from app.db.models import User

    bind = id(db.bind)
    if bind not in _JOB_USER:
        _JOB_USER[bind] = uuid.uuid4()
        db.add(User(id=_JOB_USER[bind], email=f"{_JOB_USER[bind].hex}@x.io", password_hash="h", role="user"))
        await db.flush()
    now = datetime.now(timezone.utc)
    await db.execute(text(
        "INSERT INTO job_status (id, user_id, job_type, status, retry_count, created_at, updated_at, started_at) "
        "VALUES (:id, :uid, 'backtest', :st, :rc, :at, :at, :started)"
    ), {"id": str(uuid.uuid4()), "uid": str(_JOB_USER[bind]), "st": status, "rc": retries,
        "at": now - timedelta(minutes=minutes_ago),
        "started": now - timedelta(hours=started_hours_ago) if started_hours_ago is not None else None})


@requires_pg
@pytest.mark.asyncio
async def test_pg_job_counts_failures_and_stuck_jobs(pg, monkeypatch):
    monkeypatch.setenv("PLATFORM_ALERT_JOB_FAILURES_PER_HOUR", "3")
    async with pg() as db:
        await _job(db, "pending")
        await _job(db, "queued")
        await _job(db, "running", started_hours_ago=10)  # stuck
        await _job(db, "running", started_hours_ago=0)
        await _job(db, "failed", retries=2)
        await _job(db, "failed")
        await _job(db, "failed", minutes_ago=3 * 60)  # within 24h, not the last hour
        await db.commit()
        res = await pm.check_jobs(db)
        assert (res["pending"], res["running"], res["failed_total"]) == (2, 2, 3)
        assert (res["failed_last_hour"], res["failed_last_24h"], res["retry_failures_last_24h"]) == (2, 3, 1)
        assert res["stale_running"] == 1 and res["status"] == pm.DEGRADED
        await _job(db, "failed")
        await db.commit()
        assert (await pm.check_jobs(db))["status"] == pm.UNHEALTHY  # 3 failures in the hour


@requires_pg
@pytest.mark.asyncio
async def test_pg_empty_sources_are_reported_not_invented(pg):
    async with pg() as db:
        md = await pm.check_market_data(db)
        assert md["status"] == pm.NOT_CONFIGURED and md["last_successful_sync_at"] is None
        email = await pm.check_email(db)
        assert email["failures_last_24h"] == 0
        jobs = await pm.check_jobs(db)
        assert jobs["status"] == pm.HEALTHY and jobs["pending"] == 0


@requires_pg
@pytest.mark.asyncio
async def test_pg_failed_section_does_not_poison_the_others(pg):
    from sqlalchemy import text

    async with pg() as db:
        await db.execute(text("DROP TABLE job_status CASCADE"))
        await db.commit()
        assert (await pm.check_jobs(db))["status"] == pm.UNAVAILABLE
        assert (await pm.check_database(db))["status"] == pm.HEALTHY  # transaction was rolled back


@requires_pg
@pytest.mark.asyncio
async def test_pg_alerts_reach_admins_once_per_cooldown(pg):
    from sqlalchemy import func, select

    from app.db.models import Notification, User

    admin_a, admin_b, customer = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with pg() as db:
        db.add_all([User(id=admin_a, email="a@x.io", password_hash="h", role="admin"),
                    User(id=admin_b, email="b@x.io", password_hash="h", role="ADMIN"),
                    User(id=customer, email="c@x.io", password_hash="h", role="user")])
        await db.commit()
    conditions = [{"key": "redis_unavailable", "severity": "critical", "title": "Redis unavailable", "message": "m"},
                  {"key": "worker:backtest", "severity": "warning", "title": "Worker backtest", "message": "m"}]

    async with pg() as db:
        first = await pm.dispatch_alerts(db, conditions, cooldown_seconds=3600)
        await db.commit()
    assert first == {"sent": 4, "suppressed": 0}
    async with pg() as db:
        second = await pm.dispatch_alerts(db, conditions, cooldown_seconds=3600)
        await db.commit()
    assert second == {"sent": 0, "suppressed": 4}  # no spam while the condition persists

    async with pg() as db:
        rows = (await db.execute(select(Notification.user_id, Notification.type, Notification.entity_id,
                                        Notification.action_url))).all()
        assert {r[0] for r in rows} == {admin_a, admin_b}  # never a customer
        assert {r[1] for r in rows} == {pm.ALERT_TYPE} and {r[3] for r in rows} == {"/admin/platform-operations"}
        # An expired cooldown lets a still-active condition notify again.
        await db.execute(Notification.__table__.update().values(created_at=func.now() - timedelta(hours=2)))
        await db.commit()
        third = await pm.dispatch_alerts(db, conditions[:1], cooldown_seconds=3600)
        await db.commit()
    assert third == {"sent": 2, "suppressed": 0}


@requires_pg
@pytest.mark.asyncio
async def test_pg_snapshot_end_to_end_without_redis(pg, redis, monkeypatch):
    redis(None)
    monkeypatch.setattr(pm, "_ping_celery", lambda timeout: {})
    async with pg() as db:
        snap = await pm.build_snapshot(db, None)
    assert snap["database"]["status"] == pm.HEALTHY
    assert snap["redis"]["status"] == pm.UNAVAILABLE and snap["queues"]["status"] == pm.UNAVAILABLE
    assert snap["overall"] in (pm.DEGRADED, pm.UNHEALTHY)  # never "healthy" with Redis down
    assert "redis_unavailable" in {a["key"] for a in snap["alerts"]}
    assert snap["api"]["response_ms"] >= 0 and snap["generated_at"]
    blob = repr(snap).lower()
    for leak in ("password", "postgresql://", "redis://", "ac1test", "secret"):
        assert leak not in blob, leak


# ---------------------------------------------------------------- final QA: dispatcher + email


@pytest.mark.asyncio
async def test_backtest_dispatcher_is_observed_through_redis(redis, monkeypatch):
    monkeypatch.setattr(pm, "_ping_celery", lambda timeout: {})
    fresh = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    redis(FakeRedis(keys={pm.DISPATCHER_KEY: fresh}))
    res = _workers_by_name(await pm.check_workers({"status": pm.HEALTHY}))
    assert res["backtest_dispatcher"]["status"] == pm.HEALTHY and res["backtest_dispatcher"]["heartbeat_ttl_seconds"] == 120
    old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    redis(FakeRedis(keys={pm.DISPATCHER_KEY: old}))
    assert _workers_by_name(await pm.check_workers({"status": pm.HEALTHY}))["backtest_dispatcher"]["status"] == pm.STALE
    redis(FakeRedis())
    assert _workers_by_name(await pm.check_workers({"status": pm.HEALTHY}))["backtest_dispatcher"]["status"] == pm.NOT_REPORTING


@pytest.mark.asyncio
async def test_dispatcher_publishes_heartbeat_only_best_effort(monkeypatch):
    import app.core.redis_manager as rm
    from app.services import backtest_dispatcher as bd

    class Client:
        def __init__(self):
            self.calls = []

        async def set(self, key, value, ex=None):
            self.calls.append((key, ex))

    class Manager:
        def __init__(self, ok):
            self.ok, self.client = ok, Client()

        async def ensure_connected(self):
            if self.ok is None:
                raise ConnectionError("redis down")
            return self.ok

    up = Manager(True)
    monkeypatch.setattr(rm, "redis_manager", up)
    await bd.publish_redis_heartbeat()
    assert up.client.calls == [(bd.REDIS_HEARTBEAT_KEY, 120)] and bd.REDIS_HEARTBEAT_KEY == pm.DISPATCHER_KEY
    monkeypatch.setattr(rm, "redis_manager", Manager(None))
    await bd.publish_redis_heartbeat()  # Redis outage: no exception, dispatch loop keeps running


@pytest.mark.asyncio
async def test_smtp_failure_is_recorded_without_private_content(monkeypatch, caplog):
    from types import SimpleNamespace

    from app.services import email_service as es

    monkeypatch.setattr(es, "is_email_enabled", lambda: True)

    def smtp_down(*a, **k):
        raise OSError("535 auth failed for user smtp-user password=hunter2 to alice@example.com")

    monkeypatch.setattr(es, "_send_sync", smtp_down)
    sent, failure = await es.send_email_with_status("alice@example.com", "s", "<p>b</p>")
    assert sent is False and failure == "SMTP_SEND_FAILED: OSError"
    assert "hunter2" not in caplog.text and "alice@example.com" not in caplog.text and "a***@example.com" in caplog.text

    class Rows:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class DB:
        async def execute(self, *a, **k):
            return Rows(SimpleNamespace(id=uuid.uuid4(), email="alice@example.com", role="user"))

    async def prefs(db, uid):
        return {}

    monkeypatch.setattr(es, "_get_preferences", prefs)
    notification = SimpleNamespace(type="SUPPORT_TICKET_REPLY", title="t", message="private body", action_url=None, email_error=None)
    assert await es.send_notification_email(DB(), str(uuid.uuid4()), notification) is False
    assert notification.email_error == "SMTP_SEND_FAILED: OSError"

    monkeypatch.setattr(es, "_send_sync", lambda *a, **k: True)
    ok = SimpleNamespace(type="SUPPORT_TICKET_REPLY", title="t", message="m", action_url=None, email_error=None)
    assert await es.send_notification_email(DB(), str(uuid.uuid4()), ok) is True and ok.email_error is None
    skipped = SimpleNamespace(type="SYSTEM", title="t", message="m", action_url=None, email_error=None)
    assert await es.send_notification_email(DB(), str(uuid.uuid4()), skipped) is False
    assert skipped.email_error is None  # skipped by preference is not a delivery failure


def test_email_and_server_scope_are_labelled():
    assert pm.check_server()["scope"] == "api_container"
    note = " ".join(inspect.getsource(pm.build_snapshot).split())
    assert "external" in note and "uptime monitor" in note.replace('" "', "")


# ---------------------------------------------------------------- environment-aware workers

@pytest.mark.asyncio
async def test_workers_not_run_by_this_environment_are_not_deployed_not_unhealthy(redis, monkeypatch):
    # Development stack: live workers only start with `--profile live`.
    redis(FakeRedis(keys={pm.ALERT_WORKER_KEY: datetime.now(timezone.utc).isoformat()}))
    monkeypatch.setattr(pm, "_ping_celery", lambda timeout: {"celery@h": {"ok": "pong"}, "backtest@h": {"ok": "pong"}})
    monkeypatch.setenv("PLATFORM_EXPECTED_CELERY_WORKERS", "celery,backtest,strategy_verify")
    monkeypatch.setenv("PLATFORM_EXPECTED_LIVE_WORKERS", "none")
    res = await pm.check_workers({"status": pm.HEALTHY})
    by = _workers_by_name(res)
    for name in ("live_dry_test", "live_runonce", "live_history", *pm.LIVE_HEARTBEAT_ROLES):
        assert by[name]["status"] == pm.NOT_DEPLOYED and by[name]["expected"] is False
    # Expected workers are still judged honestly: a silent expected worker stays NOT_REPORTING.
    assert by["strategy_verify"]["status"] == pm.NOT_REPORTING
    assert by["celery"]["status"] == pm.HEALTHY and by["alert_worker"]["status"] == pm.HEALTHY
    assert set(res["not_deployed"]) >= set(pm.LIVE_HEARTBEAT_ROLES)
    # Not-deployed workers raise no alerts; the real failure does.
    keys = {a["key"] for a in pm.alert_conditions({"workers": res})}
    assert keys == {"worker:strategy_verify", "worker:backtest_dispatcher"}


@pytest.mark.asyncio
async def test_unexpected_worker_that_reports_is_still_evaluated(redis, monkeypatch):
    stale_key, stale = _beat("live_market_worker", 3600)
    redis(FakeRedis(keys={stale_key: stale}))
    monkeypatch.setattr(pm, "_ping_celery", lambda timeout: {"live_dry_test@h": {"ok": "pong"}})
    monkeypatch.setenv("PLATFORM_EXPECTED_LIVE_WORKERS", "none")
    monkeypatch.setenv("PLATFORM_EXPECTED_CELERY_WORKERS", "celery")
    by = _workers_by_name(await pm.check_workers({"status": pm.HEALTHY}))
    assert by["live_market_worker"]["status"] == pm.STALE  # never hidden behind "not deployed"
    assert by["live_dry_test"]["status"] == pm.HEALTHY


@pytest.mark.asyncio
async def test_default_expectations_unchanged_when_env_not_set(redis, monkeypatch):
    redis(FakeRedis())
    monkeypatch.setattr(pm, "_ping_celery", lambda timeout: {})
    monkeypatch.delenv("PLATFORM_EXPECTED_LIVE_WORKERS", raising=False)
    monkeypatch.delenv("PLATFORM_EXPECTED_CELERY_WORKERS", raising=False)
    res = await pm.check_workers({"status": pm.HEALTHY})
    assert not res["not_deployed"]  # production defaults: every worker is expected
    assert _workers_by_name(res)["live_market_worker"]["status"] == pm.NOT_REPORTING
