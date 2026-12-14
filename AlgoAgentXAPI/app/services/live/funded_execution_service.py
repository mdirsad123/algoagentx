"""Signal-time funded risk validation and order integration (Phase 1D).

Used only by the FUNDED branch of execution_engine, inside the existing account_execution_lock
(which _execute_with_account_lock already holds: this module never takes it again).

    1. lock_held()               the account lock is held by this execution (else no new risk)
    2. fast_precheck()           Redis snapshot: cheap early refusal only, never an authorization
    3. budget()                  PostgreSQL, row-locked: freshness/completeness + available risk;
                                 per-trade cap = min(guard's fixed base risk, available * (1 - buffer))
    4. reserve()                 durable reservation (reserve_risk, not the locked variant), keyed by
                                 the order's stable client order id; caller COMMITS before any broker I/O
    5. record_outcome()          map the LiveOrder outcome onto the reservation lifecycle
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ...core.config import settings
from ...core.redis_manager import redis_manager
from .funded_exposure_math import dec

logger = logging.getLogger(__name__)
ACK_STATUSES = {"PLACED", "SUBMITTED", "ACCEPTED", "PENDING_DEMO"}


@dataclass
class FundedBudget:
    allowed: bool
    reason: str | None
    available_risk: Decimal | None = None
    risk_cap: Decimal | None = None          # max risk for THIS order
    summary: dict | None = None


def lock_held(context) -> bool:
    return bool(context is not None and context.metrics.get("account_lock_held") is True)


async def fast_precheck(broker_account_id: Any) -> str | None:
    """Return a refusal reason from the cached snapshot, or None (unknown/healthy -> go to PostgreSQL)."""
    if not redis_manager.is_available or redis_manager.client is None:
        return None
    try:
        from .funded_account_state_events import read_snapshot
        snap = await read_snapshot(redis_manager.client, broker_account_id)
    except Exception:
        return None
    if not snap:
        return None
    if str(snap.get("status") or "") not in {"", "ACTIVE", "TARGET_PENDING_QUALIFICATION"}:
        return f"Funded account is {snap.get('status')}"
    return None


def _buffer(deployment) -> Decimal | None:
    """Same semantics as apply_effective_risk_guard: a fraction, 0 <= buffer < 1. Invalid -> None."""
    raw = getattr(deployment, "funded_safety_buffer_pct", None)
    if raw is None:
        return Decimal("0")
    value = dec(raw)
    return value if value is not None and Decimal("0") <= value < Decimal("1") else None


async def budget(db, deployment, *, guard_risk: Any) -> FundedBudget:
    from .funded_reservation_service import FundedReservationError, account_risk_summary

    try:
        summary = await account_risk_summary(db, deployment.broker_account_id)
    except FundedReservationError as exc:
        return FundedBudget(False, f"Funded account state unavailable: {exc}")
    if summary["blocking_reasons"]:
        return FundedBudget(False, "; ".join(summary["blocking_reasons"]), summary.get("available_risk"), None, summary)
    available = summary["available_risk"]
    if available is None or available <= 0:
        return FundedBudget(False, f"No funded risk budget available ({available})", available, None, summary)
    buffer = _buffer(deployment)
    if buffer is None:
        return FundedBudget(False, "Funded safety buffer is invalid (must be a fraction 0 <= buffer < 1)", available, None, summary)
    buffered = available * (Decimal("1") - buffer)
    base = dec(guard_risk)
    cap = buffered if base is None or base <= 0 else min(base, buffered)
    if cap <= 0:
        return FundedBudget(False, "Funded risk budget is fully consumed by the safety buffer", available, cap, summary)
    return FundedBudget(True, None, available, cap, summary)


async def reserve(db, deployment, signal, *, client_order_id: str, symbol: str, side: str, qty: Any,
                  quantity_unit: str, entry_price: Any, stop_loss: Any, max_risk: Any):
    from .funded_reservation_service import reserve_risk
    from .funded_account_state_service import _lock_state

    state = await _lock_state(db, deployment.broker_account_id)
    return await reserve_risk(
        db, broker_account_id=deployment.broker_account_id, deployment_id=deployment.id,
        order_intent_key=f"ENTRY:{client_order_id}", idempotency_key=client_order_id, symbol=symbol, side=side,
        quantity=qty, quantity_unit=quantity_unit, entry_price=entry_price, stop_loss=stop_loss,
        currency=getattr(state, "account_currency", None), signal_id=getattr(signal, "id", None), max_risk=max_risk)


async def record_outcome(db, reservation_id: Any, order, client_order_id: str) -> str:
    """Apply the submission outcome. Never releases risk for an order that may have reached the broker."""
    from .funded_broker_exposure import live_order_events
    from .funded_reservation_service import (apply_broker_event, confirm_submission, mark_submission_unknown,
                                             release_unsubmitted, _locked_reservation, _now)

    sent_this_order = order is not None and getattr(order, "client_order_id", None) == client_order_id
    status = str(getattr(order, "status", "") or "").upper()
    if not sent_this_order:
        # Pre-submit refusal (_create_error_order: broker disconnected, SL/TP invalid): never sent.
        await release_unsubmitted(db, reservation_id, reason=f"Not submitted: {getattr(order, 'error_message', None) or 'no order'}")
        return "RELEASED"
    if status == "SKIPPED" and not getattr(order, "broker_order_id", None):
        await release_unsubmitted(db, reservation_id, reason=getattr(order, "error_message", None) or "Skipped before submission")
        return "RELEASED"
    if status == "FILLED" or status in ACK_STATUSES:
        await confirm_submission(db, reservation_id, broker_order_id=getattr(order, "broker_order_id", None),
                                 acknowledged=bool(getattr(order, "broker_order_id", None)))
        if status == "FILLED":
            _, reservation = await _locked_reservation(db, reservation_id)
            for event in live_order_events(reservation, order, _now()):
                if event["event_type"] == "ORDER_FILLED":
                    await apply_broker_event(db, broker_account_id=reservation.broker_account_id, event=event)
            return "FILLED"
        return "SUBMITTED"
    # PENDING / UNCERTAIN / ERROR / anything else: the broker may have it. Keep it fully reserved.
    await mark_submission_unknown(db, reservation_id, reason=f"Submission outcome {status or 'unknown'}: "
                                  f"{(getattr(order, 'error_message', None) or '')[:300]}")
    return "UNKNOWN"


async def record_outcome_safely(db, reservation_id: Any, order, client_order_id: str) -> str:
    try:
        async with db.begin_nested():
            return await record_outcome(db, reservation_id, order, client_order_id)
    except Exception as exc:
        # The reservation stays RESERVED/SUBMITTED: its risk remains held until reconciliation.
        logger.error("FUNDED_RESERVATION_OUTCOME_FAILED reservation=%s error_type=%s", reservation_id, type(exc).__name__)
        return "OUTCOME_NOT_RECORDED"


async def record_failed_submission(db, reservation_id: Any, reason: str, *, sent: bool) -> None:
    """The submission raised. Never sent: free the risk. Possibly sent: keep it held. Never raises.

    A database error leaves the session unusable until it is rolled back, and the caller rolls back when the
    exception reaches it, so the outcome is committed here."""
    try:
        if not db.is_active:
            await db.rollback()
        if sent:
            await mark_unknown_safely(db, reservation_id, reason)
        else:
            from .funded_reservation_service import release_unsubmitted
            await release_unsubmitted(db, reservation_id, reason=f"Not submitted: {reason}")
        await db.commit()
    except Exception as exc:
        logger.error("FUNDED_FAILED_SUBMISSION_NOT_RECORDED reservation=%s error_type=%s", reservation_id, type(exc).__name__)


async def mark_unknown_safely(db, reservation_id: Any, reason: str) -> None:
    """Submission raised: the order may have reached the broker, so the risk stays held."""
    from .funded_reservation_service import mark_submission_unknown
    try:
        async with db.begin_nested():
            await mark_submission_unknown(db, reservation_id, reason=reason)
    except Exception as exc:
        logger.error("FUNDED_RESERVATION_UNKNOWN_NOT_RECORDED reservation=%s error_type=%s", reservation_id, type(exc).__name__)


# --------------------------------------------------------------------------- per-account contract check


def _single_range(value: Any, field: str) -> Decimal | None:
    """TradeLocker tickSize/tickCost are arrays of {leftRangeLimit, <field>}; several ranges => ambiguous."""
    if isinstance(value, list):
        if len(value) != 1 or not isinstance(value[0], dict):
            return None
        return dec(value[0].get(field))
    return dec(value)


def check_tradelocker_contract(details: dict | None, spec: dict | None, *, account_currency: str,
                               qty: Any = None) -> str | None:
    """Compare the platform instrument master with THIS TradeLocker account's instrument details.

    The tick value is never taken from TradeLocker's tickCost (its unit is not documented): for an
    instrument quoted in the account currency the money value of one tick per lot is exactly
    tickSize x lotSize, computed independently and required to equal the master's tick_value_per_lot.
    Anything ambiguous (several tick ranges, cross-currency quote, missing field) fails closed.
    """
    if not isinstance(details, dict):
        return "TradeLocker instrument details unavailable"
    if not spec:
        return "Instrument master specification unavailable"
    name = details.get("name") or spec.get("symbol")
    if str(spec.get("quantity_mode") or "").upper() != "LOTS":
        return f"{name}: master quantity mode {spec.get('quantity_mode')} is not LOTS (TradeLocker trades lots)"
    tick, lot = _single_range(details.get("tickSize"), "tickSize"), dec(details.get("lotSize"))
    quoting, acct = str(details.get("quotingCurrency") or "").upper(), str(account_currency or "").upper()
    if tick is None or tick <= 0 or lot is None or lot <= 0 or not quoting:
        return f"{name}: TradeLocker tickSize/lotSize/quotingCurrency missing or ambiguous"
    if dec(spec.get("tick_size")) != tick:
        return f"{name}: tick size {spec.get('tick_size')} does not match TradeLocker {tick}"
    if spec.get("contract_size") is not None and dec(spec.get("contract_size")) != lot:
        return f"{name}: contract size {spec.get('contract_size')} does not match TradeLocker lotSize {lot}"
    if spec.get("quote_currency") and str(spec.get("quote_currency")).upper() != quoting:
        return f"{name}: quote currency {spec.get('quote_currency')} does not match TradeLocker {quoting}"
    if quoting != acct or str(spec.get("account_currency") or "").upper() != acct:
        return f"{name}: quoted in {quoting}, account in {acct}: cross-currency tick value is not verified"
    expected = tick * lot
    if dec(spec.get("tick_value_per_lot")) != expected:
        return (f"{name}: tick value per lot {spec.get('tick_value_per_lot')} does not match "
                f"tickSize x lotSize = {expected.normalize()} {acct}")
    if qty is not None:
        q, lo, hi, step = dec(qty), dec(details.get("minLot")), dec(details.get("maxLot")), dec(details.get("lotStep"))
        if q is None or lo is None or hi is None or step is None or step <= 0:
            return f"{name}: TradeLocker minLot/maxLot/lotStep unavailable"
        if q < lo or q > hi:
            return f"{name}: quantity {q} outside TradeLocker limits [{lo}, {hi}]"
        if (q / step) != (q / step).to_integral_value():
            return f"{name}: quantity {q} is not a multiple of TradeLocker lotStep {step}"
    return None


async def verify_contract_specs(db, deployment, *, symbol: str, qty: Any) -> str | None:
    """TradeLocker only: the new order's symbol and every symbol carrying counted exposure must match
    this account's broker specification. Returns a refusal reason, or None."""
    from sqlalchemy import select

    from ...db.models import BrokerAccount, FundedAccountExposure, FundedBrokerAccountState
    from ..brokers.factory import get_broker_adapter, get_broker_code
    from .funded_exposure_math import load_instrument_spec

    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None or get_broker_code(broker) != "TRADELOCKER":
        return None
    currency = (await db.execute(select(FundedBrokerAccountState.account_currency).where(
        FundedBrokerAccountState.broker_account_id == deployment.broker_account_id))).scalar_one_or_none()
    exposure_symbols = set((await db.execute(select(FundedAccountExposure.symbol).where(
        FundedAccountExposure.broker_account_id == deployment.broker_account_id, FundedAccountExposure.status == "OPEN",
        FundedAccountExposure.risk_status == "KNOWN"))).scalars())
    adapter = get_broker_adapter(broker, db)
    # The order is sent with the deployment's broker symbol (e.g. NAS100.X); resolve THAT instrument's
    # details. Exposure rows already carry broker names. The master spec is looked up by `sym`.
    order_broker_symbol = str(getattr(deployment, "broker_symbol", None) or "").strip() or symbol
    for sym, sym_qty in [(symbol, qty)] + [(s, None) for s in sorted(exposure_symbols - {symbol, order_broker_symbol})]:
        try:
            details = await adapter.get_instrument_details(order_broker_symbol if sym == symbol else sym)
        except Exception as exc:
            return f"{sym}: TradeLocker instrument details unavailable ({type(exc).__name__})"
        reason = check_tradelocker_contract(details, await load_instrument_spec(db, sym),
                                            account_currency=currency, qty=sym_qty)
        if reason:
            return f"Contract specification check failed: {reason}"
    return None
