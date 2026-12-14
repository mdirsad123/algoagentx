"""Atomic funded-account risk reservations and account-wide exposure (Phase 1C).

Serialization: every operation first locks the account's funded_broker_account_states row
(SELECT ... FOR UPDATE, the same lock used by Phase 1B). All deployments that share the broker
account therefore draw on ONE budget and their reservations are strictly serialized; PostgreSQL
is the only source of truth (no Redis counters). Callers that are not already inside the existing
account_execution_lock() may use reserve_risk_locked(), which takes that lock around reserve_risk().
Nothing here commits: the caller's commit makes the ledger rows, the account totals, the history
rows and the Phase 1B outbox event durable together.

Budget (account currency):
    capacity  = min(equity - daily_floor, equity - max_loss_floor)  # equity already has floating P&L
    (daily_floor for new risk = stricter of observed rule-day floor and broker day-P&L floor)
    committed = sum(active reservations' unfilled share of approved risk)
              + sum(counted_risk of open, known broker exposure)     # remaining downside only
    available = capacity - committed
New risk is refused (fail closed) unless the account is ACTIVE, its verified broker snapshot is
fresh, its daily baseline is for the current funded day, its exposure snapshot is fresh and
complete, and no open position/order has unknown downside.

Order placement uses this via funded_execution_service (Phase 1D). Not here: copy trading, target liquidation, dynamic risk.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from ...core.config import settings
from ...db.models import (
    FundedAccountExposure,
    FundedBrokerAccountState,
    FundedReservationEvent,
    FundedRiskReservation,
    FundedCopyFollower,
    StrategyDeployment,
)
from ...db.models.funded_risk import ACTIVE_RESERVATION_STATUSES
from ...db.models.funded_live import ENTRY_ALLOWED_STATUSES
from .funded_account_state_service import _emit, _lock_state, _money, _utc, daily_floor_of, daily_mode_of, rule_date_for
from .funded_exposure_math import RiskValue, dec, entry_risk, load_instrument_spec, position_downside, side_of

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
Q8 = Decimal("0.00000001")


class FundedReservationError(ValueError):
    """Invalid request (unknown account/deployment/reservation, idempotency conflict, bad transition)."""


@dataclass(frozen=True)
class ReservationResult:
    outcome: str                         # RESERVED | DUPLICATE | REJECTED
    reservation: FundedRiskReservation
    available_risk: Decimal | None
    reason: str | None = None


@dataclass(frozen=True)
class BrokerEventResult:
    outcome: str                         # APPLIED | DUPLICATE | IGNORED
    reservation_status: str | None = None
    reason: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _q(value: Decimal) -> Decimal:
    return value.quantize(Q8)


def _uuid(value: Any) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _set(obj, attr: str, value) -> bool:
    if getattr(obj, attr) != value:
        setattr(obj, attr, value)
        return True
    return False


async def _require_state(db: AsyncSession, broker_account_id: Any) -> FundedBrokerAccountState:
    state = await _lock_state(db, _uuid(broker_account_id))
    if state is None:
        raise FundedReservationError("Broker account has no funded account state")
    return state


async def _history(db: AsyncSession, state, *, event_type: str, reservation=None, exposure=None,
                   from_status=None, to_status=None, payload: dict | None = None, event_key: str | None = None,
                   broker_event_at=None, outcome: str = "APPLIED") -> None:
    db.add(FundedReservationEvent(
        id=uuid.uuid4(), account_state_id=state.id, reservation_id=getattr(reservation, "id", None),
        exposure_id=getattr(exposure, "id", None), event_key=event_key or f"internal:{uuid.uuid4()}",
        event_type=event_type, from_status=from_status, to_status=to_status, outcome=outcome,
        broker_event_at=broker_event_at, payload=_jsonable(payload or {})))


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, uuid.UUID)):
        return str(value)
    return value


# --------------------------------------------------------------------------- totals


def _held_risk_expr():
    r = FundedRiskReservation
    return func.coalesce(func.sum(case(
        (r.status.in_(ACTIVE_RESERVATION_STATUSES),
         r.approved_risk * (r.requested_qty - r.filled_qty) / r.requested_qty),
        else_=0)), 0)


async def _recompute_totals(db: AsyncSession, state) -> bool:
    """Recompute the account's committed totals from the ledger rows (this account only)."""
    reserved = (await db.execute(select(_held_risk_expr()).where(
        FundedRiskReservation.account_state_id == state.id))).scalar_one()
    e = FundedAccountExposure
    known, unknown_count = (await db.execute(select(
        func.coalesce(func.sum(case((e.risk_status == "KNOWN", e.counted_risk), else_=0)), 0),
        func.coalesce(func.sum(case((e.risk_status == "UNKNOWN", 1), else_=0)), 0),
    ).where(e.account_state_id == state.id, e.status == "OPEN"))).one()
    changed = _set(state, "reserved_risk", _q(Decimal(str(reserved))))
    changed |= _set(state, "open_exposure_risk", _q(Decimal(str(known))))
    changed |= _set(state, "unknown_exposure_count", int(unknown_count))
    return changed


