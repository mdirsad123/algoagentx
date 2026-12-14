from __future__ import annotations

import logging
import os
import time
import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings as runtime_settings
from ...db.models import (
    PlatformTradingSettings,
    BrokerAccount,
    BrokerOrderEvent,
    LiveOrder,
    LivePosition,
    LivePositionManagementState,
    LiveSignal,
    LiveTradeLog,
    StrategyDeployment,
)
from ..brokers.factory import get_broker_adapter, get_broker_code
from ..brokers.request_context import order_request_context, sync_read_memo
from .trading_safety import get_platform_trading_settings

logger = logging.getLogger(__name__)


def _dec(value: Any, default: str = "0") -> Decimal:
    try:
        if value in (None, ""):
            return Decimal(default)
        return Decimal(str(value))
    except Exception:
        return Decimal(default)


def _safe_payload(value: Any) -> Any:
    if isinstance(value, dict):
        safe = {}
        for k, v in value.items():
            key = str(k)
            if key.lower() in {"access_token", "refresh_token", "token", "authorization", "client_secret", "password"}:
                safe[key] = "***redacted***"
            else:
                safe[key] = _safe_payload(v)
        return safe
    if isinstance(value, list):
        return [_safe_payload(v) for v in value]
    if isinstance(value, (datetime, UUID, Decimal)):
        return str(value)
    return value


def _symbol_key(value: object) -> str:
    return str(value or "").strip().upper().replace(".", "").replace("_", "").replace("-", "")


def _symbols_match(requested: object, actual: object) -> bool:
    req = _symbol_key(requested)
    act = _symbol_key(actual)
    return bool(req and act and (req == act or req.startswith(act) or act.startswith(req)))


def _tradelocker_position_matches_deployment(deployment: StrategyDeployment, broker_symbol: object) -> bool:
    """A shared TradeLocker account must not assign another market's position here.

    For example, X479 can be NAS100's primary and GOLD's copy at the same
    time. /positions returns the *whole account*, not just the instrument
    being reconciled. Match broker_symbol first and also accept the configured
    strategy instrument (e.g. XAUUSD versus XAUUSD.X).

    If the target has no identifiable instrument, fail closed: assigning an
    unknown position to this deployment corrupts downstream exposure/exit state.
    """
    # The broker-specific symbol is the authoritative choice when configured.
    # Fall back to the deployment instrument only when no broker mapping exists.
    # An inconsistent/stale secondary alias must not broaden ownership.
    configured = getattr(deployment, "broker_symbol", None) or getattr(deployment, "instrument", None)
    return _symbols_match(configured, broker_symbol)


def _normalize_order_status(value: object) -> str:
    v = str(value or "").strip().lower()
    if v in {"complete", "completed", "filled", "fill", "executed"}:
        return "FILLED"
    if v in {"cancelled", "canceled", "expired", "removed"}:
        return "CANCELLED"
    if v in {"rejected", "failed", "error", "refused", "unplaced"}:
        return "REJECTED"
    if v in {"open", "trigger pending", "validation pending", "put order req received", "placed", "pending", "new"}:
        return "PLACED"
    return "PLACED" if v else "PENDING"


def _extract_order_id(payload: dict[str, Any]) -> str | None:
    for key in ("order_id", "orderId", "broker_order_id", "exchange_order_id", "app_order_id", "id"):
        value = payload.get(key)
        if value not in (None, ""):
            return str(value)
    data = payload.get("data")
    if isinstance(data, dict):
        return _extract_order_id(data)
    return None


def _extract_order_status(payload: dict[str, Any]) -> str:
    for key in ("status", "order_status", "orderStatus", "state"):
        if payload.get(key) not in (None, ""):
            return _normalize_order_status(payload.get(key))
    data = payload.get("data")
    if isinstance(data, dict):
        return _extract_order_status(data)
    return "PENDING"


def _extract_order_price(payload: dict[str, Any]) -> Decimal | None:
    for key in ("average_price", "avg_price", "avgPrice", "executed_price", "price", "filled_price"):
        if payload.get(key) not in (None, ""):
            return _dec(payload.get(key))
    data = payload.get("data")
    if isinstance(data, dict):
        return _extract_order_price(data)
    return None


def _mt5_side(position: dict[str, Any]) -> str:
    try:
        return "LONG" if int(position.get("type", 0)) == 0 else "SHORT"
    except Exception:
        return "LONG"


def _mt5_opened_at(position: dict[str, Any]) -> datetime:
    value = position.get("time") or position.get("time_msc")
    try:
        if value is not None:
            ivalue = int(value)
            if ivalue > 10_000_000_000:
                ivalue = int(ivalue / 1000)
            return datetime.fromtimestamp(ivalue, tz=timezone.utc)
    except Exception:
        pass
    return datetime.now(timezone.utc)


def _upstox_position_values(position: dict[str, Any], deployment: StrategyDeployment) -> dict[str, Any] | None:
    qty = _dec(position.get("quantity") or position.get("net_quantity") or position.get("netQty") or position.get("day_buy_quantity") or 0)
    if qty == 0:
        return None
    symbol = str(
        position.get("instrument_token")
        or position.get("instrument_key")
        or position.get("tradingsymbol")
        or position.get("trading_symbol")
        or deployment.instrument_key
        or deployment.broker_symbol
        or deployment.instrument
    )
    side = "LONG" if qty > 0 else "SHORT"
    avg = _dec(position.get("average_price") or position.get("buy_price") or position.get("sell_price") or 0)
    current = _dec(position.get("last_price") or position.get("ltp") or avg, str(avg))
    pnl = _dec(position.get("pnl") or position.get("unrealised") or position.get("unrealized_pnl") or 0)
    realized = _dec(position.get("realised") or position.get("realized_pnl") or 0)
    return {"symbol": symbol, "side": side, "qty": abs(qty), "avg": avg, "current": current, "unrealized": pnl, "realized": realized, "opened_at": datetime.now(timezone.utc)}


def _mt5_position_values(position: dict[str, Any], deployment: StrategyDeployment) -> dict[str, Any] | None:
    qty = _dec(position.get("volume") or 0)
    if qty == 0:
        return None
    avg = _dec(position.get("price_open") or 0)
    current = _dec(position.get("price_current") or avg, str(avg))
    return {
        "broker_position_id": str(position.get("ticket") or position.get("position_id") or "").strip() or None,
        "symbol": str(position.get("symbol") or deployment.broker_symbol or deployment.instrument),
        "side": _mt5_side(position),
        "qty": abs(qty),
        "avg": avg,
        "current": current,
        "unrealized": _dec(position.get("profit") or 0),
        "realized": Decimal("0"),
        "opened_at": _mt5_opened_at(position),
        "stop_loss": _dec(position.get("sl")) if position.get("sl") not in (None, "", 0) else None,
        "target": _dec(position.get("tp")) if position.get("tp") not in (None, "", 0) else None,
    }


