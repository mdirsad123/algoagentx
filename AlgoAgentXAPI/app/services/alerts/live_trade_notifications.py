"""Out-of-band, durable live-trade notifications.

No import or call from the trading executor. We discover *persisted* primary ENTRY
orders using a DB cursor, wait for related copy orders/reconciliation, and write
an independent PostgreSQL outbox. All network I/O runs in the existing alert
worker; notifications cannot delay or roll back broker submissions.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import (
    BrokerAccount, LiveOrder, LiveSignal, LiveTradeLog, LiveTradeNotificationEvent,
    LiveTradeNotificationSetting, LiveTradeNotificationState,
    StrategyDeployment,
)
from ...db.models.strategies import Strategy
from ..live.copy_observability import load_copy_events, resolve_copy_status_from_events
from .telegram import resolve_chat_id, send_telegram

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
# Intentionally bounded: partial results after the normal copy/reconcile window.
PARTIAL_AFTER_SECONDS = 150
SETTLE_SECONDS = 12
MONITOR_HOURS = 48
RETRY_DELAYS = (5, 20)
STALE_SENDING_SECONDS = 300
TERMINAL = {"FILLED", "RECONCILED", "ERROR", "FAILED", "REJECTED", "SKIPPED", "CANCELLED", "CANCELED", "EXPIRED"}
CONFIRMED = {"FILLED", "RECONCILED"}


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat() if value else None


def _stamp(value: str | None) -> str:
    if not value:
        return "Unavailable"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(IST).strftime("%d-%b-%Y %I:%M:%S %p IST")
    except (ValueError, TypeError):
        return "Unavailable"


def _num(value: object, places: int = 2) -> str:
    if value is None or value == "":
        return "Unavailable"
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            return "Unavailable"
        return f"{number:,.{places}f}"
    except (InvalidOperation, ValueError, TypeError):
        return "Unavailable"


def _raw(value: object) -> str | None:
    return str(value) if value is not None else None


def _visible_error(error: object) -> str | None:
    """Do not reveal arbitrary broker exception bodies (can contain credentials)."""
    msg = str(error or "").lower()
    if not msg:
        return None
    if "429" in msg or "rate limit" in msg or "too many requests" in msg:
        return "Broker API rate limit (429)"
    if "insufficient" in msg and ("margin" in msg or "fund" in msg):
        return "Insufficient margin/funds"
    if "timeout" in msg or "timed out" in msg:
        return "Broker request timeout; verify broker status"
    return "See live execution logs"


def expected_accounts(primary: LiveOrder, deployment: StrategyDeployment) -> list[str]:
    ids = [str(primary.broker_account_id)] if primary.broker_account_id else []
    raw = primary.raw_response if isinstance(primary.raw_response, dict) else {}
    intent = raw.get("copy_dispatch_intent") if isinstance(raw, dict) else None
    if isinstance(intent, dict):
        copies = intent.get("targets") or []
    elif deployment.copy_trading_enabled:
        # The reservation can be committed before the copy intent is written.
        copies = deployment.copy_broker_account_ids or []
    else:
        copies = []
    for item in copies:
        value = str(item or "")
        if value and value not in ids:
            ids.append(value)
    return ids


def status_signature(accounts: list[dict[str, Any]]) -> str:
    """Only durable broker result changes produce a correlated status update."""
    items = [{k: a.get(k) for k in ("broker_account_id", "status", "broker_order_id", "executed_price", "qty", "reason")}
             for a in accounts]
    raw = json.dumps(items, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _order_account(order: LiveOrder | None, account_id: str) -> dict[str, Any]:
    if order is None:
        return {"broker_account_id": account_id, "status": "NOT_RECORDED", "qty": None,
                "broker_order_id": None, "entry_price": None, "executed_price": None,
                "stop_loss": None, "target": None, "risk_amount": None,
                "reason": None, "updated_at": None}
    # A PLACED order's requested/entry price is not necessarily an executed price.
    status = str(order.status or "UNKNOWN").upper()
    return {
        "broker_account_id": account_id, "status": status,
        "broker_order_id": order.broker_order_id,
        "qty": _raw(order.final_lot or order.final_quantity or order.qty),
        "entry_price": _raw(order.entry_price),
        "executed_price": _raw(order.executed_price) if status in CONFIRMED else None,
        "stop_loss": _raw(order.stop_loss), "target": _raw(order.target),
        "risk_amount": _raw(order.actual_risk or order.risk_amount),
        "reason": _visible_error(order.error_message), "updated_at": _iso(order.updated_at or order.created_at),
    }


def _short_number(value: object, places: int = 5, minimum: int = 2) -> str:
    """Readable broker numeric output; never turn an absent value into zero."""
    formatted = _num(value, places)
    if formatted == "Unavailable":
        return "Unavailable"
    whole, dot, fraction = formatted.partition(".")
    return whole + (dot + fraction.rstrip("0").ljust(minimum, "0") if dot else "")


def _clean_label(value: object, maximum: int = 55) -> str:
    """Broker/user supplied labels must not add arbitrary Telegram lines."""
    return " ".join(str(value or "").split())[:maximum]


def _ratio(value: object) -> str | None:
    """Format saved '1:2.00' as '1:2', with no inferred risk/reward."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("1:"):
        suffix = _short_number(text[2:], places=3, minimum=0)
        if suffix != "Unavailable":
            return f"1:{suffix.rstrip('.') }"
    return _clean_label(text, 24)