def _capacity(state, broker_baseline: dict | None = None) -> Decimal | None:
    """Loss budget for NEW risk. The daily floor is the stricter of the observed rule-day floor and the
    floor implied by the broker's verified day P&L (funded_daily_capacity); never looser."""
    equity = dec(state.last_verified_equity)
    daily_floor, max_floor = daily_floor_of(state), dec(state.max_loss_floor)
    if equity is None or daily_floor is None or max_floor is None:
        return None
    if broker_baseline:
        from .funded_daily_capacity import entry_daily_floor
        rules = state.phase_rules_snapshot or {}
        daily_floor, _source = entry_daily_floor(
            mode=daily_mode_of(state), initial_balance=state.initial_account_size,
            drawdown_pct=rules.get("daily_drawdown_pct"), observed_floor=daily_floor, broker_baseline=broker_baseline)
    return min(equity - daily_floor, equity - max_floor)


async def _broker_day_baseline(db: AsyncSession, state, now: datetime) -> dict | None:
    """Broker-verified day start for the current rule day (read-only), or None."""
    from ...db.models import BrokerAccount
    from .funded_daily_capacity import broker_day_baseline
    meta = (await db.execute(select(BrokerAccount.metadata_json).where(
        BrokerAccount.id == state.broker_account_id))).scalar_one_or_none()
    try:
        return broker_day_baseline(meta, tz_name=state.rule_timezone, reset_text=state.daily_reset_time, now=now)
    except ValueError:
        return None


def blocking_reasons(state, now: datetime) -> list[str]:
    """Conditions under which no NEW funded risk may be authorized."""
    stale = int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300)
    reasons: list[str] = []
    if state.status not in ENTRY_ALLOWED_STATUSES:
        reasons.append(f"Funded account is {state.status}")
    sync_pending = (state.qualification_json or {}).get("broker_sync_pending")
    if sync_pending:
        reasons.append(f"Broker history reconciliation is pending: {sync_pending}")
    if state.broker_snapshot_at is None or (now - state.broker_snapshot_at).total_seconds() > stale:
        reasons.append("Verified broker balance/equity snapshot is missing or stale")
    elif state.daily_rule_date != rule_date_for(now, state.rule_timezone, state.daily_reset_time):
        reasons.append("Daily baseline is not for the current funded trading day")
    if state.exposure_synced_at is None or (now - state.exposure_synced_at).total_seconds() > stale:
        reasons.append("Broker position/order snapshot is missing or stale")
    elif not state.exposure_complete:
        reasons.append(f"Broker position/order snapshot incomplete: {state.exposure_incomplete_reason or 'unknown'}")
    if int(state.unknown_exposure_count or 0) > 0:
        reasons.append(f"{state.unknown_exposure_count} open position(s)/order(s) have unknown downside risk")
    if _capacity(state) is None:
        reasons.append("Drawdown floors are not initialized")
    return reasons


async def account_risk_summary(db: AsyncSession, broker_account_id: Any, *, now: datetime | None = None) -> dict:
    """Locked, recomputed view of the shared budget (for diagnostics and Phase 1D)."""
    now = now or _now()
    state = await _require_state(db, broker_account_id)
    if await _recompute_totals(db, state):  # drift corrected: every committed version gets its outbox event
        await _emit(db, state, "RISK_TOTALS_RECOMPUTED", {"source": "account_risk_summary"})
    capacity = _capacity(state, await _broker_day_baseline(db, state, now))
    committed = dec(state.reserved_risk) + dec(state.open_exposure_risk)
    return {"capacity": capacity, "reserved_risk": dec(state.reserved_risk),
            "open_exposure_risk": dec(state.open_exposure_risk), "unknown_exposure_count": state.unknown_exposure_count,
            "available_risk": None if capacity is None else capacity - committed,
            "blocking_reasons": blocking_reasons(state, now)}


# --------------------------------------------------------------------------- reserve