def _tradelocker_position_values(position: dict[str, Any], deployment: StrategyDeployment) -> dict[str, Any] | None:
    """TradeLocker /positions is a configured array mapped by the adapter.

    Do NOT use the Upstox parser here: TradeLocker uses qty/side/avgPrice/id,
    and silently dropping positions is a max-position-limit safety violation.
    """
    if position.get('qty') is None:
        raise RuntimeError('TradeLocker position has no quantity; refusing unsafe broker sync')
    qty = _dec(position['qty'])
    if qty <= 0:
        return None
    broker_id = str(position.get('broker_position_id') or position.get('id') or '').strip()
    symbol = str(position.get('symbol') or '').strip()
    side_raw = str(position.get('side') or '').strip().upper()
    if not broker_id or not symbol or side_raw not in {'BUY', 'SELL'}:
        raise RuntimeError('TradeLocker position missing broker ID, symbol or valid side')
    opened_at = datetime.now(timezone.utc)
    try:
        if position.get('openDate') not in (None, ''):
            iv = int(position['openDate'])
            opened_at = datetime.fromtimestamp(iv / (1000 if iv > 10_000_000_000 else 1), tz=timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise RuntimeError('TradeLocker position openDate cannot be parsed safely')
    avg = _dec(position.get('avgPrice'))
    if avg <= 0:
        raise RuntimeError('TradeLocker position average price is invalid')
    return {
        'broker_position_id': broker_id,
        'symbol': symbol,
        'side': 'LONG' if side_raw == 'BUY' else 'SHORT',
        'qty': qty,
        'avg': avg,
        # TradeLocker does not expose a guaranteed last-price field in the
        # positions table. Do not invent one; use avg and broker-provided PnL.
        'current': avg,
        'unrealized': _dec(position.get('unrealizedPl')),
        'realized': Decimal('0'),
        'opened_at': opened_at,
        'stop_loss': _dec(position['protection']['stop_loss']) if (position.get('protection') or {}).get('stop_loss') else None,
        'target': _dec(position['protection']['target']) if (position.get('protection') or {}).get('target') else None,
    }


def _ctrader_position_values(position: dict[str, Any], deployment: StrategyDeployment) -> dict[str, Any] | None:
    qty = _dec(position.get("volume") or position.get("lot_volume") or 0)
    if qty <= 0:
        return None
    side = str(position.get("side") or "").upper()
    if side not in {"LONG", "SHORT"}:
        side = "LONG" if str(position.get("tradeSide") or "1") in {"1", "BUY"} else "SHORT"
    avg = _dec(position.get("price_open") or position.get("price") or 0)
    current = _dec(position.get("price_current") or avg, str(avg))
    opened = position.get("time") or position.get("openTimestamp")
    opened_at = datetime.now(timezone.utc)
    try:
        if opened not in (None, ""):
            iv = int(opened)
            opened_at = datetime.fromtimestamp(iv / 1000 if iv > 10_000_000_000 else iv, tz=timezone.utc)
    except Exception:
        pass
    return {
        "broker_position_id": str(position.get("broker_position_id") or position.get("position_id") or "") or None,
        "symbol": str(position.get("symbol") or deployment.broker_symbol or deployment.instrument),
        "side": side,
        "qty": qty,
        "avg": avg,
        "current": current,
        "unrealized": _dec(position.get("profit") or position.get("unrealized_pnl") or 0),
        "realized": _dec(position.get("realized_pnl") or 0),
        "opened_at": opened_at,
        "stop_loss": _dec(position.get("sl")) if position.get("sl") not in (None, "", 0) else None,
        "target": _dec(position.get("tp")) if position.get("tp") not in (None, "", 0) else None,
    }


async def _write_log(db: AsyncSession, deployment: StrategyDeployment, event_type: str, message: str, level: str = "INFO", metadata: dict[str, Any] | None = None) -> None:
    db.add(LiveTradeLog(
        deployment_id=deployment.id,
        user_id=deployment.user_id,
        event_type=event_type,
        level=level,
        message=message,
        metadata_json=metadata or {},
    ))


async def _save_event(
    db: AsyncSession,
    *,
    provider_code: str,
    broker_account_id: UUID | None,
    deployment_id: UUID | None,
    broker_order_id: str | None,
    event_type: str,
    raw_payload: dict[str, Any],
    processed: bool = False,
) -> BrokerOrderEvent:
    event = BrokerOrderEvent(
        broker_provider_code=provider_code.upper(),
        broker_account_id=broker_account_id,
        deployment_id=deployment_id,
        broker_order_id=broker_order_id,
        event_type=event_type,
        raw_payload=_safe_payload(raw_payload),
        processed=processed,
    )
    db.add(event)
    await db.flush()
    return event


async def reconcile_orders(db: AsyncSession, deployment: StrategyDeployment, broker_orders: list[dict[str, Any]], provider_code: str) -> dict[str, int]:
    updated = 0
    unmatched = 0
    events = 0
    for raw in broker_orders or []:
        if not isinstance(raw, dict) or raw.get("success") is False:
            continue
        broker_order_id = _extract_order_id(raw)
        if not broker_order_id:
            continue
        status = _extract_order_status(raw)
        price = _extract_order_price(raw)
        await _save_event(
            db,
            provider_code=provider_code,
            broker_account_id=deployment.broker_account_id,
            deployment_id=deployment.id,
            broker_order_id=broker_order_id,
            event_type="BROKER_ORDER_SYNC",
            raw_payload=raw,
            processed=True,
        )
        events += 1
        local = (await db.execute(
            select(LiveOrder).where(
                LiveOrder.deployment_id == deployment.id,
                LiveOrder.broker_account_id == deployment.broker_account_id,
                LiveOrder.broker_order_id == broker_order_id,
            )
        )).scalar_one_or_none()
        if local is None:
            # Only an exact account-scoped strategyId can recover a lost ACK.
            # Never infer identity from side/size/time proximity or empty positions.
            if provider_code.upper() == 'TRADELOCKER' and raw.get('strategyId'):
                candidates = (await db.execute(select(LiveOrder).where(
                    LiveOrder.deployment_id == deployment.id,
                    LiveOrder.broker_account_id == deployment.broker_account_id,
                    LiveOrder.broker_order_id.is_(None), LiveOrder.status == 'PENDING',
                    LiveOrder.idempotency_key.is_not(None),
                ))).scalars().all()
                matches = [item for item in candidates if
                           'AX-' + hashlib.sha256(item.idempotency_key.encode()).hexdigest()[:28] == str(raw['strategyId'])]
                if len(matches) == 1:
                    local = matches[0]
                    local.broker_order_id = broker_order_id
            if local is None:
                unmatched += 1
                continue
        local.status = status
        if price is not None and price > 0:
            local.executed_price = price
        local.raw_response = {**(local.raw_response or {}), "broker_sync": _safe_payload(raw), "last_broker_sync_at": datetime.now(timezone.utc).isoformat()}
        updated += 1
    return {"orders_updated": updated, "orders_unmatched": unmatched, "order_events_saved": events}


async def reconcile_positions(db: AsyncSession, deployment: StrategyDeployment, broker_positions: list[dict[str, Any]], provider_code: str) -> dict[str, Any]:
    # A single deployment may fan one signal out to several broker accounts.
    # Reconciliation must therefore be account-scoped: syncing the primary
    # account must never mark copy-account positions CLOSED, and vice versa.
    open_rows = (await db.execute(
        select(LivePosition).where(
            LivePosition.deployment_id == deployment.id,
            LivePosition.broker_account_id == deployment.broker_account_id,
            LivePosition.status == "OPEN",
        )
    )).scalars().all()
    matched: set[str] = set()
    created = 0
    updated = 0
    closed = 0
    total_unrealized = Decimal("0")
    total_realized = Decimal("0")
    unrelated_positions_skipped = 0
    foreign_owner_conflicts = 0
    provider_upper = provider_code.upper()
    normalizer = (_tradelocker_position_values if provider_upper == "TRADELOCKER" else _mt5_position_values if provider_upper == "MT5" else _ctrader_position_values if provider_upper in {"CTRADER", "CTRADER_API"} else _upstox_position_values)

    for raw in broker_positions or []:
        if not isinstance(raw, dict) or raw.get("success") is False:
            continue
        values = normalizer(raw, deployment)
        if not values:
            continue
        # TradeLocker returns all instruments on one account. The same broker
        # account may be a primary for NAS100 and a copy target for GOLD.
        # Never create an XAUUSD position under a NAS100 deployment (or vice
        # versa). Account-scoped snapshots are still read in full so transport
        # errors cannot be mistaken for a flat account.
        if provider_upper == "TRADELOCKER" and not _tradelocker_position_matches_deployment(
            deployment, values["symbol"]
        ):
            unrelated_positions_skipped += 1
            continue
        total_unrealized += _dec(values.get("unrealized"))
        total_realized += _dec(values.get("realized"))
        broker_position_id = str(values.get("broker_position_id") or "").strip() or None
        existing = None
        # cTrader/hedging accounts can hold multiple positions with the same
        # symbol and side. Broker position id is therefore the authoritative
        # reconciliation key whenever it exists. Falling back to symbol+side is
        # reserved for legacy/local rows that do not yet have a broker id.
        if broker_position_id:
            existing = next((
                p for p in open_rows
                if str(p.id) not in matched
                and str(getattr(p, "broker_position_id", None) or "") == broker_position_id
            ), None)
        if existing is None:
            existing = next((
                p for p in open_rows
                if str(p.id) not in matched
                and not getattr(p, "broker_position_id", None)
                and p.side == values["side"]
                and _symbols_match(p.symbol, values["symbol"])
            ), None)
        if existing is None and provider_upper == "TRADELOCKER" and broker_position_id:
            # Even two deployments trading the SAME symbol must not each
            # manufacture ownership of one broker position. Only an existing
            # OPEN row under this deployment can be updated. Ownership across
            # deployments requires an explicit order/position reconciliation,
            # not time/qty/price guesses.
            foreign_owner = (await db.execute(select(LivePosition.id).where(
                LivePosition.broker_account_id == deployment.broker_account_id,
                LivePosition.broker_position_id == broker_position_id,
                LivePosition.deployment_id != deployment.id,
                LivePosition.status == "OPEN",
            ).limit(1))).scalar_one_or_none()
            if foreign_owner is not None:
                # Fail closed rather than assign a second position to this
                # deployment. Expose the count in reconciliation audit stats.
                foreign_owner_conflicts += 1
                continue
        if existing is None:
            existing = LivePosition(
                deployment_id=deployment.id,
                user_id=deployment.user_id,
                broker_account_id=deployment.broker_account_id,
                broker_position_id=values.get("broker_position_id"),
                symbol=values["symbol"],
                side=values["side"],
                qty=values["qty"],
                avg_entry_price=values["avg"],
                current_price=values["current"],
                stop_loss=values.get("stop_loss"),
                target=values.get("target"),
                unrealized_pnl=values["unrealized"],
                realized_pnl=values["realized"],
                status="OPEN",
                opened_at=values.get("opened_at") or datetime.now(timezone.utc),
            )
            db.add(existing)
            await db.flush()
            open_rows.append(existing)
            created += 1
        else:
            existing.broker_account_id = deployment.broker_account_id
            if values.get("broker_position_id"):
                existing.broker_position_id = values.get("broker_position_id")
            existing.symbol = values["symbol"]
            existing.qty = values["qty"]
            existing.avg_entry_price = values["avg"]
            existing.current_price = values["current"]
            existing.unrealized_pnl = values["unrealized"]
            existing.realized_pnl = values["realized"]
            if values.get("stop_loss") is not None or provider_upper == 'TRADELOCKER':
                existing.stop_loss = values.get("stop_loss")
            if values.get("target") is not None or provider_upper == 'TRADELOCKER':
                existing.target = values.get("target")
            updated += 1
        matched.add(str(existing.id))

    now = datetime.now(timezone.utc)
    closed_position_ids: list[UUID] = []
    for local in open_rows:
        if str(local.id) not in matched:
            local.status = "CLOSED"
            local.closed_at = local.closed_at or now
            local.unrealized_pnl = Decimal("0")
            closed_position_ids.append(local.id)
            closed += 1

    # Partial-exit management is position-scoped for both the primary account and
    # every copy account. If broker truth says the position is gone (SL/TP/manual
    # close/full exit), a still-PENDING management row must not linger forever.
    # Terminalize it immediately; this also prevents any future quote from trying
    # to partially close a broker position that no longer exists.
    management_states_closed = 0
    if closed_position_ids:
        management_states = (await db.execute(
            select(LivePositionManagementState).where(
                LivePositionManagementState.live_position_id.in_(closed_position_ids),
                LivePositionManagementState.partial_status.notin_([
                    "DONE", "SKIPPED_MIN_SIZE", "FAILED_TERMINAL", "BROKER_POSITION_CLOSED"
                ]),
            )
        )).scalars().all()
        for state in management_states:
            state.partial_status = "BROKER_POSITION_CLOSED"
            state.filled_at = state.filled_at or now
            state.last_error = None
            management_states_closed += 1
            await _write_log(
                db,
                deployment,
                "PARTIAL_EXIT_POSITION_ALREADY_CLOSED",
                "Broker reconciliation confirmed the managed position is already closed; partial management is terminalized.",
                "INFO",
                {
                    "live_position_id": str(state.live_position_id),
                    "broker_position_id": state.broker_position_id,
                    "broker_account_id": str(state.broker_account_id),
                    "partial_status": state.partial_status,
                },
            )

    if broker_positions:
        await _save_event(
            db,
            provider_code=provider_code,
            broker_account_id=deployment.broker_account_id,
            deployment_id=deployment.id,
            broker_order_id=None,
            event_type="BROKER_POSITION_SYNC",
            raw_payload={"positions_count": len(broker_positions), "positions": broker_positions[:25]},
            processed=True,
        )

    return {
        "positions_created": created,
        "positions_updated": updated,
        "positions_unrelated_skipped": unrelated_positions_skipped,
        "positions_foreign_owner_conflicts": foreign_owner_conflicts,
        "positions_closed": closed,
        "management_states_closed": management_states_closed,
        "open_positions_count": len([p for p in open_rows if p.status == "OPEN"]),
        "unrealized_pnl": str(total_unrealized),
        "realized_pnl": str(total_realized),
    }


async def sync_ctrader_account_positions_via_gateway(
    db: AsyncSession,
    deployment: StrategyDeployment,
    broker_account_id: UUID | str,
) -> dict[str, Any]:
    """Refresh one cTrader account over the existing persistent gateway.

    This is intentionally account-scoped so copy-account position management does
    not open another cTrader WebSocket and never syncs the primary account by
    mistake. Only broker position truth is required for partial-exit management.
    """
    from ..brokers.ctrader_order_gateway import request_account_snapshot

    broker = (await db.execute(
        select(BrokerAccount).where(BrokerAccount.id == broker_account_id)
    )).scalar_one_or_none()
    if broker is None:
        raise ValueError("cTrader account not found")
    if get_broker_code(broker) not in {"CTRADER", "CTRADER_API"}:
        raise ValueError("Persistent cTrader account refresh requires a cTrader account")

    response = await request_account_snapshot(
        broker_account_id=str(broker.id),
        deployment_id=str(deployment.id),
    )
    positions = response.get("positions") if isinstance(response.get("positions"), list) else []

    proxy = SimpleNamespace(**{c.name: getattr(deployment, c.name) for c in StrategyDeployment.__table__.columns})
    proxy.broker_account_id = broker.id
    result = await reconcile_positions(db, proxy, positions, "CTRADER")
    await _write_log(
        db,
        proxy,
        "COPY_BROKER_POSITION_SYNCED" if str(broker.id) != str(deployment.broker_account_id) else "BROKER_POSITION_SYNCED",
        "CTRADER account positions refreshed over persistent session",
        "INFO",
        {
            "broker_account_id": str(broker.id),
            "provider_code": "CTRADER",
            "transport": "PERSISTENT_SESSION",
            "broker_positions": len(positions),
            **result,
        },
    )
    return {"provider_code": "CTRADER", "positions_count": len(positions), **result}


# Background-only TradeLocker close-out reconciliation. This is intentionally
# separate from the pre-trade path: a pending exit must not cause extra REST
# requests every time a fresh 5-minute strategy signal arrives.
_TL_FULL_EXIT_HISTORY_INTERVAL_SECONDS = 90
_tl_full_exit_last_check: dict[tuple[str, str], float] = {}


async def reconcile_tradelocker_pending_full_exits(
    db: AsyncSession,
    deployment: StrategyDeployment,
    *,
    adapter: Any = None,
    force: bool = False,
) -> dict[str, Any]:
    """Reconcile broker-confirmed final FULL_EXIT orders for one account.

    The broker account must be an explicit field of *deployment*. Never infer
    an exit's completion just because positions are empty or the deployment
    is stopped. Only terminal TradeLocker history can transition to terminal DB
    statuses. No commit: caller owns transaction.

    TradeLocker's close call returns no order id, so FULL_EXIT orders carry the POSITION id. The
    confirmation is the filled closing order of exactly that position (positionId, isOpen=false, our
    side) at or after our request. Matching it as an order id never succeeded: exits stayed PLACED and
    every sync asked for the history again.
    """
    account_id = getattr(deployment, "broker_account_id", None)
    if not account_id:
        return {"full_exit_unconfirmed": 0, "full_exit_orders_updated": 0}
    exits = (await db.execute(select(LiveOrder).where(
        LiveOrder.deployment_id == deployment.id,
        LiveOrder.broker_account_id == account_id,
        LiveOrder.action == "FULL_EXIT",
        LiveOrder.status.in_(("PENDING", "PENDING_DEMO", "SUBMITTED", "PLACED", "ACCEPTED")),
        LiveOrder.broker_order_id.is_not(None),
        # The broker's history covers two days; an older exit cannot be confirmed by asking again.
        LiveOrder.created_at > datetime.now(timezone.utc) - timedelta(hours=46),
    ))).scalars().all()
    ids = list(dict.fromkeys(str(item.broker_order_id) for item in exits if item.broker_order_id))
    if not ids:
        return {"full_exit_unconfirmed": 0, "full_exit_orders_updated": 0}

    key = (str(deployment.id), str(account_id))
    now = time.monotonic()
    last_check = _tl_full_exit_last_check.get(key)
    if not force and last_check is not None and now - last_check < _TL_FULL_EXIT_HISTORY_INTERVAL_SECONDS:
        return {"full_exit_unconfirmed": len(ids), "full_exit_orders_updated": 0,
                "full_exit_history_skipped": "rate_limit_cooldown"}
    # Set BEFORE the request so a 429 does not produce an immediate retry storm.
    _tl_full_exit_last_check[key] = now
    if adapter is None:
        broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == account_id))).scalar_one_or_none()
        if broker is None or get_broker_code(broker) != "TRADELOCKER":
            raise ValueError("TradeLocker exit reconciliation requires its exact broker account")
        adapter = get_broker_adapter(broker, db)
    history = await adapter.get_order_history(ids, position_ids=ids)
    if not isinstance(history, list):
        raise RuntimeError("TradeLocker final order history unavailable; exit remains unconfirmed")
    terminal = {"FILLED", "CANCELLED", "REJECTED"}
    wanted = set(ids)
    verified = [record for record in history
                if isinstance(record, dict)
                and _extract_order_id(record) in wanted
                and _extract_order_status(record) in terminal]
    result = (await reconcile_orders(db, deployment, verified, "TRADELOCKER")) if verified else {}
    by_position = 0
    for item in exits:
        requested_ms = (item.created_at.timestamp() - 5) * 1000
        fills = [row for row in history if isinstance(row, dict)
                 and str(row.get("positionId") or "") == str(item.broker_order_id)
                 and str(row.get("isOpen")).lower() == "false" and _extract_order_status(row) == "FILLED"
                 and str(row.get("side") or "").upper() == str(item.side or "").upper()
                 and float(row.get("lastModified") or 0) >= requested_ms]
        if not fills:
            continue
        fill = max(fills, key=lambda row: float(row.get("lastModified") or 0))
        item.status = "FILLED"
        price = _extract_order_price(fill)
        if price is not None and price > 0:
            item.executed_price = price
        item.raw_response = {**(item.raw_response or {}), "requires_reconciliation": False,
                             "closing_order_id": str(fill.get("id") or ""), "broker_sync": _safe_payload(fill)}
        by_position += 1
    return {"full_exit_unconfirmed": len(ids) - by_position,
            "full_exit_orders_updated": int(result.get("orders_updated", 0)) + by_position,
            "full_exit_history_matched": len(verified) + by_position}


