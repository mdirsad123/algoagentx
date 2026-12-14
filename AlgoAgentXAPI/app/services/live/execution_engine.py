from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
import hashlib
import time
from datetime import timedelta
from uuid import uuid4
from typing import Optional

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import SQLAlchemyError

from ...core.config import settings
from ...core.redis_manager import redis_manager
from ...db.session import async_session
from ..brokers.request_context import OrderRequestContext, order_request_context, check_order_deadline, confirm_account_state, mark_order_submission

from ...db.models import BrokerAccount, Instrument, LiveOrder, LivePosition, LiveSignal, LiveTradeLog, StrategyDeployment
from ..brokers.base import BrokerOrderRequest, BrokerOrderResult
from ..brokers.factory import get_broker_adapter, get_broker_code
from .paper_broker import fill_market_order
from .pnl_service import create_equity_point, to_decimal
from .position_service import close_position, get_open_positions, open_position
from .risk_manager import RiskResult, validate_signal_for_execution, validate_upstox_order_rules
from .trading_safety import check_execution_safety, check_new_order_gate, mark_heartbeat
from .capital_service import get_effective_trading_capital
from .order_preview_service import build_live_order_preview
from .funded_follower_setup import is_funded_follower
from .funded_guard_service import current_funded_trades_count, evaluate_funded_guard, record_funded_trade_count
from .broker_sync_service import sync_copy_target_positions, sync_ctrader_deployment_via_gateway, sync_deployment_broker_state, sync_funded_follower_broker_state, sync_tradelocker_pretrade_positions, take_pretrade_positions
from .live_latency_trace_service import LiveLatencyTraceService
from .live_event_bus import LiveEventBus
from ..brokers.ctrader_order_gateway import submit_close_position, submit_market_order

_trace_logger = logging.getLogger(__name__)


async def _safe_tradelocker_trace(signal, stage: str, **kwargs):
    """Best-effort observability; Redis failure must never change order execution."""
    try:
        if getattr(signal, "trace_id", None):
            # A failing Redis telemetry write must not hold a broker order.
            await asyncio.wait_for(_trace_service().mark(signal.trace_id, stage, **kwargs), timeout=0.15)
    except Exception:
        _trace_logger.exception("TradeLocker tracing failed at stage %s", stage)



def _round(value: Decimal, places: str = "0.00000001") -> Decimal:
    return value.quantize(Decimal(places), rounding=ROUND_DOWN)


def _result_volume(result, fallback: Decimal) -> Decimal:
    raw = getattr(result, "raw_response", None) or {}
    try:
        request = raw.get("request") if isinstance(raw, dict) else {}
        if isinstance(request, dict) and request.get("volume") not in (None, ""):
            return to_decimal(request.get("volume"), str(fallback))
        volume_debug = raw.get("volume_debug") if isinstance(raw, dict) else {}
        if isinstance(volume_debug, dict) and volume_debug.get("normalized_volume") not in (None, ""):
            return to_decimal(volume_debug.get("normalized_volume"), str(fallback))
    except Exception:
        pass
    return fallback


def _resolved_order_symbol(result, fallback: object) -> str:
    """Return the exact broker symbol when an adapter/gateway reports it.

    Cross-broker copy trading routes a broker-neutral symbol (for example
    ``XAUUSD``), while the target account may execute ``XAUUSDm`` or
    ``XAUUSD.c``.  Persist the exact resolved symbol when it is available, and
    otherwise keep the requested/fallback symbol.
    """
    raw = getattr(result, "raw_response", None) or {}
    candidates: list[object] = []
    if isinstance(raw, dict):
        candidates.extend((raw.get("resolved_symbol"), raw.get("symbol")))
        request = raw.get("request")
        if isinstance(request, dict):
            candidates.append(request.get("symbol"))
        candidates.append(raw.get("requested_symbol"))
    candidates.append(fallback)
    for value in candidates:
        clean = str(value or "").strip()
        if clean:
            return clean
    return str(fallback or "").strip()


def _is_ctrader_broker(broker: BrokerAccount | None) -> bool:
    return get_broker_code(broker) in {"CTRADER", "CTRADER_API"} if broker is not None else False


def _symbol_compact(value: object) -> str:
    return "".join(ch for ch in str(value or "").strip().upper() if ch.isalnum())


def _copy_pending_entry_conflicts(pending_orders, deployment_id: object, symbol: object) -> bool:
    """Prevent duplicate/ambiguous entries without coupling unrelated markets.

    The same broker account can be NAS100 primary and XAUUSD copy. A pending
    NAS100 entry must not block a new XAUUSD order. Pending entries from this
    deployment *or the same underlying symbol on another deployment* remain
    blockers until broker history confirms their outcome.
    """
    wanted = _symbol_compact(symbol)
    if not wanted:
        # Missing instrument identity is not proof that the pending order is
        # unrelated; do not loosen the safety gate.
        return bool(pending_orders)
    for row in pending_orders:
        if str(row.deployment_id) == str(deployment_id):
            return True
        existing = _symbol_compact(row.symbol)
        if not existing or wanted == existing or wanted.startswith(existing) or existing.startswith(wanted):
            return True
    return False


def _canonical_symbol_fallback(value: object) -> str:
    """Best-effort broker-neutral symbol for cross-broker routing.

    Broker symbols frequently add suffixes/punctuation (XAUUSDm, XAUUSD.c,
    EURUSD_pro). For the common six-letter FX/metal/crypto pair family, keep
    the first six alphabetic characters as the canonical symbol. Other symbols
    remain unchanged so indices/custom CFDs are not aggressively rewritten.
    """
    raw = str(value or "").strip().upper()
    compact = _symbol_compact(raw)
    if len(compact) > 6 and compact[:6].isalpha():
        return compact[:6]
    return raw


async def _canonical_copy_symbol(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal) -> str:
    """Resolve the broker-neutral instrument used by copy targets.

    Prefer Market Master mapping first because it is authoritative for symbols
    like XAUUSDm -> XAUUSD. Fall back to conservative suffix normalization only
    when the project has no matching instrument row. The PRIMARY deployment is
    never modified; this value is used only for copy-account contexts.
    """
    candidates: list[str] = []
    for value in (
        getattr(deployment, "instrument", None),
        getattr(deployment, "broker_symbol", None),
        getattr(deployment, "instrument_key", None),
        getattr(signal, "symbol", None),
    ):
        clean = str(value or "").strip()
        if clean and clean.upper() not in {x.upper() for x in candidates}:
            candidates.append(clean)

    for candidate in candidates:
        upper = candidate.upper()
        row = (await db.execute(
            select(Instrument.symbol)
            .where(
                Instrument.is_active.is_(True),
                or_(
                    func.upper(Instrument.symbol) == upper,
                    func.upper(Instrument.broker_symbol) == upper,
                ),
            )
            .order_by(Instrument.updated_at.desc().nullslast(), Instrument.id.asc())
            .limit(1)
        )).scalars().first()
        if row:
            return str(row).strip().upper()

    for candidate in candidates:
        normalized = _canonical_symbol_fallback(candidate)
        if normalized:
            return normalized
    return str(getattr(signal, "symbol", None) or getattr(deployment, "instrument", None) or "").strip().upper()


def _client_order_id(deployment: StrategyDeployment, signal: LiveSignal, action: str = "ENTRY") -> str:
    """Return a compact, deterministic, account-scoped order identity.

    ``live_orders.idempotency_key`` is VARCHAR(128), and broker/client ids have
    even tighter limits on some providers.  The previous copy-trading version
    embedded three full UUIDs plus an ISO timestamp, producing ~149 characters
    and causing PostgreSQL ``StringDataRightTruncationError`` before an order
    could be persisted.

    Use the canonical execution facts as the hash input so retries of the same
    candle produce the same id even when the failed signal row is recreated.
    The broker account is part of the identity, so one strategy signal can fan
    out safely to multiple accounts without colliding.
    """
    candle_time = getattr(signal, "candle_time", None)
    if hasattr(candle_time, "isoformat"):
        event_key = candle_time.isoformat()
    else:
        # Manual/non-candle signals still need a unique event identity.
        event_key = f"signal:{getattr(signal, 'id', 'manual')}"
    strategy_id = getattr(signal, "strategy_id", None) or getattr(deployment, "strategy_id", None) or "unknown"
    full = (
        f"AX:{deployment.id}:{deployment.broker_account_id}:{strategy_id}:"
        f"{event_key}:{getattr(signal, 'signal_type', '')}:{action}"
    )
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:24]
    dep = str(getattr(deployment, "id", "unknown"))[:8]
    account = str(getattr(deployment, "broker_account_id", "none"))[:8]
    action_key = str(action or "X")[:1].upper()
    # 3 + 8 + 1 + 8 + 1 + 1 + 1 + 24 = 47 chars; comfortably below 128.
    return f"AX-{dep}-{account}-{action_key}-{digest}"


def _ctrader_client_order_id(
    deployment: StrategyDeployment,
    signal: LiveSignal,
    action: str = "ENTRY",
    *,
    scope: str | None = None,
) -> str:
    """Stable external id independent of a retry-created signal row UUID."""
    candle_time = getattr(signal, "candle_time", None)
    candle_key = candle_time.isoformat() if hasattr(candle_time, "isoformat") else str(candle_time or "manual")
    strategy_id = getattr(signal, "strategy_id", None) or getattr(deployment, "strategy_id", None) or "unknown"
    full = f"AX:{deployment.id}:{getattr(deployment, 'broker_account_id', None)}:{strategy_id}:{candle_key}:{signal.signal_type}:{action}:{scope or ''}"
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:24]
    return f"AX-{str(deployment.id)[:8]}-{action[:1]}-{digest}"[:50]


def _trace_service() -> LiveLatencyTraceService:
    return LiveLatencyTraceService(redis_manager.client if redis_manager.is_available else None)


async def _persistent_ctrader_connection_healthy(broker: BrokerAccount) -> bool:
    if not redis_manager.is_available or redis_manager.client is None:
        return False
    try:
        state = await LiveEventBus(redis_manager.client).get_health("live_market_worker")
        selected = _selected_ctrader_account(broker) or {}
        environment = "LIVE" if bool(selected.get("is_live")) or str(selected.get("account_type") or "").upper() == "LIVE" else "DEMO"
        connections = state.get("connections") if isinstance(state, dict) else None
        connection = connections.get(environment) if isinstance(connections, dict) else None
        return bool(isinstance(connection, dict) and connection.get("connected"))
    except Exception:
        return False


def _short_order_comment(client_order_id: str, prefix: str = "AX") -> str:
    safe = str(client_order_id or "")[-12:].replace(":", "").replace("-", "")
    return f"{prefix}-{safe}"[:31]


def _valid_entry_sltp(side: str, price: Decimal, stop_loss: Decimal | None, target: Decimal | None) -> tuple[bool, str | None]:
    if stop_loss is None or target is None or stop_loss <= 0 or target <= 0:
        return False, "SL/TP missing or zero. Broker order blocked for safety."
    side_u = str(side or "").upper()
    if side_u == "BUY" and not (stop_loss < price < target):
        return False, "Invalid BUY SL/TP: expected stop_loss < entry < target."
    if side_u == "SELL" and not (target < price < stop_loss):
        return False, "Invalid SELL SL/TP: expected target < entry < stop_loss."
    return True, None


async def _existing_order_for_client_id(db: AsyncSession, client_order_id: str) -> LiveOrder | None:
    if not client_order_id:
        return None
    return (await db.execute(select(LiveOrder).where(LiveOrder.client_order_id == client_order_id))).scalar_one_or_none()


def _is_recoverable_copy_pre_submit_throttle(*, is_tradelocker: bool, is_copy: bool,
                                               submitted_at: str | None, success: bool,
                                               message: str) -> bool:
    """Only transient failures proven to occur BEFORE an order POST can retry.

    HTTP POST 429/timeout is not eligible because submitted_at is already set.
    An unknown post-submit result must be reconciled, never sent twice.
    """
    message = str(message or '').lower()
    return bool(
        is_tradelocker and is_copy and not submitted_at and not success
        and any(token in message for token in (
            '429', 'cooldown', 'request pacing', 'rate limit',
            'route allowance', 'request coordinator', 'background read deferred',
        ))
    )


def _safe_to_reclaim_copy_pre_submit(order: LiveOrder | None) -> bool:
    if order is None or str(getattr(order, 'status', '')).upper() != 'SKIPPED':
        return False
    if getattr(order, 'broker_order_id', None):
        return False
    raw = getattr(order, 'raw_response', None)
    return isinstance(raw, dict) and raw.get('safe_pre_submit_retry') is True


_THROTTLE_MARKERS = ('429', 'cooldown', 'request pacing', 'rate limit', 'route allowance', 'request coordinator')


async def _place_tradelocker_entry(adapter, request: BrokerOrderRequest, *, retry_pause: float = 1.0):
    """Send one TradeLocker entry. Returns (result, never_sent).

    never_sent is True only when the order provably did not reach the broker: either no request was made, or
    the broker refused it with HTTP 429 AND its positions, active orders and history do not contain this
    order's unique strategyId. Only then is it tried again (up to 3 times, inside the signal deadline).
    Timeouts and gateway errors are never retried: the broker may have the order.
    """
    from .funded_broker_exposure import tradelocker_strategy_tag
    context = order_request_context.get()
    for attempt in range(3):
        result = await adapter.place_market_order(request)
        if result.success or context is None or str(result.status or '').upper() in {'UNCERTAIN', 'REJECTED'}:
            return result, False
        message = str(result.message or '').lower()
        if context.metrics.get('submitted_at'):
            if 'http 429' not in message or not request.idempotency_key:
                return result, False
            tag = tradelocker_strategy_tag(request.idempotency_key)
            try:
                rows = [*await adapter.get_positions(), *await adapter.get_orders(),
                        *await adapter.get_order_history([], strategy_ids=[tag])]
            except Exception:
                # Not verifiable now: possibly sent. Reconciliation resolves it by strategyId either way.
                return BrokerOrderResult(False, 'UNCERTAIN', f'TradeLocker rate limited the order and could not confirm it: {result.message}',
                                         raw_response={'requires_reconciliation': True}), False
            if any(str(row.get('strategyId') or '') == tag for row in rows):
                return BrokerOrderResult(False, 'UNCERTAIN', 'TradeLocker received the order; awaiting fill confirmation',
                                         raw_response={'requires_reconciliation': True}), False
            context.metrics['throttled_submissions'] = context.metrics.get('throttled_submissions', 0) + 1
            context.metrics.pop('submitted_at', None)
        throttled = any(marker in message for marker in _THROTTLE_MARKERS)
        if not throttled or attempt == 2 or time.time() + retry_pause + 2 >= context.deadline:
            return result, True
        await asyncio.sleep(retry_pause)


async def _close_tradelocker_position(adapter, position_id: str, side: str, qty: Decimal, *, retry_pause: float = 1.0):
    """Close one position. A rate-limited close is sent again, but only after a fresh broker read shows the
    position still open with the same quantity; so an accepted close can never be repeated."""
    result = await adapter.close_position(position_id, side, qty)
    for _ in range(4):
        message = str(result.message or '').lower()
        if result.success or not any(marker in message for marker in _THROTTLE_MARKERS):
            return result
        context = order_request_context.get()
        if context is not None and time.time() + retry_pause + 2 >= context.deadline:
            return result
        await asyncio.sleep(retry_pause)
        try:
            positions = await adapter.get_positions()
        except Exception:
            continue
        current = next((p for p in positions if str(p.get('id') or p.get('broker_position_id') or '') == position_id), None)
        if current is None:
            return BrokerOrderResult(True, 'PLACED', 'Position is no longer open at the broker.', broker_order_id=position_id,
                                     raw_response={'requires_reconciliation': True})
        if to_decimal(current.get('qty')) != to_decimal(qty):
            return result
        result = await adapter.close_position(position_id, side, qty)
    return result