async def reserve_risk(
    db: AsyncSession, *, broker_account_id: Any, deployment_id: Any, order_intent_key: str, idempotency_key: str,
    symbol: str, side: str, quantity: Any, quantity_unit: str, entry_price: Any, stop_loss: Any, currency: str,
    signal_id: Any = None, requested_risk: Any = None, instrument_spec: dict | None = None,
    max_risk: Any = None, now: datetime | None = None,
) -> ReservationResult:
    """max_risk: optional caller limit (e.g. the safety-buffered per-trade budget); exceeding it refuses."""
    now = now or _now()
    if not idempotency_key or not order_intent_key:
        raise FundedReservationError("idempotency_key and order_intent_key are required")
    state = await _require_state(db, broker_account_id)  # serialization point for the account

    existing = (await db.execute(select(FundedRiskReservation).where(
        FundedRiskReservation.idempotency_key == idempotency_key))).scalar_one_or_none()
    # Released before it was ever sent (throttled, expired wait): a retry of the same signal inside its
    # deadline takes the risk again on this row. Anything that may have been sent stays a DUPLICATE.
    rearm = (existing if existing is not None and existing.status == "RELEASED" and existing.submitted_at is None
             and existing.unknown_at is None and not existing.broker_order_id and dec(existing.filled_qty or 0) == 0
             and existing.account_state_id == state.id and str(existing.deployment_id) == str(deployment_id)
             and existing.order_intent_key == order_intent_key else None)
    if existing is not None and rearm is None:
        same = (existing.broker_account_id == state.broker_account_id and str(existing.deployment_id) == str(deployment_id)
                and existing.order_intent_key == order_intent_key and existing.symbol == symbol
                and existing.side == side_of(side) and dec(existing.requested_qty) == dec(quantity))
        if not same:
            raise FundedReservationError("Idempotency key already used for a different order intent")
        await _recompute_totals(db, state)
        cap = _capacity(state)
        avail = None if cap is None else cap - dec(state.reserved_risk) - dec(state.open_exposure_risk)
        return ReservationResult("DUPLICATE", existing, avail, existing.status_reason)

    deployment = (await db.execute(select(StrategyDeployment.broker_account_id, StrategyDeployment.user_id,
                                          StrategyDeployment.account_policy_type, StrategyDeployment.funded_profile_id,
                                          StrategyDeployment.funded_phase_number)
                                   .where(StrategyDeployment.id == _uuid(deployment_id)))).one_or_none()
    if deployment is None or deployment.user_id != state.user_id or str(deployment.account_policy_type or "").upper() != "FUNDED":
        raise FundedReservationError("Deployment is not a FUNDED deployment on this broker account")
    assignment = deployment
    if deployment.broker_account_id != state.broker_account_id:
        # A follower account of this primary deployment: its own configuration must authorize the account.
        assignment = (await db.execute(select(FundedCopyFollower.funded_profile_id, FundedCopyFollower.funded_phase_number).where(
            FundedCopyFollower.source_deployment_id == _uuid(deployment_id), FundedCopyFollower.enabled.is_(True),
            FundedCopyFollower.broker_account_id == state.broker_account_id))).one_or_none()
        if assignment is None:
            raise FundedReservationError("Deployment is not a FUNDED deployment on this broker account")
    # The executing deployment or follower must carry the SAME profile/phase the account state is frozen
    # to; a mismatched one can never draw on this account's budget.
    if str(assignment.funded_profile_id) != str(state.profile_id) or int(assignment.funded_phase_number or 1) != int(state.phase_number):
        raise FundedReservationError("Deployment funded profile/phase does not match the account's assigned profile/phase")

    s = side_of(side)
    spec = instrument_spec if instrument_spec is not None else await load_instrument_spec(db, symbol)
    risk: RiskValue = entry_risk(spec, side=side, qty=quantity, quantity_unit=quantity_unit, entry=entry_price,
                                 stop=stop_loss, account_currency=state.account_currency)
    await _recompute_totals(db, state)
    reasons = blocking_reasons(state, now)
    if str(currency or "").upper() != str(state.account_currency or "").upper():
        reasons.append(f"Risk currency {currency} does not match account currency {state.account_currency}")
    requested = dec(requested_risk) if requested_risk is not None else risk.amount
    if not risk.known:
        reasons.append(f"Order risk cannot be valued: {risk.reason}")
    elif requested is None or requested < risk.amount:
        reasons.append(f"Requested risk {requested} is below the order's computed risk {_q(risk.amount)}")
    capacity = _capacity(state, await _broker_day_baseline(db, state, now))
    available = None if capacity is None else capacity - dec(state.reserved_risk) - dec(state.open_exposure_risk)
    if not reasons and requested > available:
        reasons.append(f"Insufficient funded risk budget: requested {_q(requested)}, available {_q(available)}")
    limit = dec(max_risk) if max_risk is not None else None
    if not reasons and max_risk is not None and (limit is None or requested > limit):
        reasons.append(f"Requested risk {_q(requested)} exceeds the safety-buffered limit {max_risk}")

    ok = not reasons
    reservation = FundedRiskReservation(
        id=uuid.uuid4(), account_state_id=state.id, broker_account_id=state.broker_account_id, user_id=state.user_id,
        deployment_id=_uuid(deployment_id), signal_id=_uuid(signal_id) if signal_id else None,
        order_intent_key=order_intent_key, idempotency_key=idempotency_key, symbol=symbol, side=s or "LONG",
        quantity_unit=str(quantity_unit or "").upper(), requested_qty=dec(quantity) if dec(quantity) and dec(quantity) > 0 else Decimal("0"),
        filled_qty=ZERO, entry_price=dec(entry_price), stop_loss=dec(stop_loss),
        requested_risk=_q(requested) if requested is not None and requested > 0 else None,
        approved_risk=_q(requested) if ok else ZERO, currency=state.account_currency,
        risk_basis=_jsonable({"computed_risk": risk.amount, "costs_included": risk.costs_included, "detail": risk.detail,
                              "capacity": capacity, "available_before": available,
                              "reserved_before": state.reserved_risk, "open_exposure_before": state.open_exposure_risk}),
        status="RESERVED" if ok else "REJECTED", status_reason=None if ok else "; ".join(reasons),
        reserved_at=now if ok else None)
    if reservation.requested_qty <= 0 or s is None:
        raise FundedReservationError("Order side and a positive quantity are required")
    if rearm is not None:
        for field in ("signal_id", "symbol", "side", "quantity_unit", "requested_qty", "entry_price", "stop_loss",
                      "requested_risk", "approved_risk", "currency", "risk_basis", "status", "status_reason", "reserved_at"):
            setattr(rearm, field, getattr(reservation, field))
        rearm.released_at = None
        reservation = rearm
    try:
        async with db.begin_nested():
            if rearm is None:
                db.add(reservation)
            await db.flush()
    except IntegrityError as exc:
        raise FundedReservationError("Reservation conflicts with an existing idempotency key or broker order") from exc
    await _history(db, state, event_type="RESERVE", reservation=reservation, to_status=reservation.status,
                   payload={"requested_risk": requested, "available_before": available, "reasons": reasons})
    if ok:
        await _recompute_totals(db, state)
        await _emit(db, state, "RISK_RESERVED", {"reservation_id": str(reservation.id), "approved_risk": str(reservation.approved_risk)})
    elif state in db.dirty:  # totals drifted and were corrected while refusing: publish that version too
        await _emit(db, state, "RISK_TOTALS_RECOMPUTED", {"reservation_id": str(reservation.id)})
    return ReservationResult("RESERVED" if ok else "REJECTED", reservation,
                             None if available is None else available - (reservation.approved_risk if ok else ZERO),
                             reservation.status_reason)