# One execution reads an account's positions first and runs the full funded verification moments later. The
# account lock is held throughout, so that verification reuses the read instead of requesting it again.
_PRETRADE_POSITIONS_REUSE_SECONDS = 10


def _remember_pretrade_positions(db: Any, account_id: Any, positions: list[dict[str, Any]]) -> None:
    info = getattr(db, 'info', None)
    if isinstance(info, dict) and order_request_context.get() is not None:
        info.setdefault('tradelocker_pretrade_positions', {})[str(account_id)] = (time.monotonic(), positions)


def take_pretrade_positions(db: Any, account_id: Any) -> list[dict[str, Any]] | None:
    """This execution's own recent positions read, usable once. Callers drop it after closing a position."""
    info = getattr(db, 'info', None)
    stored = info.get('tradelocker_pretrade_positions', {}).pop(str(account_id), None) if isinstance(info, dict) else None
    if stored is None or order_request_context.get() is None:
        return None
    return stored[1] if time.monotonic() - stored[0] <= _PRETRADE_POSITIONS_REUSE_SECONDS else None


async def sync_tradelocker_pretrade_positions(db: AsyncSession, deployment: StrategyDeployment, *, refresh_financials: bool = True) -> dict[str, Any]:
    """Fresh account-scoped TradeLocker position truth for primary AND copy entries.

    Unlike the expensive full background sync, this hot path never fetches
    balance/config/order lists unless a locally unconfirmed ENTRY requires
    order reconciliation. The broker /positions read is ALWAYS fresh; a 429
    fails closed, never interpreted as an empty position list.
    No commit: the primary/copy caller controls the transaction boundary.
    """
    broker = (await db.execute(select(BrokerAccount).where(
        BrokerAccount.id == deployment.broker_account_id,
    ))).scalar_one_or_none()
    if broker is None or get_broker_code(broker) != 'TRADELOCKER':
        raise ValueError('TradeLocker pre-trade sync requires a TradeLocker broker account')
    adapter = get_broker_adapter(broker, db)
    # Critical: verify ALL account positions, not just the deployment's symbol.
    # Do this BEFORE history/financial polling so a history 429 cannot leave
    # a CLOSED-by-SL position falsely OPEN in the local DB.
    positions = await adapter.get_positions()
    if not isinstance(positions, list):
        raise RuntimeError('TradeLocker position snapshot unavailable; entry blocked')
    _remember_pretrade_positions(db, broker.id, positions)
    position_result = await reconcile_positions(db, deployment, positions, 'TRADELOCKER')

    # A broker ACK is not proof of fill. Before clearing the pending-entry guard,
    # check broker order history; if unavailable, keep PENDING/PLACED (fail closed).
    pending = (await db.execute(select(LiveOrder.broker_order_id).where(
        LiveOrder.deployment_id == deployment.id,
        LiveOrder.broker_account_id == deployment.broker_account_id,
        LiveOrder.status.in_(('PLACED', 'SUBMITTED', 'PENDING', 'PENDING_DEMO')),
        or_(LiveOrder.action.is_(None), LiveOrder.action == 'ENTRY'),
    ))).scalars().all()
    pending_ids = [str(p) for p in pending if p]
    order_result = {}
    if pending:
        try:
            orders = await adapter.get_orders()
            # Lost acknowledgements have no broker ID. Fetch only exact
            # account-scoped strategy identifiers; never infer a fill by size.
            if any(p is None for p in pending):
                keys = (await db.execute(select(LiveOrder.idempotency_key).where(
                    LiveOrder.deployment_id == deployment.id,
                    LiveOrder.broker_account_id == deployment.broker_account_id,
                    LiveOrder.status == 'PENDING',
                    LiveOrder.broker_order_id.is_(None),
                    LiveOrder.idempotency_key.is_not(None),
                    LiveOrder.action == 'ENTRY',
                ))).scalars().all()
                strategies = ['AX-' + hashlib.sha256(key.encode()).hexdigest()[:28] for key in keys]
                orders.extend(await adapter.get_order_history(pending_ids, strategy_ids=strategies))
            else:
                orders.extend(await adapter.get_order_history(pending_ids))
            order_result = await reconcile_orders(db, deployment, orders, 'TRADELOCKER')
        except Exception as exc:
            await _write_log(db, deployment, 'TRADELOCKER_PENDING_ORDER_UNVERIFIED',
                             'Broker position snapshot refreshed; pending entry order could not be verified',
                             'WARNING', {'broker_account_id': str(deployment.broker_account_id), 'error': str(exc)[:300]})
    # Order sizing may use Broker Balance. It must not silently rely on an
    # indefinitely stale financial snapshot when the background poll is OFF.
    # Reuse only a recent successful sync, otherwise fetch fresh account info.
    if refresh_financials and hasattr(adapter, 'get_account_info'):
        meta = dict(getattr(broker, 'metadata_json', None) or {})
        last_test = meta.get('last_test') or {}
        last_at = None
        if isinstance(last_test, dict) and last_test.get('connected') is True and last_test.get('synced_at'):
            try:
                last_at = datetime.fromisoformat(str(last_test['synced_at']).replace('Z', '+00:00'))
                if last_at.tzinfo is None:
                    last_at = last_at.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                last_at = None
        # Entry sizing requires current financial truth, not a background equity
        # snapshot from before a close/deposit. Only stable identity is cached by
        # the shared adapter; positions and /state remain fresh for each entry.
        # Reuse an already verified financial snapshot only for a *very short*
        # window; consecutive primary/copy pre-trade checks need not each call
        # /trade/accounts and /state if the same account was verified seconds ago.
        # Never cache position truth: it was freshly reconciled above.
        recent = bool(last_at and (datetime.now(timezone.utc) - last_at).total_seconds() <= 10
                      and isinstance(last_test, dict) and _dec(last_test.get('balance')) > 0)
        if not recent:
            info = await adapter.get_account_info()
            if not isinstance(info, dict) or not info.get('connected') or _dec(info.get('balance')) <= 0:
                raise RuntimeError('TradeLocker broker balance unavailable; risk sizing blocked')
            # Pre-trade sizing must use fresh broker truth without writing the
            # shared broker_accounts metadata row while position reconciliation
            # holds other locks. Background broker sync owns persisted metadata.
            # This avoids transaction lock inversion with the reconciliation
            # worker and prevents a later SELECT from autoflushing this large
            # JSON document during the live order path.
            last_test = {
                'connected': True, 'message': info.get('message'),
                'account_login': info.get('account_login'), 'server': info.get('server'),
                'balance': str(info['balance']),
                'equity': str(info.get('equity')) if info.get('equity') is not None else None,
                'free_margin': str(info.get('free_margin')) if info.get('free_margin') is not None else None,
                'currency': info.get('currency'),
                'synced_at': datetime.now(timezone.utc).isoformat(),
            }
        # Auto-order preview reads this per-AsyncSession snapshot before the
        # persisted account metadata; risk sizing is NEVER based on stale
        # account metadata when the broker returned fresher financial data.
        # No snapshot is shared between sessions/deployments/accounts.
        session_info = getattr(db, 'info', None)
        if isinstance(session_info, dict) and isinstance(last_test, dict):
            session_info.setdefault('tradelocker_pretrade_financial_snapshots', {})[str(broker.id)] = dict(last_test)

    await _write_log(db, deployment, 'TRADELOCKER_PRE_TRADE_POSITIONS_SYNCED',
                     'Fresh TradeLocker account positions verified before risk/position gates',
                     'INFO', {'broker_account_id': str(deployment.broker_account_id),
                              'broker_positions': len(positions), **position_result, **order_result})
    return {'provider_code': 'TRADELOCKER', 'positions_count': len(positions),
            **position_result, **order_result}