def format_trade_message(payload: dict[str, Any], balances: dict[str, dict[str, Any]]) -> str:
    """Compact trade status from persisted orders, never inferred fills or capital."""
    accounts = payload.get("accounts") or []
    confirmed = sum(str(a.get("status") or "").upper() in CONFIRMED for a in accounts)
    pending = sum(str(a.get("status") or "").upper() not in TERMINAL for a in accounts)
    failed = len(accounts) - confirmed - pending
    direction = _clean_label(payload.get("direction") or "TRADE", 10).upper()
    symbol = _clean_label(payload.get("instrument") or "Trade", 24)
    # Keep the same clean signal headline for initial and later reconciliation
    # events. The per-account status distinguishes pending versus confirmed.
    prefix = "🟢" if direction == "BUY" else "🔴" if direction == "SELL" else "📈"
    header = f"{prefix} AlgoAgentX | {symbol} | {direction} Signal"
    lines = [header]
    strategy = _clean_label(payload.get("strategy"), 100)
    if strategy:
        lines.append(f"Strategy: {strategy}")
    if payload.get("signal_time"):
        lines.append(f"Signal: {_stamp(payload['signal_time'])}")

    # Trading setup, sourced from the persisted PRIMARY order.  The requested
    # entry is *not* a broker fill: never display it as an executed price.
    # Actual copy fills (which can differ) appear inside their account blocks.
    primary_status = str(accounts[0].get("status") or "").upper() if accounts else ""
    primary_fill = (_short_number(accounts[0].get("executed_price"))
                    if primary_status in CONFIRMED else "Unavailable") if accounts else "Unavailable"
    lines.append("")
    if primary_fill != "Unavailable":
        lines.append(f"Entry: {primary_fill} (filled)")
    elif primary_status and primary_status not in TERMINAL:
        lines.append("Entry: Awaiting broker fill")

    stop = _short_number(payload.get("stop_loss"))
    target = _short_number(payload.get("target"))
    if stop != "Unavailable":
        lines.append(f"SL: {stop}")
    if target != "Unavailable":
        lines.append(f"TP: {target}")
    # R:R intentionally omitted from Telegram; remains unchanged in trading.

    for index, account in enumerate(accounts):
        account_id = str(account.get("broker_account_id") or "")
        snapshot = balances.get(account_id) or {}
        role = "Primary" if str(account.get("role") or "").upper() == "PRIMARY" else "Copy"
        label = _clean_label(account.get("label") or f"Account …{account_id[-4:]}")
        status = _clean_label(account.get("status") or "UNKNOWN", 30).upper()
        tag = "✅" if status in CONFIRMED else "❌" if status in TERMINAL else "⏳"
        display_status = "PLACED · Fill pending" if status == "PLACED" else status
        lines += ["", f"👤 {role}: {label}", f"{tag} {display_status}"]

        size = _short_number(account.get("qty"))
        risk = _num(account.get("risk_amount"))
        currency = _clean_label(snapshot.get("currency"), 12)
        if size != "Unavailable":
            lines.append(f"Size: {size} lot")
        if risk != "Unavailable":
            lines.append(f"Risk: {risk}{' ' + currency if currency else ''}")
        fill = _short_number(account.get("executed_price")) if status in CONFIRMED else "Unavailable"
        # Primary filled entry is already shown once with the setup above;
        # connected accounts retain their own broker-confirmed execution prices.
        if index > 0 and fill != "Unavailable":
            lines.append(f"Entry: {fill} (filled)")

        balance, equity = _num(snapshot.get("balance")), _num(snapshot.get("equity"))
        # Only print broker-reported values that actually exist.  No invented
        # equity and no noisy "Equity: Unavailable" or snapshot placeholders.
        if balance != "Unavailable":
            lines.append(f"Balance: {balance}{' ' + currency if currency else ''}")
        if equity != "Unavailable":
            lines.append(f"Equity: {equity}{' ' + currency if currency else ''}")
        if account.get("reason"):
            lines.append(f"Reason: {_clean_label(account['reason'], 100)}")

    # Avoid repeating a one-account PLACED/confirmed count beneath the status.
    if len(accounts) > 1:
        parts = [f"{confirmed}/{len(accounts)} filled"]
        if failed:
            parts.append(f"{failed} failed")
        if pending:
            parts.append(f"{pending} pending")
        lines += ["", "Accounts: " + " · ".join(parts)]
    return "\n".join(lines)