async def reserve_risk_locked(db: AsyncSession, *, wait_seconds: float | None = None, **kwargs) -> ReservationResult:
    """reserve_risk() inside the EXISTING account_execution_lock (do not call while already holding it)."""
    from .deployment_lock import account_execution_lock

    wait = float(wait_seconds if wait_seconds is not None else getattr(settings, "live_account_execution_lock_wait_seconds", 20))
    async with account_execution_lock(db, kwargs["broker_account_id"], wait_seconds=wait) as acquired:
        if not acquired:
            raise FundedReservationError("Account execution lock not acquired; no risk reserved")
        return await reserve_risk(db, **kwargs)


# --------------------------------------------------------------------------- lifecycle


async def _locked_reservation(db: AsyncSession, reservation_id: Any) -> tuple[FundedBrokerAccountState, FundedRiskReservation]:
    account = (await db.execute(select(FundedRiskReservation.broker_account_id).where(
        FundedRiskReservation.id == _uuid(reservation_id)))).scalar_one_or_none()
    if account is None:
        raise FundedReservationError("Reservation not found")
    state = await _require_state(db, account)
    reservation = (await db.execute(select(FundedRiskReservation).where(FundedRiskReservation.id == _uuid(reservation_id))
                                    .execution_options(populate_existing=True))).scalar_one()
    return state, reservation


async def _finish(db, state, reservation, event_type: str, from_status: str, payload: dict | None = None, **hist) -> None:
    await _history(db, state, event_type=event_type, reservation=reservation, from_status=from_status,
                   to_status=reservation.status, payload=payload, **hist)
    await _recompute_totals(db, state)
    await _emit(db, state, f"RESERVATION_{event_type}", {"reservation_id": str(reservation.id), "status": reservation.status})


async def confirm_submission(db: AsyncSession, reservation_id: Any, *, broker_order_id: str | None = None,
                             acknowledged: bool = False, now: datetime | None = None) -> FundedRiskReservation:
    """Order sent (acknowledged=True when the broker returned an order id/accept)."""
    now = now or _now()
    state, r = await _locked_reservation(db, reservation_id)
    if r.status not in ("RESERVED", "SUBMITTED", "UNKNOWN"):
        return r  # already filled/terminal: idempotent no-op
    before = r.status
    if broker_order_id:
        if r.broker_order_id and r.broker_order_id != str(broker_order_id):
            raise FundedReservationError("Reservation already bound to a different broker order")
        r.broker_order_id = str(broker_order_id)
    r.status, r.submitted_at = "SUBMITTED", r.submitted_at or now
    if acknowledged:
        r.acknowledged_at = r.acknowledged_at or now
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError as exc:
        raise FundedReservationError("Broker order id already bound to another reservation") from exc
    await _finish(db, state, r, "SUBMITTED", before, {"broker_order_id": broker_order_id, "acknowledged": acknowledged})
    return r