async def sync_copy_target_positions(db: AsyncSession, deployment: StrategyDeployment, *, reconcile_full_exits: bool = False, refresh_financials: bool = True) -> dict[str, Any]:
    """Refresh broker position truth for one copy-trading target account.

    Copy targets share the deployment id but have their own broker_account_id.
    The normal deployment sync is intentionally primary-account scoped, so using
    it for a copy target would silently reload/sync the primary account.  This
    helper performs only the account-specific position refresh needed by the
    copy risk gate and never commits or mutates the primary deployment row.
    """
    if not getattr(deployment, "broker_account_id", None):
        raise ValueError("Copy target broker account is missing")

    broker = (await db.execute(
        select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id)
    )).scalar_one_or_none()
    if broker is None:
        raise ValueError("Copy target broker account not found")
    if str(getattr(broker, "status", "") or "").upper() != "CONNECTED":
        raise ValueError("Copy target broker account is not CONNECTED")

    provider_code = get_broker_code(broker)
    adapter = get_broker_adapter(broker, db)
    symbol = (
        getattr(deployment, "broker_symbol", None)
        or getattr(deployment, "instrument", None)
        or getattr(deployment, "instrument_key", None)
    )

    if provider_code == "TRADELOCKER":
        # Preserve the fast pre-trade path; background worker additionally
        # checks the exact copy account's pending FULL_EXIT IDs at low cadence.
        result = await sync_tradelocker_pretrade_positions(db, deployment, refresh_financials=refresh_financials)
        if reconcile_full_exits:
            try:
                result.update(await reconcile_tradelocker_pending_full_exits(
                    db, deployment, adapter=adapter))
            except Exception as exc:
                result["full_exit_history_warning"] = str(exc)[:300]
        return result
    else:
        try:
            positions = await adapter.get_positions(symbol) or []
        except TypeError:
            positions = await adapter.get_positions() or []

    if positions and isinstance(positions[0], dict) and positions[0].get("success") is False:
        raise RuntimeError(str(positions[0].get("message") or "Copy broker positions fetch failed"))

    copy_order_result = {}
    if provider_code == "TRADELOCKER":
        active_orders = await adapter.get_orders() or []
        pending_ids = (await db.execute(select(LiveOrder.broker_order_id).where(
            LiveOrder.deployment_id == deployment.id,
            LiveOrder.broker_account_id == deployment.broker_account_id,
            LiveOrder.status.in_(("PLACED", "SUBMITTED", "PENDING", "PENDING_DEMO")),
            or_(LiveOrder.action.is_(None), LiveOrder.action == "ENTRY"),
            LiveOrder.broker_order_id.is_not(None),
        ))).scalars().all()
        if pending_ids:
            try:
                active_orders.extend(await adapter.get_order_history(pending_ids))
            except Exception as exc:
                # The pending-ACK entry risk gate remains blocked until broker
                # history confirms the fill/rejection, never assume filled.
                await _write_log(db, deployment, "COPY_ORDER_HISTORY_WARNING",
                                 f"TradeLocker order history pending verification: {exc}", "WARNING")
        copy_order_result = await reconcile_orders(db, deployment, active_orders, provider_code)
    result = await reconcile_positions(db, deployment, positions, provider_code)
    await _write_log(
        db,
        deployment,
        "COPY_BROKER_POSITION_SYNCED",
        f"{provider_code} copy-account positions refreshed before risk checks",
        "INFO",
        {
            "broker_account_id": str(deployment.broker_account_id),
            "provider_code": provider_code,
            "broker_positions": len(positions),
            **copy_order_result,
            **result,
        },
    )
    return {"provider_code": provider_code, "positions_count": len(positions), **copy_order_result, **result}


