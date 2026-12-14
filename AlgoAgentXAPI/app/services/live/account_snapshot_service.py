"""Timestamped broker account financial snapshots (balance/equity/PnL).

Runs inside the existing reconcile worker, never in the order hot path or an
HTTP request. Values are copied only from verified broker fields; a missing
value stays missing (no balance-as-equity substitution here). Risk sizing is
not affected: capital_service keeps reading its existing sources.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
from datetime import datetime, timezone, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import DateTime, bindparam, cast, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB

from ...core.config import settings
from ...db.models import BrokerAccount, StrategyDeployment

logger = logging.getLogger(__name__)

SNAPSHOT_FIELDS = (
    "balance", "account_equity", "account_equity_source", "free_margin", "open_gross_pnl",
    "open_net_pnl", "today_net_pnl", "today_gross_pnl", "today_fees", "today_pnl",
    "today_trades_count", "positions_count", "pnl_day_boundary", "currency",
)


# funded_broker_account_states.last_verified_* are Numeric(20, 8). Comparing a broker
# value with more fractional digits (TradeLocker returns JSON floats) against the
# stored value must happen at the storage scale, with PostgreSQL's rounding rule.
MONEY_QUANTUM = Decimal("0.00000001")


def quantize_money(value: Any) -> Decimal | None:
    """Canonical storage-scale Decimal for a broker money value; None when not a finite number."""
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not parsed.is_finite():
        return None
    return parsed.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def canonical_observation_time(value: Any) -> datetime | None:
    """UTC, microsecond precision (PostgreSQL timestamptz precision)."""
    if isinstance(value, datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    else:
        parsed = _parse(value)
    return None if parsed is None else parsed.astimezone(timezone.utc)


def observation_fingerprint(broker_account_id: Any, snapshot_at: Any, balance: Any, equity: Any) -> str | None:
    """Deterministic identity of one broker financial observation.

    Computed identically from metadata_json['account_snapshot'] and from the funded
    account state's (broker_snapshot_at, last_verified_balance, last_verified_equity),
    so both sides can prove they hold the *same* observation without a new column and
    without depending on two services generating equal timestamps independently.
    """
    at = canonical_observation_time(snapshot_at)
    bal, eq = quantize_money(balance), quantize_money(equity)
    if broker_account_id in (None, "") or at is None or bal is None or eq is None:
        return None
    raw = f"{str(broker_account_id).lower()}|{at.isoformat(timespec='microseconds')}|{format(bal, 'f')}|{format(eq, 'f')}"
    return "obs_" + hashlib.sha256(raw.encode("ascii")).hexdigest()[:32]


def runtime_identity() -> dict[str, Any]:
    """Build/worker identity for diagnostics. Never contains credentials."""
    return {
        "build": os.getenv("APP_BUILD_VERSION") or os.getenv("GIT_SHA") or os.getenv("IMAGE_TAG") or "unknown",
        "service_role": os.getenv("SERVICE_ROLE") or "api",
        "host": socket.gethostname(),
        "pid": os.getpid(),
    }


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def build_account_snapshot(info: dict[str, Any], *, provider: str, now: datetime | None = None) -> dict[str, Any] | None:
    """Normalize an adapter get_account_info() result into a stored snapshot."""
    if not isinstance(info, dict) or not info.get("connected"):
        return None
    now = now or datetime.now(timezone.utc)
    # Broker observation time is part of the proof. Never manufacture a timestamp
    # from our local request time: adapters without a provider timestamp are not
    # eligible to publish a verified financial snapshot.
    broker_at = _parse(info.get("snapshot_at"))
    if broker_at is None or broker_at > now + timedelta(seconds=30):
        return None
    normalized = dict(info)
    if normalized.get("account_equity") is None:
        normalized["account_equity"] = normalized.get("equity")
    if normalized.get("open_gross_pnl") is None:
        normalized["open_gross_pnl"] = normalized.get("unrealized_pnl")
    snapshot = {key: _text(normalized.get(key)) for key in SNAPSHOT_FIELDS}
    snapshot["provider"] = provider
    snapshot["source"] = f"{provider}_ACCOUNT_STATE"
    snapshot["snapshot_at"] = broker_at.isoformat()
    snapshot["recorded_at"] = now.isoformat()
    return snapshot


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def snapshot_freshness(snapshot: dict[str, Any] | None, now: datetime | None = None,
                       stale_seconds: int | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    stale_after = int(stale_seconds or getattr(settings, "live_account_snapshot_stale_seconds", 300))
    taken = _parse((snapshot or {}).get("snapshot_at"))
    if taken is None:
        return {"snapshot_at": None, "snapshot_age_seconds": None, "snapshot_stale": True}
    age = max(0.0, (now - taken).total_seconds())
    return {"snapshot_at": taken.isoformat(), "snapshot_age_seconds": round(age, 1),
            "snapshot_stale": age > stale_after}


def snapshot_from_metadata(meta: Any) -> dict[str, Any] | None:
    """Read metadata_json['account_snapshot'] as a dict.

    Rows written before the JSONB binding fix hold a JSON *string*; decode it
    once here so readers never see str. Anything malformed reads as missing.
    """
    if not isinstance(meta, dict):
        return None
    snap = meta.get("account_snapshot")
    if isinstance(snap, str):
        try:
            snap = json.loads(snap)
        except (TypeError, ValueError):
            return None
    return snap if isinstance(snap, dict) else None


def _money_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def account_financial_view(broker_code: str | None, meta: dict, last_test: dict) -> dict:
    """Balance/equity with their real broker timestamp and source.

    Prefers a consistent (balance, equity) pair from the freshest timestamped
    source: the background account snapshot (TradeLocker /state), the MT5
    agent heartbeat, or the last broker sync. Equity is only ever a broker
    equity value; it is never filled from balance here.
    """
    view = {
        "balance": _money_or_none(last_test.get("balance")),
        "equity": _money_or_none(last_test.get("equity")),
        "equity_source": "BROKER_EQUITY" if last_test.get("equity") is not None else None,
        "snapshot_at": last_test.get("synced_at"),
        "snapshot_source": "LAST_BROKER_SYNC" if last_test else None,
        "currency": last_test.get("currency"),
    }
    candidates = []
    agent = meta.get("mt5_agent") if isinstance(meta.get("mt5_agent"), dict) else None
    if agent and str(broker_code or "").upper() == "MT5" and agent.get("last_heartbeat_at"):
        candidates.append((_parse(agent.get("last_heartbeat_at")), {
            "balance": _money_or_none(agent.get("balance")), "equity": _money_or_none(agent.get("equity")),
            "equity_source": "BROKER_EQUITY" if agent.get("equity") is not None else None,
            "snapshot_at": agent.get("last_heartbeat_at"), "snapshot_source": "MT5_AGENT_HEARTBEAT",
            "currency": agent.get("currency") or view["currency"],
        }))
    snap = snapshot_from_metadata(meta)
    if snap and snap.get("snapshot_at"):
        candidates.append((_parse(snap.get("snapshot_at")), {
            "balance": _money_or_none(snap.get("balance")), "equity": _money_or_none(snap.get("account_equity")),
            "equity_source": "BROKER_EQUITY" if snap.get("account_equity") is not None else None,
            "equity_detail_source": snap.get("account_equity_source"),
            "snapshot_at": snap.get("snapshot_at"), "snapshot_source": snap.get("source"),
            "currency": snap.get("currency") or view["currency"],
            "account_today_pnl": _money_or_none(snap.get("today_pnl")),
            "account_today_realized_pnl": _money_or_none(snap.get("today_net_pnl")),
            "account_open_pnl": _money_or_none(snap.get("open_gross_pnl")),
            "account_today_fees": _money_or_none(snap.get("today_fees")),
            "account_today_gross_pnl": _money_or_none(snap.get("today_gross_pnl")),
            "account_positions_count": snap.get("positions_count"),
            "pnl_day_boundary": snap.get("pnl_day_boundary"),
        }))
    current = _parse(view["snapshot_at"])
    for taken, candidate in candidates:
        if taken is not None and (current is None or taken >= current):
            view, current = candidate, taken
    view.update(snapshot_freshness({"snapshot_at": view.get("snapshot_at")}))
    return view


async def persist_account_snapshot(db, broker_account_id: Any, snapshot: dict[str, Any]) -> bool:
    """Atomic, monotonic JSONB merge of one broker observation; returns whether it was stored.

    * Never rewrites other metadata keys (lost-update safe).
    * The dict is bound as JSONB so the driver serializes it exactly once; it replaces any
      legacy string-form snapshot under the same key.
    * Out-of-order responses are rejected in SQL: an observation older than the one already
      stored is never written (an equal timestamp is an idempotent rewrite). Under
      READ COMMITTED a concurrent writer's UPDATE waits for the row lock and re-evaluates
      the predicate against the committed newer value, so two workers cannot move the
      published observation backwards.
    * The stored snapshot carries its observation_id and broker_account_id, so readers can
      prove which account and which exact observation it is.
    """
    if not isinstance(snapshot, dict):
        raise TypeError("account snapshot must be a dict")
    at = canonical_observation_time(snapshot.get("snapshot_at"))
    if at is None:
        logger.warning("ACCOUNT_SNAPSHOT_REJECTED account_suffix=%s reason=missing_broker_observation_time",
                       str(broker_account_id)[-4:])
        return False
    stamped = {
        **snapshot,
        "snapshot_at": at.isoformat(),
        "broker_account_id": str(broker_account_id),
        "observation_id": observation_fingerprint(broker_account_id, at, snapshot.get("balance"),
                                                  snapshot.get("account_equity")),
    }
    payload = bindparam("account_snapshot_payload", value={"account_snapshot": stamped}, type_=JSONB)
    not_older = text(
        "CASE WHEN jsonb_typeof(broker_accounts.metadata_json->'account_snapshot') = 'object' "
        "AND (broker_accounts.metadata_json->'account_snapshot'->>'snapshot_at') "
        "~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}' "
        "THEN (broker_accounts.metadata_json->'account_snapshot'->>'snapshot_at')::timestamptz "
        "<= :new_snapshot_at ELSE true END"
    ).bindparams(bindparam("new_snapshot_at", value=at, type_=DateTime(timezone=True)))
    result = await db.execute(
        update(BrokerAccount)
        .where(BrokerAccount.id == broker_account_id)
        .where(not_older)
        .values(metadata_json=func.coalesce(BrokerAccount.metadata_json, cast(text("'{}'"), JSONB)).op("||")(payload))
    )
    applied = bool(getattr(result, "rowcount", 1))
    if not applied:
        logger.info("ACCOUNT_SNAPSHOT_OUT_OF_ORDER account_suffix=%s snapshot_at=%s reason=newer_observation_already_stored",
                    str(broker_account_id)[-4:], at.isoformat())
    return applied


async def _refresh_loaded_broker_metadata(db, broker_account_id: Any) -> None:
    """A BrokerAccount already loaded in this session must see the observation just published
    (the guard later in the same transaction reads it); reload only that attribute."""
    try:
        loaded = [obj for obj in list(db.identity_map.values())
                  if isinstance(obj, BrokerAccount) and str(obj.id) == str(broker_account_id)]
    except Exception:
        return
    for obj in loaded:
        await db.refresh(obj, attribute_names=["metadata_json"])


async def publish_verified_observation(db, *, broker_account_id: Any, info: dict[str, Any] | None, provider: str,
                                       source: str, now: datetime | None = None) -> dict[str, Any]:
    """The single account-level path that turns one broker read into the authoritative observation.

    1. Normalize and validate the adapter read (broker observation timestamp required).
    2. Publish it to metadata_json['account_snapshot'] (monotonic; out-of-order reads rejected).
    3. Reconcile *the same* observation (identical timestamp/balance/equity) into the funded
       account state in the same transaction (record_broker_snapshot_safely locks the state
       row and applies the balance-delta rules).

    Any path that advances the funded state from a fresh broker read must use this, so the
    funded guard never sees the funded state and the published snapshot disagree because a
    second read updated one of them only. Caller commits. Never raises for broker data.
    """
    now = now or datetime.now(timezone.utc)
    snapshot = build_account_snapshot(info or {}, provider=str(provider or "UNKNOWN").upper(), now=now)
    if snapshot is None:
        logger.warning("FUNDED_OBSERVATION_REJECTED account_suffix=%s source=%s reason=missing_or_invalid_observation",
                       str(broker_account_id)[-4:], source)
        return {"outcome": "INVALID", "funded_outcome": "INVALID", "observation_id": None,
                "reason": "Broker read is not a connected, timestamped financial observation"}
    observation_id = observation_fingerprint(broker_account_id, snapshot.get("snapshot_at"), snapshot.get("balance"),
                                             snapshot.get("account_equity"))
    flush = getattr(db, "flush", None)
    if flush is not None:
        await flush()  # pending ORM metadata edits must not be lost by the refresh below
    applied = await persist_account_snapshot(db, broker_account_id, snapshot)
    await _refresh_loaded_broker_metadata(db, broker_account_id)
    if not applied:
        # A newer observation is already authoritative; never reconcile an older read over it.
        return {"outcome": "OUT_OF_ORDER", "funded_outcome": "STALE", "observation_id": observation_id,
                "snapshot_at": snapshot.get("snapshot_at"),
                "reason": "A newer broker observation is already published for this account"}
    from .funded_account_state_service import record_broker_snapshot_safely
    funded = await record_broker_snapshot_safely(
        db, broker_account_id=broker_account_id, observed_at=now, source=source,
        info={"connected": True, "balance": snapshot.get("balance"), "account_equity": snapshot.get("account_equity"),
              "currency": snapshot.get("currency"), "snapshot_at": snapshot.get("snapshot_at")})
    level = logging.INFO if funded.outcome in {"NO_FUNDED_STATE", "UPDATED", "ACTIVATED", "STALE", "CLOSED"} else logging.WARNING
    if funded.outcome != "NO_FUNDED_STATE" or level == logging.WARNING:
        logger.log(level, "FUNDED_OBSERVATION_PUBLISHED %s", json.dumps({
            "broker_account_id": str(broker_account_id), "source": source, "broker_snapshot_id": observation_id,
            "broker_snapshot_at": snapshot.get("snapshot_at"), "broker_balance": snapshot.get("balance"),
            "broker_equity": snapshot.get("account_equity"), "broker_currency": snapshot.get("currency"),
            "reconciliation_status": funded.outcome, "reconciliation_reason": (funded.reason or "")[:300] or None,
            "state_version": funded.state_version, **runtime_identity(),
        }, default=str))
    return {"outcome": "PUBLISHED", "funded_outcome": funded.outcome, "funded_reason": funded.reason,
            "state_version": funded.state_version, "observation_id": observation_id,
            "snapshot_at": snapshot.get("snapshot_at")}


async def tradelocker_snapshot_targets(db) -> list[BrokerAccount]:
    """Connected broker accounts used by RUNNING deployments or ever assigned as funded accounts."""
    rows = (await db.execute(
        select(StrategyDeployment.broker_account_id, StrategyDeployment.copy_broker_account_ids,
               StrategyDeployment.copy_trading_enabled)
        .where(StrategyDeployment.status == "RUNNING")
    )).all()
    ids: set[str] = set()
    for primary, copies, copy_enabled in rows:
        if primary:
            ids.add(str(primary))
        if copy_enabled:
            ids.update(str(x) for x in (copies or []) if x)
    # Funded accounts are refreshed even with no RUNNING deployment, so the funded rule-day baseline is
    # captured right after the daily reset and the Brokers page shows a fresh balance/equity/day P&L.
    # Released (CLOSED) accounts too: they can be assigned again, and a snapshot frozen at release time
    # would keep reporting positions the broker closed long ago.
    try:
        from ...db.models import FundedBrokerAccountState
        funded = (await db.execute(select(FundedBrokerAccountState.broker_account_id))).scalars().all()
        ids.update(str(x) for x in funded if x)
    except Exception:  # funded schema not migrated: Standard targets only
        await db.rollback()
    if not ids:
        return []
    from ..brokers.factory import get_broker_code
    accounts = (await db.execute(select(BrokerAccount).where(
        BrokerAccount.id.in_(list(ids)), BrokerAccount.status == "CONNECTED"))).scalars().all()
    return accounts


def _recently_observed(account, max_age_seconds: float) -> bool:
    """The account's stored broker observation is newer than one refresh interval: no request is needed."""
    stored = (account.metadata_json or {}).get("account_snapshot") if isinstance(account.metadata_json, dict) else None
    at = canonical_observation_time(stored.get("snapshot_at")) if isinstance(stored, dict) else None
    return at is not None and 0 <= (datetime.now(timezone.utc) - at).total_seconds() < max_age_seconds