def split_telegram_message(message: str, max_chars: int = 3900) -> list[str]:
    """Every selected account remains represented even for unusually large fan-outs."""
    if len(message) <= max_chars:
        return [message]
    lines = message.split("\n")
    chunks: list[str] = []
    buf = ""
    for line in lines:
        if len(line) > max_chars - 50:
            line = line[:max_chars - 55] + "…"
        if buf and len(buf) + len(line) + 1 > max_chars - 30:
            chunks.append(buf)
            buf = ""
        buf += ("\n" if buf else "") + line
    if buf:
        chunks.append(buf)
    return [f"AlgoAgentX trade alert ({i + 1}/{len(chunks)})\n" + part for i, part in enumerate(chunks)]


async def discover_new_signals(db: AsyncSession, per_deployment: int = 100) -> int:
    """Capture new PRIMARY orders with a durable per-deployment cursor.

    A lock on each settings row serializes scanning across multiple alert workers.
    Even after prolonged worker downtime the next scan starts at the old cursor.
    """
    settings_rows = (await db.execute(
        select(LiveTradeNotificationSetting)
        .where(LiveTradeNotificationSetting.telegram_enabled.is_(True),
               LiveTradeNotificationSetting.enabled_at.is_not(None))
        .with_for_update(skip_locked=True)
    )).scalars().all()
    inserted = 0
    for config in settings_rows:
        dep = (await db.execute(select(StrategyDeployment).where(
            StrategyDeployment.id == config.deployment_id,
            StrategyDeployment.user_id == config.user_id,
        ))).scalar_one_or_none()
        if dep is None or not dep.broker_account_id:
            continue
        query = (select(LiveOrder)
                 .join(LiveSignal, LiveSignal.id == LiveOrder.signal_id)
                 .where(LiveOrder.deployment_id == config.deployment_id,
                        LiveOrder.broker_account_id == dep.broker_account_id,
                        LiveOrder.action == "ENTRY",
                        LiveOrder.created_at >= config.enabled_at,
                        LiveSignal.signal_type.in_(("BUY", "SELL"))))
        if config.last_discovered_at:
            query = query.where(or_(
                LiveOrder.created_at > config.last_discovered_at,
                and_(LiveOrder.created_at == config.last_discovered_at,
                     LiveOrder.id > config.last_discovered_order_id),
            ))
        orders = (await db.execute(query.order_by(LiveOrder.created_at, LiveOrder.id).limit(per_deployment))).scalars().all()
        for order in orders:
            config.last_discovered_at = order.created_at
            config.last_discovered_order_id = order.id
            if order.signal_id is None:
                continue
            account_ids = expected_accounts(order, dep)
            if not account_ids:
                continue
            first = _utc(order.created_at) or datetime.now(timezone.utc)
            insert = pg_insert(LiveTradeNotificationState).values(
                signal_id=order.signal_id, deployment_id=dep.id, user_id=dep.user_id,
                first_order_at=first, expected_account_ids=account_ids,
                next_check_at=datetime.now(timezone.utc), monitor_until=max(first, datetime.now(timezone.utc)) + timedelta(hours=MONITOR_HOURS),
            ).on_conflict_do_nothing(index_elements=["signal_id"])
            result = await db.execute(insert)
            inserted += result.rowcount or 0
    await db.commit()
    return inserted