async def _record_funded_account_snapshot(db: AsyncSession, deployment: StrategyDeployment, broker_account_id: Any,
                                          account_info: dict[str, Any] | None, now: datetime, source: str) -> dict[str, Any] | None:
    """FUNDED deployments only: feed this sync's verified balance/equity to the account-level
    funded state (savepoint inside this transaction; never raises). STANDARD is untouched."""
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        return None
    if not (isinstance(account_info, dict) and account_info.get("connected")):
        return None
    from .funded_account_state_service import record_broker_snapshot_safely
    result = await record_broker_snapshot_safely(db, broker_account_id=broker_account_id, info=account_info,
                                                 observed_at=now, source=source)
    return {"outcome": result.outcome, "state_version": result.state_version, "status": result.status, "reason": result.reason}


async def sync_deployment_broker_state(db: AsyncSession, deployment_id: UUID | str) -> dict[str, Any]:
    """Full verified refresh of the deployment's own (primary) broker account."""
    deployment = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment_id))).scalar_one_or_none()
    if deployment is None:
        raise ValueError("Deployment not found")
    return await _sync_account_broker_state(db, deployment)


async def sync_funded_follower_broker_state(db: AsyncSession, target: Any) -> dict[str, Any]:
    """The same refresh for a follower account (funded_follower_setup.follower_target).

    Orders and positions are reconciled under the primary deployment id and the follower's account id,
    and the follower's own funded account state and exposure are updated. The detached target means the
    primary deployment row is never read or changed here.
    """
    if not getattr(target, "_funded_follower_id", None):
        raise ValueError("A funded follower target is required")
    return await _sync_account_broker_state(db, target)


async def _sync_account_broker_state(db: AsyncSession, deployment: Any) -> dict[str, Any]:
    if order_request_context.get() is not None or sync_read_memo.get() is not None:
        return await _sync_account_broker_state_once(db, deployment)
    token = sync_read_memo.set({})  # one order-history read serves every check of this sync
    try:
        return await _sync_account_broker_state_once(db, deployment)
    finally:
        sync_read_memo.reset(token)


