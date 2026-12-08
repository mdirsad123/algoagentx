"""Admin Platform Operations monitoring (AC-6).

Read-only aggregation of EXISTING health sources: the database connection, the Redis manager,
Celery ``inspect ping``, the Redis worker heartbeats already published by the live workers and the
alert worker, the ``job_status`` table, Celery queue lengths, ``ai_usage_logs``, market-data sync
runs and ``notifications.email_error``. Nothing is guessed: a source that cannot be read is
reported as ``unavailable``. Errors are reduced to an exception class name, never a message,
because driver messages can contain connection strings.

Statuses: healthy | degraded | unhealthy | stale | not_reporting | unavailable | not_configured.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

HEALTHY, DEGRADED, UNHEALTHY, STALE = "healthy", "degraded", "unhealthy", "stale"
NOT_REPORTING, UNAVAILABLE, NOT_CONFIGURED = "not_reporting", "unavailable", "not_configured"
# A worker this environment does not run (not in its PLATFORM_EXPECTED_* list) and that is not
# reporting either. Informational only: never counted as a problem, never alerted. A worker that is
# not expected but DOES report (ping or heartbeat) is evaluated normally, so real failures still show.
NOT_DEPLOYED = "not_deployed"
PROBLEM_STATES = {DEGRADED, UNHEALTHY, STALE, NOT_REPORTING}

# Celery worker name prefixes (``-n <prefix>@host``) from the compose services, and the queues they
# consume. Override per environment with comma-separated env values.
DEFAULT_CELERY_WORKERS = ("celery", "backtest", "strategy_verify", "live_dry_test", "live_runonce", "live_history", "market_data_history")
DEFAULT_QUEUES = ("celery", "backtest", "strategy_verify", "live_dry_test", "live_runonce", "live_history", "market_data_daily")
LIVE_HEARTBEAT_ROLES = (
    "live_market_worker", "live_strategy_worker", "live_reconcile_worker",
    "live_position_manager_worker", "live_legacy_runner_worker", "live_tradelocker_candle_worker",
)
ALERT_WORKER_KEY = "alerts:worker:heartbeat"
DISPATCHER_KEY = "backtest:dispatcher:heartbeat"  # written by app.services.backtest_dispatcher
DISPATCHER_TTL_SECONDS = 120
JOB_ACTIVE = ("pending", "queued", "running", "retry", "processing")
SYNC_SUCCESS = ("UP_TO_DATE", "NO_NEW_CANDLE")
SYNC_FAILED = ("FAILED", "AUTH_EXPIRED", "AGENT_OFFLINE", "UNSUPPORTED", "PARTIAL")


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Comma-separated env list; unset/empty keeps ``default``, ``none`` means an empty list."""
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return default
    if raw.strip().lower() == "none":
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


