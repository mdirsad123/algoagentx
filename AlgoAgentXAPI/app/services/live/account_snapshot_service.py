"""Timestamped broker account financial snapshots (balance/equity/PnL).

Runs inside the existing reconcile worker, never in the order hot path or an
HTTP request. Values are copied only from verified broker fields; a missing
value stays missing (no balance-as-equity substitution here). Risk sizing is
not affected: capital_service keeps reading its existing sources.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, cast, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB

from ...core.config import settings
from ...db.models import BrokerAccount, StrategyDeployment

logger = logging.getLogger(__name__)

SNAPSHOT_FIELDS = (
    "balance", "account_equity", "account_equity_source", "free_margin", "open_gross_pnl",
    "open_net_pnl", "today_net_pnl", "today_gross_pnl", "today_fees", "today_pnl",
    "today_trades_count", "positions_count", "pnl_day_boundary", "currency",
)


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
    snapshot = {key: _text(info.get(key)) for key in SNAPSHOT_FIELDS}
    snapshot["provider"] = provider
    snapshot["source"] = f"{provider}_ACCOUNT_STATE"
    snapshot["snapshot_at"] = str(info.get("snapshot_at") or now.isoformat())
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


async def persist_account_snapshot(db, broker_account_id: Any, snapshot: dict[str, Any]) -> None:
    """Atomic JSONB merge: never rewrites other metadata keys (lost-update safe).

    The dict is bound with a JSONB type so the driver serializes it exactly
    once; the stored value is a JSON object, and it replaces any legacy
    string-form snapshot under the same key.
    """
    if not isinstance(snapshot, dict):
        raise TypeError("account snapshot must be a dict")
    payload = bindparam("account_snapshot_payload", value={"account_snapshot": snapshot}, type_=JSONB)
    await db.execute(
        update(BrokerAccount)
        .where(BrokerAccount.id == broker_account_id)
        .values(metadata_json=func.coalesce(BrokerAccount.metadata_json, cast(text("'{}'"), JSONB)).op("||")(payload))
    )


async def tradelocker_snapshot_targets(db) -> list[BrokerAccount]:
    """Connected TradeLocker accounts used by RUNNING deployments (primary + copies)."""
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
    try:
        from ...db.models import FundedBrokerAccountState
        funded = (await db.execute(select(FundedBrokerAccountState.broker_account_id).where(
            FundedBrokerAccountState.status != "CLOSED"))).scalars().all()
        ids.update(str(x) for x in funded if x)
    except Exception:  # funded schema not migrated: Standard targets only
        await db.rollback()
    if not ids:
        return []
    from ..brokers.factory import get_broker_code
    accounts = (await db.execute(select(BrokerAccount).where(
        BrokerAccount.id.in_(list(ids)), BrokerAccount.status == "CONNECTED"))).scalars().all()
    return [a for a in accounts if get_broker_code(a) == "TRADELOCKER"]


async def refresh_tradelocker_snapshots(session_factory, redis_client, *, interval_seconds: int,
                                        concurrency: int = 2) -> dict[str, int]:
    """One pass. Shared Redis keys dedupe across processes and honor 429 cooldowns."""
    from ..brokers.factory import get_broker_adapter
    async with session_factory() as db:
        targets = await tradelocker_snapshot_targets(db)
        adapters = [(account.id, get_broker_adapter(account, db)) for account in targets]
        await db.rollback()
    stats = {"targets": len(adapters), "refreshed": 0, "skipped": 0, "failed": 0}
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def one(account_id, adapter) -> None:
        if redis_client is not None:
            try:
                if (await redis_client.pttl("tradelocker:cooldown:demo") > 0
                        or await redis_client.pttl("tradelocker:cooldown:live") > 0):
                    stats["skipped"] += 1
                    return
                if not await redis_client.set(f"tradelocker:account-snapshot:{account_id}", "1",
                                              nx=True, ex=max(15, interval_seconds)):
                    stats["skipped"] += 1
                    return
            except Exception:
                logger.warning("ACCOUNT_SNAPSHOT_REDIS_UNAVAILABLE account_suffix=%s", str(account_id)[-4:])
        async with semaphore:
            try:
                info = await asyncio.wait_for(adapter.get_account_info(), timeout=15)
                snapshot = build_account_snapshot(info, provider="TRADELOCKER")
                if snapshot is None:
                    stats["failed"] += 1
                    return
                async with session_factory() as db:
                    await persist_account_snapshot(db, account_id, snapshot)
                    # Same transaction: a funded account's state + outbox event commit with the
                    # snapshot; accounts without funded state cost one indexed lookup, no write.
                    from .funded_account_state_service import record_broker_snapshot_safely
                    await record_broker_snapshot_safely(
                        db, broker_account_id=account_id, observed_at=datetime.now(timezone.utc),
                        source="ACCOUNT_SNAPSHOT",
                        info={"connected": True, "balance": snapshot.get("balance"),
                              "equity": snapshot.get("account_equity"), "currency": snapshot.get("currency"),
                              "snapshot_at": snapshot.get("snapshot_at")})
                    await db.commit()
                stats["refreshed"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Never log provider bodies; they may include credentials.
                stats["failed"] += 1
                logger.warning("ACCOUNT_SNAPSHOT_FAILED account_suffix=%s error_type=%s",
                               str(account_id)[-4:], type(exc).__name__)

    await asyncio.gather(*(one(account_id, adapter) for account_id, adapter in adapters))
    return stats