async def _reserve_entry(db, deployment, signal, client_order_id, idempotency_key, symbol, side, qty, price, stop_loss, target):
    """Commit intent BEFORE external I/O. A crash leaves a blocking PENDING row.

    Uses the existing PostgreSQL partial unique indexes, not a TTL Redis lock.
    Unknown outcomes are never automatically re-sent, including after restart.
    """
    check_order_deadline()
    await db.flush()  # signal FK must exist before committing its intent
    values = dict(id=uuid4(), deployment_id=deployment.id, signal_id=signal.id,
                  user_id=deployment.user_id, broker_account_id=deployment.broker_account_id,
                  client_order_id=client_order_id, idempotency_key=idempotency_key,
                  trace_id=getattr(signal, 'trace_id', None), symbol=symbol, side=side,
                  order_type='MARKET', action='ENTRY', qty=qty, entry_price=price,
                  stop_loss=stop_loss, target=target, status='PENDING',
                  raw_response={'submission_intent_at': datetime.now(timezone.utc).isoformat(),
                                'requires_reconciliation': True})
    inserted = (await db.execute(pg_insert(LiveOrder).values(**values).on_conflict_do_nothing().returning(LiveOrder.id))).scalar_one_or_none()
    claimed = inserted is not None
    if not claimed:
        # A prior attempt may have failed BEFORE any broker order POST. Only
        # that explicitly audited, terminal pre-submit SKIPPED reservation can
        # be atomically reclaimed. Uncertain PENDING and real broker orders
        # must NEVER be resent merely because the runner/reconciler restarted.
        reclaimed = (await db.execute(update(LiveOrder).where(
            LiveOrder.client_order_id == client_order_id,
            LiveOrder.status == 'SKIPPED',
            LiveOrder.broker_order_id.is_(None),
            LiveOrder.raw_response['safe_pre_submit_retry'].as_boolean().is_(True),
        ).values(status='PENDING', error_message=None, signal_id=signal.id, symbol=symbol, side=side, qty=qty,
                 entry_price=price, stop_loss=stop_loss, target=target,
                 raw_response={'submission_intent_at': datetime.now(timezone.utc).isoformat(),
                               'requires_reconciliation': True,
                               'pre_submit_reclaimed': True}).returning(LiveOrder.id))).scalar_one_or_none()
        claimed = reclaimed is not None
    await db.commit()
    order = await _existing_order_for_client_id(db, client_order_id)
    if order is None:
        raise RuntimeError('Durable entry reservation unavailable; broker submission blocked')
    return order, claimed

def _selected_ctrader_account(broker: BrokerAccount | None) -> dict | None:
    meta = getattr(broker, "metadata_json", None) or {}
    selected = meta.get("ctrader_selected_account") if isinstance(meta, dict) else None
    return selected if isinstance(selected, dict) else None

def _ctrader_account_is_demo(broker: BrokerAccount | None) -> bool:
    selected = _selected_ctrader_account(broker)
    return str((selected or {}).get("account_type") or getattr(broker, "mode", "") or "").upper() == "DEMO"


def calculate_entry_plan(deployment: StrategyDeployment, signal_type: str, price: Decimal) -> tuple[str, Decimal, Decimal, Decimal]:
    capital = to_decimal(deployment.capital, "100000")
    risk_per_trade = to_decimal(deployment.risk_per_trade, "0.01")
    price_risk_pct = to_decimal(deployment.price_risk_pct, "0.002")
    rr_ratio = to_decimal(deployment.rr_ratio, "2")

    if signal_type == "BUY":
        stop_loss = price * (Decimal("1") - price_risk_pct)
        target = price + ((price - stop_loss) * rr_ratio)
        side = "LONG"
    else:
        stop_loss = price * (Decimal("1") + price_risk_pct)
        target = price - ((stop_loss - price) * rr_ratio)
        side = "SHORT"

    risk_amount = capital * risk_per_trade
    price_risk = abs(price - stop_loss)
    if str(getattr(deployment, "quantity_mode", "RISK_BASED") or "RISK_BASED").upper() == "FIXED_QTY":
        qty = to_decimal(getattr(deployment, "fixed_quantity", None), "0")
    else:
        qty = Decimal("0") if price_risk <= 0 else risk_amount / price_risk
    return side, _round(qty, "1") if str(getattr(deployment, "quantity_mode", "") or "").upper() == "FIXED_QTY" else _round(qty), _round(stop_loss), _round(target)


async def _log(db: AsyncSession, deployment: StrategyDeployment, event_type: str, message: str, level: str = "INFO", metadata: Optional[dict] = None) -> None:
    if is_funded_follower(deployment):  # every account logs under the one primary deployment
        metadata = {"follower_broker_account_id": str(deployment.broker_account_id), **(metadata or {})}
    db.add(LiveTradeLog(
        deployment_id=deployment.id,
        user_id=deployment.user_id,
        event_type=event_type,
        level=level,
        message=message,
        metadata_json=metadata or {},
    ))


def _safe_float(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except Exception:
        return None


def _preview_cap_applied(preview: dict | None) -> bool:
    preview = preview or {}
    risk_metadata = preview.get("risk_metadata") if isinstance(preview.get("risk_metadata"), dict) else {}
    risk_engine = preview.get("risk_engine") if isinstance(preview.get("risk_engine"), dict) else {}
    raw_lot = _safe_float(risk_metadata.get("raw_lot") or risk_metadata.get("requested_lot") or risk_engine.get("raw_lot_size"))
    final_lot = _safe_float(risk_metadata.get("final_lot") or preview.get("final_lot_size") or risk_engine.get("final_lot_size"))
    max_lot = _safe_float(risk_metadata.get("max_lot_cap") or risk_engine.get("max_lot_cap"))
    raw_qty = _safe_float(risk_metadata.get("raw_quantity") or risk_metadata.get("requested_quantity") or risk_engine.get("raw_quantity"))
    final_qty = _safe_float(risk_metadata.get("final_quantity") or preview.get("final_quantity") or risk_engine.get("final_quantity"))
    max_qty = _safe_float(risk_metadata.get("max_quantity_cap") or risk_engine.get("max_quantity_cap"))
    if raw_lot is not None and final_lot is not None and max_lot is not None and raw_lot > final_lot and final_lot <= max_lot:
        return True
    if raw_qty is not None and final_qty is not None and max_qty is not None and raw_qty > final_qty and final_qty <= max_qty:
        return True
    return False


def _broker_payload_ok(preview: dict | None) -> bool:
    preview = preview or {}
    payload = preview.get("broker_payload_preview") or preview.get("broker_order_payload_preview")
    if not isinstance(payload, dict) or not payload.get("side") or not payload.get("symbol"):
        return False
    has_size = payload.get("volume") not in (None, "", 0) or payload.get("quantity") not in (None, "", 0)
    return bool(has_size and payload.get("sl") is not None and payload.get("tp") is not None)


async def _log_live_engine_qa_preview(
    db: AsyncSession,
    deployment: StrategyDeployment,
    *,
    signal: LiveSignal,
    preview: dict | None,
    strategy_stop_loss=None,
    strategy_target=None,
) -> None:
    preview = preview or {}
    base = {
        "context": "execute_signal",
        "signal_id": str(signal.id),
        "signal_type": signal.signal_type,
        "strategy_stop_loss": strategy_stop_loss,
        "strategy_target": strategy_target,
    }
    await _log(db, deployment, "LIVE_ENGINE_QA_SIGNAL_CONTRACT_PASS", "Live engine signal contract validated", metadata={**base, "signal_reason": getattr(signal, "reason", None)})

    entry_plan = preview.get("entry_plan") if isinstance(preview.get("entry_plan"), dict) else {}
    if entry_plan.get("status") == "OK" and preview.get("stop_loss") is not None and preview.get("target") is not None:
        await _log(db, deployment, "LIVE_ENGINE_QA_SLTP_PASS", "Live engine SL/TP contract validated", metadata={**base, "entry_price": preview.get("entry_price"), "final_stop_loss": preview.get("stop_loss"), "final_target": preview.get("target"), "sl_mode": entry_plan.get("sl_mode"), "stop_loss_source": entry_plan.get("stop_loss_source"), "target_source": entry_plan.get("target_source"), "risk_points": entry_plan.get("risk_points"), "reward_points": entry_plan.get("reward_points"), "rr_ratio": entry_plan.get("rr_ratio")})

    if str(preview.get("validation_status") or preview.get("status") or "").upper() == "OK":
        risk_metadata = preview.get("risk_metadata") if isinstance(preview.get("risk_metadata"), dict) else {}
        await _log(db, deployment, "LIVE_ENGINE_QA_RISK_PASS", "Live engine risk sizing validated", metadata={**base, "effective_capital": risk_metadata.get("effective_capital") or preview.get("effective_capital"), "effective_capital_source": risk_metadata.get("effective_capital_source") or preview.get("effective_capital_source"), "risk_percent": risk_metadata.get("risk_percent"), "risk_amount": risk_metadata.get("risk_amount") or preview.get("risk_amount"), "position_size_mode": risk_metadata.get("position_size_mode"), "raw_lot": risk_metadata.get("raw_lot"), "final_lot": risk_metadata.get("final_lot") or preview.get("final_lot_size"), "raw_quantity": risk_metadata.get("raw_quantity"), "final_quantity": risk_metadata.get("final_quantity") or preview.get("final_quantity"), "max_lot_cap": risk_metadata.get("max_lot_cap"), "cap_applied": _preview_cap_applied(preview)})
        if _broker_payload_ok(preview):
            await _log(db, deployment, "LIVE_ENGINE_QA_BROKER_PAYLOAD_PASS", "Live engine broker payload validated", metadata={**base, "broker_payload_preview": preview.get("broker_payload_preview") or preview.get("broker_order_payload_preview"), "cap_applied": _preview_cap_applied(preview)})


async def _create_error_order(
    db: AsyncSession,
    deployment: StrategyDeployment,
    signal: LiveSignal,
    side: str,
    qty: Decimal,
    price: Decimal,
    message: str,
    raw_response: Optional[dict] = None,
    stop_loss: Optional[Decimal] = None,
    target: Optional[Decimal] = None,
    sizing_metadata: Optional[dict] = None,
) -> LiveOrder:
    order = LiveOrder(
        trace_id=getattr(signal, "trace_id", None),
        deployment_id=deployment.id,
        signal_id=signal.id,
        user_id=deployment.user_id,
        broker_account_id=deployment.broker_account_id,
        symbol=signal.symbol,
        side=side,
        order_type="MARKET",
        qty=qty,
        entry_price=price,
        executed_price=None,
        stop_loss=stop_loss,
        target=target,
        status="ERROR",
        error_message=message,
        raw_response={**(raw_response or {}), **({"sizing": sizing_metadata} if sizing_metadata else {})},
    )
    if sizing_metadata:
        for field, key in {
            "quantity_mode": "quantity_mode",
            "requested_lot": "requested_lot",
            "final_lot": "final_lot",
            "requested_quantity": "requested_quantity",
            "final_quantity": "final_quantity",
            "risk_amount": "risk_amount",
            "actual_risk": "actual_risk",
            "instrument_spec_snapshot": "instrument_spec_snapshot",
            "runtime_config_snapshot": "runtime_config_snapshot",
        }.items():
            if hasattr(order, field):
                setattr(order, field, sizing_metadata.get(key))
    db.add(order)
    await _log(db, deployment, "ORDER_ERROR", message, "ERROR", {"signal_id": str(signal.id), "symbol": signal.symbol, "side": side, "sizing": sizing_metadata or {}})
    await db.flush()
    await _trace_service().mark(getattr(signal, "trace_id", None), "t15", status="LOCAL_ERROR_ORDER_UPDATED", order_id=str(order.id))
    return order


async def _execute_demo_entry(
    db: AsyncSession,
    deployment: StrategyDeployment,
    signal: LiveSignal,
    order_side: str,
    position_side: str,
    qty: Decimal,
    price: Decimal,
    stop_loss: Decimal,
    target: Decimal,
    sizing_metadata: Optional[dict] = None,
) -> LiveOrder:
    if not deployment.broker_account_id:
        signal.status = "REJECTED"
        signal.rejection_reason = "DEMO mode requires connected MT5 broker account"
        return await _create_error_order(db, deployment, signal, order_side, qty, price, signal.rejection_reason, stop_loss=stop_loss, target=target)

    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None or broker.status != "CONNECTED":
        msg = "DEMO execution requires broker account status CONNECTED. Use Brokers → Test Connection first."
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, order_side, qty, price, msg, stop_loss=stop_loss, target=target)

    ok, sltp_error = _valid_entry_sltp(order_side, price, stop_loss, target)
    if not ok:
        signal.status = "REJECTED"
        signal.rejection_reason = sltp_error
        await _log(db, deployment, "LIVE_SLTP_SAFETY_BLOCKED", sltp_error or "SL/TP safety blocked order", "ERROR", {"signal_id": str(signal.id), "side": order_side, "entry_price": str(price), "stop_loss": str(stop_loss), "target": str(target)})
        return await _create_error_order(db, deployment, signal, order_side, qty, price, sltp_error or "SL/TP safety blocked order", stop_loss=stop_loss, target=target, sizing_metadata=sizing_metadata)

    client_order_id = _client_order_id(deployment, signal, "ENTRY")
    existing_order = await _existing_order_for_client_id(db, client_order_id)
    if existing_order is not None and not (
        bool(getattr(deployment, '_copy_execution_target', False))
        and _safe_to_reclaim_copy_pre_submit(existing_order)
    ):
        signal.status = "EXECUTED" if existing_order.status in {"FILLED", "PLACED"} else signal.status
        await _log(db, deployment, "DUPLICATE_ORDER_BLOCKED", "Duplicate broker order blocked by client_order_id", "WARNING", {"signal_id": str(signal.id), "order_id": str(existing_order.id), "client_order_id": client_order_id})
        return existing_order

    adapter = get_broker_adapter(broker, db)
    is_tradelocker = get_broker_code(broker) == "TRADELOCKER"
    await _log(db, deployment, "BROKER_EXECUTION_STARTED", "DEMO broker order send started", metadata={"broker_account_id": str(broker.id), "signal_id": str(signal.id), "client_order_id": client_order_id, "sizing": sizing_metadata or {}})
    broker_symbol = getattr(deployment, "broker_symbol", None) or signal.symbol
    reserved_order = None
    if is_tradelocker or bool(getattr(deployment, '_copy_execution_target', False)):
        reserved_order, claimed = await _reserve_entry(db, deployment, signal, client_order_id, client_order_id,
                                                       broker_symbol, order_side, qty, price, stop_loss, target)
        if not claimed:
            return reserved_order
    if not is_tradelocker:
        mark_order_submission()
    if is_tradelocker:
        await _safe_tradelocker_trace(signal, "t11", status="BROKER_SEND_READY")
        await _safe_tradelocker_trace(signal, "t12", status="BROKER_REQUEST_SENT")
    order_request = BrokerOrderRequest(
        symbol=broker_symbol,
        side=order_side,
        qty=qty,
        price=price,
        stop_loss=stop_loss,
        target=target,
        comment=_short_order_comment(client_order_id, "AX"),
        max_lot=getattr(deployment, "mt5_demo_max_lot", None),
        tag=client_order_id,
        idempotency_key=client_order_id,
        is_copy_execution=bool(getattr(deployment, "_copy_execution_target", False)),
        source_broker_code=getattr(deployment, "_copy_source_broker_code", None),
    )
    never_sent = False
    if is_tradelocker:
        result, never_sent = await _place_tradelocker_entry(adapter, order_request)
    else:
        result = await adapter.place_market_order(order_request)
    context = order_request_context.get()
    if context:
        context.metrics['broker_acknowledged_at'] = datetime.now(timezone.utc).isoformat()
        if result.status == 'FILLED':
            context.metrics['primary_to_fill_ms'] = round((time.time() - context.primary_completed_at) * 1000, 3)
    if is_tradelocker and result.success:
        # PLACED/PENDING/UNCERTAIN do not prove broker acceptance or fill.
        if str(result.status or '').upper() in {'ACCEPTED', 'FILLED'}:
            await _safe_tradelocker_trace(signal, 't13', status='BROKER_ACCEPTED')
        if str(result.status or '').upper() == 'FILLED':
            await _safe_tradelocker_trace(signal, 't14', status='BROKER_FILLED')
    actual_qty = _result_volume(result, qty)
    resolved_broker_symbol = _resolved_order_symbol(result, broker_symbol)

    # A known pre-submit throttling failure is safe to reconsider while the
    # ORIGINAL primary fill is still recent. No POST may have started.
    # Any ambiguous/attempted POST remains PENDING for broker reconciliation.
    transient_before_submit = _is_recoverable_copy_pre_submit_throttle(
        is_tradelocker=is_tradelocker,
        is_copy=bool(getattr(deployment, '_copy_execution_target', False)),
        submitted_at=context.metrics.get('submitted_at') if context is not None else None,
        success=bool(result.success),
        message=str(getattr(result, 'message', '') or ''),
    ) or (never_sent and (str(result.status or '').upper() == 'SKIPPED'
                          or any(m in str(result.message or '').lower() for m in _THROTTLE_MARKERS)))
    order_values = dict(
        trace_id=getattr(signal, 'trace_id', None),
        deployment_id=deployment.id,
        signal_id=signal.id,
        user_id=deployment.user_id,
        broker_account_id=deployment.broker_account_id,
        broker_order_id=result.broker_order_id,
        client_order_id=client_order_id,
        idempotency_key=client_order_id,
        symbol=resolved_broker_symbol,
        side=order_side,
        order_type="MARKET",
        qty=actual_qty,
        entry_price=price,
        executed_price=result.executed_price if result.success else None,
        stop_loss=stop_loss,
        target=target,
        status=(str(getattr(result, "status", "") or "PLACED").upper() if result.success
                else "PENDING" if get_broker_code(broker) == 'TRADELOCKER' and str(getattr(result, 'status', '')).upper() == 'UNCERTAIN'
                else "SKIPPED" if transient_before_submit or str(getattr(result, 'status', '')).upper() == 'SKIPPED'
                else "ERROR"),
        error_message=None if result.success else result.message,
        raw_response={**(result.raw_response or {}), "client_order_id": client_order_id,
                      **({'safe_pre_submit_retry': True, 'requires_reconciliation': False}
                         if transient_before_submit else {}),
                      'execution_timing': dict(context.metrics) if context else {},
                      **({"sizing": sizing_metadata} if sizing_metadata else {})},
    )
    if reserved_order is not None:
        order = reserved_order
        for key, value in order_values.items():
            setattr(order, key, value)
    else:
        order = LiveOrder(**order_values)
    if sizing_metadata:
        for field, key in {
            "quantity_mode": "quantity_mode",
            "requested_lot": "requested_lot",
            "final_lot": "final_lot",
            "requested_quantity": "requested_quantity",
            "final_quantity": "final_quantity",
            "risk_amount": "risk_amount",
            "actual_risk": "actual_risk",
            "instrument_spec_snapshot": "instrument_spec_snapshot",
            "runtime_config_snapshot": "runtime_config_snapshot",
        }.items():
            if hasattr(order, field):
                setattr(order, field, sizing_metadata.get(key))
    db.add(order)
    await db.flush()
    if is_tradelocker:
        await _safe_tradelocker_trace(signal, 't15', status='LOCAL_ORDER_UPDATED', order_id=str(order.id))

    if not result.success:
        signal.status = "ERROR"
        signal.rejection_reason = result.message
        await _log(db, deployment, "BROKER_ORDER_ERROR", result.message, "ERROR", {"signal_id": str(signal.id), "order_id": str(order.id)})
        return order

    executed_price = result.executed_price or price
    result_status = str(getattr(result, "status", "") or "PLACED").upper()
    if result_status == "FILLED":
        await _log(db, deployment, "BROKER_ORDER_FILLED", "MT5 demo market order filled", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id, "sizing": sizing_metadata or {}})
        await open_position(db, deployment, resolved_broker_symbol, position_side, actual_qty, executed_price, stop_loss, target)
        signal.status = "EXECUTED"
    else:
        # MT5 Agent execution is asynchronous: PLACED here means the command was
        # queued for the Windows terminal, not that the broker accepted/filled
        # the market order.  Creating a local OPEN position at this point leaves
        # a stale position when the terminal later rejects the command (for
        # example with "Invalid stops").  Broker reconciliation is the source of
        # truth and will create the confirmed position after a successful fill.
        # Preserve the existing signal lifecycle/log contract: the platform has
        # accepted and queued the execution request, so the signal remains
        # EXECUTED just as before. Only the premature local position creation is
        # removed; LiveOrder.status continues to show PLACED until the agent
        # callback/reconciliation confirms the broker outcome.
        signal.status = "EXECUTED"
        await _log(db, deployment, "BROKER_ORDER_FILLED", "MT5 demo market order filled/placed", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id, "sizing": sizing_metadata or {}, "execution_state": "QUEUED_AWAITING_FILL"})
        await _log(db, deployment, "BROKER_ORDER_AWAITING_FILL", "MT5 order command queued; waiting for terminal result/broker reconciliation before opening local position", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id, "sizing": sizing_metadata or {}})
    return order