async def _build_payload(db: AsyncSession, state: LiveTradeNotificationState, kind: str) -> tuple[dict[str, Any], str, bool]:
    signal = (await db.execute(select(LiveSignal).where(LiveSignal.id == state.signal_id))).scalar_one()
    dep = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == state.deployment_id))).scalar_one()
    orders = (await db.execute(select(LiveOrder).where(
        LiveOrder.signal_id == state.signal_id, LiveOrder.action == "ENTRY"
    ).order_by(LiveOrder.updated_at.desc().nullslast(), LiveOrder.created_at.desc()))).scalars().all()
    by_account = {}
    for order in orders:
        if order.broker_account_id and str(order.broker_account_id) not in by_account:
            by_account[str(order.broker_account_id)] = order
    ids = [str(x) for x in (state.expected_account_ids or [])]
    # Primary reservation can be discovered before the copy intent is committed.
    # The actual persisted intent is the authoritative target snapshot.
    primary_order = by_account.get(str(dep.broker_account_id))
    if primary_order:
        intent = (primary_order.raw_response or {}).get("copy_dispatch_intent") if isinstance(primary_order.raw_response, dict) else None
        if isinstance(intent, dict) and isinstance(intent.get("targets"), list):
            ids = [str(dep.broker_account_id)]
            for raw_id in intent["targets"]:
                if raw_id and str(raw_id) not in ids:
                    ids.append(str(raw_id))
            state.expected_account_ids = ids
    broker_rows = (await db.execute(select(BrokerAccount).where(BrokerAccount.id.in_(ids)))).scalars().all() if ids else []
    broker_map = {str(x.id): x for x in broker_rows}
    missing_ids = [aid for aid in ids if aid not in by_account]
    # A copy can end without a LiveOrder. Resolve its actual stage from the
    # durable copy lifecycle events (never guess from a missing order alone).
    copy_events = await load_copy_events(
        db, dep.id, state.signal_id, since=state.first_order_at - timedelta(seconds=30)) if missing_ids else []
    accounts = []
    for i, account_id in enumerate(ids):
        item = _order_account(by_account.get(account_id), account_id)
        if item["status"] == "NOT_RECORDED":
            resolved = resolve_copy_status_from_events(account_id, copy_events)
            if resolved is not None:
                item["status"] = resolved["status"]
                item["reason"] = (str(resolved["reason"])[:160] if resolved.get("reason_safe")
                                  else _visible_error(resolved.get("reason")) or "Broker copy pre-submit failed")
        broker = broker_map.get(account_id)
        item["role"] = "PRIMARY" if i == 0 else "CONNECTED"
        item["label"] = str(broker.account_label or "").strip()[:55] if broker else None
        accounts.append(item)
    primary = accounts[0] if accounts else {}
    strategy = (await db.execute(select(Strategy.name).where(Strategy.id == signal.strategy_id))).scalar_one_or_none()
    all_terminal = bool(accounts) and all(a["status"] in TERMINAL for a in accounts)
    last_recorded = max((a.get("updated_at") or "" for a in accounts), default="")
    payload = {
        "kind": kind, "signal_id": str(state.signal_id), "deployment": dep.name,
        "strategy": strategy or signal.strategy_id,
        "instrument": signal.symbol or dep.instrument,
        "direction": signal.signal_type, "signal_time": _iso(signal.created_at),
        "candle_time": _iso(signal.candle_time),
        "execution_time": last_recorded or _iso(state.first_order_at),
        "confirmed_entry": primary.get("executed_price"),
        "stop_loss": primary.get("stop_loss"), "target": primary.get("target"),
        "rr": f"1:{_num(dep.rr_ratio)}" if dep.rr_ratio is not None else None,
        "accounts": accounts,
    }
    return payload, status_signature(accounts), all_terminal