async def mark_submission_unknown(db: AsyncSession, reservation_id: Any, *, reason: str,
                                  now: datetime | None = None) -> FundedRiskReservation:
    """Ambiguous outcome (timeout, lost response): stays fully reserved until reconciled."""
    state, r = await _locked_reservation(db, reservation_id)
    if r.status not in ("RESERVED", "SUBMITTED"):
        return r
    before = r.status
    r.status, r.unknown_at, r.status_reason = "UNKNOWN", now or _now(), reason
    await _finish(db, state, r, "UNKNOWN", before, {"reason": reason})
    return r


async def release_unsubmitted(db: AsyncSession, reservation_id: Any, *, reason: str,
                              now: datetime | None = None) -> FundedRiskReservation:
    """Release only a reservation that was NEVER sent. Sent orders need broker-confirmed rejection/cancel."""
    state, r = await _locked_reservation(db, reservation_id)
    if r.status == "RELEASED":
        return r
    if r.status != "RESERVED":
        raise FundedReservationError(
            f"Reservation is {r.status}; only a broker-confirmed rejection or cancellation can release it")
    r.status, r.released_at, r.status_reason = "RELEASED", now or _now(), reason
    await _finish(db, state, r, "RELEASED", "RESERVED", {"reason": reason})
    return r


async def release_never_received(db: AsyncSession, reservation_id: Any, *, reason: str,
                                 now: datetime | None = None) -> FundedRiskReservation:
    """Release a reservation whose order the broker confirmed it does not know (unsent_order_recovery)."""
    state, r = await _locked_reservation(db, reservation_id)
    if r.status not in ("RESERVED", "UNKNOWN") or r.broker_order_id or dec(r.filled_qty or 0) > 0:
        return r
    before = r.status
    r.status, r.released_at, r.status_reason = "RELEASED", now or _now(), reason
    await _finish(db, state, r, "RELEASED", before, {"reason": reason})
    return r


# --------------------------------------------------------------------------- broker events

BROKER_EVENT_TYPES = {"ORDER_ACKNOWLEDGED", "ORDER_REJECTED", "ORDER_CANCELLED", "ORDER_FILLED",
                      "POSITION_MODIFIED", "POSITION_CLOSED"}


async def _exposure_row(db, state, kind: str, ref: str) -> FundedAccountExposure | None:
    return (await db.execute(select(FundedAccountExposure).where(
        FundedAccountExposure.broker_account_id == state.broker_account_id,
        FundedAccountExposure.kind == kind, FundedAccountExposure.broker_ref == ref)
        .execution_options(populate_existing=True))).scalar_one_or_none()


def _apply_risk(row: FundedAccountExposure, risk: RiskValue, *, covered: bool = False) -> None:
    row.risk_status = "KNOWN" if risk.known else "UNKNOWN"
    row.downside_risk = _q(risk.amount) if risk.known else None
    row.unknown_reason = None if risk.known else risk.reason
    row.costs_included = bool(risk.costs_included)
    row.counted_risk = ZERO if (covered or not risk.known) else _q(risk.amount)


async def _value_position(db, state, row: FundedAccountExposure, spec_cache: dict) -> RiskValue:
    if row.symbol not in spec_cache:
        spec_cache[row.symbol] = await load_instrument_spec(db, row.symbol)
    return position_downside(spec_cache[row.symbol], side=row.side, qty=row.qty, quantity_unit=row.quantity_unit,
                             entry=row.entry_price, stop=row.stop_loss, mark=row.mark_price,
                             unrealized_pnl=row.unrealized_pnl, account_currency=state.account_currency)


async def _maybe_close_reservation(db, state, reservation_id, now) -> None:
    if reservation_id is None:
        return
    r = (await db.execute(select(FundedRiskReservation).where(FundedRiskReservation.id == reservation_id)
                          .execution_options(populate_existing=True))).scalar_one_or_none()
    if r is None or r.status != "FILLED":
        return
    still_open = (await db.execute(select(func.count()).select_from(FundedAccountExposure).where(
        FundedAccountExposure.reservation_id == r.id, FundedAccountExposure.status == "OPEN"))).scalar_one()
    if not still_open:
        r.status, r.closed_at = "CLOSED", now
        await _history(db, state, event_type="CLOSED", reservation=r, from_status="FILLED", to_status="CLOSED")


async def apply_broker_event(db: AsyncSession, *, broker_account_id: Any, event: dict,
                             spec_cache: dict | None = None) -> BrokerEventResult:
    """Idempotent, out-of-order-safe application of one broker order/position event.

    event: event_key (stable, required), event_type, broker_event_at, and depending on type
    broker_order_id / reservation_id, cumulative_filled_qty, fill_price, broker_position_id,
    stop_loss, mark_price, unrealized_pnl, qty.
    """
    spec_cache = {} if spec_cache is None else spec_cache
    etype = str(event.get("event_type") or "").upper()
    key, at = str(event.get("event_key") or ""), _utc(event.get("broker_event_at"))
    if etype not in BROKER_EVENT_TYPES or not key or at is None:
        raise FundedReservationError("Broker event needs a known event_type, event_key and broker_event_at")
    state = await _require_state(db, broker_account_id)

    marker = FundedReservationEvent(id=uuid.uuid4(), account_state_id=state.id, event_key=f"broker:{key}",
                                    event_type=etype, broker_event_at=at, outcome="RECEIVED", payload=_jsonable(event))
    try:
        async with db.begin_nested():
            db.add(marker)
            await db.flush()
    except IntegrityError:
        return BrokerEventResult("DUPLICATE")

    result = await _apply_event(db, state, etype, event, at, spec_cache)
    marker.outcome = result.outcome
    marker.to_status = result.reservation_status
    if result.outcome == "APPLIED":
        await _recompute_totals(db, state)
        await _emit(db, state, f"BROKER_{etype}", {"event_key": key})
    return result