async def refresh_account_snapshots(session_factory, redis_client, *, interval_seconds: int,
                                    concurrency: int = 2) -> dict[str, int]:
    """Refresh the selected broker's latest financial snapshot with bounded account-level caching."""
    from ..brokers.factory import get_broker_adapter, get_broker_code
    async with session_factory() as db:
        targets = await tradelocker_snapshot_targets(db)
        adapters, reused = [], 0
        for account in targets:
            try:
                provider = get_broker_code(account).upper()
                if _recently_observed(account, interval_seconds):
                    reused += 1  # a sync stored this account's verified figures moments ago
                    continue
                adapters.append((account.id, provider, get_broker_adapter(account, db)))
            except Exception as exc:
                logger.warning("ACCOUNT_SNAPSHOT_ADAPTER_UNAVAILABLE account_suffix=%s error_type=%s",
                               str(account.id)[-4:], type(exc).__name__)
        await db.rollback()
    stats = {"targets": len(targets), "refreshed": 0, "skipped": reused, "failed": 0}
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def one(account_id, provider, adapter) -> None:
        provider_key = str(provider or "UNKNOWN").lower()
        if redis_client is not None:
            try:
                if provider_key == "tradelocker" and (
                    await redis_client.pttl("tradelocker:cooldown:demo") > 0
                    or await redis_client.pttl("tradelocker:cooldown:live") > 0
                ):
                    stats["skipped"] += 1
                    return
                if not await redis_client.set(f"broker:account-snapshot:{provider_key}:{account_id}", "1",
                                              nx=True, ex=max(15, interval_seconds)):
                    stats["skipped"] += 1
                    return
            except Exception:
                logger.warning("ACCOUNT_SNAPSHOT_REDIS_UNAVAILABLE account_suffix=%s", str(account_id)[-4:])
        async with semaphore:
            try:
                info = await asyncio.wait_for(adapter.get_account_info(), timeout=15)
                if build_account_snapshot(info, provider=provider.upper()) is None:
                    stats["failed"] += 1
                    return
                async with session_factory() as db:
                    # One authoritative publish: metadata snapshot + funded state, same observation,
                    # same transaction. Accounts without funded state cost one indexed lookup.
                    published = await publish_verified_observation(
                        db, broker_account_id=account_id, info=info, provider=provider,
                        source="ACCOUNT_SNAPSHOT", now=datetime.now(timezone.utc))
                    if published["funded_outcome"] not in {"NO_FUNDED_STATE", "UPDATED", "ACTIVATED", "CLOSED", "STALE"}:
                        logger.warning(
                            "ACCOUNT_SNAPSHOT_FUNDED_RECONCILIATION account_suffix=%s outcome=%s reason=%s",
                            str(account_id)[-4:], published["funded_outcome"],
                            str(published.get("funded_reason") or "")[:300],
                        )
                    await db.commit()
                stats["refreshed"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Never log provider bodies; they may include credentials.
                stats["failed"] += 1
                logger.warning("ACCOUNT_SNAPSHOT_FAILED account_suffix=%s error_type=%s",
                               str(account_id)[-4:], type(exc).__name__)

    await asyncio.gather(*(one(account_id, provider, adapter) for account_id, provider, adapter in adapters))
    return stats


async def refresh_tradelocker_snapshots(session_factory, redis_client, *, interval_seconds: int,
                                        concurrency: int = 2) -> dict[str, int]:
    """Backward-compatible alias; snapshots are now refreshed for every supported adapter."""
    return await refresh_account_snapshots(session_factory, redis_client, interval_seconds=interval_seconds,
                                           concurrency=concurrency)