async def _execute_demo_close(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal, position, price: Decimal) -> LiveOrder:
    close_side = "SELL" if position.side == "LONG" else "BUY"
    if not deployment.broker_account_id:
        signal.status = "REJECTED"
        signal.rejection_reason = "DEMO close requires broker account"
        return await _create_error_order(db, deployment, signal, close_side, to_decimal(position.qty), price, signal.rejection_reason)
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None or broker.status != "CONNECTED":
        signal.status = "REJECTED"
        signal.rejection_reason = "DEMO close requires CONNECTED broker account"
        return await _create_error_order(db, deployment, signal, close_side, to_decimal(position.qty), price, signal.rejection_reason)
    adapter = get_broker_adapter(broker, db)
    await _log(db, deployment, "BROKER_CLOSE_STARTED", "MT5 demo close order send started", metadata={"signal_id": str(signal.id), "position_id": str(position.id), "symbol": position.symbol})
    close_ref = str(getattr(position, "broker_position_id", None) or position.symbol)
    if get_broker_code(broker) == "TRADELOCKER":
        result = await _close_tradelocker_position(adapter, close_ref, position.side, to_decimal(position.qty))
    else:
        result = await adapter.close_position(close_ref, position.side, to_decimal(position.qty))
    actual_qty = _result_volume(result, to_decimal(position.qty))

    order = LiveOrder(
        deployment_id=deployment.id,
        signal_id=signal.id,
        user_id=deployment.user_id,
        broker_account_id=deployment.broker_account_id,
        broker_order_id=result.broker_order_id,
        symbol=position.symbol,
        side=close_side,
        order_type="MARKET",
        action="FULL_EXIT",
        qty=actual_qty,
        entry_price=price,
        executed_price=result.executed_price if result.success else None,
        status=(str(getattr(result, "status", "") or "PLACED").upper() if result.success else "ERROR"),
        error_message=None if result.success else result.message,
        raw_response={**(result.raw_response or {}), "local_position_id": str(position.id), "broker_position_id": str(getattr(position, "broker_position_id", None) or "") or None},
    )
    db.add(order)
    await db.flush()
    if result.success:
        # MT5 Agent execution is asynchronous. A queued close is PLACED, not
        # FILLED. Keep the local position OPEN until the Windows agent confirms
        # the broker close; the callback/reconciliation will close it then.
        if str(order.status or "").upper() in {"FILLED", "RECONCILED"}:
            await close_position(db, deployment, position, result.executed_price or price, reason=f"{signal.signal_type} signal")
            signal.status = "EXECUTED"
            await _log(db, deployment, "BROKER_POSITION_CLOSED", "MT5 demo position close confirmed", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id})
        else:
            signal.status = "ACCEPTED"
            await _log(db, deployment, "BROKER_POSITION_CLOSE_QUEUED", "MT5 demo position close queued; awaiting agent confirmation", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id, "broker_position_id": getattr(position, "broker_position_id", None)})
    else:
        signal.status = "ERROR"
        signal.rejection_reason = result.message
        await _log(db, deployment, "BROKER_CLOSE_ERROR", result.message, "ERROR", {"signal_id": str(signal.id), "position_id": str(position.id), "order_id": str(order.id)})
    return order


async def _execute_ctrader_entry(
    db: AsyncSession,
    deployment: StrategyDeployment,
    signal: LiveSignal,
    order_side: str,
    position_side: str,
    qty: Decimal,
    price: Decimal,
    stop_loss: Decimal,
    target: Decimal,
    sizing_metadata: Optional[dict] = None,
) -> LiveOrder:
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none() if deployment.broker_account_id else None
    if broker is None or broker.status != "CONNECTED":
        msg = "cTrader demo execution requires CONNECTED broker account"
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, order_side, qty, price, msg, stop_loss=stop_loss, target=target)
    if not bool(getattr(settings, "ctrader_demo_trading_enabled", True)):
        msg = "cTrader demo auto trading is disabled by platform configuration."
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, order_side, qty, price, msg, stop_loss=stop_loss, target=target)
    if not _selected_ctrader_account(broker):
        msg = "cTrader account selection required before routing live deployment signals."
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, order_side, qty, price, msg, stop_loss=stop_loss, target=target)
    if not _ctrader_account_is_demo(broker):
        msg = "cTrader live trading is not enabled yet."
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, order_side, qty, price, msg, stop_loss=stop_loss, target=target)

    broker_symbol = getattr(deployment, "broker_symbol", None) or getattr(deployment, "instrument_key", None) or signal.symbol
    trace_id = str(getattr(signal, "trace_id", None) or "") or None
    client_order_id = _ctrader_client_order_id(deployment, signal, "ENTRY")
    idempotency_key = hashlib.sha256(f"CTRADER:{client_order_id}".encode()).hexdigest()
    existing = await _existing_order_for_client_id(db, client_order_id)
    if existing is not None and not (
        bool(getattr(deployment, '_copy_execution_target', False))
        and _safe_to_reclaim_copy_pre_submit(existing)
    ):
        signal.status = "EXECUTED" if existing.status in {"FILLED", "PLACED", "ACCEPTED"} else signal.status
        await _log(db, deployment, "DUPLICATE_ORDER_BLOCKED", "Existing cTrader client order id reused; broker send skipped", "WARNING", {"signal_id": str(signal.id), "order_id": str(existing.id), "client_order_id": client_order_id})
        return existing

    order_request = BrokerOrderRequest(
        symbol=broker_symbol,
        side=order_side,
        qty=qty,
        price=price,
        stop_loss=stop_loss,
        target=target,
        comment="AlgoAgentX cTrader DEMO deployment",
        tag=client_order_id,
        idempotency_key=idempotency_key,
    )
    reserved_order = None
    if bool(getattr(deployment, '_copy_execution_target', False)):
        reserved_order, claimed = await _reserve_entry(db, deployment, signal, client_order_id, idempotency_key,
                                                       broker_symbol, order_side, qty, price, stop_loss, target)
        if not claimed:
            return reserved_order
    mark_order_submission()
    await _log(db, deployment, "CTRADER_SIGNAL_ROUTED", "cTrader DEMO signal routed to order service", metadata={"signal_id": str(signal.id), "symbol": broker_symbol, "side": order_side, "qty": str(qty), "client_order_id": client_order_id, "trace_id": trace_id, "sizing": sizing_metadata or {}})
    if settings.live_event_pipeline_enabled and settings.ctrader_persistent_connection_enabled:
        result = await submit_market_order(
            broker_account_id=str(broker.id),
            deployment_id=str(deployment.id),
            order_request=order_request,
            client_order_id=client_order_id,
            idempotency_key=idempotency_key,
            trace_id=trace_id,
        )
    else:
        adapter = get_broker_adapter(broker, db)
        result = await adapter.place_market_order(order_request)
    actual_qty = _result_volume(result, qty)
    result_raw = result.raw_response or {}
    context = order_request_context.get()
    if context:
        context.metrics['broker_acknowledged_at'] = datetime.now(timezone.utc).isoformat()
        if result.status == 'FILLED':
            context.metrics['primary_to_fill_ms'] = round((time.time() - context.primary_completed_at) * 1000, 3)
        result_raw = {**result_raw, 'execution_timing': dict(context.metrics)}
    resolved_broker_symbol = _resolved_order_symbol(result, broker_symbol)
    order_values = dict(
        trace_id=trace_id,
        deployment_id=deployment.id,
        signal_id=signal.id,
        user_id=deployment.user_id,
        broker_account_id=deployment.broker_account_id,
        broker_order_id=result.broker_order_id,
        client_order_id=client_order_id,
        idempotency_key=idempotency_key,
        symbol=resolved_broker_symbol,
        side=order_side,
        order_type="MARKET",
        qty=actual_qty,
        entry_price=price,
        executed_price=result.executed_price if result.success else None,
        stop_loss=stop_loss,
        target=target,
        status=("FILLED" if result.status == "FILLED" else "PLACED") if result.success else "ERROR",
        error_message=None if result.success else result.message,
        raw_response={**result_raw, **({"provider": "CTRADER", "sizing": sizing_metadata} if sizing_metadata else {"provider": "CTRADER"})},
    )
    if reserved_order is not None:
        order = reserved_order
        for key, value in order_values.items():
            setattr(order, key, value)
        if not result.success and str(result.status).upper() in {'UNCERTAIN', 'PENDING', 'TIMEOUT'}:
            order.status = 'PENDING'
    else:
        order = LiveOrder(**order_values)
    if sizing_metadata:
        for field, key in {
            "quantity_mode": "quantity_mode",
            "requested_lot": "requested_lot",
            "final_lot": "final_lot",
            "requested_quantity": "requested_quantity",
            "final_quantity": "final_quantity",
            "risk_amount": "risk_amount",
            "actual_risk": "actual_risk",
            "instrument_spec_snapshot": "instrument_spec_snapshot",
            "runtime_config_snapshot": "runtime_config_snapshot",
        }.items():
            if hasattr(order, field):
                setattr(order, field, sizing_metadata.get(key))
    db.add(order)
    await db.flush()
    await _trace_service().mark(trace_id, "t15", status="LOCAL_ORDER_UPDATED", order_id=str(order.id))
    if not result.success:
        signal.status = "ERROR"
        signal.rejection_reason = result.message
        await _log(db, deployment, "CTRADER_ORDER_ERROR", result.message, "ERROR", {"signal_id": str(signal.id), "order_id": str(order.id), "broker_response": result.raw_response or {}})
        return order
    if result.status != "FILLED":
        signal.status = "ACCEPTED"
        await _log(db, deployment, "CTRADER_ORDER_AWAITING_FILL", "Broker accepted cTrader order; awaiting execution event and reconciliation", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id})
        return order
    executed_price = result.executed_price or price
    signal.status = "EXECUTED"
    live_position = await open_position(db, deployment, resolved_broker_symbol, position_side, actual_qty, executed_price, stop_loss, target)
    broker_position_id = (result.raw_response or {}).get("position_id")
    if broker_position_id:
        live_position.broker_position_id = str(broker_position_id)
    await _trace_service().mark(trace_id, "t16", status="LOCAL_POSITION_UPDATED", order_id=str(order.id))
    await _log(db, deployment, "CTRADER_ORDER_PLACED", "cTrader DEMO order placed", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id, "broker_position_id": broker_position_id, "broker_response": result.raw_response or {}, "sizing": sizing_metadata or {}})
    return order