async def _reservation_for(db, state, event) -> FundedRiskReservation | None:
    q = select(FundedRiskReservation).where(FundedRiskReservation.account_state_id == state.id)
    if event.get("reservation_id"):
        q = q.where(FundedRiskReservation.id == _uuid(event["reservation_id"]))
    elif event.get("broker_order_id"):
        q = q.where(FundedRiskReservation.broker_order_id == str(event["broker_order_id"]))
    else:
        return None
    return (await db.execute(q.execution_options(populate_existing=True))).scalar_one_or_none()


async def _apply_event(db, state, etype, event, at, spec_cache) -> BrokerEventResult:
    now = _now()
    if etype in ("POSITION_MODIFIED", "POSITION_CLOSED"):
        ref = str(event.get("broker_position_id") or "")
        row = await _exposure_row(db, state, "POSITION", ref) if ref else None
        if row is None:
            return BrokerEventResult("IGNORED", reason="Unknown broker position")
        if at <= row.last_seen_at:
            return BrokerEventResult("IGNORED", reason="Older than the stored position state")
        row.last_seen_at = at
        if etype == "POSITION_CLOSED":
            if row.status == "CLOSED":
                return BrokerEventResult("IGNORED", reason="Already closed")
            row.status, row.closed_at, row.counted_risk = "CLOSED", at, ZERO
            await _history(db, state, event_type="POSITION_CLOSED", exposure=row, broker_event_at=at)
            await db.flush()
            await _maybe_close_reservation(db, state, row.reservation_id, now)
            return BrokerEventResult("APPLIED")
        for field in ("stop_loss", "mark_price", "unrealized_pnl", "qty"):
            if event.get(field) is not None:
                setattr(row, field, dec(event[field]))
        if "stop_loss" in event and event["stop_loss"] is None:
            row.stop_loss = None  # stop removed at the broker => unknown downside
        _apply_risk(row, await _value_position(db, state, row, spec_cache))
        await _history(db, state, event_type="POSITION_MODIFIED", exposure=row, broker_event_at=at)
        return BrokerEventResult("APPLIED")

    r = await _reservation_for(db, state, event)
    if r is None:
        return BrokerEventResult("IGNORED", reason="No reservation for this broker order")
    before = r.status
    if r.last_broker_event_at is not None and at < r.last_broker_event_at and etype != "ORDER_FILLED":
        return BrokerEventResult("IGNORED", before, "Older than the reservation's last broker event")
    if etype == "ORDER_ACKNOWLEDGED":
        if r.status not in ("RESERVED", "SUBMITTED", "UNKNOWN"):
            return BrokerEventResult("IGNORED", before, "Reservation already past acknowledgement")
        if event.get("broker_order_id"):
            r.broker_order_id = str(event["broker_order_id"])
        r.status, r.acknowledged_at, r.submitted_at = "SUBMITTED", r.acknowledged_at or at, r.submitted_at or at
    elif etype in ("ORDER_REJECTED", "ORDER_CANCELLED"):
        if r.status not in ACTIVE_RESERVATION_STATUSES:
            return BrokerEventResult("IGNORED", before, "Reservation already terminal")
        if dec(r.filled_qty) > 0:
            r.status, r.filled_at = "FILLED", r.filled_at or at  # remainder released; fills stay exposure
            r.status_reason = f"Remaining quantity {etype.split('_')[1].lower()} after partial fill"
        else:
            r.status, r.released_at = "RELEASED", at
            r.status_reason = f"Broker-confirmed {etype.split('_')[1].lower()}"
    else:  # ORDER_FILLED, cumulative
        cumulative, price = dec(event.get("cumulative_filled_qty")), dec(event.get("fill_price"))
        if cumulative is None or cumulative <= 0 or price is None or price <= 0:
            raise FundedReservationError("ORDER_FILLED needs cumulative_filled_qty and fill_price")
        if cumulative > dec(r.requested_qty):
            raise FundedReservationError("Filled quantity exceeds the reserved quantity")
        if r.status in ("RELEASED", "REJECTED"):
            raise FundedReservationError(f"Fill reported for a {r.status} reservation; manual reconciliation required")
        if cumulative <= dec(r.filled_qty):
            return BrokerEventResult("IGNORED", before, "Fill not newer than the recorded cumulative fill")
        r.filled_qty, r.first_fill_at = cumulative, r.first_fill_at or at
        if event.get("broker_position_id"):
            r.broker_position_id = str(event["broker_position_id"])
        if r.status in ("FILLED", "CLOSED"):
            pass  # late fill growth after a cancel confirmation: exposure grows, status stays terminal
        elif cumulative == dec(r.requested_qty):
            r.status, r.filled_at = "FILLED", at
        else:
            r.status = "PARTIALLY_FILLED"
        ref = r.broker_position_id or f"fill:{r.id}"
        row = await _exposure_row(db, state, "POSITION", ref)
        if row is None:
            row = FundedAccountExposure(id=uuid.uuid4(), account_state_id=state.id, broker_account_id=state.broker_account_id,
                                        kind="POSITION", broker_ref=ref, reservation_id=r.id, symbol=r.symbol, side=r.side,
                                        quantity_unit=r.quantity_unit, qty=cumulative, entry_price=price,
                                        stop_loss=r.stop_loss, unrealized_pnl=ZERO, status="OPEN",
                                        first_seen_at=at, last_seen_at=at, risk_status="UNKNOWN", unknown_reason="pending")
            db.add(row)
        else:
            row.qty, row.reservation_id, row.status, row.closed_at = cumulative, r.id, "OPEN", None
            row.entry_price = row.entry_price or price
            if row.stop_loss is None:
                row.stop_loss = r.stop_loss
            row.last_seen_at = max(row.last_seen_at, at)
            if row.unrealized_pnl is None and row.mark_price is None:
                row.unrealized_pnl = ZERO
        _apply_risk(row, await _value_position(db, state, row, spec_cache))
        await db.flush()
    r.last_broker_event_at = max(r.last_broker_event_at or at, at)
    await _history(db, state, event_type=etype, reservation=r, from_status=before, to_status=r.status,
                   broker_event_at=at, payload={"cumulative_filled_qty": event.get("cumulative_filled_qty")})
    return BrokerEventResult("APPLIED", r.status)