async def schedule_trade_events(db: AsyncSession, limit: int = 50) -> int:
    now = datetime.now(timezone.utc)
    rows = (await db.execute(
        select(LiveTradeNotificationState)
        .join(LiveTradeNotificationSetting,
              LiveTradeNotificationSetting.deployment_id == LiveTradeNotificationState.deployment_id)
        .where(LiveTradeNotificationSetting.telegram_enabled.is_(True),
               LiveTradeNotificationState.next_check_at <= now,
               LiveTradeNotificationState.first_order_at >= LiveTradeNotificationSetting.enabled_at,
               LiveTradeNotificationState.monitor_until > now)
        .order_by(LiveTradeNotificationState.next_check_at)
        .limit(limit).with_for_update(of=LiveTradeNotificationState, skip_locked=True)
    )).scalars().all()
    created = 0
    for state in rows:
        payload, signature, terminal = await _build_payload(db, state, "SUMMARY")
        elapsed = (now - _utc(state.first_order_at)).total_seconds()
        state.next_check_at = now + timedelta(seconds=60 if terminal else 10)
        summary = (await db.execute(select(LiveTradeNotificationEvent).where(
            LiveTradeNotificationEvent.signal_id == state.signal_id,
            LiveTradeNotificationEvent.kind == "SUMMARY",
        ))).scalar_one_or_none()
        if summary is None:
            if not (terminal and elapsed >= SETTLE_SECONDS) and elapsed < PARTIAL_AFTER_SECONDS:
                continue
            db.add(LiveTradeNotificationEvent(
                signal_id=state.signal_id, deployment_id=state.deployment_id, user_id=state.user_id,
                kind="SUMMARY", idempotency_key=f"live:{state.signal_id}:summary",
                signature=signature, payload=payload,
            ))
            created += 1
            continue
        if summary.status in {"PENDING", "RETRYING"}:
            # No provider request has started; coalesce late copy outcomes before sending.
            summary.payload = payload
            summary.signature = signature
            continue
        # One signal -> at most one Telegram trade message. Once the SUMMARY
        # has been handed to the provider (SENT/SENDING/AMBIGUOUS/FAILED) no
        # later UPDATE is ever created; stop monitoring this signal.
        state.monitor_until = now
    await db.commit()
    return created


def _fresh_persisted_snapshot(broker: BrokerAccount) -> dict[str, Any] | None:
    """Return a notification snapshot from metadata_json['account_snapshot']
    only when it is fresh; stale/missing data falls back to one broker read."""
    from ..live.account_snapshot_service import snapshot_freshness, snapshot_from_metadata
    snap = snapshot_from_metadata(broker.metadata_json or {})
    if not snap:
        return None
    freshness = snapshot_freshness(snap)
    if freshness.get("snapshot_stale"):
        return None
    return {
        "balance": _raw(snap.get("balance")), "equity": _raw(snap.get("account_equity")),
        "currency": str(snap.get("currency") or "")[:12],
        "timestamp": freshness.get("snapshot_at"),
        "source": f"{snap.get('source') or 'Broker account'} snapshot ({freshness.get('snapshot_age_seconds')}s old)",
    }