async def _sync_account_broker_state_once(db: AsyncSession, deployment: Any) -> dict[str, Any]:
    if not deployment.broker_account_id:
        raise ValueError("No broker account connected to this deployment")
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None:
        raise ValueError("Broker account not found")
    provider_code = get_broker_code(broker)
    adapter = get_broker_adapter(broker, db)
    now = datetime.now(timezone.utc)

    orders: list[dict[str, Any]] = []
    positions: list[dict[str, Any]] = []
    warnings: list[str] = []
    account_info: dict[str, Any] | None = None
    # Funded exposure (Phase 1D): the broker's ACTIVE orders, before final-history rows are added.
    active_orders: list[dict[str, Any]] = []
    active_orders_ok = hasattr(adapter, "get_orders")
    history_rows: list[dict[str, Any]] = []  # TradeLocker /ordersHistory rows (final by API definition)

    # Always refresh account financial state as part of broker sync. Funded live
    # trading requires fresh balance + equity and must never rely on deployment
    # fallback capital.
    async def refresh_financials() -> None:
        nonlocal account_info
        now = datetime.now(timezone.utc)
        if not hasattr(adapter, "get_account_info"):
            return
        try:
            account_info = await adapter.get_account_info() or {}
            if isinstance(account_info, dict) and account_info.get("connected"):
                broker.status = "CONNECTED"
                broker.last_connected_at = now
                meta = dict(broker.metadata_json or {})
                meta["last_test"] = {
                    "connected": True,
                    "message": account_info.get("message"),
                    "account_login": account_info.get("account_login"),
                    "server": account_info.get("server"),
                    "balance": str(account_info.get("balance")) if account_info.get("balance") is not None else None,
                    "equity": str(account_info.get("equity")) if account_info.get("equity") is not None else None,
                    "free_margin": str(account_info.get("free_margin")) if account_info.get("free_margin") is not None else None,
                    "unrealized_pnl": str(account_info.get("unrealized_pnl")) if account_info.get("unrealized_pnl") is not None else None,
                    "currency": account_info.get("currency"),
                    "warning": account_info.get("warning"),
                    "synced_at": now.isoformat(),
                }
                # Keep cTrader's selected-account snapshot current as well. Several
                # UI/readiness surfaces use this object, so stale OAuth-time balance
                # must not survive after a live broker sync.
                selected = meta.get("ctrader_selected_account")
                if isinstance(selected, dict):
                    selected = dict(selected)
                    if account_info.get("balance") is not None:
                        selected["balance"] = account_info.get("balance")
                    if account_info.get("equity") is not None:
                        selected["equity"] = account_info.get("equity")
                    if account_info.get("currency"):
                        selected["currency"] = account_info.get("currency")
                    selected["financial_synced_at"] = now.isoformat()
                    meta["ctrader_selected_account"] = selected
                broker.metadata_json = meta
                session_info = getattr(db, "info", None)
                if provider_code == "TRADELOCKER" and isinstance(session_info, dict):
                    # Order sizing in this session uses the newest verified financials.
                    session_info.setdefault("tradelocker_pretrade_financial_snapshots", {})[str(broker.id)] = dict(meta["last_test"])
                # Publish the exact financial pair and adapter observation timestamp to the
                # same account_snapshot consumed by the Brokers UI and funded guard. For
                # TradeLocker, equity is account_equity (projectedBalance), not the legacy
                # `equity` field which is intentionally None.
                try:
                    from .account_snapshot_service import build_account_snapshot, persist_account_snapshot
                    snapshot = build_account_snapshot(account_info, provider=provider_code, now=now)
                    if snapshot is not None:
                        await db.flush()
                        await persist_account_snapshot(db, broker.id, snapshot)
                        await db.refresh(broker, attribute_names=["metadata_json"])
                        logger.info(
                            "BROKER_FINANCIAL_SNAPSHOT_STORED account_suffix=%s provider=%s has_balance=%s has_equity=%s snapshot_at=%s",
                            str(broker.id)[-4:], provider_code,
                            snapshot.get("balance") not in (None, ""),
                            snapshot.get("account_equity") not in (None, ""),
                            snapshot.get("snapshot_at"),
                        )
                    else:
                        logger.warning(
                            "BROKER_FINANCIAL_SNAPSHOT_REJECTED account_suffix=%s provider=%s reason=missing_or_invalid_observation",
                            str(broker.id)[-4:], provider_code,
                        )
                except Exception:
                    # Do not mark financials fresh merely because the /state endpoint
                    # returned 200. The funded account-state service below remains
                    # authoritative and will fail closed if no verified snapshot is stored.
                    logger.exception("BROKER_FINANCIAL_SNAPSHOT_STORE_FAILED account_suffix=%s provider=%s",
                                     str(broker.id)[-4:], provider_code)
                if hasattr(broker, "last_connection_result"):
                    broker.last_connection_result = {
                        "connected": True,
                        "message": account_info.get("message"),
                        "account_login": account_info.get("account_login"),
                        "server": account_info.get("server"),
                        "balance": str(account_info.get("balance")) if account_info.get("balance") is not None else None,
                        "equity": str(account_info.get("equity")) if account_info.get("equity") is not None else None,
                        "free_margin": str(account_info.get("free_margin")) if account_info.get("free_margin") is not None else None,
                        "unrealized_pnl": str(account_info.get("unrealized_pnl")) if account_info.get("unrealized_pnl") is not None else None,
                        "currency": account_info.get("currency"),
                        "synced_at": now.isoformat(),
                    }
            elif isinstance(account_info, dict):
                warnings.append(str(account_info.get("message") or "Broker account-info refresh failed"))
        except Exception as exc:
            warnings.append(f"Broker account-info refresh failed: {exc}")

    # FUNDED TradeLocker: equity must be read AFTER positions/orders (see _refresh_equity_after_positions).
    # One /state read there serves the whole sync instead of a second one before it.
    equity_last = (provider_code == "TRADELOCKER"
                   and str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED")
    if not equity_last:
        await refresh_financials()

    if provider_code == 'TRADELOCKER':
        # Position truth must not be starved by a throttled order-history read.
        # Other brokers keep their original sync ordering.
        positions = take_pretrade_positions(db, broker.id)
        if positions is None:
            positions = await adapter.get_positions()
        if not isinstance(positions, list):
            raise RuntimeError('TradeLocker broker position snapshot unavailable')

    if hasattr(adapter, "get_orders"):
        try:
            orders = await adapter.get_orders() or []
        except Exception as exc:
            if provider_code != 'TRADELOCKER':
                raise
            # No order-state inference is permitted. Pending entries remain
            # pending, but the independently verified positions can still sync.
            warnings.append(f'TradeLocker active orders unavailable; outstanding orders remain unconfirmed: {exc}')
            orders = []
            active_orders_ok = False
        if orders and isinstance(orders[0], dict) and orders[0].get("success") is False:
            warnings.append(str(orders[0].get("message") or "Broker orders fetch failed"))
            orders = []
            active_orders_ok = False
        active_orders = list(orders)
        if provider_code == "TRADELOCKER" and hasattr(adapter, "get_order_history"):
            # Final market-order fills disappear from /orders. Only fetch
            # recent final history for locally unconfirmed broker order IDs;
            # avoid re-ingesting hundreds of finalized orders every 10 seconds.
            pending_ids = (await db.execute(select(LiveOrder.broker_order_id).where(
                LiveOrder.deployment_id == deployment.id,
                LiveOrder.broker_account_id == deployment.broker_account_id,
                LiveOrder.status.in_(("PLACED", "SUBMITTED", "PENDING", "PENDING_DEMO")),
                or_(LiveOrder.action.is_(None), LiveOrder.action == "ENTRY"),
                LiveOrder.broker_order_id.is_not(None),
            ))).scalars().all()
            if pending_ids:
                try:
                    history_rows = list(await adapter.get_order_history(pending_ids) or [])
                    orders.extend(history_rows)
                except Exception as exc:
                    warnings.append(f"TradeLocker order history not available; outstanding orders remain unconfirmed: {exc}")
            if active_orders_ok and order_request_context.get() is None:
                from .unsent_order_recovery import recover_unsent_entries
                try:
                    async with db.begin_nested():
                        found = await recover_unsent_entries(
                            db, deployment_id=deployment.id, broker_account_id=broker.id, adapter=adapter,
                            positions=positions, active_orders=active_orders)
                    history_rows.extend(found)
                    orders.extend(found)
                except Exception as exc:
                    warnings.append(f"Unconfirmed entry orders could not be verified: {type(exc).__name__}")
    if provider_code != 'TRADELOCKER' and hasattr(adapter, "get_positions"):
        if provider_code == "MT5":
            try:
                positions = await adapter.get_positions(deployment.instrument) or []
            except TypeError:
                positions = await adapter.get_positions() or []
        else:
            positions = await adapter.get_positions() or []
        if positions and isinstance(positions[0], dict) and positions[0].get("success") is False:
            warnings.append(str(positions[0].get("message") or "Broker positions fetch failed"))
            positions = []

    if equity_last:
        await refresh_financials()
    order_result = await reconcile_orders(db, deployment, orders, provider_code)
    position_result = await reconcile_positions(db, deployment, positions, provider_code)
    if provider_code == "TRADELOCKER":
        try:
            order_result.update(await reconcile_tradelocker_pending_full_exits(
                db, deployment, adapter=adapter))
        except Exception as exc:
            # Leave unresolved FULL_EXIT orders PLACED. A broker 429, missing
            # history or timeout can NEVER prove an exit completed.
            warnings.append(f"TradeLocker FULL_EXIT history unconfirmed: {str(exc)[:200]}")

    deployment.last_broker_sync_at = now
    deployment.last_live_sync_at = now
    deployment.live_sync_error_count = 0
    deployment.live_sync_last_error = None
    deployment.last_heartbeat_at = now

    async def record_snapshot() -> dict[str, Any] | None:
        return await _record_funded_account_snapshot(
            db, deployment, broker.id, account_info, datetime.now(timezone.utc) if equity_last else now, "DEPLOYMENT_SYNC")

    funded_account_state = None if equity_last else await record_snapshot()
    funded_exposure = None
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        from .funded_broker_exposure import sync_funded_exposure_safely
        funded_exposure = await sync_funded_exposure_safely(
            db, deployment=deployment, provider_code=provider_code, positions=positions, orders=active_orders,
            orders_ok=active_orders_ok, observed_at=now, adapter=adapter, source="DEPLOYMENT_SYNC",
            history_rows=history_rows, account_info=account_info if equity_last else None)
        if equity_last and "equity_after_positions" not in (funded_exposure or {}):
            # The exposure read was incomplete: still record the verified balance/equity.
            funded_account_state = await record_snapshot()
    funded_guard = None
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        try:
            from .funded_guard_service import evaluate_funded_guard
            funded_decision = await evaluate_funded_guard(db, deployment, purpose="SYNC", persist_decision=False, auto_pause_on_breach=True)
            funded_guard = funded_decision.to_dict()
        except Exception as exc:
            warnings.append(f"Funded guard evaluation failed: {exc}")
            funded_guard = {"allowed_new_entry": False, "guard_status": "BLOCKED", "reason": str(exc)}

    await _write_log(
        db,
        deployment,
        "BROKER_STATE_SYNCED" if not warnings else "BROKER_SYNC_WARNING",
        f"{provider_code} broker sync completed" if not warnings else f"{provider_code} broker sync completed with warnings",
        "INFO" if not warnings else "WARNING",
        {"provider_code": provider_code, "orders_count": len(orders), "positions_count": len(positions), "warnings": warnings, "account_info": _safe_payload(account_info or {}), "funded_guard": funded_guard, **order_result, **position_result,
         **({"funded_account_state": funded_account_state} if funded_account_state is not None else {}),
         **({"funded_exposure": _safe_payload(funded_exposure)} if funded_exposure is not None else {})},
    )
    await db.commit()
    return {
        "success": True,
        "deployment_id": str(deployment.id),
        "provider_code": provider_code,
        "last_broker_sync_at": now.isoformat(),
        "orders_count": len(orders),
        "positions_count": len(positions),
        "warnings": warnings,
        "account_info": _safe_payload(account_info or {}),
        "funded_guard": funded_guard,
        **order_result,
        **position_result,
    }


async def replay_pending_ctrader_execution_events(db: AsyncSession, deployment: StrategyDeployment) -> int:
    """Apply broker fills that arrived before the local order was committed.

    The market worker saves every execution event independently of the strategy
    transaction. A fast broker fill can precede that transaction's commit; the
    ordinary position snapshot repairs exposure, and this pass repairs the
    associated order and signal state without re-sending an external action.
    """
    pending = (
        await db.execute(
            select(BrokerOrderEvent)
            .where(
                BrokerOrderEvent.deployment_id == deployment.id,
                BrokerOrderEvent.event_type == "CTRADER_EXECUTION_EVENT",
                BrokerOrderEvent.processed.is_(False),
            )
            .order_by(BrokerOrderEvent.created_at, BrokerOrderEvent.id)
            .limit(100)
        )
    ).scalars().all()
    replayed = 0
    for event in pending:
        payload = event.raw_payload if isinstance(event.raw_payload, dict) else {}
        order_data = payload.get("order") if isinstance(payload.get("order"), dict) else {}
        trade_data = order_data.get("tradeData") if isinstance(order_data.get("tradeData"), dict) else {}
        client_id = order_data.get("clientOrderId") or trade_data.get("label")
        identifiers = []
        if event.broker_order_id:
            identifiers.append(LiveOrder.broker_order_id == event.broker_order_id)
        if client_id:
            identifiers.append(LiveOrder.client_order_id == str(client_id))
        if not identifiers:
            continue
        local_order = (
            await db.execute(
                select(LiveOrder).where(LiveOrder.deployment_id == deployment.id, or_(*identifiers)).limit(1)
            )
        ).scalar_one_or_none()
        if local_order is None:
            continue
        execution_type = int(payload.get("executionType") or 0)
        status = {2: "PLACED", 3: "FILLED", 5: "CANCELLED", 7: "REJECTED", 11: "PARTIAL"}.get(execution_type)
        if status and (local_order.status not in {"FILLED", "RECONCILED"} or status == "FILLED"):
            local_order.status = status
        deal_data = payload.get("deal") if isinstance(payload.get("deal"), dict) else {}
        price = deal_data.get("executionPrice") or order_data.get("executionPrice")
        if price not in (None, ""):
            local_order.executed_price = _dec(price)
        if event.broker_order_id:
            local_order.broker_order_id = event.broker_order_id
        if local_order.status == "FILLED" and local_order.signal_id:
            signal = (
                await db.execute(select(LiveSignal).where(LiveSignal.id == local_order.signal_id))
            ).scalar_one_or_none()
            if signal is not None:
                signal.status = "EXECUTED"
        local_order.raw_response = {
            **(local_order.raw_response or {}),
            "replayed_execution_event_id": str(event.id),
        }
        if status == "FILLED" and local_order.trace_id:
            from ...core.redis_manager import redis_manager
            from .live_latency_trace_service import LiveLatencyTraceService

            trace = LiveLatencyTraceService(redis_manager.client if redis_manager.is_available else None)
            snapshot = await trace.snapshot(local_order.trace_id)
            if snapshot and not snapshot.get("t14_broker_fill_received_at"):
                try:
                    received_at = datetime.fromisoformat(str(payload.get("_received_at")))
                except (TypeError, ValueError):
                    received_at = datetime.now(timezone.utc)
                await trace.mark(local_order.trace_id, "t14", at=received_at, status="BROKER_FILLED")
            if snapshot:
                await trace.mark(local_order.trace_id, "t15", status="LOCAL_ORDER_UPDATED")
                position_data = payload.get("position") if isinstance(payload.get("position"), dict) else {}
                position_id = position_data.get("positionId")
                if position_id not in (None, ""):
                    local_position = (
                        await db.execute(select(LivePosition).where(
                            LivePosition.deployment_id == deployment.id,
                            LivePosition.broker_position_id == str(position_id),
                        ).limit(1))
                    ).scalar_one_or_none()
                    if local_position is not None:
                        await trace.mark(local_order.trace_id, "t16", status="LOCAL_POSITION_UPDATED")
                await trace.persist(db, local_order.trace_id)
        event.processed = True
        replayed += 1
    return replayed


async def sync_ctrader_deployment_via_gateway(
    db: AsyncSession,
    deployment_id: UUID | str,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """Reconcile cTrader without opening another WebSocket in this process."""
    from ..brokers.ctrader_order_gateway import request_account_snapshot

    deployment = (
        await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment_id))
    ).scalar_one_or_none()
    if deployment is None or not deployment.broker_account_id:
        raise ValueError("Deployment/broker account not found")
    broker = (
        await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))
    ).scalar_one_or_none()
    if broker is None or get_broker_code(broker) not in {"CTRADER", "CTRADER_API"}:
        raise ValueError("Persistent reconciliation is only available for cTrader")

    response = await request_account_snapshot(
        broker_account_id=str(broker.id),
        deployment_id=str(deployment.id),
    )
    orders = response.get("orders") if isinstance(response.get("orders"), list) else []
    positions = response.get("positions") if isinstance(response.get("positions"), list) else []
    account_info = response.get("account_info") if isinstance(response.get("account_info"), dict) else {}
    now = datetime.now(timezone.utc)

    if account_info.get("connected"):
        broker.status = "CONNECTED"
        broker.last_connected_at = now
        meta = dict(broker.metadata_json or {})
        last_test = {
            "connected": True,
            "message": account_info.get("message"),
            "account_login": account_info.get("account_login"),
            "server": account_info.get("server"),
            "balance": str(account_info.get("balance")) if account_info.get("balance") is not None else None,
            "equity": str(account_info.get("equity")) if account_info.get("equity") is not None else None,
            "unrealized_pnl": str(account_info.get("unrealized_pnl")) if account_info.get("unrealized_pnl") is not None else None,
            "currency": account_info.get("currency"),
            "synced_at": now.isoformat(),
            "transport": "PERSISTENT_SESSION",
        }
        meta["last_test"] = last_test
        selected = meta.get("ctrader_selected_account")
        if isinstance(selected, dict):
            selected = dict(selected)
            for key in ("balance", "equity", "currency"):
                if account_info.get(key) is not None:
                    selected[key] = account_info.get(key)
            selected["financial_synced_at"] = now.isoformat()
            meta["ctrader_selected_account"] = selected
        broker.metadata_json = meta
        broker.last_connection_result = last_test

    order_result = await reconcile_orders(db, deployment, orders, "CTRADER")
    position_result = await reconcile_positions(db, deployment, positions, "CTRADER")
    execution_events_replayed = await replay_pending_ctrader_execution_events(db, deployment)
    deployment.last_broker_sync_at = now
    deployment.last_live_sync_at = now
    deployment.live_sync_error_count = 0
    deployment.live_sync_last_error = None
    deployment.last_heartbeat_at = now
    await _record_funded_account_snapshot(db, deployment, broker.id, account_info, now, "CTRADER_GATEWAY_SYNC")
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        from .funded_broker_exposure import sync_funded_exposure_safely
        await sync_funded_exposure_safely(
            db, deployment=deployment, provider_code="CTRADER", positions=positions, orders=orders,
            orders_ok=True, observed_at=now, source="CTRADER_GATEWAY_SYNC")

    funded_guard = None
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        from .funded_guard_service import evaluate_funded_guard
        funded_guard = (
            await evaluate_funded_guard(
                db,
                deployment,
                purpose="SYNC",
                persist_decision=False,
                auto_pause_on_breach=True,
            )
        ).to_dict()

    await _write_log(
        db,
        deployment,
        "BROKER_STATE_SYNCED",
        "CTRADER broker sync completed over persistent session",
        metadata={
            "transport": "PERSISTENT_SESSION",
            "orders_count": len(orders),
            "positions_count": len(positions),
            "execution_events_replayed": execution_events_replayed,
            "account_info": _safe_payload(account_info),
            "funded_guard": funded_guard,
            **order_result,
            **position_result,
        },
    )
    if commit:
        await db.commit()
    else:
        # Strategy execution keeps its transaction-scoped advisory lock and
        # signal/position state until the final order outcome is recorded.
        await db.flush()
    return {
        "success": True,
        "deployment_id": str(deployment.id),
        "provider_code": "CTRADER",
        "transport": "PERSISTENT_SESSION",
        "last_broker_sync_at": now.isoformat(),
        "orders_count": len(orders),
        "positions_count": len(positions),
        "execution_events_replayed": execution_events_replayed,
        "account_info": _safe_payload(account_info),
        "funded_guard": funded_guard,
        **order_result,
        **position_result,
    }