async def _execute_ctrader_close(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal, position, price: Decimal) -> LiveOrder:
    close_side = "SELL" if position.side == "LONG" else "BUY"
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none() if deployment.broker_account_id else None
    if broker is None or broker.status != "CONNECTED" or not _selected_ctrader_account(broker):
        msg = "cTrader close requires CONNECTED broker account and selected cTrader account"
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, close_side, to_decimal(position.qty), price, msg)
    if not _ctrader_account_is_demo(broker):
        msg = "cTrader live trading is not enabled yet."
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, close_side, to_decimal(position.qty), price, msg)
    adapter = get_broker_adapter(broker, db)
    trace_id = str(getattr(signal, "trace_id", None) or "") or None
    # One reversal may close several broker positions. Each close must have its
    # own stable id; a single candle-level id would silently skip later legs.
    client_order_id = _ctrader_client_order_id(deployment, signal, "EXIT", scope=str(position.id))
    idempotency_key = hashlib.sha256(f"CTRADER:{client_order_id}".encode()).hexdigest()
    existing = await _existing_order_for_client_id(db, client_order_id)
    if existing is not None:
        signal.status = "EXECUTED" if existing.status in {"FILLED", "PLACED", "ACCEPTED", "RECONCILED"} else signal.status
        await _log(db, deployment, "DUPLICATE_ORDER_BLOCKED", "Existing cTrader close client order id reused; broker send skipped", "WARNING", {"signal_id": str(signal.id), "order_id": str(existing.id), "client_order_id": client_order_id})
        return existing
    await _log(db, deployment, "CTRADER_CLOSE_STARTED", "cTrader DEMO close order requested", metadata={"signal_id": str(signal.id), "position_id": str(position.id), "symbol": position.symbol})
    broker_position_id = getattr(position, "broker_position_id", None)
    if not broker_position_id:
        try:
            if settings.live_event_pipeline_enabled and settings.ctrader_persistent_connection_enabled:
                await sync_ctrader_deployment_via_gateway(db, deployment.id, commit=False)
                await db.refresh(position)
                broker_position_id = getattr(position, "broker_position_id", None)
            else:
                broker_positions = await adapter.get_positions(position.symbol)
                wanted_side = "LONG" if position.side == "LONG" else "SHORT"
                matched = next((p for p in broker_positions if str(p.get("side") or "").upper() == wanted_side and p.get("broker_position_id")), None)
                broker_position_id = (matched or {}).get("broker_position_id")
            if broker_position_id:
                position.broker_position_id = str(broker_position_id)
        except Exception:
            broker_position_id = None
    if not broker_position_id:
        msg = "cTrader broker position id is unavailable. Sync Broker before closing this position."
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, close_side, to_decimal(position.qty), price, msg)
    if settings.live_event_pipeline_enabled and settings.ctrader_persistent_connection_enabled:
        result = await submit_close_position(
            broker_account_id=str(broker.id),
            deployment_id=str(deployment.id),
            broker_position_id=str(broker_position_id),
            qty=to_decimal(position.qty),
            client_order_id=client_order_id,
            idempotency_key=idempotency_key,
            trace_id=trace_id,
        )
    else:
        result = await adapter.close_position(str(broker_position_id), close_side, to_decimal(position.qty))
    if not result.success and "not found" in str(result.message or "").lower():
        # A broker-side SL/TP or manual close can win the race after the pre-trade
        # sync. This is an idempotent close: broker truth already says the position
        # is gone, so reconcile the local row instead of turning the strategy
        # signal into an execution error.
        position.status = "CLOSED"
        position.closed_at = position.closed_at or datetime.now(timezone.utc)
        position.current_price = price
        position.unrealized_pnl = Decimal("0")
        reconciled = LiveOrder(
            trace_id=trace_id,
            deployment_id=deployment.id, signal_id=signal.id, user_id=deployment.user_id, broker_account_id=deployment.broker_account_id,
            broker_order_id=None, client_order_id=client_order_id, idempotency_key=idempotency_key, symbol=position.symbol, side=close_side, order_type="MARKET", action="FULL_EXIT", qty=to_decimal(position.qty),
            entry_price=price, executed_price=None, status="RECONCILED", error_message=None,
            raw_response={"provider": "CTRADER", "broker_already_closed": True, "broker_position_id": str(broker_position_id), "message": result.message},
        )
        db.add(reconciled)
        await db.flush()
        await _trace_service().mark(trace_id, "t15", status="LOCAL_ORDER_RECONCILED", order_id=str(reconciled.id))
        await _trace_service().mark(trace_id, "t16", status="LOCAL_POSITION_RECONCILED", order_id=str(reconciled.id))
        signal.status = "EXECUTED"
        signal.rejection_reason = None
        await _log(db, deployment, "CTRADER_POSITION_ALREADY_CLOSED", "cTrader position was already closed at broker; local position reconciled", "INFO", {"signal_id": str(signal.id), "position_id": str(position.id), "broker_position_id": str(broker_position_id)})
        return reconciled
    order = LiveOrder(
        trace_id=trace_id,
        deployment_id=deployment.id, signal_id=signal.id, user_id=deployment.user_id, broker_account_id=deployment.broker_account_id,
        broker_order_id=result.broker_order_id, client_order_id=client_order_id, idempotency_key=idempotency_key, symbol=position.symbol, side=close_side, order_type="MARKET", action="FULL_EXIT", qty=to_decimal(position.qty),
        entry_price=price, executed_price=result.executed_price if result.success else None, status=("FILLED" if result.status == "FILLED" else "PLACED") if result.success else "ERROR",
        error_message=None if result.success else result.message, raw_response={**(result.raw_response or {}), "provider": "CTRADER"},
    )
    db.add(order)
    await db.flush()
    await _trace_service().mark(trace_id, "t15", status="LOCAL_ORDER_UPDATED", order_id=str(order.id))
    if result.success and result.status == "FILLED":
        await close_position(db, deployment, position, result.executed_price or price, reason=f"{signal.signal_type} signal")
        await _trace_service().mark(trace_id, "t16", status="LOCAL_POSITION_UPDATED", order_id=str(order.id))
        signal.status = "EXECUTED"
        await _log(db, deployment, "CTRADER_POSITION_CLOSED", "cTrader DEMO position close order placed", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id})
    elif result.success:
        signal.status = "ACCEPTED"
        await _log(db, deployment, "CTRADER_CLOSE_AWAITING_FILL", "Broker accepted cTrader close; awaiting fill and reconciliation", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id})
    else:
        signal.status = "ERROR"
        signal.rejection_reason = result.message
        await _log(db, deployment, "CTRADER_CLOSE_ERROR", result.message, "ERROR", {"signal_id": str(signal.id), "position_id": str(position.id), "order_id": str(order.id)})
    return order


async def _execute_upstox_entry(
    db: AsyncSession,
    deployment: StrategyDeployment,
    signal: LiveSignal,
    order_side: str,
    position_side: str,
    qty: Decimal,
    price: Decimal,
    stop_loss: Decimal,
    target: Decimal,
    sizing_metadata: Optional[dict] = None,
) -> LiveOrder:
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None or broker.status != "CONNECTED":
        msg = "Upstox execution requires CONNECTED broker account"
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, order_side, qty, price, msg, stop_loss=stop_loss, target=target)

    risk = await validate_upstox_order_rules(db, deployment, signal, qty, price)
    if not risk.allowed:
        signal.status = "REJECTED"
        signal.rejection_reason = risk.reason
        return await _create_error_order(db, deployment, signal, order_side, qty, price, risk.reason or "Upstox risk rejected", stop_loss=stop_loss, target=target)

    instrument_key = getattr(deployment, "instrument_key", None) or getattr(deployment, "broker_symbol", None) or signal.symbol
    client_order_id = _client_order_id(deployment, signal, "ENTRY")
    existing_order = await _existing_order_for_client_id(db, client_order_id)
    if existing_order is not None:
        signal.status = "EXECUTED" if existing_order.status in {"FILLED", "PLACED", "SUBMITTED", "PENDING"} else signal.status
        await _log(db, deployment, "DUPLICATE_ORDER_BLOCKED", "Duplicate Upstox order blocked by client_order_id", "WARNING", {"signal_id": str(signal.id), "order_id": str(existing_order.id), "client_order_id": client_order_id})
        return existing_order
    adapter = get_broker_adapter(broker, db)
    await _log(db, deployment, "UPSTOX_ORDER_STARTED", "Upstox order send started", metadata={"instrument_key": instrument_key, "signal_id": str(signal.id), "side": order_side, "qty": str(qty), "client_order_id": client_order_id, "sizing": sizing_metadata or {}})
    result = await adapter.place_market_order(BrokerOrderRequest(
        symbol=instrument_key,
        instrument_key=instrument_key,
        side=order_side,
        qty=qty,
        price=price,
        stop_loss=stop_loss,
        target=target,
        product_type=getattr(deployment, "product_type", "MIS"),
        order_variety=getattr(deployment, "order_variety", "REGULAR"),
        tag=f"AlgoAgentX-{str(deployment.id)[:8]}-{str(signal.id)[:8]}",
        idempotency_key=client_order_id,
    ))
    status = result.status if result.success else "ERROR"
    order = LiveOrder(
        deployment_id=deployment.id, signal_id=signal.id, user_id=deployment.user_id, broker_account_id=deployment.broker_account_id,
        broker_order_id=result.broker_order_id, client_order_id=client_order_id, idempotency_key=client_order_id, symbol=instrument_key, side=order_side, order_type="MARKET", qty=qty, entry_price=price,
        executed_price=result.executed_price if result.success else None, stop_loss=stop_loss, target=target, status=status,
        error_message=None if result.success else result.message, raw_response={**(result.raw_response or {}), "client_order_id": client_order_id, **({"sizing": sizing_metadata} if sizing_metadata else {})},
    )
    if sizing_metadata:
        for field, key in {
            "quantity_mode": "quantity_mode",
            "requested_lot": "requested_lot",
            "final_lot": "final_lot",
            "requested_quantity": "requested_quantity",
            "final_quantity": "final_quantity",
            "risk_amount": "risk_amount",
            "actual_risk": "actual_risk",
            "instrument_spec_snapshot": "instrument_spec_snapshot",
            "runtime_config_snapshot": "runtime_config_snapshot",
        }.items():
            if hasattr(order, field):
                setattr(order, field, sizing_metadata.get(key))
    db.add(order)
    await db.flush()
    if not result.success:
        signal.status = "ERROR"
        signal.rejection_reason = result.message
        await _log(db, deployment, "UPSTOX_ORDER_ERROR", result.message, "ERROR", {"signal_id": str(signal.id), "order_id": str(order.id)})
        return order

    signal.status = "EXECUTED"
    executed_price = result.executed_price or price
    await open_position(db, deployment, instrument_key, position_side, qty, executed_price, stop_loss, target)
    await _log(db, deployment, "UPSTOX_ORDER_PLACED", "Upstox order placed", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id, "status": status, "sizing": sizing_metadata or {}})
    return order


async def _execute_upstox_close(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal, position, price: Decimal) -> LiveOrder:
    close_side = "SELL" if position.side == "LONG" else "BUY"
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None or broker.status != "CONNECTED":
        msg = "Upstox close requires CONNECTED broker account"
        signal.status = "REJECTED"
        signal.rejection_reason = msg
        return await _create_error_order(db, deployment, signal, close_side, to_decimal(position.qty), price, msg)

    risk = await validate_upstox_order_rules(db, deployment, signal, to_decimal(position.qty), price)
    if not risk.allowed:
        signal.status = "REJECTED"
        signal.rejection_reason = risk.reason
        return await _create_error_order(db, deployment, signal, close_side, to_decimal(position.qty), price, risk.reason or "Upstox close rejected")

    adapter = get_broker_adapter(broker, db)
    result = await adapter.place_market_order(BrokerOrderRequest(
        symbol=position.symbol, instrument_key=position.symbol, side=close_side, qty=to_decimal(position.qty), price=price, product_type=getattr(deployment, "product_type", "MIS"), tag=f"AlgoAgentX-EXIT-{str(deployment.id)[:8]}-{str(signal.id)[:8]}"
    ))
    order = LiveOrder(
        deployment_id=deployment.id, signal_id=signal.id, user_id=deployment.user_id, broker_account_id=deployment.broker_account_id,
        broker_order_id=result.broker_order_id, symbol=position.symbol, side=close_side, order_type="MARKET", action="FULL_EXIT", qty=to_decimal(position.qty),
        entry_price=price, executed_price=result.executed_price if result.success else None, status=result.status if result.success else "ERROR",
        error_message=None if result.success else result.message, raw_response=result.raw_response,
    )
    db.add(order)
    await db.flush()
    if result.success:
        await close_position(db, deployment, position, result.executed_price or price, reason=f"{signal.signal_type} signal")
        signal.status = "EXECUTED"
        await _log(db, deployment, "UPSTOX_POSITION_CLOSE_PLACED", "Upstox close order placed", metadata={"signal_id": str(signal.id), "order_id": str(order.id), "broker_order_id": result.broker_order_id})
    else:
        signal.status = "ERROR"
        signal.rejection_reason = result.message
        await _log(db, deployment, "UPSTOX_CLOSE_ERROR", result.message, "ERROR", {"signal_id": str(signal.id), "order_id": str(order.id)})
    return order


def _funded_risk_pct(funded_decision, funded_budget):
    """Preview sizes by percent of broker balance: scale the guard's percent to the reserved cap."""
    if funded_decision is None:
        return None
    pct = funded_decision.effective_risk_pct
    base = to_decimal(funded_decision.effective_risk_amount, "0")
    if funded_budget is None or funded_budget.risk_cap is None or pct is None or base <= 0:
        return pct
    if funded_budget.risk_cap >= base:
        return pct
    return to_decimal(pct, "0") * funded_budget.risk_cap / base


async def _funded_reject(db, deployment, signal, event: str, reason: str, metadata: Optional[dict] = None) -> None:
    signal.status = "REJECTED"
    signal.rejection_reason = reason
    await _log(db, deployment, event, reason, "WARNING", {"signal_id": str(signal.id), **(metadata or {})})


async def _funded_entry_budget(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal, funded_decision):
    """Funded signal-time validation (Phase 1D). None => entry refused (signal already rejected)."""
    from . import funded_execution_service as funded_exec
    if not funded_exec.lock_held(order_request_context.get()):
        # Never take the non-reentrant account lock here: without it, no new funded risk.
        await _funded_reject(db, deployment, signal, "FUNDED_RISK_LOCK_REQUIRED",
                             "Funded entry requires the account execution lock; new entry blocked")
        return None
    fast_reason = await funded_exec.fast_precheck(deployment.broker_account_id)
    if fast_reason:
        await _funded_reject(db, deployment, signal, "FUNDED_RISK_BLOCKED", fast_reason, {"source": "REDIS_PRECHECK"})
        return None
    try:
        result = await funded_exec.budget(db, deployment, guard_risk=getattr(funded_decision, "effective_risk_amount", None))
    except Exception as exc:
        await _funded_reject(db, deployment, signal, "FUNDED_RISK_BLOCKED", f"Funded risk budget check failed safely: {type(exc).__name__}")
        return None
    if not result.allowed:
        await _funded_reject(db, deployment, signal, "FUNDED_RISK_BLOCKED", result.reason or "Funded risk budget unavailable",
                             {"available_risk": str(result.available_risk) if result.available_risk is not None else None})
        return None
    await _log(db, deployment, "FUNDED_RISK_BUDGET", "Funded account risk budget checked", metadata={
        "signal_id": str(signal.id), "available_risk": str(result.available_risk), "risk_cap": str(result.risk_cap)})
    return result


async def _reserve_funded_entry(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal, funded_budget, *,
                                client_order_id: str, symbol: str, side: str, qty, quantity_unit: str, entry_price, stop_loss):
    """Durable account-wide reservation, COMMITTED before any broker I/O. None => refused."""
    from . import funded_execution_service as funded_exec
    from .funded_reservation_service import FundedReservationError
    try:
        spec_reason = await funded_exec.verify_contract_specs(db, deployment, symbol=symbol, qty=qty)
    except Exception as exc:
        spec_reason = f"Contract specification check failed safely: {type(exc).__name__}"
    if spec_reason:
        await _funded_reject(db, deployment, signal, "FUNDED_CONTRACT_SPEC_BLOCKED", spec_reason)
        return None
    try:
        result = await funded_exec.reserve(db, deployment, signal, client_order_id=client_order_id, symbol=symbol,
                                           side=side, qty=qty, quantity_unit=quantity_unit, entry_price=entry_price,
                                           stop_loss=stop_loss, max_risk=funded_budget.risk_cap)
    except FundedReservationError as exc:
        await _funded_reject(db, deployment, signal, "FUNDED_RISK_RESERVATION_REFUSED", f"Funded risk reservation refused: {exc}")
        return None
    meta = {"reservation_id": str(result.reservation.id), "client_order_id": client_order_id,
            "approved_risk": str(result.reservation.approved_risk), "available_after": str(result.available_risk)}
    if result.outcome == "DUPLICATE":
        await _funded_reject(db, deployment, signal, "FUNDED_RISK_RESERVATION_DUPLICATE",
                             f"Order intent already has a funded reservation ({result.reservation.status}); not resent", meta)
        return None
    await db.commit()  # reservation (or the audited refusal) is durable before any broker call
    if result.outcome != "RESERVED":
        await _funded_reject(db, deployment, signal, "FUNDED_RISK_RESERVATION_REFUSED",
                             f"Funded risk reservation refused: {result.reason}", meta)
        return None
    await _log(db, deployment, "FUNDED_RISK_RESERVED", "Funded account risk reserved before submission", metadata=meta)
    return result.reservation.id


async def _execute_signal_for_account(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal) -> Optional[LiveOrder]:
    # Primary and copies share the same request-priority mechanism. Copy tasks
    # already carry the original candle deadline; never reset it mid-execution.
    if order_request_context.get() is not None:
        return await _execute_with_account_lock(db, deployment, signal)
    deadline = float('inf')
    if str(getattr(signal, 'source', '')).upper() == 'ENGINE':
        from .runner_scheduler import ensure_utc, parse_timeframe_to_seconds
        candle = ensure_utc(getattr(signal, 'candle_time', None))
        if candle is None:
            raise ValueError('Engine order requires its original candle timestamp')
        deadline = (candle.timestamp() + parse_timeframe_to_seconds(deployment.timeframe)
                    + max(0, int(getattr(settings, 'live_runner_max_order_age_after_close_seconds', 60))))
    context = OrderRequestContext(deadline, str(signal.id), str(deployment.broker_account_id), time.time())
    context.metrics['deployment_id'] = str(deployment.id)
    token = order_request_context.set(context)
    try:
        check_order_deadline()
        return await _execute_with_account_lock(db, deployment, signal)
    finally:
        order_request_context.reset(token)