async def _balances(db: AsyncSession, payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Low-priority broker snapshots after results have entered the outbox.

    Multi-account signals wait for settled copy outcomes. A single-account
    partial-status event can fetch once after the normal partial notification
    window without risking a competing copy submission. Missing broker data
    stays missing, never reconstructed from configured capital or risk.
    """
    accounts = payload.get("accounts") or []
    if not accounts:
        return {}
    # A single PLACED primary account is still awaiting reconciliation, but
    # the summary has already waited PARTIAL_AFTER_SECONDS before reaching here.
    # Fetch once in this *separate* alert worker; never in the trading path.
    # Do not query while multi-account copy executions remain outstanding.
    if len(accounts) > 1 and not all(a.get("status") in TERMINAL for a in accounts):
        return {}
    ids = [a.get("broker_account_id") for a in accounts if a.get("broker_account_id")]
    rows = (await db.execute(select(BrokerAccount).where(BrokerAccount.id.in_(ids),
                     BrokerAccount.user_id == payload.get("user_id")))).scalars().all()
    brokers = {str(x.id): x for x in rows}
    snapshots = {}
    for idx, account in enumerate(accounts):
        aid = str(account.get("broker_account_id"))
        broker = brokers.get(aid)
        if not broker or str(broker.status or "").upper() != "CONNECTED":
            continue
        # Prefer the reconcile worker's fresh persisted broker snapshot: no
        # extra broker REST request per notification.
        persisted = _fresh_persisted_snapshot(broker)
        if persisted is not None:
            snapshots[aid] = persisted
            continue
        # Avoid racing bursty broker copy submissions with notification snapshots.
        if idx:
            await asyncio.sleep(2)
        try:
            from ..brokers.factory import get_broker_adapter
            adapter = get_broker_adapter(broker, db)
            info = await asyncio.wait_for(adapter.get_account_info(), timeout=8)
            if not isinstance(info, dict):
                continue
            # TradeLocker _get_account_info uses the selected /state account, not
            # a login-wide balance or deployment-wide capital fallback.
            balance = info.get("balance")
            equity = info.get("equity")
            currency = info.get("currency")
            is_tradelocker = str(broker.broker_code or broker.broker_name or "").upper() == "TRADELOCKER"
            snapshots[aid] = {
                "balance": _raw(balance), "equity": _raw(equity),
                "currency": str(currency or "")[:12],
                "timestamp": _iso(datetime.now(timezone.utc)),
                "source": "TradeLocker /state read" if is_tradelocker else "Broker adapter read (freshness unverified)",
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Avoid printing provider exception bodies: they might include secrets.
            log.warning("Trade notification account snapshot unavailable account_suffix=%s error_type=%s",
                        aid[-4:], type(exc).__name__)
    return snapshots


DELIVERED_OR_UNCERTAIN = ("SENDING", "SENT", "AMBIGUOUS")


def _signal_lock_key(signal_id: object) -> int:
    digest = hashlib.sha256(f"live-trade-telegram:{signal_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def _already_notified(db: AsyncSession, event: LiveTradeNotificationEvent) -> bool:
    if str(event.kind or "").upper() != "SUMMARY":
        return True
    # Serialize the check-and-claim per signal across alert workers: a second
    # worker waits until the first commits SENDING, then sees it and suppresses.
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _signal_lock_key(event.signal_id)})
    other = (await db.execute(select(LiveTradeNotificationEvent.id).where(
        LiveTradeNotificationEvent.signal_id == event.signal_id,
        LiveTradeNotificationEvent.id != event.id,
        LiveTradeNotificationEvent.status.in_(DELIVERED_OR_UNCERTAIN),
    ).limit(1))).scalar_one_or_none()
    return other is not None


async def process_live_trade_deliveries(db: AsyncSession, limit: int = 10) -> int:
    now = datetime.now(timezone.utc)
    # Stale provider request may have succeeded. No automatic retry after uncertainty.
    stale = (await db.execute(select(LiveTradeNotificationEvent).where(
        LiveTradeNotificationEvent.status == "SENDING",
        LiveTradeNotificationEvent.requested_at < now - timedelta(seconds=STALE_SENDING_SECONDS),
    ).with_for_update(skip_locked=True))).scalars().all()
    for event in stale:
        event.status = "AMBIGUOUS"
        event.error = "Provider request interrupted; manual verification required (not retried)"
        event.completed_at = now
    await db.commit()
    due_ids = (await db.execute(select(LiveTradeNotificationEvent.id)
        .join(LiveTradeNotificationSetting, LiveTradeNotificationSetting.deployment_id == LiveTradeNotificationEvent.deployment_id)
        .where(LiveTradeNotificationSetting.telegram_enabled.is_(True),
               LiveTradeNotificationEvent.status.in_(("PENDING", "RETRYING")),
               or_(LiveTradeNotificationEvent.next_attempt_at.is_(None),
                   LiveTradeNotificationEvent.next_attempt_at <= now))
        .order_by(LiveTradeNotificationEvent.created_at).limit(limit))).scalars().all()
    sent = 0
    for event_id in due_ids:
        event = (await db.execute(select(LiveTradeNotificationEvent).where(
            LiveTradeNotificationEvent.id == event_id,
            LiveTradeNotificationEvent.status.in_(("PENDING", "RETRYING")),
        ).with_for_update(skip_locked=True))).scalar_one_or_none()
        if event is None:
            continue
        if await _already_notified(db, event):
            # Legacy queued UPDATE rows, or any second event for a signal whose
            # message was already handed to Telegram, are never delivered.
            event.status = "SUPPRESSED"
            event.error = "Duplicate notification for signal suppressed (one message per signal)"
            event.completed_at = datetime.now(timezone.utc)
            await db.commit()
            log.info("LIVE_TRADE_TELEGRAM_SUPPRESSED event=%s kind=%s signal=%s", event_id, event.kind, event.signal_id)
            continue
        event.status = "SENDING"
        event.attempt = int(event.attempt or 0) + 1
        event.requested_at = datetime.now(timezone.utc)
        event.next_attempt_at = None
        await db.commit()
        result = None
        recipient = None
        parts_sent = 0
        try:
            recipient, _ = await resolve_chat_id(db, str(event.user_id))
            if recipient:
                payload = dict(event.payload)
                payload["user_id"] = str(event.user_id)
                snapshot = await _balances(db, payload)
                text = format_trade_message(payload, snapshot)
                # Large copy fan-outs can exceed Telegram's 4096-character limit.
                # Explicit part numbers preserve every selected account.
                for part in split_telegram_message(text):
                    result = await send_telegram(recipient, part)
                    if not result.ok:
                        break
                    parts_sent += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Live-trade Telegram request failed event=%s error_type=%s", event_id, type(exc).__name__)
            result = None  # Unknown provider status is always AMBIGUOUS.
        await db.rollback()  # discard any accidental broker-adapter session changes
        event = (await db.execute(select(LiveTradeNotificationEvent).where(
            LiveTradeNotificationEvent.id == event_id).with_for_update()
        )).scalar_one_or_none()
        if event is None:
            await db.rollback()
            continue
        event.completed_at = datetime.now(timezone.utc)
        if not recipient:
            event.status = "FAILED"
            event.error = "Telegram recipient not configured"
        elif result and result.ok:
            event.status = "SENT"
            event.provider_message_id = result.message_id
            event.response_code = result.status_code
            event.error = None
            state = (await db.execute(select(LiveTradeNotificationState).where(
                LiveTradeNotificationState.signal_id == event.signal_id).with_for_update()
            )).scalar_one_or_none()
            if state:
                state.last_sent_signature = event.signature
            sent += 1
        elif result and result.retryable and not result.ambiguous and parts_sent == 0 and event.attempt < 3:
            event.status = "RETRYING"
            event.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=RETRY_DELAYS[min(event.attempt - 1, len(RETRY_DELAYS) - 1)])
            event.error = _visible_error(result.error) or "Telegram temporarily unavailable"
            event.response_code = result.status_code
        else:
            event.status = "AMBIGUOUS" if parts_sent or result is None or result.ambiguous else "FAILED"
            event.response_code = result.status_code if result else None
            event.error = "Delivery may be partial or provider outcome uncertain; no automatic retry" if event.status == "AMBIGUOUS" else "Telegram rejected request"
        await db.commit()
        log.info("LIVE_TRADE_TELEGRAM_DELIVERY event=%s kind=%s status=%s attempt=%s",
                 event_id, event.kind, event.status, event.attempt)
    return sent


async def run_live_trade_notification_cycle() -> None:
    """Dedicated DB sessions; failure cannot affect existing price alerts/trading."""
    from ...db.session import async_session
    async with async_session() as db:
        await discover_new_signals(db)
    async with async_session() as db:
        await schedule_trade_events(db)
    async with async_session() as db:
        await process_live_trade_deliveries(db)