def clamp_live_sync_interval(settings: PlatformTradingSettings, value: int | None) -> int:
    min_s = int(getattr(settings, "min_broker_sync_interval_seconds", 5) or 5)
    max_s = int(getattr(settings, "max_broker_sync_interval_seconds", 300) or 300)
    default_s = int(getattr(settings, "default_broker_sync_interval_seconds", 10) or 10)
    min_s = max(5, min_s)
    max_s = min(300, max(max_s, min_s))
    raw = int(value or default_s)
    return max(min_s, min(max_s, raw))


async def should_auto_sync_deployment(db: AsyncSession, deployment: StrategyDeployment, settings: PlatformTradingSettings | None = None) -> tuple[bool, str, int]:
    settings = settings or await get_platform_trading_settings(db)
    interval = clamp_live_sync_interval(settings, getattr(deployment, "live_sync_interval_seconds", None))
    if not bool(getattr(settings, "broker_auto_sync_enabled", True)):
        return False, "Platform broker auto sync is disabled", interval
    if deployment.status != "RUNNING":
        return False, f"Deployment is {deployment.status}", interval
    # Auto Runner depends on fresh broker truth for position/risk decisions.
    # Treat an active auto-runner as an implicit broker-sync request so older
    # deployments created before live_sync_enabled defaulted ON do not remain stale.
    sync_requested = bool(getattr(deployment, "live_sync_enabled", False)) or bool(getattr(deployment, "auto_runner_enabled", False))
    if not sync_requested:
        return False, "Deployment live sync and auto runner are OFF", interval
    if not deployment.broker_account_id:
        return False, "No broker account", interval
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None or broker.status != "CONNECTED":
        return False, "Broker is not CONNECTED", interval
    if (
        runtime_settings.live_event_pipeline_enabled
        and runtime_settings.live_market_worker_enabled
        and get_broker_code(broker) in {"CTRADER", "CTRADER_API"}
    ):
        return False, "cTrader synchronization is owned by the persistent worker", interval
    if get_broker_code(broker) == 'TRADELOCKER':
        # The REST provider does not have cTrader's persistent stream. Polling
        # /accounts/state + /orders + /positions every 10s per deployment/copy
        # exhausts the broker API. Entries STILL make fresh /positions checks.
        interval = max(interval, 60)
    last_sync = getattr(deployment, "last_live_sync_at", None) or getattr(deployment, "last_broker_sync_at", None)
    if last_sync is not None:
        elapsed = (datetime.now(timezone.utc) - last_sync).total_seconds()
        if elapsed < interval:
            return False, f"Not due for {int(interval - elapsed)}s", interval
    return True, "Due", interval