# --------------------------------------------------------------------------- broker snapshot reconciliation


async def reconcile_broker_snapshot(
    db: AsyncSession, *, broker_account_id: Any, observed_at: Any, complete: bool,
    positions: Iterable[dict] = (), orders: Iterable[dict] = (), incomplete_reason: str | None = None,
    spec_cache: dict | None = None,
) -> dict[str, Any]:
    """Reconcile the WHOLE account's open positions and pending ENTRY orders as seen by the broker.

    positions: broker_position_id, symbol, side, qty, quantity_unit, entry_price, mark_price,
               unrealized_pnl, stop_loss, [broker_order_id]
    orders:    broker_order_id, symbol, side, qty, quantity_unit, entry_price, stop_loss
    complete=False (e.g. orders or positions could not be fetched) records what was seen, closes
    nothing, and blocks new risk. Snapshots not newer than the last one are ignored.
    Never releases a submitted/unknown reservation: only broker-confirmed events do that.
    """
    spec_cache = {} if spec_cache is None else spec_cache
    at = _utc(observed_at)
    if at is None:
        raise FundedReservationError("observed_at is required")
    state = await _require_state(db, broker_account_id)
    if state.exposure_synced_at is not None and at <= state.exposure_synced_at:
        return {"outcome": "STALE"}

    stats = {"opened": 0, "updated": 0, "closed": 0, "unknown": 0, "outcome": "APPLIED"}
    content_changed = False
    seen: dict[str, set[str]] = {"POSITION": set(), "ORDER": set()}
    reservations_by_order = {r.broker_order_id: r for r in (await db.execute(
        select(FundedRiskReservation).where(FundedRiskReservation.account_state_id == state.id,
                                            FundedRiskReservation.broker_order_id.is_not(None),
                                            FundedRiskReservation.status.in_(ACTIVE_RESERVATION_STATUSES + ("FILLED",)))
        .execution_options(populate_existing=True))).scalars().all()}

    async def upsert(kind: str, item: dict) -> None:
        nonlocal content_changed
        ref_key = "broker_position_id" if kind == "POSITION" else "broker_order_id"
        ref = str(item.get(ref_key) or "").strip()
        if not ref:
            raise FundedReservationError(f"Broker {kind.lower()} without {ref_key}")
        seen[kind].add(ref)
        row = await _exposure_row(db, state, kind, ref)
        if row is not None and row.last_seen_at >= at:
            return  # a newer explicit event already describes this row
        if row is None:
            row = FundedAccountExposure(id=uuid.uuid4(), account_state_id=state.id, broker_account_id=state.broker_account_id,
                                        kind=kind, broker_ref=ref, first_seen_at=at, last_seen_at=at, status="OPEN",
                                        risk_status="UNKNOWN", unknown_reason="pending", symbol=str(item.get("symbol") or ""),
                                        side=side_of(item.get("side")) or "LONG", qty=dec(item.get("qty")) or ZERO)
            db.add(row)
            stats["opened"] += 1
        else:
            stats["updated"] += 1
        before = (row.status, row.qty, row.stop_loss, row.mark_price, row.unrealized_pnl, row.counted_risk, row.risk_status)
        order_ref = ref if kind == "ORDER" else str(item.get("broker_order_id") or "")
        linked = reservations_by_order.get(order_ref) if order_ref else None
        if linked is not None:
            row.reservation_id = linked.id
        row.status, row.closed_at, row.last_seen_at = "OPEN", None, at
        row.symbol, row.side = str(item.get("symbol") or row.symbol), side_of(item.get("side")) or row.side
        row.qty, row.quantity_unit = dec(item.get("qty")) or ZERO, item.get("quantity_unit")
        row.entry_price, row.stop_loss = dec(item.get("entry_price")), dec(item.get("stop_loss"))
        row.mark_price, row.unrealized_pnl = dec(item.get("mark_price")), dec(item.get("unrealized_pnl"))
        if row.symbol not in spec_cache:
            spec_cache[row.symbol] = await load_instrument_spec(db, row.symbol)
        if kind == "POSITION":
            risk = await _value_position(db, state, row, spec_cache)
            covered = False
        else:
            risk = entry_risk(spec_cache[row.symbol], side=row.side, qty=row.qty, quantity_unit=row.quantity_unit,
                              entry=row.entry_price, stop=row.stop_loss, account_currency=state.account_currency)
            # A pending order of an active reservation is already counted by that reservation.
            covered = linked is not None and linked.status in ACTIVE_RESERVATION_STATUSES
            if covered and not risk.known:
                # e.g. an in-flight market entry (no limit price): its downside is the reservation's
                # approved risk, already counted by that reservation.
                risk = RiskValue(dec(linked.approved_risk), detail={"source": "reservation", "reservation_id": str(linked.id)})
            if linked is not None and linked.status in ("RESERVED", "UNKNOWN"):
                linked.status, linked.acknowledged_at = "SUBMITTED", linked.acknowledged_at or at
                linked.submitted_at = linked.submitted_at or at
                await _history(db, state, event_type="ORDER_SEEN", reservation=linked, to_status="SUBMITTED", broker_event_at=at)
        _apply_risk(row, risk, covered=covered)
        stats["unknown"] += int(not risk.known)
        if before != (row.status, row.qty, row.stop_loss, row.mark_price, row.unrealized_pnl, row.counted_risk, row.risk_status):
            content_changed = True

    for item in positions or ():
        await upsert("POSITION", item)
    for item in orders or ():
        await upsert("ORDER", item)
    await db.flush()

    if complete:
        open_rows = (await db.execute(select(FundedAccountExposure).where(
            FundedAccountExposure.account_state_id == state.id, FundedAccountExposure.status == "OPEN")
            .execution_options(populate_existing=True))).scalars().all()
        for row in open_rows:
            if row.broker_ref in seen[row.kind] or row.last_seen_at >= at:
                continue
            row.status, row.closed_at, row.counted_risk, row.last_seen_at = "CLOSED", at, ZERO, at
            stats["closed"] += 1
            content_changed = True
            await _history(db, state, event_type=f"{row.kind}_GONE", exposure=row, broker_event_at=at)
            if row.kind == "POSITION":
                await db.flush()
                await _maybe_close_reservation(db, state, row.reservation_id, _now())
            elif row.reservation_id is not None:
                r = next((x for x in reservations_by_order.values() if x.id == row.reservation_id), None)
                if r is not None and r.status in ("SUBMITTED", "PARTIALLY_FILLED"):
                    # Order left the book without a confirmed fill/cancel: keep it reserved, flag it.
                    before_status = r.status
                    if r.status == "SUBMITTED":
                        r.status, r.unknown_at = "UNKNOWN", at
                    r.status_reason = "Order no longer pending at broker; awaiting fill or cancel confirmation"
                    await _history(db, state, event_type="ORDER_UNRESOLVED", reservation=r,
                                   from_status=before_status, to_status=r.status, broker_event_at=at)

    # State columns change only after the last query (no autoflush => one version, one event).
    totals_changed = await _recompute_totals(db, state)
    content_changed |= totals_changed
    content_changed |= _set(state, "exposure_complete", bool(complete))
    content_changed |= _set(state, "exposure_incomplete_reason", None if complete else (incomplete_reason or "Broker snapshot incomplete"))
    if content_changed:
        state.exposure_synced_at = at
        await _emit(db, state, "EXPOSURE_RECONCILED", {k: v for k, v in stats.items() if k != "outcome"})
    else:
        # Freshness only: no version bump or outbox event for an unchanged heartbeat.
        await db.execute(update(FundedBrokerAccountState).where(FundedBrokerAccountState.id == state.id)
                         .values(exposure_synced_at=at))
        set_committed_value(state, "exposure_synced_at", at)
        stats["outcome"] = "FRESHNESS_ONLY"
    return stats