async def _execute_with_account_lock(db: AsyncSession, deployment, signal) -> Optional[LiveOrder]:
    """Serialize ALL executions (primary and copy) that target one broker account.

    Covers the pre-trade broker sync, account risk/exposure checks, the durable
    reservation and the broker submission, so two deployments sharing an account
    can never both pass the same exposure check. Waiting is bounded by the
    order's own deadline. A busy account rejects a NEW entry before any
    reservation (no order is sent); a risk-reducing EXIT still proceeds.
    """
    from .deployment_lock import account_execution_lock
    account_id = getattr(deployment, 'broker_account_id', None)
    mode = str(getattr(deployment, 'mode', '') or '').upper()
    if (not account_id or mode not in {'DEMO', 'LIVE'}
            or not bool(getattr(settings, 'live_account_execution_lock_enabled', True))):
        return await _execute_signal_for_account_inner(db, deployment, signal)
    is_exit = str(getattr(signal, 'signal_type', '') or '').upper() == 'EXIT'
    wait = max(0.0, float(getattr(settings, 'live_account_execution_lock_wait_seconds', 20)))
    context = order_request_context.get()
    if context is not None and context.deadline != float('inf'):
        wait = max(0.0, min(wait, context.deadline - time.time()))
    started = time.monotonic()
    lock_cm = account_execution_lock(db, account_id, wait_seconds=wait)
    try:
        held = await lock_cm.__aenter__()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        lock_cm = None
        held = False
        _trace_logger.warning('ACCOUNT_EXECUTION_LOCK_UNAVAILABLE account_suffix=%s error_type=%s',
                              str(account_id)[-4:], type(exc).__name__)
    waited_ms = round((time.monotonic() - started) * 1000, 3)
    if context is not None:
        context.metrics['account_lock_wait_ms'] = waited_ms
        context.metrics['account_lock_held'] = held
    try:
        if not held and not is_exit:
            signal.status = 'REJECTED'
            signal.rejection_reason = ('Another execution is in progress on this broker account; '
                                       'entry blocked to keep account exposure checks serialized')
            _trace_logger.warning('ACCOUNT_EXECUTION_LOCK_BUSY account_suffix=%s signal=%s waited_ms=%s',
                                  str(account_id)[-4:], getattr(signal, 'id', None), waited_ms)
            await _log(db, deployment, 'ACCOUNT_EXECUTION_LOCK_BUSY', signal.rejection_reason, 'WARNING',
                       {'signal_id': str(getattr(signal, 'id', '')), 'waited_ms': waited_ms})
            return None
        if not held:
            _trace_logger.warning('ACCOUNT_EXECUTION_LOCK_BUSY_EXIT_PROCEEDING account_suffix=%s signal=%s',
                                  str(account_id)[-4:], getattr(signal, 'id', None))
        elif waited_ms >= 250:
            _trace_logger.info('ACCOUNT_EXECUTION_LOCK_WAITED account_suffix=%s waited_ms=%s',
                               str(account_id)[-4:], waited_ms)
        return await _execute_signal_for_account_inner(db, deployment, signal)
    finally:
        if lock_cm is not None:
            await lock_cm.__aexit__(None, None, None)