async def auto_sync_deployment_if_due(db: AsyncSession, deployment: StrategyDeployment) -> dict[str, Any]:
    # Cache scalar identifiers before any awaited broker call. SQLAlchemy rollback()
    # expires ORM state, and touching deployment.id afterwards can trigger an
    # implicit lazy-load outside greenlet_spawn (MissingGreenlet).
    deployment_id = deployment.id
    deployment_id_text = str(deployment_id)

    settings = await get_platform_trading_settings(db)
    due, reason, interval = await should_auto_sync_deployment(db, deployment, settings)
    deployment.live_sync_interval_seconds = interval
    if not due:
        return {"deployment_id": deployment_id_text, "synced": False, "reason": reason, "interval_seconds": interval}

    try:
        result = await sync_deployment_broker_state(db, deployment_id)
        result["auto_sync"] = True
        return result
    except Exception as exc:
        # cTrader/WebSocket timeouts are transient. Roll back first, then query by
        # the cached UUID rather than touching an expired ORM object.
        await db.rollback()
        error_text = str(exc) or exc.__class__.__name__
        fresh = (await db.execute(
            select(StrategyDeployment).where(StrategyDeployment.id == deployment_id)
        )).scalar_one_or_none()
        if fresh is not None:
            fresh.live_sync_error_count = int(getattr(fresh, "live_sync_error_count", 0) or 0) + 1
            fresh.live_sync_last_error = error_text[:2000]
            # Do not silently disable synchronization because of temporary broker
            # transport timeouts. Keep it enabled and let the next loop retry.
            level = "WARNING"
            message = "Live broker auto-sync transient failure; retrying on next sync cycle"
            await _write_log(
                db,
                fresh,
                "AUTO_BROKER_SYNC_RETRY",
                message,
                level,
                {"error": error_text, "error_count": fresh.live_sync_error_count},
            )
            await db.commit()

        return {
            "deployment_id": deployment_id_text,
            "synced": False,
            "success": False,
            "transient_error": True,
            "reason": error_text,
            "interval_seconds": interval,
        }


async def sync_all_running_deployments(db: AsyncSession) -> dict[str, Any]:
    # IMPORTANT: never keep ORM instances alive across per-deployment sync attempts.
    # A transient broker failure can call db.rollback() inside
    # auto_sync_deployment_if_due(). SQLAlchemy expires *all* ORM state attached to
    # that session on rollback. Touching an expired settings/deployment attribute
    # afterwards can perform implicit async I/O and raise MissingGreenlet.
    #
    # Cache only primitive values/UUIDs up front, then reload each deployment just
    # before processing it. This makes a rollback for one deployment unable to
    # poison the settings object or the remaining deployment objects in the loop.
    settings = await get_platform_trading_settings(db)
    platform_auto_sync_enabled = bool(getattr(settings, "broker_auto_sync_enabled", True))

    deployment_ids = list((await db.execute(
        select(StrategyDeployment.id).where(
            StrategyDeployment.status == "RUNNING",
            StrategyDeployment.broker_account_id.is_not(None),
        )
    )).scalars().all())

    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for deployment_id in deployment_ids:
        deployment_id_text = str(deployment_id)
        try:
            # Reload on every iteration. If a previous sync rolled back, this query
            # obtains a fresh ORM instance instead of touching expired session state.
            row = (await db.execute(
                select(StrategyDeployment).where(StrategyDeployment.id == deployment_id)
            )).scalar_one_or_none()
            if row is None:
                skipped.append({
                    "deployment_id": deployment_id_text,
                    "synced": False,
                    "reason": "Deployment no longer exists",
                })
                continue

            result = await auto_sync_deployment_if_due(db, row)
            if result.get("success") or result.get("synced"):
                results.append(result)
            elif result.get("transient_error"):
                errors.append({"deployment_id": deployment_id_text, "error": result.get("reason")})
            else:
                skipped.append(result)
        except Exception as exc:
            # Put the session back into a clean transaction state before the next
            # deployment. Use only the cached primitive UUID after rollback.
            try:
                await db.rollback()
            except Exception:
                pass
            errors.append({
                "deployment_id": deployment_id_text,
                "error": str(exc) or exc.__class__.__name__,
            })

    return {
        "checked": len(deployment_ids),
        "synced": len(results),
        "skipped": skipped,
        "errors": errors,
        "platform_auto_sync_enabled": platform_auto_sync_enabled,
        "results": results,
    }


async def apply_broker_order_webhook(db: AsyncSession, provider_code: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
    provider = str(provider_code or "").upper().strip()
    headers = headers or {}
    configured_secret = os.getenv(f"{provider}_WEBHOOK_SECRET") or os.getenv("BROKER_WEBHOOK_SECRET")
    provided_secret = headers.get("x-webhook-secret") or headers.get("x-upstox-webhook-secret") or str(payload.get("secret") or "")
    if configured_secret and provided_secret != configured_secret:
        event = await _save_event(db, provider_code=provider, broker_account_id=None, deployment_id=None, broker_order_id=_extract_order_id(payload), event_type="BROKER_WEBHOOK_REJECTED", raw_payload={"reason": "invalid_secret", "payload": payload}, processed=False)
        await db.commit()
        return {"success": False, "processed": False, "reason": "Invalid broker webhook secret", "event_id": str(event.id)}

    broker_order_id = _extract_order_id(payload)
    status = _extract_order_status(payload)
    price = _extract_order_price(payload)
    local = None
    if broker_order_id:
        local = (await db.execute(select(LiveOrder).where(LiveOrder.broker_order_id == broker_order_id).order_by(LiveOrder.created_at.desc()).limit(1))).scalar_one_or_none()

    deployment_id = local.deployment_id if local else None
    broker_account_id = local.broker_account_id if local else None
    event = await _save_event(db, provider_code=provider, broker_account_id=broker_account_id, deployment_id=deployment_id, broker_order_id=broker_order_id, event_type="BROKER_ORDER_WEBHOOK", raw_payload=payload, processed=bool(local))

    if local is not None:
        local.status = status
        if price is not None and price > 0:
            local.executed_price = price
        local.raw_response = {**(local.raw_response or {}), "broker_webhook": _safe_payload(payload), "broker_webhook_event_id": str(event.id)}
        deployment = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == local.deployment_id))).scalar_one_or_none()
        if deployment is not None:
            deployment.last_broker_sync_at = datetime.now(timezone.utc)
            await _write_log(db, deployment, "BROKER_ORDER_WEBHOOK", f"{provider} order webhook updated order {broker_order_id} to {status}", "INFO", {"event_id": str(event.id), "broker_order_id": broker_order_id, "status": status})
    await db.commit()
    return {"success": True, "processed": bool(local), "event_id": str(event.id), "broker_order_id": broker_order_id, "status": status}


async def broker_sync_loop() -> None:
    import asyncio
    import logging
    from ...core.config import settings
    from ...db.session import async_session

    logger = logging.getLogger(__name__)
    interval = max(5, int(getattr(settings, "live_broker_sync_loop_seconds", 5) or 5))
    while True:
        try:
            async with async_session() as db:
                await sync_all_running_deployments(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Broker sync loop failed safely: %s", exc)
        await asyncio.sleep(interval)
