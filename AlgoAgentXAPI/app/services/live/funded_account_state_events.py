"""Durable delivery of funded account-state events and the derived Redis snapshot (Phase 1B).

    PostgreSQL (authoritative)            Redis (derived, reconstructible)
    funded_broker_account_states  --+
    funded_account_state_events   --+--relay-->  stream funded:account_state_events
       (outbox, same transaction)                   |  consumer group funded-account-state-cache
                                                    v
                                     hash funded:account_state:<broker_account_id>
                                       v=<state_version> data=<json> cached_at=<iso>

* Relay: unpublished outbox rows, oldest first, FOR UPDATE SKIP LOCKED (safe with several
  workers). XADD, then mark published in the same DB transaction. A crash between the two
  re-publishes the row (at-least-once). When Redis is down the row stays unpublished with a
  backoff; nothing is lost and later rows of the batch are not published ahead of it.
* Consumer: reuses LiveEventBus (consumer group, XAUTOCLAIM of idle pending messages, XACK).
  Messages are acked only after the snapshot write; a crash before the ack redelivers.
* Version-aware write: a Lua compare-and-set writes only when the incoming state_version is
  greater than the stored one, so duplicates and out-of-order events are no-ops.
* Recovery: if the marker key is missing (Redis flushed/restarted without persistence) every
  account snapshot is rebuilt from PostgreSQL with the same compare-and-set; orphan keys are
  removed. Readers fall back to PostgreSQL on a miss.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import delete, select
from sqlalchemy.orm import noload

from ...core.config import settings
from ...db.models import FundedAccountStateEvent, FundedBrokerAccountState
from .funded_account_state_service import account_state_schema_ready, build_state_snapshot
from .live_event_bus import LiveEventBus, json_dumps, worker_identity

logger = logging.getLogger(__name__)

STREAM = "funded:account_state_events"
GROUP = "funded-account-state-cache"
KEY_PREFIX = "funded:account_state:"
META_KEY = "funded:account_state:_meta"
STREAM_MAXLEN = 100000
PUBLISHED_RETENTION = timedelta(days=7)

# KEYS[1]=snapshot key; ARGV: version, json, cached_at. Returns 1 if written, 0 if not newer.
_CAS_LUA = """
local cur = redis.call('HGET', KEYS[1], 'v')
if cur and tonumber(cur) >= tonumber(ARGV[1]) then return 0 end
redis.call('HSET', KEYS[1], 'v', ARGV[1], 'data', ARGV[2], 'cached_at', ARGV[3])
return 1
"""


def snapshot_key(broker_account_id: Any) -> str:
    return f"{KEY_PREFIX}{broker_account_id}"


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- Redis snapshot


async def write_snapshot(redis, snapshot: dict[str, Any]) -> bool:
    """Version-aware write. True if stored, False if Redis already holds this or a newer version."""
    version = int(snapshot["state_version"])
    body = {k: v for k, v in snapshot.items() if k not in ("event_type", "detail")}
    written = await redis.eval(_CAS_LUA, 1, snapshot_key(snapshot["broker_account_id"]),
                               version, json_dumps(body), _now().isoformat())
    return bool(int(written or 0))


async def read_snapshot(redis, broker_account_id: Any) -> dict[str, Any] | None:
    raw = await redis.hgetall(snapshot_key(broker_account_id))
    if not raw:
        return None
    fields = {_text(k): _text(v) for k, v in raw.items()}
    try:
        data = json.loads(fields["data"])
    except (KeyError, ValueError):
        return None
    data["snapshot_cached_at"] = fields.get("cached_at")
    return data if int(data.get("state_version") or 0) == int(fields.get("v") or -1) else None


async def load_account_snapshot(db, redis, broker_account_id: Any) -> dict[str, Any] | None:
    """Redis first; on miss or Redis error read PostgreSQL and repopulate (never older)."""
    if redis is not None:
        try:
            cached = await read_snapshot(redis, broker_account_id)
            if cached is not None:
                return cached
        except Exception as exc:
            logger.warning("FUNDED_STATE_CACHE_READ_FAILED error_type=%s", type(exc).__name__)
    state = (await db.execute(select(FundedBrokerAccountState)
                              .options(noload(FundedBrokerAccountState.broker_account), noload(FundedBrokerAccountState.profile))
                              .where(FundedBrokerAccountState.broker_account_id == broker_account_id))).unique().scalar_one_or_none()
    if state is None:
        return None
    snapshot = build_state_snapshot(state)
    if redis is not None:
        try:
            await write_snapshot(redis, snapshot)
        except Exception:
            pass
    return snapshot


async def rebuild_snapshots(session_factory, redis, *, batch: int = 500) -> dict[str, int]:
    """Rebuild every account snapshot from PostgreSQL (safe to run at any time, concurrently)."""
    stats = {"accounts": 0, "written": 0, "orphans_removed": 0}
    live_keys: set[str] = set()
    last_id = None
    async with session_factory() as db:
        while True:
            stmt = (select(FundedBrokerAccountState)
                    .options(noload(FundedBrokerAccountState.broker_account), noload(FundedBrokerAccountState.profile))
                    .order_by(FundedBrokerAccountState.id).limit(batch))
            if last_id is not None:
                stmt = stmt.where(FundedBrokerAccountState.id > last_id)
            rows = (await db.execute(stmt)).unique().scalars().all()
            if not rows:
                break
            for state in rows:
                snapshot = build_state_snapshot(state)
                live_keys.add(snapshot_key(state.broker_account_id))
                stats["accounts"] += 1
                stats["written"] += int(await write_snapshot(redis, snapshot))
            last_id = rows[-1].id
        await db.rollback()
    async for raw in redis.scan_iter(match=f"{KEY_PREFIX}*", count=500):
        key = _text(raw)
        if key != META_KEY and key not in live_keys:
            # Re-check in PostgreSQL: the account may have been assigned during the scan.
            account_id = key[len(KEY_PREFIX):]
            async with session_factory() as db:
                exists = (await db.execute(select(FundedBrokerAccountState.id).where(
                    FundedBrokerAccountState.broker_account_id == account_id))).scalar_one_or_none()
            if exists is None:
                stats["orphans_removed"] += int(await redis.delete(key) or 0)
    await redis.set(META_KEY, json_dumps({"rebuilt_at": _now().isoformat(), **stats}))
    return stats


async def ensure_snapshots_present(session_factory, redis) -> dict[str, int] | None:
    """Rebuild when the marker is missing: first start, FLUSH, or a restart without persistence."""
    if await redis.exists(META_KEY):
        return None
    stats = await rebuild_snapshots(session_factory, redis)
    logger.info("FUNDED_STATE_CACHE_REBUILT accounts=%s written=%s orphans=%s",
                stats["accounts"], stats["written"], stats["orphans_removed"])
    return stats


# --------------------------------------------------------------------------- outbox relay


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(300, 2 ** min(attempts, 8)))


async def relay_once(session_factory, redis, *, batch: int = 100) -> dict[str, int]:
    stats = {"published": 0, "failed": 0}
    now = _now()
    async with session_factory() as db:
        rows = (await db.execute(
            select(FundedAccountStateEvent)
            .where(FundedAccountStateEvent.published_at.is_(None))
            .order_by(FundedAccountStateEvent.created_at, FundedAccountStateEvent.state_version)
            .limit(batch).with_for_update(skip_locked=True)
        )).scalars().all()
        for row in rows:
            if row.next_attempt_at is not None and row.next_attempt_at > now:
                break  # keep per-account order: never publish later events ahead of a backed-off one
            envelope = {"event_id": str(row.id), "event_type": row.event_type, "state_version": int(row.state_version),
                        "broker_account_id": str(row.broker_account_id), "user_id": str(row.user_id),
                        "account_state_id": str(row.account_state_id), "snapshot": row.payload}
            row.publish_attempts = int(row.publish_attempts or 0) + 1
            try:
                message_id = await redis.xadd(STREAM, {"data": json_dumps(envelope)},
                                              maxlen=STREAM_MAXLEN, approximate=True)
            except Exception as exc:
                row.last_error = type(exc).__name__
                row.next_attempt_at = now + _backoff(row.publish_attempts)
                stats["failed"] += 1
                logger.warning("FUNDED_STATE_EVENT_PUBLISH_DEFERRED event=%s error_type=%s", row.id, type(exc).__name__)
                break
            row.published_at, row.stream_message_id, row.last_error = now, _text(message_id), None
            stats["published"] += 1
        await db.commit()
    return stats


async def purge_published(session_factory, *, older_than: timedelta = PUBLISHED_RETENTION) -> int:
    async with session_factory() as db:
        result = await db.execute(delete(FundedAccountStateEvent).where(
            FundedAccountStateEvent.published_at.is_not(None),
            FundedAccountStateEvent.published_at < _now() - older_than))
        await db.commit()
        return int(result.rowcount or 0)


# --------------------------------------------------------------------------- consumer


async def handle_message(redis, payload: dict[str, Any]) -> str:
    """Apply one stream message. Returns APPLIED, IGNORED (dup/older) or POISON (malformed)."""
    snapshot = payload.get("snapshot") if isinstance(payload, dict) else None
    try:
        if not isinstance(snapshot, dict) or int(snapshot["state_version"]) != int(payload["state_version"]) \
                or str(snapshot["broker_account_id"]) != str(payload["broker_account_id"]):
            return "POISON"
    except (KeyError, TypeError, ValueError):
        return "POISON"
    return "APPLIED" if await write_snapshot(redis, snapshot) else "IGNORED"


async def consume_once(bus: LiveEventBus, consumer: str, *, count: int = 100, block_ms: int = 500) -> dict[str, int]:
    stats = {"applied": 0, "ignored": 0, "poison": 0}
    await bus.ensure_group(STREAM, GROUP)
    messages = await bus.reclaim_pending(stream=STREAM, group=GROUP, consumer=consumer, count=count)
    messages += await bus.read_group(stream=STREAM, group=GROUP, consumer=consumer, count=count, block_ms=block_ms)
    for message in messages:
        outcome = await handle_message(bus.redis, message.payload)  # raises on Redis error: no ack
        if outcome == "POISON":
            logger.error("FUNDED_STATE_EVENT_MALFORMED message=%s", message.message_id)
        stats[outcome.lower()] += 1
        await bus.ack(STREAM, GROUP, message.message_id)
    return stats


# --------------------------------------------------------------------------- worker


class FundedAccountStateWorker:
    """One cycle = cache recovery check, outbox relay, stream consumption. Hosted by the reconcile worker."""

    def __init__(self, session_factory, redis_provider: Callable[[], Any], *, consumer: str | None = None):
        self.session_factory = session_factory
        self.redis_provider = redis_provider
        self.consumer = consumer or worker_identity("funded-account-state")
        self._last_purge = 0.0

    async def run_once(self) -> dict[str, Any]:
        async with self.session_factory() as db:
            ready = await account_state_schema_ready(db)
            await db.rollback()
        if not ready:
            return {"skipped": "schema_not_migrated"}
        redis = self.redis_provider()
        if redis is None:
            return {"skipped": "redis_unavailable"}  # outbox rows wait in PostgreSQL
        result: dict[str, Any] = {"rebuild": await ensure_snapshots_present(self.session_factory, redis)}
        result["relay"] = await relay_once(self.session_factory, redis)
        result["consume"] = await consume_once(LiveEventBus(redis), self.consumer, block_ms=200)
        loop_time = asyncio.get_running_loop().time()
        if loop_time - self._last_purge > 3600:
            self._last_purge = loop_time
            result["purged"] = await purge_published(self.session_factory)
        return result

    async def run_forever(self, stop: asyncio.Event) -> None:
        delay = 1.0
        while not stop.is_set():
            try:
                await self.run_once()
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                delay = min(30.0, delay * 2)
                logger.warning("FUNDED_STATE_WORKER_CYCLE_FAILED error_type=%s retry_in=%.0fs", type(exc).__name__, delay)
            interval = max(1.0, float(getattr(settings, "funded_account_state_events_interval_seconds", 2) or 2))
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(interval, delay))
            except asyncio.TimeoutError:
                pass