async def _execute_signal_for_account_inner(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal) -> Optional[LiveOrder]:
    trace_id = str(getattr(signal, "trace_id", None) or "") or None
    latency_trace = _trace_service()
    await latency_trace.mark(trace_id, "t9", status="EXECUTION_STARTED", signal_id=str(signal.id))
    await _log(db, deployment, "EXECUTION_STARTED", f"{deployment.mode} execution started for {signal.signal_type}", metadata={"signal_id": str(signal.id)})
    await _log(db, deployment, "LIVE_ENGINE_QA_STARTED", "Live engine final QA execution started", metadata={"context": "execute_signal", "signal_id": str(signal.id), "mode": deployment.mode, "signal_type": signal.signal_type})

    if str(deployment.mode or "").upper() == "PAPER":
        signal.status = "REJECTED"
        signal.rejection_reason = "PAPER deployments are deprecated. Please create a DEMO or LIVE broker deployment."
        await _log(db, deployment, "PAPER_DEPRECATED", signal.rejection_reason, "WARNING", {"signal_id": str(signal.id)})
        return None

    # Funded V1 Phase 5 cross-policy isolation (narrow): a broker account assigned to a funded
    # account policy is FUNDED-only. A STANDARD deployment (or a Standard copy target, which runs
    # through this same path) may not open new exposure on it. Risk-reducing EXIT is untouched.
    if (str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED"
            and str(signal.signal_type or "").upper() in {"BUY", "SELL"} and deployment.broker_account_id):
        from .funded_account_state_service import funded_policy_blocks_account
        funded_block = await funded_policy_blocks_account(db, deployment.broker_account_id)
        if funded_block:
            signal.status = "REJECTED"
            signal.rejection_reason = funded_block
            await _log(db, deployment, "FUNDED_ACCOUNT_POLICY_BLOCKED", funded_block, "WARNING",
                       {"signal_id": str(signal.id), "broker_account_id": str(deployment.broker_account_id)})
            return None

    # Broker state is execution truth. Refresh it immediately before risk checks
    # so a position that was closed by broker SL/TP/manual action cannot remain
    # locally OPEN and incorrectly reject the next signal. Background sync still
    # runs independently; this pre-trade sync is the final race-safe guard.
    broker_for_sync = None
    if deployment.broker_account_id:
        broker_for_sync = (
            await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))
        ).scalar_one_or_none()
    if deployment.broker_account_id and str(deployment.mode or "").upper() in {"DEMO", "LIVE"}:
        try:
            is_copy_target = bool(getattr(deployment, "_copy_execution_target", False))
            persistent_ctrader = bool(
                broker_for_sync is not None
                and _is_ctrader_broker(broker_for_sync)
                and settings.live_event_pipeline_enabled
                and settings.ctrader_persistent_connection_enabled
            )
            last_sync = getattr(deployment, "last_broker_sync_at", None)
            if last_sync is not None and last_sync.tzinfo is None:
                last_sync = last_sync.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - last_sync).total_seconds() if last_sync else None
            cached_state_fresh = bool(
                persistent_ctrader
                and age_seconds is not None
                and age_seconds <= max(0, int(settings.broker_state_max_age_seconds))
                and await _persistent_ctrader_connection_healthy(broker_for_sync)
            )
            if is_copy_target:
                # Copy accounts need their OWN fresh broker-position truth before
                # max-open-position / reversal checks. Never call the normal
                # deployment-id sync here because that is intentionally bound to
                # the primary account. The copy helper is account-scoped and does
                # not commit or overwrite the primary deployment configuration.
                validation_started = time.monotonic()
                # A FUNDED entry reads balance/equity in its full verification below; reading them here too
                # only spent the shared broker request quota.
                copy_sync = await (sync_copy_target_positions(db, deployment, refresh_financials=False)
                                   if is_funded_follower(deployment) else sync_copy_target_positions(db, deployment))
                context = order_request_context.get()
                if context:
                    context.metrics['account_validation_ms'] = round((time.monotonic() - validation_started) * 1000, 3)
                    context.metrics['risk_verified_at_epoch'] = time.time()
                await _log(
                    db,
                    deployment,
                    "COPY_PRE_TRADE_ACCOUNT_READY",
                    "Copy target broker positions verified before risk checks",
                    metadata={
                        "signal_id": str(signal.id),
                        "broker_account_id": str(deployment.broker_account_id),
                        "positions_count": copy_sync.get("open_positions_count"),
                        "provider_code": copy_sync.get("provider_code"),
                    },
                )
            else:
                if cached_state_fresh:
                    await _log(db, deployment, "PRE_TRADE_BROKER_CACHE", "Fresh continuously reconciled cTrader state used for risk checks", metadata={"signal_id": str(signal.id), "age_seconds": round(age_seconds or 0, 3)})
                elif persistent_ctrader:
                    await sync_ctrader_deployment_via_gateway(db, deployment.id, commit=False)
                elif broker_for_sync is not None and get_broker_code(broker_for_sync) == 'TRADELOCKER':
                    # Do not perform the heavy background finance+orders sync on
                    # every M5 entry. /positions is fresh; pending entries are
                    # independently confirmed before position/risk checks.
                    funded_primary = str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED"
                    await sync_tradelocker_pretrade_positions(db, deployment, refresh_financials=not funded_primary)
                else:
                    await sync_deployment_broker_state(db, deployment.id)
                deployment = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment.id))).scalar_one()
                await _log(db, deployment, "PRE_TRADE_BROKER_SYNC", "Broker state verified before execution risk checks", metadata={"signal_id": str(signal.id), "persistent_ctrader": persistent_ctrader, "cached_state_fresh": cached_state_fresh})
        except SQLAlchemyError as exc:
            # A PostgreSQL deadlock (40P01), serialization failure, or autoflush
            # error poisons the transaction. Accessing even deployment.id or
            # signal.id through ORM logging before rollback can raise
            # PendingRollbackError and mask the original failure. The broker
            # order POST has NOT been reached on this pre-trade path: fail closed
            # and let the outer strategy runner start a new clean transaction.
            _trace_logger.error(
                'PRE_TRADE_DB_TRANSACTION_FAILED deployment=%s error_type=%s',
                object.__getattribute__(deployment, '__dict__').get('id'),
                type(exc).__name__,
            )
            await db.rollback()
            raise
        except Exception as exc:
            # The adapter can also surface a SQLAlchemy error wrapped by an
            # application exception. A failed DB session must never be used
            # to log that error; let the outer runner roll back and report it.
            if not db.is_active:
                await db.rollback()
                raise
            signal.status = "REJECTED"
            signal.rejection_reason = f"Broker state refresh failed safely before execution: {exc}"
            await _log(db, deployment, "PRE_TRADE_BROKER_SYNC_FAILED", signal.rejection_reason, "ERROR", {"signal_id": str(signal.id)})
            return None

    # A funded hard-rule breach may pause the deployment/disable Auto Trade.
    # That must block NEW risk, never an explicit/risk-reducing close. Keep the
    # existing Standard and LIVE entry gates unchanged; only funded close-only
    # actions receive this narrow capital-protection override.
    funded_close_only = False
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        open_for_close = await get_open_positions(db, deployment.id, deployment.broker_account_id)
        if str(signal.signal_type or "").upper() == "EXIT" and open_for_close and str(deployment.mode or "").upper() != "LIVE":
            # Preserve the platform's independent LIVE execution safety block.
            # Funded guard state may not block a DEMO/risk-reducing close, but
            # funded support must not implicitly enable real LIVE execution.
            funded_close_only = True
        elif str(signal.signal_type or "").upper() in {"BUY", "SELL"} and open_for_close:
            requested_side = "LONG" if str(signal.signal_type).upper() == "BUY" else "SHORT"
            opposite_exists = any(str(position.side or "").upper() != requested_side for position in open_for_close)
            new_entry_gates_closed = (
                str(deployment.status or "").upper() != "RUNNING"
                or not bool(deployment.auto_trade_enabled)
            )
            funded_close_only = opposite_exists and new_entry_gates_closed

    if funded_close_only:
        risk = RiskResult(True, action="CLOSE_ONLY")
        await _log(db, deployment, "FUNDED_RISK_REDUCING_CLOSE_ALLOWED", "Funded guard allowed risk-reducing close while new-entry gates are closed", metadata={"signal_id": str(signal.id), "signal_type": signal.signal_type, "deployment_status": deployment.status, "auto_trade_enabled": deployment.auto_trade_enabled})
    else:
        # Kill switch CLOSE_ONLY: a reversal BUY/SELL may flatten existing opposite exposure, but its
        # new entry is refused by the pre-entry gate below. Without opposite exposure the signal is
        # a plain new entry and check_execution_safety rejects it exactly as before.
        reversal_close_only = False
        if str(signal.signal_type or "").upper() in {"BUY", "SELL"} and not (await check_new_order_gate(db)).allowed:
            requested_side = "LONG" if str(signal.signal_type).upper() == "BUY" else "SHORT"
            open_now = await get_open_positions(db, deployment.id, deployment.broker_account_id)
            reversal_close_only = any(str(p.side or "").upper() != requested_side for p in open_now)
        safety = await check_execution_safety(db, deployment, signal, reversal_close_only=reversal_close_only)
        if not safety.allowed:
            signal.status = "REJECTED"
            signal.rejection_reason = safety.reason
            await _log(db, deployment, "SAFETY_REJECTED", safety.reason or "Safety rejected", "WARNING", {"signal_id": str(signal.id)})
            return None

        await mark_heartbeat(db, deployment)

        risk = await validate_signal_for_execution(db, deployment, signal)
        if not risk.allowed:
            signal.status = "REJECTED"
            signal.rejection_reason = risk.reason
            await _log(db, deployment, "RISK_REJECTED", risk.reason or "Risk rejected", "WARNING", {"signal_id": str(signal.id)})
            return None
        await latency_trace.mark(trace_id, "t10", status="BASE_RISK_CHECKS_FINISHED")

    if risk.action == "HOLD":
        signal.status = "ACCEPTED"
        await _log(db, deployment, "EXECUTION_SKIPPED", "HOLD signal saved without order", metadata={"signal_id": str(signal.id)})
        await create_equity_point(db, deployment)
        return None

    price = to_decimal(signal.price)
    signal_payload = signal.raw_payload if isinstance(getattr(signal, "raw_payload", None), dict) else {}
    strategy_stop_loss = signal_payload.get("strategy_stop_loss")
    strategy_target = signal_payload.get("strategy_target")
    latest_order: Optional[LiveOrder] = None

    if risk.action in {"CLOSE_ONLY", "CLOSE_AND_OPEN"}:
        open_positions = await get_open_positions(db, deployment.id, deployment.broker_account_id)
        for position in open_positions:
            exit_side = "SELL" if position.side == "LONG" else "BUY"
            if deployment.mode == "PAPER":
                latest_order = await fill_market_order(db, deployment, signal, exit_side, to_decimal(position.qty), price, action="EXIT")
                await close_position(db, deployment, position, price, reason=f"{signal.signal_type} signal")
            elif deployment.mode in {"DEMO", "LIVE"}:
                broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none() if deployment.broker_account_id else None
                if broker is not None and get_broker_code(broker) == "UPSTOX":
                    latest_order = await _execute_upstox_close(db, deployment, signal, position, price)
                elif _is_ctrader_broker(broker):
                    latest_order = await _execute_ctrader_close(db, deployment, signal, position, price)
                else:
                    latest_order = await _execute_demo_close(db, deployment, signal, position, price)
            if latest_order is not None and (
                latest_order.status == "ERROR"
                or (risk.action == "CLOSE_AND_OPEN" and latest_order.status not in {"FILLED", "RECONCILED"})
            ):
                # Check every close leg, not just the last position in a
                # multi-position reversal. Never open new risk on an ACK.
                await create_equity_point(db, deployment)
                await _log(db, deployment, "EXECUTION_ABORTED", "Entry skipped until every broker position close is confirmed filled" if latest_order.status != "ERROR" else "Broker position close failed", "WARNING" if latest_order.status != "ERROR" else "ERROR", {"signal_id": str(signal.id), "order_id": str(latest_order.id), "close_status": latest_order.status})
                return latest_order
        await create_equity_point(db, deployment)
        if risk.action == "CLOSE_ONLY":
            if signal.status not in {"ERROR", "REJECTED", "ACCEPTED"}:
                signal.status = "EXECUTED"
            return latest_order

    if signal.signal_type in {"BUY", "SELL"}:
        # Global kill switch: re-read (fail-safe) immediately before any NEW exposure. Runs after the
        # close legs above, so a reversal's close stands and only its new entry is skipped. Also
        # catches a switch activated while this signal was already in flight.
        entry_gate = await check_new_order_gate(db)
        if not entry_gate.allowed:
            if latest_order is None:
                signal.status = "REJECTED"
                signal.rejection_reason = entry_gate.reason
            elif signal.status not in {"ERROR", "REJECTED", "ACCEPTED"}:
                signal.status = "EXECUTED"  # the reversal close leg ran; only the new entry is skipped
            await _log(db, deployment, "KILL_SWITCH_ENTRY_BLOCKED", entry_gate.reason or "New entry blocked", "WARNING", {
                "signal_id": str(signal.id),
                "signal_type": signal.signal_type,
                "mode": deployment.mode,
                "close_leg_executed": latest_order is not None,
            })
            await create_equity_point(db, deployment)
            return latest_order

        # Subscription entitlement: block NEW strategy entries (DEMO and LIVE) once the owner's
        # plan no longer includes Live Trading. Placed after every close leg above, so exits and
        # reversal closes still run; broker SL/TP and position management are never touched.
        try:
            from app.services.subscriptions.expiry import EVENT_ENTRY_BLOCKED, live_entry_block_reason

            entry_block = await live_entry_block_reason(db, deployment)
        except SQLAlchemyError:
            await db.rollback()
            raise
        except Exception as exc:  # fail closed for new risk only
            entry_block = f"SUBSCRIPTION_CHECK_FAILED: entitlement check failed ({type(exc).__name__}); new entry blocked."
            EVENT_ENTRY_BLOCKED = "SUBSCRIPTION_EXPIRED_ENTRY_BLOCKED"
        if entry_block:
            if latest_order is None:
                signal.status = "REJECTED"
                signal.rejection_reason = entry_block
            elif signal.status not in {"ERROR", "REJECTED", "ACCEPTED"}:
                signal.status = "EXECUTED"  # the reversal close leg ran; only the new entry is skipped
            await _log(db, deployment, EVENT_ENTRY_BLOCKED, entry_block, "WARNING", {
                "signal_id": str(signal.id),
                "signal_type": signal.signal_type,
                "mode": deployment.mode,
                "close_leg_executed": latest_order is not None,
            })
            return latest_order

        funded_decision = None
        funded_budget = None
        if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
            # A reverse signal has already completed its close leg above. Refresh
            # broker truth and re-run funded rules before adding any new risk.
            if latest_order is not None:
                take_pretrade_positions(db, deployment.broker_account_id)  # read before the close: discard
            try:
                if (
                    broker_for_sync is not None
                    and _is_ctrader_broker(broker_for_sync)
                    and settings.live_event_pipeline_enabled
                    and settings.ctrader_persistent_connection_enabled
                ):
                    await sync_ctrader_deployment_via_gateway(db, deployment.id, commit=False)
                elif is_funded_follower(deployment):
                    # Same verified refresh, on the follower's own account. Re-reading the deployment row
                    # by id here would silently switch this execution to the primary account.
                    await sync_funded_follower_broker_state(db, deployment)
                else:
                    await sync_deployment_broker_state(db, deployment.id)
                if is_funded_follower(deployment):
                    confirm_account_state()
                else:
                    deployment = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment.id))).scalar_one()
                funded_decision = await evaluate_funded_guard(
                    db, deployment, signal_id=signal.id, purpose="ENTRY", persist_decision=True, auto_pause_on_breach=True
                )
                if is_funded_follower(deployment) and order_request_context.get() is not None:
                    order_request_context.get().metrics["funded_risk"] = {
                        **funded_decision.to_dict(), "risk_mode": deployment.funded_risk_mode,
                        "risk_tier": funded_decision.selected_risk_tier_name}
            except Exception as exc:
                signal.status = "REJECTED"
                signal.rejection_reason = f"Funded guard failed safely: {exc}"
                await _log(db, deployment, "FUNDED_GUARD_ERROR", signal.rejection_reason, "ERROR", {"signal_id": str(signal.id)})
                return latest_order
            if not funded_decision.allowed_new_entry:
                signal.status = "REJECTED"
                signal.rejection_reason = funded_decision.reason or "Funded guard blocked new entry"
                await _log(db, deployment, "FUNDED_ENTRY_BLOCKED", signal.rejection_reason, "WARNING", {"signal_id": str(signal.id), "funded_guard": funded_decision.to_dict()})
                return latest_order

            # Additional user safety caps remain stricter guards, but they are not
            # the prop-firm DD calculation. Evaluate them only for the new entry.
            max_trades_per_day = getattr(deployment, "max_trades_per_day", None)
            if max_trades_per_day is not None:
                funded_orders_today = await current_funded_trades_count(db, deployment)
                if funded_orders_today >= int(max_trades_per_day):
                    signal.status = "REJECTED"
                    signal.rejection_reason = "Max trades per day reached"
                    await _log(db, deployment, "MAX_TRADES_REACHED", signal.rejection_reason, "WARNING", {"signal_id": str(signal.id)})
                    return latest_order
            if deployment.mode in {"DEMO", "LIVE"}:
                funded_budget = await _funded_entry_budget(db, deployment, signal, funded_decision)
                if funded_budget is None:
                    return latest_order

        current_open_positions = await get_open_positions(db, deployment.id, deployment.broker_account_id)
        max_open_positions = int(getattr(deployment, "max_open_positions", 1) or 1)
        # A TradeLocker order acknowledgement is NOT a filled position. Prevent
        # a second signal while the first order is still awaiting broker truth,
        # even if /positions temporarily returns zero between request and fill.
        # This is account-scoped and deliberately leaves cTrader/MT5 untouched.
        if broker_for_sync is not None and get_broker_code(broker_for_sync) == "TRADELOCKER":
            pending_entry = (await db.execute(
                select(LiveOrder.id).where(
                    LiveOrder.deployment_id == deployment.id,
                    LiveOrder.broker_account_id == deployment.broker_account_id,
                    LiveOrder.status.in_(("PLACED", "SUBMITTED", "PENDING", "PENDING_DEMO")),
                    or_(LiveOrder.action.is_(None), LiveOrder.action == "ENTRY"),
                ).limit(1)
            )).scalar_one_or_none()
            if pending_entry is not None:
                signal.status = "REJECTED"
                signal.rejection_reason = "TradeLocker previous entry awaiting broker fill/reconciliation; new entry blocked."
                await _log(db, deployment, "TRADELOCKER_PENDING_ENTRY_BLOCKED", signal.rejection_reason, "WARNING",
                           {"signal_id": str(signal.id), "broker_account_id": str(deployment.broker_account_id)})
                return latest_order
        if len(current_open_positions) >= max_open_positions:
            signal.status = "REJECTED"
            signal.rejection_reason = "Max open positions reached."
            await _log(db, deployment, "MAX_OPEN_POSITIONS_REACHED", "Max open positions reached. New signal skipped.", "WARNING", {"signal_id": str(signal.id), "open_positions": len(current_open_positions), "max_open_positions": max_open_positions})
            return latest_order
        broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none() if deployment.broker_account_id else None
        broker_code = get_broker_code(broker) if broker is not None else ("PAPER" if deployment.mode == "PAPER" else "MT5")
        preview = await build_live_order_preview(
            db,
            deployment=deployment,
            broker_code=broker_code,
            symbol=signal.symbol or deployment.instrument,
            side=signal.signal_type,
            entry_price=price,
            stop_loss=strategy_stop_loss,
            strategy_target=strategy_target,
            runtime_config=None,
            strict_instrument=deployment.mode in {"DEMO", "LIVE"},
            preview_mode="AUTO_LIVE_SIGNAL",
            funded_guard=funded_decision.to_dict() if funded_decision is not None else None,
            risk_amount_override=(funded_budget.risk_cap if funded_budget is not None
                                  else funded_decision.effective_risk_amount if funded_decision is not None else None),
            risk_percent_override=_funded_risk_pct(funded_decision, funded_budget),
        )
        preview_log_metadata = {
            "signal_id": str(signal.id),
            "strategy_stop_loss": strategy_stop_loss,
            "strategy_target": strategy_target,
            "preview_stop_loss": preview.get("stop_loss"),
            "preview_target": preview.get("target"),
            "strategy_sltp_received": preview.get("strategy_sltp_received"),
        }
        audit_preview = {
            "validation_status": preview.get("validation_status"),
            "status": preview.get("status"),
            "rejected_reason": preview.get("rejected_reason"),
            "symbol": preview.get("symbol"),
            "side": preview.get("side"),
            "entry_price": preview.get("entry_price"),
            "latest_price": preview.get("latest_price"),
            "stop_loss": preview.get("stop_loss"),
            "target": preview.get("target"),
            "strategy_stop_loss": preview.get("strategy_stop_loss"),
            "strategy_target": preview.get("strategy_target"),
            "strategy_sltp_received": preview.get("strategy_sltp_received"),
            "quantity_mode": preview.get("quantity_mode"),
            "final_lot_size": preview.get("final_lot_size"),
            "final_quantity": preview.get("final_quantity"),
            "risk_amount": preview.get("risk_amount"),
            "actual_risk_amount": preview.get("actual_risk_amount"),
            "account_currency": preview.get("account_currency"),
            "entry_plan": preview.get("entry_plan"),
            "risk_metadata": preview.get("risk_metadata"),
            "broker_payload_preview": preview.get("broker_payload_preview"),
            "funded_guard": preview.get("funded_guard"),
        }
        await _log(db, deployment, "ORDER_PREVIEW_BUILT", "Live order preview built from signal", metadata=preview_log_metadata)
        entry_plan_snapshot = preview.get("entry_plan") if isinstance(preview.get("entry_plan"), dict) else {}
        await _log(
            db,
            deployment,
            "LIVE_SLTP_RESOLVED",
            "Live SL/TP resolved for signal",
            metadata={
                "signal_id": str(signal.id),
                "entry_price": float(price),
                "side": signal.signal_type,
                "sl_mode": entry_plan_snapshot.get("sl_mode"),
                "strategy_stop_loss": strategy_stop_loss,
                "strategy_target": strategy_target,
                "final_stop_loss": preview.get("stop_loss"),
                "final_target": preview.get("target"),
                "stop_loss_source": entry_plan_snapshot.get("stop_loss_source"),
                "target_source": entry_plan_snapshot.get("target_source"),
                "validation_status": preview.get("validation_status"),
                "rejected_reason": preview.get("rejected_reason"),
            },
        )

        await _log_live_engine_qa_preview(db, deployment, signal=signal, preview=preview, strategy_stop_loss=strategy_stop_loss, strategy_target=strategy_target)

        if preview.get("validation_status") != "OK":
            # PAPER may keep legacy behavior when an old deployment has no instrument master; DEMO/LIVE never fallback.
            if deployment.mode in {"DEMO", "LIVE"}:
                signal.status = "REJECTED"
                signal.rejection_reason = preview.get("rejected_reason") or "Risk engine rejected order sizing"
                await _log(db, deployment, "RISK_ENGINE_REJECTED", signal.rejection_reason, "WARNING", {**preview_log_metadata, "preview": preview})
                return latest_order
            position_side, qty, stop_loss, target = calculate_entry_plan(deployment, signal.signal_type, price)
            sizing_metadata = {"legacy_fallback": True, "rejected_preview": preview, "audit_preview": audit_preview, **preview_log_metadata}
        else:
            position_side = "LONG" if signal.signal_type == "BUY" else "SHORT"
            order_side = signal.signal_type
            stop_loss = to_decimal(preview.get("stop_loss"), "0")
            target = to_decimal(preview.get("target"), "0")
            if str(preview.get("quantity_mode") or "").upper() == "LOTS":
                qty = to_decimal(preview.get("final_lot_size"), "0")
            else:
                qty = to_decimal(preview.get("final_quantity"), "0")
            sizing_metadata = {
                **(preview.get("risk_metadata") or {}),
                **preview_log_metadata,
                "validation_status": preview.get("validation_status"),
                "entry_plan": preview.get("entry_plan"),
                "broker_payload_preview": preview.get("broker_payload_preview"),
                "audit_preview": audit_preview,
            }
        if qty <= 0:
            signal.status = "REJECTED"
            signal.rejection_reason = "Calculated lot/quantity is zero"
            await _log(db, deployment, "RISK_REJECTED", "Calculated lot/quantity is zero", "WARNING", {"signal_id": str(signal.id), "sizing": sizing_metadata})
            return latest_order
        order_side = "BUY" if position_side == "LONG" else "SELL"
        if deployment.mode in {"DEMO", "LIVE"}:
            ok, sltp_error = _valid_entry_sltp(order_side, price, stop_loss, target)
            if not ok:
                signal.status = "REJECTED"
                signal.rejection_reason = sltp_error
                await _log(db, deployment, "LIVE_SLTP_SAFETY_BLOCKED", sltp_error or "SL/TP safety blocked order", "ERROR", {"signal_id": str(signal.id), "side": order_side, "entry_price": str(price), "stop_loss": str(stop_loss), "target": str(target), "sizing": sizing_metadata})
                return await _create_error_order(db, deployment, signal, order_side, qty, price, sltp_error or "SL/TP safety blocked order", stop_loss=stop_loss, target=target, sizing_metadata=sizing_metadata)
        await latency_trace.mark(trace_id, "t10", status="RISK_CHECKS_FINISHED")
        if deployment.mode == "PAPER":
            latest_order = await fill_market_order(db, deployment, signal, order_side, qty, price, stop_loss, target, action="ENTRY")
            if latest_order is not None:
                raw = getattr(latest_order, "raw_response", None) or {}
                latest_order.raw_response = {**raw, **({"sizing": sizing_metadata} if sizing_metadata else {})}
                for field, key in {
                    "quantity_mode": "quantity_mode",
                    "requested_lot": "requested_lot",
                    "final_lot": "final_lot",
                    "requested_quantity": "requested_quantity",
                    "final_quantity": "final_quantity",
                    "risk_amount": "risk_amount",
                    "actual_risk": "actual_risk",
                    "instrument_spec_snapshot": "instrument_spec_snapshot",
                    "runtime_config_snapshot": "runtime_config_snapshot",
                }.items():
                    if hasattr(latest_order, field):
                        setattr(latest_order, field, sizing_metadata.get(key))
            await open_position(db, deployment, signal.symbol, position_side, qty, price, stop_loss, target)
            signal.status = "EXECUTED"
            await _log(db, deployment, "PAPER_ORDER_SIZED", "Paper order sized with shared risk engine", metadata={"signal_id": str(signal.id), "sizing": sizing_metadata})
        elif deployment.mode in {"DEMO", "LIVE"}:
            funded_reservation_id = funded_client_id = None
            if funded_budget is not None:
                funded_client_id = (_ctrader_client_order_id(deployment, signal, "ENTRY") if _is_ctrader_broker(broker)
                                    else _client_order_id(deployment, signal, "ENTRY"))
                funded_reservation_id = await _reserve_funded_entry(
                    db, deployment, signal, funded_budget, client_order_id=funded_client_id,
                    symbol=preview.get("symbol") or signal.symbol or deployment.instrument, side=order_side, qty=qty,
                    quantity_unit=str(preview.get("quantity_mode") or "").upper(), entry_price=price, stop_loss=stop_loss)
                if funded_reservation_id is None:
                    return latest_order
            try:
                if broker is not None and get_broker_code(broker) == "UPSTOX":
                    latest_order = await _execute_upstox_entry(db, deployment, signal, order_side, position_side, qty, price, stop_loss, target, sizing_metadata=sizing_metadata)
                elif _is_ctrader_broker(broker):
                    latest_order = await _execute_ctrader_entry(db, deployment, signal, order_side, position_side, qty, price, stop_loss, target, sizing_metadata=sizing_metadata)
                else:
                    latest_order = await _execute_demo_entry(db, deployment, signal, order_side, position_side, qty, price, stop_loss, target, sizing_metadata=sizing_metadata)
            except Exception as exc:
                if funded_reservation_id is not None:
                    from .funded_execution_service import record_failed_submission
                    context = order_request_context.get()
                    sent = context is None or bool(context.metrics.get("submitted_at"))
                    await record_failed_submission(db, funded_reservation_id, f"Submission raised {type(exc).__name__}",
                                                   sent=sent)
                raise
            if funded_reservation_id is not None:
                from .funded_execution_service import record_outcome_safely
                funded_outcome = await record_outcome_safely(db, funded_reservation_id, latest_order, funded_client_id)
                await _log(db, deployment, "FUNDED_RESERVATION_OUTCOME", f"Funded risk reservation {funded_outcome}",
                           "INFO" if funded_outcome != "OUTCOME_NOT_RECORDED" else "ERROR",
                           {"signal_id": str(signal.id), "reservation_id": str(funded_reservation_id),
                            "order_id": str(getattr(latest_order, "id", "") or ""), "outcome": funded_outcome})
        if (
            latest_order is not None
            and str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED"
            and str(getattr(latest_order, "status", "") or "").upper() in {"FILLED", "PLACED", "SUBMITTED", "PENDING", "PENDING_DEMO"}
        ):
            await record_funded_trade_count(db, deployment)
        await create_equity_point(db, deployment)
        return latest_order

    signal.status = "ACCEPTED"
    await create_equity_point(db, deployment)
    return latest_order