def thresholds() -> dict[str, float]:
    return {
        "queue_backlog": _env_num("PLATFORM_ALERT_QUEUE_BACKLOG", 100),
        "job_failures_per_hour": _env_num("PLATFORM_ALERT_JOB_FAILURES_PER_HOUR", 5),
        "ai_failures_per_hour": _env_num("PLATFORM_ALERT_AI_FAILURES_PER_HOUR", 5),
        "disk_used_pct": _env_num("PLATFORM_ALERT_DISK_USED_PCT", 90),
        "memory_used_pct": _env_num("PLATFORM_ALERT_MEMORY_USED_PCT", 95),
        "stale_running_job_hours": _env_num("PLATFORM_STALE_RUNNING_JOB_HOURS", 6),
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _parse_time(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _failure(exc: BaseException) -> str:
    return type(exc).__name__  # never the message: it can contain a DSN or host


async def _reset(db: AsyncSession) -> None:
    """A failed statement aborts the PostgreSQL transaction; roll back (read-only: nothing pending)
    so the remaining sections are still checked instead of all failing together."""
    try:
        await db.rollback()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- individual checks

async def check_database(db: AsyncSession) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        await db.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        await _reset(db)
        return {"status": UNAVAILABLE, "error": _failure(exc), "checked_at": _iso(_now())}
    return {"status": HEALTHY, "latency_ms": round((time.perf_counter() - started) * 1000, 1), "checked_at": _iso(_now())}


async def check_redis() -> dict[str, Any]:
    from ..core.redis_manager import redis_manager

    checked = _iso(_now())
    if not redis_manager.is_available or redis_manager.client is None:
        return {"status": UNAVAILABLE, "error": "Redis client not connected", "checked_at": checked}
    started = time.perf_counter()
    try:
        await asyncio.wait_for(redis_manager.client.ping(), 2.0)
        latency = round((time.perf_counter() - started) * 1000, 1)
        info = await asyncio.wait_for(redis_manager.client.info("memory"), 2.0)
    except Exception as exc:  # noqa: BLE001
        return {"status": UNAVAILABLE, "error": _failure(exc), "checked_at": checked}
    used, peak, maxmem = info.get("used_memory"), info.get("used_memory_peak"), info.get("maxmemory")
    result: dict[str, Any] = {
        "status": HEALTHY, "latency_ms": latency, "checked_at": checked,
        "used_memory_bytes": used, "used_memory_human": info.get("used_memory_human"),
        "peak_memory_bytes": peak, "max_memory_bytes": maxmem or None,
    }
    if maxmem and used:
        pct = round(used / maxmem * 100, 1)
        result["memory_used_pct"] = pct
        if pct >= 90:
            result["status"] = DEGRADED
    return result


def _ping_celery(timeout: float) -> Optional[dict[str, Any]]:
    from ..celery_app import celery_app

    inspector = celery_app.control.inspect(timeout=timeout)
    return inspector.ping() if inspector is not None else None


async def check_workers(redis_status: dict[str, Any]) -> dict[str, Any]:
    """Celery workers by ``inspect ping``; plain-process workers by their Redis heartbeat.

    A worker is healthy when ANY reliable source confirms it: a ping reply or a fresh heartbeat.
    A missing/old heartbeat alone never marks a worker down when its ping answered.
    """
    from ..core.config import settings
    from ..core.redis_manager import redis_manager

    now = _now()
    checked = _iso(now)
    # Environment-aware: e.g. the development stack starts the live workers only with
    # ``--profile live`` and lists just the workers it runs in these two variables.
    expected = _env_list("PLATFORM_EXPECTED_CELERY_WORKERS", DEFAULT_CELERY_WORKERS)
    expected_live = set(_env_list("PLATFORM_EXPECTED_LIVE_WORKERS", LIVE_HEARTBEAT_ROLES))
    ping_ok = True
    try:
        replies = await asyncio.to_thread(_ping_celery, 1.5) or {}
    except Exception as exc:  # noqa: BLE001
        replies, ping_ok = {}, False
        logger.warning("Celery ping failed: %s", _failure(exc))
    responding = {name.split("@", 1)[0] for name in replies}

    heartbeats: dict[str, Optional[dict]] = {}
    heartbeat_ok = redis_status.get("status") in (HEALTHY, DEGRADED) and redis_manager.client is not None
    if heartbeat_ok:
        try:
            from .live.live_event_bus import LiveEventBus

            heartbeats = await LiveEventBus(redis_manager.client).get_health_many(LIVE_HEARTBEAT_ROLES)
            raw = await redis_manager.client.get(ALERT_WORKER_KEY)
            heartbeats["alert_worker"] = {"heartbeat_at": raw.decode() if isinstance(raw, bytes) else raw} if raw else None
            raw = await redis_manager.client.get(DISPATCHER_KEY)
            heartbeats["backtest_dispatcher"] = {"heartbeat_at": raw.decode() if isinstance(raw, bytes) else raw} if raw else None
        except Exception as exc:  # noqa: BLE001
            heartbeat_ok = False
            logger.warning("Worker heartbeat read failed: %s", _failure(exc))

    workers: list[dict[str, Any]] = []
    known = tuple(dict.fromkeys((*expected, *DEFAULT_CELERY_WORKERS)))
    for prefix in known:
        is_expected = prefix in expected
        if prefix in responding:
            status = HEALTHY
        elif not is_expected:
            status = NOT_DEPLOYED
        else:
            status = NOT_REPORTING if ping_ok else UNAVAILABLE
        workers.append({"name": prefix, "kind": "celery", "source": "inspect ping", "status": status,
                        "responding": prefix in responding, "expected": is_expected,
                        "last_heartbeat_at": None, "checked_at": checked})
    for name in sorted(responding - set(known)):
        workers.append({"name": name, "kind": "celery", "source": "inspect ping", "status": HEALTHY,
                        "responding": True, "expected": False, "last_heartbeat_at": None, "checked_at": checked})

    live_ttl = max(5, int(getattr(settings, "live_worker_health_ttl_seconds", 90) or 90))
    alert_ttl = max(10, int(getattr(settings, "alert_worker_heartbeat_ttl_seconds", 30) or 30))
    ttls = {"alert_worker": alert_ttl, "backtest_dispatcher": DISPATCHER_TTL_SECONDS}
    for role in (*LIVE_HEARTBEAT_ROLES, "alert_worker", "backtest_dispatcher"):
        ttl = ttls.get(role, live_ttl)
        beat = heartbeats.get(role) if heartbeat_ok else None
        at = _parse_time((beat or {}).get("heartbeat_at"))
        confirmed_by_ping = role in responding
        is_expected = role in expected_live or role not in LIVE_HEARTBEAT_ROLES
        if not is_expected and not confirmed_by_ping and beat is None:
            status = NOT_DEPLOYED  # not run here and not reporting (key absent or unreadable)
        elif not heartbeat_ok:
            status = HEALTHY if confirmed_by_ping else UNAVAILABLE
        elif confirmed_by_ping:
            status = HEALTHY
        elif beat is None:
            status = NOT_REPORTING  # heartbeat key expired (its own TTL)
        elif at is not None and (now - at).total_seconds() > ttl:
            status = STALE
        else:
            reported = str((beat or {}).get("status") or "").upper()
            status = DEGRADED if reported in {"DEGRADED", "ERROR"} else HEALTHY
        workers.append({
            "name": role, "kind": "process", "source": "redis heartbeat", "status": status,
            "responding": confirmed_by_ping, "expected": is_expected, "last_heartbeat_at": _iso(at), "heartbeat_ttl_seconds": ttl,
            "reported_status": (beat or {}).get("status"), "checked_at": checked,
        })
    counts = {s: sum(1 for w in workers if w["status"] == s) for s in {w["status"] for w in workers}}
    return {"ping_available": ping_ok, "heartbeats_available": heartbeat_ok, "workers": workers, "counts": counts,
            "not_deployed": [w["name"] for w in workers if w["status"] == NOT_DEPLOYED], "checked_at": checked}


async def check_jobs(db: AsyncSession) -> dict[str, Any]:
    now = _now()
    limits = thresholds()
    try:
        by_status = {str(s or "unknown").lower(): int(c) for s, c in (await db.execute(text(
            "SELECT LOWER(COALESCE(status, 'unknown')), COUNT(*) FROM job_status GROUP BY 1"))).all()}
        recent = (await db.execute(text("""
            SELECT
              COUNT(*) FILTER (WHERE LOWER(status) IN ('failed','error') AND COALESCE(completed_at, updated_at, created_at) >= :hour),
              COUNT(*) FILTER (WHERE LOWER(status) IN ('failed','error') AND COALESCE(completed_at, updated_at, created_at) >= :day),
              COUNT(*) FILTER (WHERE LOWER(status) IN ('failed','error') AND COALESCE(retry_count, 0) > 0 AND COALESCE(completed_at, updated_at, created_at) >= :day),
              COUNT(*) FILTER (WHERE LOWER(status) = 'running' AND COALESCE(started_at, created_at) < :stale)
            FROM job_status
        """), {"hour": now - timedelta(hours=1), "day": now - timedelta(days=1),
               "stale": now - timedelta(hours=limits["stale_running_job_hours"])})).one()
    except Exception as exc:  # noqa: BLE001
        await _reset(db)
        return {"status": UNAVAILABLE, "error": _failure(exc), "checked_at": _iso(now)}
    failed_hour, failed_day, retry_failed_day, stale_running = (int(v or 0) for v in recent)
    status = HEALTHY
    if stale_running:
        status = DEGRADED
    if failed_hour >= limits["job_failures_per_hour"]:
        status = UNHEALTHY
    return {
        "status": status, "checked_at": _iso(now),
        "pending": by_status.get("pending", 0) + by_status.get("queued", 0),
        "running": by_status.get("running", 0) + by_status.get("processing", 0),
        "retrying": by_status.get("retry", 0),
        "failed_total": by_status.get("failed", 0) + by_status.get("error", 0),
        "failed_last_hour": failed_hour, "failed_last_24h": failed_day, "retry_failures_last_24h": retry_failed_day,
        "stale_running": stale_running, "by_status": by_status,
    }


async def check_queues(redis_status: dict[str, Any]) -> dict[str, Any]:
    from ..core.redis_manager import redis_manager

    checked = _iso(_now())
    if redis_status.get("status") not in (HEALTHY, DEGRADED) or redis_manager.client is None:
        return {"status": UNAVAILABLE, "error": "Redis unavailable", "queues": {}, "checked_at": checked}
    limit = thresholds()["queue_backlog"]
    depths: dict[str, int] = {}
    try:
        for queue in _env_list("PLATFORM_MONITORED_QUEUES", DEFAULT_QUEUES):
            depths[queue] = int(await redis_manager.client.llen(queue) or 0)
    except Exception as exc:  # noqa: BLE001
        return {"status": UNAVAILABLE, "error": _failure(exc), "queues": depths, "checked_at": checked}
    backlogged = sorted(q for q, d in depths.items() if d >= limit)
    return {"status": DEGRADED if backlogged else HEALTHY, "queues": depths, "backlogged": backlogged,
            "backlog_threshold": int(limit), "total": sum(depths.values()), "checked_at": checked,
            "note": "Depth of the Celery Redis list per queue (messages waiting, not in progress)."}


async def check_ai(db: AsyncSession, provider_router: Any) -> dict[str, Any]:
    from ..db.models.ai_usage import AIUsageLog

    now = _now()
    checked = _iso(now)
    providers: list[dict[str, Any]] = []
    try:
        if provider_router is not None:
            primary = provider_router.plan()
            providers = [{"name": p.name, "model": p.model, "configured": bool(p.is_configured()),
                          "default_primary": bool(primary) and primary[0] is p} for p in provider_router.providers]
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI provider overview failed: %s", _failure(exc))
    try:
        since = now - timedelta(hours=1)
        rows = (await db.execute(
            select(AIUsageLog.provider, AIUsageLog.status, func.count(), func.max(AIUsageLog.created_at))
            .where(AIUsageLog.created_at >= since).group_by(AIUsageLog.provider, AIUsageLog.status)
        )).all()
        errors = (await db.execute(
            select(AIUsageLog.provider, AIUsageLog.feature, AIUsageLog.error_kind, AIUsageLog.created_at)
            .where(AIUsageLog.status == "failed", AIUsageLog.created_at >= now - timedelta(days=1))
            .order_by(AIUsageLog.created_at.desc()).limit(10)
        )).all()
    except Exception as exc:  # noqa: BLE001
        await _reset(db)
        return {"status": UNAVAILABLE, "error": _failure(exc), "providers": providers, "checked_at": checked}
    per_provider: dict[str, dict[str, int]] = {}
    for provider, status, count, _last in rows:
        per_provider.setdefault(str(provider or "unknown"), {})[str(status)] = int(count)
    failed = sum(v.get("failed", 0) for v in per_provider.values())
    success = sum(v.get("success", 0) for v in per_provider.values())
    configured = [p for p in providers if p["configured"]]
    if providers and not configured:
        status = NOT_CONFIGURED
    elif failed >= thresholds()["ai_failures_per_hour"] and success == 0:
        status = UNHEALTHY
    elif failed:
        status = DEGRADED
    else:
        status = HEALTHY if configured else UNAVAILABLE
    return {
        "status": status, "checked_at": checked, "providers": providers,
        "last_hour": {"success": success, "failed": failed, "by_provider": per_provider},
        "recent_errors": [{"provider": r[0], "feature": r[1], "error_kind": r[2], "at": _iso(r[3])} for r in errors],
    }


async def check_market_data(db: AsyncSession) -> dict[str, Any]:
    from ..db.models import MarketDataSyncConfig, MarketDataSyncRun

    checked = _iso(_now())
    try:
        last_success = (await db.execute(select(func.max(MarketDataSyncRun.finished_at)).where(
            MarketDataSyncRun.status.in_(SYNC_SUCCESS)))).scalar_one_or_none()
        last_failure = (await db.execute(select(func.max(MarketDataSyncRun.finished_at)).where(
            MarketDataSyncRun.status.in_(SYNC_FAILED)))).scalar_one_or_none()
        active = MarketDataSyncConfig.is_archived.is_(False)
        enabled = int((await db.execute(select(func.count()).select_from(MarketDataSyncConfig).where(
            active, MarketDataSyncConfig.enabled.is_(True)))).scalar() or 0)
        failing = int((await db.execute(select(func.count()).select_from(MarketDataSyncConfig).where(
            active, MarketDataSyncConfig.enabled.is_(True), MarketDataSyncConfig.last_status.in_(SYNC_FAILED)))).scalar() or 0)
    except Exception as exc:  # noqa: BLE001
        await _reset(db)
        return {"status": UNAVAILABLE, "error": _failure(exc), "checked_at": checked}
    if not enabled:
        status = NOT_CONFIGURED
    elif failing:
        status = UNHEALTHY if failing == enabled else DEGRADED
    elif last_success is None or (_now() - _parse_time(last_success)).total_seconds() > 36 * 3600:
        status = STALE  # the daily batch should have succeeded within ~a day and a half
    else:
        status = HEALTHY
    return {"status": status, "checked_at": checked, "enabled_feeds": enabled, "failing_feeds": failing,
            "last_successful_sync_at": _iso(last_success), "last_failed_sync_at": _iso(last_failure)}


async def check_email(db: AsyncSession) -> dict[str, Any]:
    from ..db.models import Notification
    from .email_service import is_email_enabled

    checked = _iso(_now())
    try:
        enabled = bool(is_email_enabled())
    except Exception:  # noqa: BLE001
        enabled = False
    try:
        since = _now() - timedelta(days=1)
        row = (await db.execute(select(
            func.count().filter(Notification.email_error.is_not(None)),
            func.count().filter(Notification.email_sent.is_(True)),
            func.max(Notification.created_at).filter(Notification.email_error.is_not(None)),
        ).where(Notification.created_at >= since))).one()
    except Exception as exc:  # noqa: BLE001
        await _reset(db)
        return {"status": UNAVAILABLE, "error": _failure(exc), "enabled": enabled, "checked_at": checked}
    failures, sent = int(row[0] or 0), int(row[1] or 0)
    status = NOT_CONFIGURED if not enabled else (DEGRADED if failures else HEALTHY)
    return {"status": status, "checked_at": checked, "enabled": enabled, "failures_last_24h": failures,
            "sent_last_24h": sent, "last_failure_at": _iso(row[2]),
            "note": "Notification emails only. A failure is an SMTP send error or unready SMTP recorded in "
                    "notifications.email_error (error class only); emails skipped by user preferences are not failures. "
                    "OTP, account-recovery and login-alert emails are not recorded here."}


def check_server() -> dict[str, Any]:
    """Disk and memory of the container running THIS API process (not the Docker host, and not
    the worker, database or Redis containers), where the OS exposes them."""
    checked = _iso(_now())
    limits = thresholds()
    result: dict[str, Any] = {
        "scope": "api_container", "checked_at": checked,
        "note": "API container only. Inside Docker the memory figure is the container's view; database, Redis and "
                "worker containers are not measured here. Use host monitoring for whole-server capacity.",
    }
    try:
        usage = shutil.disk_usage(os.path.abspath(os.sep))
        result["disk"] = {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free,
                          "used_pct": round(usage.used / usage.total * 100, 1) if usage.total else None}
    except Exception as exc:  # noqa: BLE001
        result["disk"] = {"status": UNAVAILABLE, "error": _failure(exc)}
    memory: dict[str, Any] = {"status": UNAVAILABLE, "error": "Not supported on this OS"}
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            info = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in fh if line.split()[1:2]}
        total, available = info.get("MemTotal"), info.get("MemAvailable")
        if total and available is not None:
            memory = {"total_bytes": total, "available_bytes": available, "used_pct": round((total - available) / total * 100, 1)}
    except OSError:
        pass
    result["memory"] = memory
    try:
        result["load_average"] = [round(v, 2) for v in os.getloadavg()]
    except (AttributeError, OSError):
        result["load_average"] = None
    disk_pct = (result.get("disk") or {}).get("used_pct")
    mem_pct = memory.get("used_pct")
    if disk_pct is None and mem_pct is None:
        result["status"] = UNAVAILABLE
    elif (disk_pct or 0) >= limits["disk_used_pct"] or (mem_pct or 0) >= limits["memory_used_pct"]:
        result["status"] = UNHEALTHY
    else:
        result["status"] = HEALTHY
    return result


# ---------------------------------------------------------------- snapshot + alerts

def _overall(sections: dict[str, dict[str, Any]]) -> str:
    states = {s.get("status") for s in sections.values()}
    if UNHEALTHY in states or (sections.get("database", {}).get("status") == UNAVAILABLE):
        return UNHEALTHY
    if states & {DEGRADED, STALE, NOT_REPORTING, UNAVAILABLE}:
        return DEGRADED
    return HEALTHY


async def build_snapshot(db: AsyncSession, provider_router: Any = None) -> dict[str, Any]:
    started = time.perf_counter()
    database = await check_database(db)
    redis = await check_redis()
    workers = await check_workers(redis)
    worker_states = {w["status"] for w in workers["workers"]} - {NOT_DEPLOYED}
    workers["status"] = (UNAVAILABLE if not workers["ping_available"] and not workers["heartbeats_available"]
                         else UNHEALTHY if NOT_REPORTING in worker_states
                         else DEGRADED if worker_states & {STALE, DEGRADED, UNAVAILABLE} else HEALTHY)
    sections = {
        "database": database,
        "redis": redis,
        "workers": workers,
        "jobs": await check_jobs(db),
        "queues": await check_queues(redis),
        "ai": await check_ai(db, provider_router),
        "market_data": await check_market_data(db),
        "email": await check_email(db),
        "server": check_server(),
    }
    sections["api"] = {"status": HEALTHY, "checked_at": _iso(_now()),
                       "response_ms": round((time.perf_counter() - started) * 1000, 1),
                       "note": "This API instance served the request; response_ms is the time to gather this snapshot. "
                               "A complete API outage cannot be reported by the API itself: configure an external "
                               "uptime monitor on /health (see docs/operations/platform-monitoring.md)."}
    snapshot = {"generated_at": _iso(_now()), "overall": _overall(sections), "thresholds": thresholds(), **sections}
    snapshot["alerts"] = alert_conditions(snapshot)
    return snapshot


def alert_conditions(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Active alert conditions (key, severity, title, message) derived from a snapshot."""
    out: list[dict[str, Any]] = []

    def add(key: str, severity: str, title: str, message: str) -> None:
        out.append({"key": key, "severity": severity, "title": title, "message": message})

    if snapshot.get("database", {}).get("status") == UNAVAILABLE:
        add("database_unavailable", "critical", "Database unavailable", "PostgreSQL did not answer the health query.")
    if snapshot.get("redis", {}).get("status") == UNAVAILABLE:
        add("redis_unavailable", "critical", "Redis unavailable", "Redis did not answer PING; queues and live heartbeats are affected.")
    for worker in snapshot.get("workers", {}).get("workers", []):
        if worker["status"] in (NOT_REPORTING, STALE):
            add(f"worker:{worker['name']}", "warning", f"Worker {worker['name']} not reporting",
                f"{worker['name']} is {worker['status'].replace('_', ' ')} ({worker['source']}).")
    for queue in snapshot.get("queues", {}).get("backlogged", []) or []:
        depth = snapshot["queues"]["queues"].get(queue)
        add(f"queue_backlog:{queue}", "warning", f"Queue backlog: {queue}", f"{depth} messages waiting in queue {queue}.")
    jobs = snapshot.get("jobs", {})
    if jobs.get("status") == UNHEALTHY:
        add("job_failures", "warning", "Repeated background job failures", f"{jobs.get('failed_last_hour')} jobs failed in the last hour.")
    ai = snapshot.get("ai", {})
    if ai.get("status") in (UNHEALTHY, NOT_CONFIGURED):
        add("ai_provider_unavailable", "warning", "AI provider unavailable",
            "No AI provider is configured." if ai.get("status") == NOT_CONFIGURED
            else f"{ai.get('last_hour', {}).get('failed')} AI requests failed in the last hour with no success.")
    md = snapshot.get("market_data", {})
    if md.get("status") in (UNHEALTHY, DEGRADED):
        add("market_sync_failed", "warning", "Market data synchronization failing", f"{md.get('failing_feeds')} enabled feed(s) are in a failed state.")
    elif md.get("status") == STALE:
        add("market_sync_stale", "warning", "Market data synchronization stale", "No successful history sync in the last 36 hours.")
    if snapshot.get("server", {}).get("status") == UNHEALTHY:
        add("storage_threshold", "warning", "Server storage or memory threshold exceeded",
            f"Disk {snapshot['server'].get('disk', {}).get('used_pct')}% / memory {snapshot['server'].get('memory', {}).get('used_pct')}% used.")
    return out


ALERT_TYPE = "PLATFORM_ALERT"
ALERT_ENTITY = "platform_alert"


async def dispatch_alerts(db: AsyncSession, conditions: list[dict[str, Any]], *, cooldown_seconds: Optional[int] = None) -> dict[str, int]:
    """Notify every active admin once per condition per cooldown, via the existing NotificationService.

    A per-process-safe PostgreSQL advisory lock serialises evaluators (API + worker), and an
    existing notification for the same condition inside the cooldown suppresses a repeat.
    Caller commits.
    """
    from ..db.models import Notification, User
    from .notification_service import NotificationService

    if not conditions:
        return {"sent": 0, "suppressed": 0}
    cooldown = int(cooldown_seconds if cooldown_seconds is not None else _env_num("PLATFORM_ALERT_COOLDOWN_SECONDS", 3600))
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('platform-monitoring-alerts'))"))
    admins = [row[0] for row in (await db.execute(select(User.id).where(func.lower(User.role) == "admin"))).all()]
    since = _now() - timedelta(seconds=cooldown)
    recent = {(str(uid), key) for uid, key in (await db.execute(
        select(Notification.user_id, Notification.entity_id).where(
            Notification.type == ALERT_TYPE, Notification.created_at >= since,
            Notification.entity_id.in_([c["key"] for c in conditions]))
    )).all()}
    sent = suppressed = 0
    for condition in conditions:
        for admin_id in admins:
            if (str(admin_id), condition["key"]) in recent:
                suppressed += 1
                continue
            await NotificationService.create_notification(
                db, str(admin_id), condition["title"], condition["message"], ALERT_TYPE,
                severity=condition["severity"], entity_type=ALERT_ENTITY, entity_id=condition["key"],
                action_url="/admin/platform-operations", metadata={"condition": condition["key"]}, send_email=False,
            )
            sent += 1
    return {"sent": sent, "suppressed": suppressed}


async def evaluate_and_alert(db: AsyncSession, provider_router: Any = None) -> dict[str, Any]:
    snapshot = await build_snapshot(db, provider_router)
    if snapshot["database"]["status"] == UNAVAILABLE:
        logger.error("Platform monitor: database unavailable; alerts cannot be stored")
        return {"overall": snapshot["overall"], "sent": 0, "suppressed": 0}
    result = await dispatch_alerts(db, snapshot["alerts"])
    await db.commit()
    return {"overall": snapshot["overall"], **result}