async def execute_signal(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal) -> Optional[LiveOrder]:
    """Entry point. STANDARD deployments go straight to the unchanged path below.

    For a FUNDED primary with follower accounts, durable per-follower dispatch rows are committed
    BEFORE the primary executes, then each follower runs concurrently in its own session on its own
    broker account with its own funded risk. The primary's own result (fill, failure, lock, rejection)
    never gates followers, and follower failures never affect the primary.
    """
    deployment_state = object.__getattribute__(deployment, "__dict__")
    if str(deployment_state.get("account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        return await _execute_signal_core(db, deployment, signal)
    from .funded_copy_service import prepare_dispatches, run_dispatch
    dispatch_ids = await prepare_dispatches(db, deployment, signal)
    if not dispatch_ids:
        return await _execute_signal_core(db, deployment, signal)
    await db.commit()  # the signal + dispatch rows are durable before anything is sent anywhere
    owner = f"inline:{uuid4().hex[:12]}"
    timeout = float(getattr(settings, "funded_copy_dispatch_timeout_seconds", 120) or 120)
    tasks = [asyncio.create_task(asyncio.wait_for(run_dispatch(async_session, dispatch_id, owner=owner), timeout=timeout))
             for dispatch_id in dispatch_ids]
    try:
        return await _execute_signal_core(db, deployment, signal)
    finally:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                # Leased RUNNING rows are recovered by the reconcile worker (persisted order first).
                _trace_logger.warning("FUNDED_COPY_INLINE_DISPATCH_ERROR error_type=%s", type(result).__name__)


async def _execute_signal_core(db: AsyncSession, deployment: StrategyDeployment, signal: LiveSignal) -> Optional[LiveOrder]:
    """Execute one signal with the legacy primary path plus an isolated copy layer.

    IMPORTANT: the primary account path is intentionally unchanged.  Copy trading
    is only entered when the deployment has explicit copy targets.

    SQLAlchemy async ORM objects can become expired after broker/database work or
    a nested SAVEPOINT rollback.  Never walk ORM attributes with ``getattr`` after
    primary execution.  Copy-target contexts are rebuilt from explicit async SQL
    row mappings, which cannot trigger implicit lazy I/O / MissingGreenlet.
    """
    # Read only values that are already loaded in memory.  Accessing __dict__ does
    # not invoke SQLAlchemy descriptors and therefore cannot perform implicit I/O.
    # run_strategy_for_deployment() loads StrategyDeployment normally, so these
    # fields are present on every real runner call.  If copy config is somehow not
    # loaded, fail safe to the proven single-account primary path.
    deployment_state = object.__getattribute__(deployment, "__dict__")
    signal_state = object.__getattribute__(signal, "__dict__")
    payload = signal_state.get('raw_payload') or {}
    if isinstance(payload, dict) and payload.get('broker_orders_suppressed') is True:
        signal.status = 'REJECTED'
        signal.rejection_reason = 'Monitor/catch-up signals cannot be replayed as broker orders'
        return None

    deployment_id = deployment_state.get("id")
    deployment_user_id = deployment_state.get("user_id")
    primary_id = deployment_state.get("broker_account_id")
    copy_enabled = bool(
        settings.live_copy_trading_enabled
        and bool(deployment_state.get("copy_trading_enabled", False))
        and str(deployment_state.get("account_policy_type", "STANDARD") or "STANDARD").upper() == "STANDARD"
    )

    raw_copy_ids = list(deployment_state.get("copy_broker_account_ids") or []) if copy_enabled else []
    copy_ids = []
    seen = {str(primary_id)} if primary_id else set()
    for raw_id in raw_copy_ids:
        if raw_id and str(raw_id) not in seen:
            copy_ids.append(raw_id)
            seen.add(str(raw_id))

    # Absolute regression guard: no targets => EXACT legacy primary execution.
    if not copy_ids:
        return await _execute_signal_for_account(db, deployment, signal)

    original_status = signal_state.get("status", "RECEIVED")
    original_rejection = signal_state.get("rejection_reason")

    # PRIMARY remains the original ORM object and original execution function.
    # Do not wrap, clone, snapshot, or otherwise alter this working path.
    primary_order = await _execute_signal_for_account(db, deployment, signal)

    # Store an opt-in, durable copy intent on THIS primary order before commit.
    # Only new primary entries are eligible for follow-up reconciliation; old
    # historical orders are never redispatched after upgrading the application.
    # This does not authorize a copy until the broker confirms a primary fill.
    if (primary_order is not None and
            str(signal_state.get('signal_type') or '').upper() in {'BUY', 'SELL'}):
        existing_raw = dict(object.__getattribute__(primary_order, '__dict__').get('raw_response') or {})
        existing_raw['copy_dispatch_intent'] = {
            'version': 2,
            'targets': [str(x) for x in copy_ids],
            'created_at': datetime.now(timezone.utc).isoformat(),
        }
        primary_order.raw_response = existing_raw

    # CRITICAL COPY-ISOLATION BOUNDARY:
    # Persist the primary broker result before optional copy fan-out begins.
    # A later copy-account/network failure must never roll back the local primary
    # order/signal row after the broker has already accepted the primary order;
    # otherwise a reclaimed candle could legitimately send the primary again.
    # Committing here also makes the persisted ENGINE signal visible to any
    # concurrent/reclaimed runner, so the normal duplicate-signal guard rejects
    # the second cycle before broker execution.
    await db.commit()

    # Read the result from in-memory state only.  Never trigger an expired ORM
    # attribute loader here.
    primary_signal_status = object.__getattribute__(signal, "__dict__").get("status", original_status)
    primary_signal_rejection = object.__getattribute__(signal, "__dict__").get("rejection_reason", original_rejection)
    primary_order_state = object.__getattribute__(primary_order, "__dict__") if primary_order is not None else {}

    # Plain logging context prevents post-primary log writes from touching an
    # expired StrategyDeployment ORM instance.
    log_deployment = SimpleNamespace(id=deployment_id, user_id=deployment_user_id)
    await _log(
        db,
        log_deployment,
        "PRIMARY_ACCOUNT_RESULT",
        "Primary account execution completed",
        metadata={
            "broker_account_id": str(primary_id) if primary_id else None,
            "signal_id": str(signal_state.get("id")),
            "order_id": str(primary_order_state.get("id")) if primary_order_state.get("id") else None,
            "order_status": primary_order_state.get("status"),
        },
    )

    # Build immutable scalar contexts AFTER the primary order using explicit
    # awaited SQL.  This is the key fix: no getattr(deployment, column.key), so an
    # expired ORM attribute can never invoke sync lazy-loading / MissingGreenlet.
    dep_table = StrategyDeployment.__table__
    sig_table = LiveSignal.__table__
    try:
        with db.no_autoflush:
            dep_row = (
                await db.execute(select(dep_table).where(dep_table.c.id == deployment_id))
            ).mappings().one_or_none()
            sig_row = (
                await db.execute(select(sig_table).where(sig_table.c.id == signal_state.get("id")))
            ).mappings().one_or_none()
    except Exception:
        # Do not hide infrastructure errors. The runner owns the outer rollback
        # and retry lifecycle.
        raise

    if dep_row is None or sig_row is None:
        # Primary already completed; never turn a successful primary into a total
        # runner failure only because optional copy context could not be rebuilt.
        await _log(
            db,
            log_deployment,
            "COPY_ROUTER_CONTEXT_MISSING",
            "Primary execution completed but copy context could not be rebuilt; copy targets skipped",
            "ERROR",
            {"deployment_id": str(deployment_id), "signal_id": str(signal_state.get("id"))},
        )
        signal.status = primary_signal_status
        signal.rejection_reason = primary_signal_rejection
        return primary_order

    deployment_snapshot = dict(dep_row)
    signal_snapshot = dict(sig_row)
    signal_snapshot["status"] = original_status
    signal_snapshot["rejection_reason"] = original_rejection

    # Resolve the broker-neutral symbol using PLAIN scalar contexts, never the
    # post-primary ORM objects.
    canonical_probe_deployment = SimpleNamespace(**deployment_snapshot)
    canonical_probe_signal = SimpleNamespace(**signal_snapshot)
    canonical_symbol = await _canonical_copy_symbol(db, canonical_probe_deployment, canonical_probe_signal)
    primary_signal_symbol = str(signal_snapshot.get("symbol") or "")
    signal_id = signal_snapshot.get("id")

    primary_broker = None
    if primary_id:
        primary_broker = (
            await db.execute(select(BrokerAccount).where(BrokerAccount.id == primary_id))
        ).scalar_one_or_none()
    primary_broker_code = get_broker_code(primary_broker) if primary_broker is not None else None
    primary_mode = str(getattr(primary_broker, "mode", "") or "").upper() if primary_broker is not None else ""
    latest_copy_order: Optional[LiveOrder] = None

    primary_completed_at = time.time()
    primary_status = str(primary_order_state.get('status') or '').upper()
    copy_entry = str(signal_snapshot.get('signal_type') or '').upper() in {'BUY', 'SELL'}
    if copy_entry and primary_broker_code == 'TRADELOCKER' and primary_status == 'PLACED' and primary_order_state.get('broker_order_id'):
        # Dispatch copies only after broker fill truth, never infer a fill from
        # an HTTP acknowledgement. A few bounded history reads; no catch-up queue.
        #
        # The primary's OrderRequestContext was reset when
        # _execute_signal_for_account returned. Without a context the adapter
        # treats this read as *background* and refuses it while the primary's
        # own order-priority flag is still set (15s after the POST), so every
        # ack_pending_fill primary used to fail verification here. The
        # verification is part of the same order-critical flow: give it its
        # own short, bounded context.
        from .broker_sync_service import reconcile_orders
        verify_started = time.time()
        verify_context = OrderRequestContext(
            verify_started + _primary_fill_verify_budget_seconds(), str(signal_id),
            str(primary_id), verify_started)
        verify_context.metrics['deployment_id'] = str(deployment_id)
        verify_context.metrics['purpose'] = 'primary_fill_verification'
        verify_token = order_request_context.set(verify_context)
        verify_attempts = 0
        try:
            adapter = get_broker_adapter(primary_broker, db)
            for verify_attempts in range(1, _PRIMARY_FILL_VERIFY_ATTEMPTS + 1):
                history = await adapter.get_order_history([primary_order_state['broker_order_id']])
                await reconcile_orders(db, canonical_probe_deployment, history, 'TRADELOCKER')
                await db.commit()
                await db.refresh(primary_order)
                primary_status = str(primary_order.status).upper()
                primary_order_state = dict(object.__getattribute__(primary_order, '__dict__'))
                if primary_status != 'PLACED' or verify_attempts == _PRIMARY_FILL_VERIFY_ATTEMPTS:
                    break
                # Fill can lag the ACK by a moment in broker history.
                if time.time() + _PRIMARY_FILL_VERIFY_INTERVAL_SECONDS >= verify_context.deadline:
                    break
                await asyncio.sleep(_PRIMARY_FILL_VERIFY_INTERVAL_SECONDS)
        except Exception as exc:
            await db.rollback()
            await _log(db, log_deployment, 'COPY_WAITING_FOR_PRIMARY_FILL',
                       'Primary broker fill remains unverified; copy intent persisted for bounded reconciliation',
                       'WARNING', {'signal_id': str(signal_id), 'error_type': type(exc).__name__,
                                   'reason': str(exc)[:300], 'verify_attempts': verify_attempts,
                                   'accounts': [str(x) for x in copy_ids]})
            return primary_order
        finally:
            order_request_context.reset(verify_token)
    # New exposure requires confirmed primary execution. Explicit EXIT signals
    # still close each target independently, including when the primary is flat.
    if copy_entry and (primary_order is None or primary_status not in {'FILLED', 'RECONCILED'}):
        await _log(db, log_deployment, 'COPY_WAITING_FOR_PRIMARY_FILL',
                   'Primary order not confirmed filled; only a matching broker fill can trigger a deferred copy',
                   'WARNING', {'signal_id': str(signal_id), 'primary_status': primary_status,
                               'reason': ('Primary order was not created' if primary_order is None else
                                          f'Primary broker status {primary_status or "UNKNOWN"} is not a confirmed fill'),
                               'accounts': [str(x) for x in copy_ids]})
        return primary_order
    # Copy timing starts when a primary order is *confirmed*, NOT from candle
    # close. Full-history QA may legitimately take over a minute to calculate.
    # The primary runner already enforces fresh, latest-candle eligibility.
    # The broker still gets a bounded request deadline to avoid unsafe queues.
    if copy_entry:
        await _log(db, log_deployment, 'COPY_DISPATCH_READY',
                   'Primary fill verified; dispatching eligible copy targets',
                   metadata={'signal_id': str(signal_id),
                             'broker_account_ids': [str(x) for x in copy_ids]})
    # Release the parent transaction before independent child sessions commit.
    await db.commit()
    semaphore = asyncio.Semaphore(max(1, int(settings.live_copy_max_concurrency)))

    async def dispatch(account_id):
        async with semaphore:
            return await _dispatch_copy_account(
                account_id=account_id, deployment_snapshot=deployment_snapshot,
                signal_snapshot=signal_snapshot, canonical_symbol=canonical_symbol,
                primary_signal_symbol=primary_signal_symbol, primary_mode=primary_mode,
                primary_broker_code=primary_broker_code, primary_completed_at=primary_completed_at)

    results = await asyncio.gather(*(dispatch(account_id) for account_id in copy_ids), return_exceptions=True)
    for account_id, result in zip(copy_ids, results):
        if isinstance(result, BaseException):
            await _log(db, log_deployment, 'COPY_ACCOUNT_ERROR', 'Copy task failed; inspect worker error', 'ERROR',
                       {'signal_id': str(signal_id), 'broker_account_id': str(account_id), 'error_type': type(result).__name__})
        elif result is not None:
            latest_copy_order = result

    # Copy attempts must never overwrite the primary signal result.
    signal.status = primary_signal_status
    signal.rejection_reason = primary_signal_rejection
    primary_order_status = primary_order_state.get("status")
    if primary_order is not None and primary_order_status in {"FILLED", "PLACED", "ACCEPTED", "RECONCILED", "PENDING_DEMO"}:
        signal.status = "EXECUTED"
        signal.rejection_reason = None

    return primary_order or latest_copy_order


_PRIMARY_FILL_VERIFY_ATTEMPTS = 3
_PRIMARY_FILL_VERIFY_INTERVAL_SECONDS = 1.5


def _primary_fill_verify_budget_seconds() -> float:
    """Bounded window for the immediate post-ACK primary fill check."""
    return float(max(5, min(60, int(getattr(settings, 'live_copy_primary_fill_verify_seconds', 20) or 20))))


def _copy_deadline(deployment_snapshot, signal_snapshot):
    from .runner_scheduler import parse_timeframe_to_seconds
    candle = signal_snapshot.get('candle_time')
    if not isinstance(candle, datetime):
        raise ValueError('Copy entry requires an original candle timestamp; historical replay prohibited')
    if candle.tzinfo is None:
        candle = candle.replace(tzinfo=timezone.utc)
    close = candle + timedelta(seconds=parse_timeframe_to_seconds(str(deployment_snapshot.get('timeframe') or 'M5')))
    return close.timestamp() + max(1, int(settings.live_copy_max_age_after_close_seconds))


def _copy_execution_deadline(primary_completed_at: float) -> float:
    """Allow a *fresh primary fill* to fan out even after a slow M5 calculation.

    This is deliberately bounded from the actual primary fill/ACK, rather than
    a stale candle time. Never use it to replay historical unexecuted signals.
    """
    return float(primary_completed_at) + max(
        10, int(getattr(settings, 'live_copy_max_age_after_primary_seconds', 180)))


async def dispatch_confirmed_copy_orders(deployment_id) -> dict[str, int]:
    """Recover only NEW copy intents after their broker-confirmed primary fill.

    Called by the existing reconcile worker after it updates primary broker
    truth. A durable idempotency reservation protects each target even if this
    worker and the initial runner attempt the same signal simultaneously.
    Unverified/closed/old primary entries are never copied.
    """
    counts = {'eligible': 0, 'submitted': 0, 'skipped': 0, 'errors': 0}
    plans = []
    async with async_session() as db:
        deployment = (await db.execute(select(StrategyDeployment).where(
            StrategyDeployment.id == deployment_id))).scalar_one_or_none()
        if not deployment or str(deployment.status).upper() != 'RUNNING' or not deployment.auto_trade_enabled:
            return counts
        if not (settings.live_copy_trading_enabled and deployment.copy_trading_enabled):
            return counts
        if str(deployment.account_policy_type or 'STANDARD').upper() != 'STANDARD':
            return counts
        # Global new-order kill switch (fail-safe): copies are new exposure, so none are
        # dispatched while it is ON or unreadable. Reservations stay untouched.
        if not (await check_new_order_gate(db)).allowed:
            return counts
        dep_snapshot = dict((await db.execute(select(StrategyDeployment.__table__).where(
            StrategyDeployment.id == deployment_id))).mappings().one())
        primary_id = deployment.broker_account_id
        candidates = (await db.execute(select(LiveOrder).where(
            LiveOrder.deployment_id == deployment_id,
            LiveOrder.broker_account_id == primary_id,
            LiveOrder.status.in_(('FILLED', 'RECONCILED')),
            LiveOrder.action == 'ENTRY',
            LiveOrder.signal_id.is_not(None),
        ).order_by(LiveOrder.created_at.desc()).limit(15))).scalars().all()
        primary_broker = (await db.execute(select(BrokerAccount).where(
            BrokerAccount.id == primary_id))).scalar_one_or_none()
        if primary_broker is None:
            return counts
        primary_code = get_broker_code(primary_broker)
        primary_mode = str(primary_broker.mode or '').upper()
        now = datetime.now(timezone.utc)
        max_followup = max(30, int(getattr(settings, 'live_copy_fill_followup_seconds', 600)))
        log_target = SimpleNamespace(id=deployment_id, user_id=deployment.user_id)
        dirty = False

        async def pending_targets(intent, sig_proxy) -> list:
            """Targets with no durable copy reservation (never submitted)."""
            from uuid import UUID
            pending = []
            for raw_id in list(intent.get('targets') or []):
                try:
                    target_id = UUID(str(raw_id))
                except (ValueError, TypeError):
                    continue
                target_dep = SimpleNamespace(**dep_snapshot)
                target_dep.broker_account_id = target_id
                prior = await _existing_order_for_client_id(
                    db, _client_order_id(target_dep, sig_proxy, 'ENTRY'))
                if prior is None or _safe_to_reclaim_copy_pre_submit(prior):
                    pending.append(target_id)
            return pending

        async def note_skip(primary, intent, signal_id, code, reason, targets) -> None:
            """Record WHY a confirmed primary was not copied, once per reason.

            Without this, a skipped deferred copy left no LiveOrder and no
            event, and the UI could only show NOT_RECORDED.
            """
            nonlocal dirty
            if intent.get('last_skip_code') == code:
                return
            if targets:  # Nothing to explain when every target already has an order.
                await _log(db, log_target, 'COPY_DEFERRED_SKIPPED', reason, 'WARNING', {
                    'signal_id': str(signal_id), 'primary_order_id': str(primary.id),
                    'skip_code': code, 'reason': reason,
                    'accounts': [str(x) for x in targets]})
            # Marker only; keep the order's own updated_at (broker truth time).
            await db.execute(update(LiveOrder).where(LiveOrder.id == primary.id).values(
                raw_response={**(primary.raw_response or {}), 'copy_dispatch_intent': {
                    **intent, 'last_skip_code': code,
                    'last_skip_at': datetime.now(timezone.utc).isoformat()}},
                updated_at=LiveOrder.updated_at).execution_options(synchronize_session=False))
            dirty = True

        for primary in candidates:
            raw = primary.raw_response if isinstance(primary.raw_response, dict) else {}
            intent = raw.get('copy_dispatch_intent')
            if not isinstance(intent, dict) or intent.get('version') != 2:
                continue  # No catch-up for orders created by older code.
            if intent.get('last_skip_code') == 'EXPIRED':
                continue  # Final, already recorded.
            age_anchor = primary.created_at
            if not isinstance(age_anchor, datetime):
                counts['skipped'] += 1
                continue
            if age_anchor.tzinfo is None:
                age_anchor = age_anchor.replace(tzinfo=timezone.utc)
            # Never renew eligibility on each reconciliation pass. A persisted
            # primary intent bounds both discovery and subsequent safe retries.
            max_age = min(max_followup, max(10, int(getattr(settings, 'live_copy_max_age_after_primary_seconds', 180))))
            if (now - age_anchor).total_seconds() > max_age:
                counts['skipped'] += 1
                expired_signal = (await db.execute(select(LiveSignal.__table__).where(
                    LiveSignal.id == primary.signal_id))).mappings().one_or_none()
                if expired_signal is not None:
                    await note_skip(primary, intent, primary.signal_id, 'EXPIRED',
                                    f'Copy window of {max_age}s after the primary order elapsed before a copy could be '
                                    'dispatched; no catch-up copy is opened',
                                    await pending_targets(intent, SimpleNamespace(**dict(expired_signal))))
                continue
            signal = (await db.execute(select(LiveSignal.__table__).where(
                LiveSignal.id == primary.signal_id))).mappings().one_or_none()
            if signal is None or str(signal.get('signal_type') or '').upper() not in {'BUY', 'SELL'}:
                continue
            # A later signal supersedes this one, even when its entry failed.
            subsequent = (await db.execute(select(LiveSignal.id).where(
                LiveSignal.deployment_id == deployment_id,
                LiveSignal.id != primary.signal_id,
                LiveSignal.candle_time > signal['candle_time'],
                LiveSignal.signal_type.in_(('BUY', 'SELL', 'EXIT')),
            ).limit(1))).scalar_one_or_none() if signal.get('candle_time') else None
            sig_proxy = SimpleNamespace(**{**dict(signal), 'status': 'RECEIVED', 'rejection_reason': None})
            if subsequent is not None:
                counts['skipped'] += 1
                await note_skip(primary, intent, primary.signal_id, 'SUPERSEDED',
                                'A newer signal superseded this one before the primary fill was confirmed; copy not opened',
                                await pending_targets(intent, sig_proxy))
                continue
            # Confirm the primary exposure is STILL open; a late fill of a
            # now-closed position must not open fresh risk on copy accounts.
            positions = (await db.execute(select(LivePosition).where(
                LivePosition.deployment_id == deployment_id,
                LivePosition.broker_account_id == primary_id,
                LivePosition.status == 'OPEN',
            ))).scalars().all()
            side = 'LONG' if str(signal['signal_type']).upper() == 'BUY' else 'SHORT'
            primary_symbol = _canonical_symbol_fallback(primary.symbol)
            if not any(str(pos.side).upper() == side and
                       _canonical_symbol_fallback(pos.symbol) == primary_symbol for pos in positions):
                counts['skipped'] += 1
                await note_skip(primary, intent, primary.signal_id, 'PRIMARY_POSITION_NOT_OPEN',
                                f'Primary fill confirmed but no open primary {side} {primary_symbol} position remains; '
                                'copy not opened to avoid fresh unhedged risk',
                                await pending_targets(intent, sig_proxy))
                continue
            counts['eligible'] += 1
            sig_snapshot = dict(signal)
            sig_snapshot['status'] = 'RECEIVED'
            sig_snapshot['rejection_reason'] = None
            sig_proxy = SimpleNamespace(**sig_snapshot)
            target_ids = list(intent.get('targets') or [])
            if not target_ids:
                continue
            canonical = await _canonical_copy_symbol(
                db, SimpleNamespace(**dep_snapshot), sig_proxy)
            # The initial runner can have submitted a target already. NEVER
            # retry that account if any durable client-order reservation exists.
            due = []
            for raw_id in target_ids:
                from uuid import UUID
                try:
                    target_id = UUID(str(raw_id))
                except (ValueError, TypeError):
                    counts['skipped'] += 1
                    continue
                target_dep = SimpleNamespace(**dep_snapshot)
                target_dep.broker_account_id = target_id
                client_key = _client_order_id(target_dep, sig_proxy, 'ENTRY')
                prior = await _existing_order_for_client_id(db, client_key)
                if prior is None or _safe_to_reclaim_copy_pre_submit(prior):
                    due.append(target_id)
            if not due:
                continue
            await _log(db, log_target, 'COPY_DISPATCH_READY',
                       'Primary fill verified by reconciliation; dispatching deferred copy targets',
                       metadata={'signal_id': str(primary.signal_id), 'source': 'DEFERRED_RECONCILE',
                                 'primary_order_id': str(primary.id),
                                 'broker_account_ids': [str(x) for x in due]})
            dirty = True
            # Close the DB session before any external copy order requests.
            # A network stall must not occupy a primary database connection.
            plans.append((tuple(due), dict(dep_snapshot), dict(sig_snapshot),
                          canonical, str(signal.get('symbol') or ''),
                          primary_mode, primary_code, age_anchor.timestamp()))
        if dirty:
            await db.commit()

    # Each copy uses its own connection and durable, account-scoped order key.
    for due, dep_snapshot, sig_snapshot, canonical, symbol, primary_mode, primary_code, started in plans:
        sem = asyncio.Semaphore(max(1, int(settings.live_copy_max_concurrency)))
        async def submit_one(target_id):
            async with sem:
                return await _dispatch_copy_account(
                    account_id=target_id, deployment_snapshot=dep_snapshot,
                    signal_snapshot=sig_snapshot, canonical_symbol=canonical,
                    primary_signal_symbol=symbol,
                    primary_mode=primary_mode, primary_broker_code=primary_code,
                    primary_completed_at=started)
        results = await asyncio.gather(*(submit_one(x) for x in due), return_exceptions=True)
        for target_id, result in zip(due, results):
            if isinstance(result, BaseException):
                counts['errors'] += 1
                _trace_logger.warning('COPY_DEFERRED_EXCEPTION deployment=%s target=%s type=%s',
                                      deployment_id, target_id, type(result).__name__)
            elif result is not None and str(getattr(result, 'status', '')).upper() in {
                'FILLED', 'RECONCILED', 'PLACED', 'SUBMITTED', 'PENDING', 'ACCEPTED', 'PENDING_DEMO'
            }:
                counts['submitted'] += 1
            elif result is not None and str(getattr(result, 'status', '')).upper() == 'ERROR':
                counts['errors'] += 1
            else:
                counts['skipped'] += 1
    return counts


async def _dispatch_copy_account(*, account_id, deployment_snapshot, signal_snapshot, canonical_symbol,
                                 primary_signal_symbol, primary_mode, primary_broker_code, primary_completed_at,
                                 deadline=None, audit_out=None, session_factory=None, executor=None):
    """One task, one session, one account. Never share mutable ORM state.

    Shared by Standard copies and funded followers (funded_copy_service.run_dispatch), which pass the
    signal's own deadline and read the result from audit_out to update their durable dispatch row.
    """
    target = SimpleNamespace(**deployment_snapshot)
    target.broker_account_id = account_id
    target._copy_execution_target = True
    target._copy_source_broker_code = primary_broker_code
    copy_signal = SimpleNamespace(**signal_snapshot)
    audit = {'signal_id': str(copy_signal.id), 'broker_account_id': str(account_id),
             'candle_time': str(signal_snapshot.get('candle_time')), 'enabled': True,
             'dispatch_started_at': datetime.now(timezone.utc).isoformat()}
    if audit_out is not None:
        audit_out.update(audit)
        audit = audit_out
    context = None
    token = None
    async with (session_factory or async_session)() as copy_db:
        try:
            # Entry expiry must not disable risk-reducing EXIT operations.
            if deadline is None:
                deadline = (_copy_execution_deadline(primary_completed_at)
                            if copy_signal.signal_type in {'BUY', 'SELL'} else float('inf'))
            context = OrderRequestContext(deadline, str(copy_signal.id), str(account_id), primary_completed_at)
            context.metrics['deployment_id'] = str(target.id)
            token = order_request_context.set(context)
            context.check()
            # Advisory lock does not lock the broker row: cTrader's separate
            # snapshot worker must remain free to persist fresh equity while we
            # await its response. No waiting behind another signal on this account.
            lock_id = int.from_bytes(hashlib.sha256(f'copy:{account_id}'.encode()).digest()[:8], 'big', signed=True)
            locked = (await copy_db.execute(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': lock_id})).scalar()
            if not locked:
                raise ValueError('Another copy signal is validating this destination account')
            broker = (await copy_db.execute(select(BrokerAccount).where(
                BrokerAccount.id == account_id, BrokerAccount.user_id == target.user_id
            ))).scalar_one_or_none()
            if broker is None or str(broker.status).upper() != 'CONNECTED':
                raise ValueError('Copy target unavailable or disconnected')
            audit['broker_type'] = get_broker_code(broker)
            if primary_mode and str(broker.mode).upper() != primary_mode:
                raise ValueError('Copy target DEMO/LIVE environment differs from primary')
            if copy_signal.signal_type in {'BUY', 'SELL'}:
                # Isolate distinct markets on a shared broker account while
                # keeping same-deployment/same-instrument duplicate protection.
                # X479 may be NAS100's primary AND GOLD's copy: an unrelated
                # NAS100 pending order must not block a GOLD copy entry.
                unresolved = (await copy_db.execute(select(
                    LiveOrder.deployment_id, LiveOrder.symbol,
                ).where(
                    LiveOrder.broker_account_id == account_id,
                    LiveOrder.action == 'ENTRY',
                    LiveOrder.status.in_(('PENDING', 'SUBMITTED', 'PLACED', 'ACCEPTED', 'PENDING_DEMO')),
                ))).all()
                if _copy_pending_entry_conflicts(
                    unresolved, target.id, canonical_symbol or primary_signal_symbol
                ):
                    raise ValueError('Destination account has an unresolved entry for this deployment/instrument; reconcile before another signal')
            if canonical_symbol:
                target.instrument = target.broker_symbol = copy_signal.symbol = canonical_symbol
                target.instrument_key = None
                copy_signal.raw_payload = {**(getattr(copy_signal, 'raw_payload', None) or {}),
                                           'copy_canonical_symbol': canonical_symbol,
                                           'copy_primary_symbol': primary_signal_symbol}
            if audit['broker_type'] == 'TRADELOCKER':
                inst = await get_broker_adapter(broker, copy_db)._instrument(canonical_symbol or primary_signal_symbol)
                target.broker_symbol = str(inst.get('name') or inst.get('symbol') or '')
                if not target.broker_symbol:
                    raise ValueError('TradeLocker copy instrument has no broker symbol')
            context.check()
            order = await (executor or _execute_signal_for_account)(copy_db, target, copy_signal)
            audit.update(context.metrics)
            audit.update(order_id=str(order.id) if order else None,
                         broker_order_id=order.broker_order_id if order else None,
                         order_status=order.status if order else 'SKIPPED',
                         copy_signal_status=copy_signal.status,
                         copy_rejection_reason=copy_signal.rejection_reason,
                         completed_at=datetime.now(timezone.utc).isoformat())
            await _log(copy_db, target, 'COPY_ACCOUNT_RESULT', 'Copy execution result', metadata=audit)
            await copy_db.commit()
            return order
        except Exception as exc:
            await copy_db.rollback()
            if context:
                audit.update(context.metrics)
            broker_submission_possible = bool(audit.get('submitted_at'))
            # A durable reservation is committed before the external order POST.
            # If rate limiting / account validation failed *before* the adapter
            # called mark_order_submission(), it would otherwise remain PENDING
            # forever and block every subsequent signal on that copy account.
            # Only a provably pre-submit, account-scoped reservation may become
            # safely reclaimable; after a possible POST, broker reconciliation
            # is mandatory and automatic resubmission remains forbidden.
            if not broker_submission_possible and copy_signal.signal_type in {'BUY', 'SELL'}:
                try:
                    if audit.get('broker_type') in {'CTRADER', 'CTRADER_API'}:
                        key = _ctrader_client_order_id(target, copy_signal, 'ENTRY')
                    else:
                        key = _client_order_id(target, copy_signal, 'ENTRY')
                    reserved = (await copy_db.execute(select(LiveOrder).where(
                        LiveOrder.client_order_id == key,
                        LiveOrder.broker_account_id == account_id,
                        LiveOrder.status == 'PENDING',
                        LiveOrder.broker_order_id.is_(None),
                    ).with_for_update())).scalar_one_or_none()
                    if reserved is not None and (reserved.raw_response or {}).get('requires_reconciliation'):
                        reserved.status = 'SKIPPED'
                        reserved.error_message = f'Pre-submit failure: {type(exc).__name__}'
                        reserved.raw_response = {
                            **(reserved.raw_response or {}),
                            'safe_pre_submit_retry': True,
                            'pre_submit_error_type': type(exc).__name__,
                        }
                        audit['safe_pre_submit_retry'] = True
                except Exception as cleanup_exc:
                    # Unknown persisted state: keep fail-closed; no blind retry.
                    await copy_db.rollback()
                    audit['pre_submit_cleanup_error'] = type(cleanup_exc).__name__
            audit.update(order_status='PENDING' if broker_submission_possible else 'SKIPPED',
                         error_type=type(exc).__name__, reason=str(exc)[:300])
            await _log(copy_db, target, 'COPY_ACCOUNT_ERROR', 'Copy execution failed safely', 'ERROR', audit)
            await copy_db.commit()
            return None
        finally:
            if token is not None:
                order_request_context.reset(token)

