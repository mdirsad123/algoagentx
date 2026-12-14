"""Connect actual broker exposure to the funded risk ledger (Phase 1D).

Called from broker sync for FUNDED deployments only, reusing the positions/orders that sync has
already fetched (no extra broker calls except a cached TradeLocker instrument lookup when an
order's instrument is not named by any position).

Provider support (account-wide):
  TRADELOCKER  positions valued on the floating-P&L path (broker unrealizedPl, no mark price);
               stop = the verified protective stop order (verify_protection). Pending ENTRY orders
               are separated from SL/TP protection orders; protection is never counted as exposure.
               A failed active-orders read makes the snapshot incomplete.
  CTRADER      positions only with a verified volume unit (lotSize from the full symbol; the
               adapter's /100 fallback is never used) and they are UNKNOWN anyway: cTrader rows
               carry no per-position floating P&L or mark price. Pending orders lack stop/type,
               so they are UNKNOWN. Net effect: new funded risk only while the account is flat.
               The persistent-gateway snapshot shape is unverified -> incomplete.
  MT5          incomplete: the agent adapter does not report pending orders and positions are
               fetched per symbol -> fail closed.
  others       incomplete (not supported for funded risk).
Anything incomplete or UNKNOWN blocks new funded risk (Phase 1C blocking_reasons).

The LiveOrder bridge converts broker-confirmed order outcomes that broker sync has written to
live_orders (ack id, fill, rejection, cancellation) into idempotent Phase 1C broker events.
Everything runs in a SAVEPOINT of the caller's transaction and never raises.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from ...db.models import FundedBrokerAccountState, LiveOrder
from ...db.models.funded_risk import ACTIVE_RESERVATION_STATUSES, FundedRiskReservation
from .funded_exposure_math import dec

logger = logging.getLogger(__name__)

TL_WORKING = {"new", "placed", "open", "pending", "working", "accepted"}
TL_FINAL = {"filled", "cancelled", "canceled", "refused", "rejected", "removed", "unplaced", "expired"}
CT_WORKING = {"PLACED", "ACCEPTED", "PENDING", "1"}
CT_FINAL = {"FILLED", "REJECTED", "EXPIRED", "CANCELLED", "2", "3", "4", "5"}
SUPPORTED_PROVIDERS = {"TRADELOCKER", "CTRADER", "CTRADER_API"}
# record_verified_broker_snapshot outcomes meaning "equity was verified by this read".
VERIFIED_SNAPSHOT_OUTCOMES = {"UPDATED", "ACTIVATED", "LOCKED", "STALE", "CLOSED", "BREACHED", "DAY_PAUSED",
                              "TARGET_REACHED", "TARGET_PENDING_QUALIFICATION", "PASS_READY"}


class Snapshot(dict):
    """positions, orders, complete, reason"""


def _ref(value: Any) -> str:
    s = str(value if value is not None else "").strip()
    return "" if s in {"", "0", "None", "null"} else s


def _epoch_ms(value: Any) -> datetime | None:
    """TradeLocker openDate (epoch milliseconds) -> aware UTC datetime; None if absent/invalid."""
    try:
        ms = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if ms <= 1_000_000_000_000:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _falsy_flag(value: Any) -> bool:
    return value is False or str(value).strip().lower() == "false"


# --------------------------------------------------------------------------- TradeLocker


def normalize_tradelocker(positions: list[dict], orders: list[dict], *, orders_ok: bool,
                          instrument_names: dict[str, str] | None = None) -> Snapshot:
    reasons: list[str] = []
    names = {str(k): v for k, v in (instrument_names or {}).items()}
    out_pos, out_ord = [], []
    protective_ids: set[str] = set()
    position_sides: dict[str, str | None] = {}
    for p in positions or []:
        pid = _ref(p.get("broker_position_id") or p.get("id"))
        if not pid:
            reasons.append("TradeLocker position without id")
            continue
        position_sides[pid] = str(p.get("side") or "").strip().lower() or None
        for link in ("stopLossId", "takeProfitId"):
            if _ref(p.get(link)):
                protective_ids.add(_ref(p.get(link)))
        if p.get("tradableInstrumentId") is not None and p.get("symbol"):
            names.setdefault(str(p["tradableInstrumentId"]), str(p["symbol"]))
        protection = p.get("protection") if isinstance(p.get("protection"), dict) else {}
        out_pos.append({
            "broker_position_id": pid, "symbol": str(p.get("symbol") or ""), "side": p.get("side"),
            "qty": p.get("qty"), "quantity_unit": "LOTS", "entry_price": p.get("avgPrice"),
            "mark_price": None,  # TradeLocker positions carry no guaranteed last price: P&L path
            "unrealized_pnl": p.get("unrealizedPl"), "stop_loss": protection.get("stop_loss"),
            "strategy_id": _ref(p.get("strategyId")) or None,
            "opened_at": _epoch_ms(p.get("openDate")),
        })
    for o in orders or []:
        oid = _ref(o.get("id"))
        status = str(o.get("status") or "").strip().lower()
        if not oid:
            reasons.append("TradeLocker order without id")
            continue
        if not status:
            reasons.append(f"TradeLocker order {oid} has no status")
            continue
        if status in TL_FINAL:
            continue  # cannot add risk; /ordersHistory resolves the reservation outcome
        # /orders holds non-final orders only (TradeLocker API): any other status, including ones not
        # listed in TL_WORKING (e.g. a partially filled working order), is counted as pending exposure.
        if oid in protective_ids or _falsy_flag(o.get("isOpen")):
            continue  # SL/TP or closing order of an existing position: reduces, never adds, risk
        linked_position = _ref(o.get("positionId"))
        side = str(o.get("side") or "").strip().lower()
        if linked_position and position_sides.get(linked_position) and side                 and side != position_sides[linked_position]:
            continue  # opposite-side order on a live position (SL/TP not yet referenced, close, reduce)
        qty, filled = dec(o.get("qty")), dec(o.get("filledQty")) or Decimal("0")
        remaining = None if qty is None else qty - filled
        if remaining is not None and remaining <= 0:
            continue
        otype = str(o.get("type") or "").lower()
        entry = dec(o.get("stopPrice")) if otype == "stop" else dec(o.get("price"))
        stop = dec(o.get("stopLoss")) if str(o.get("stopLossType") or "").lower() == "absolute" else None
        instrument = str(o.get("tradableInstrumentId") or "")
        out_ord.append({
            "broker_order_id": oid, "symbol": names.get(instrument) or f"TRADELOCKER_INSTRUMENT_{instrument}",
            "side": o.get("side"), "qty": remaining, "quantity_unit": "LOTS",
            "entry_price": entry if entry and entry > 0 else None, "stop_loss": stop,
            "strategy_id": _ref(o.get("strategyId")) or None,
        })
    if not orders_ok:
        reasons.append("TradeLocker active orders could not be read")
    return Snapshot(positions=out_pos, orders=out_ord, complete=not reasons, reason="; ".join(reasons) or None)


async def tradelocker_instrument_names(adapter, orders: list[dict], positions: list[dict]) -> dict[str, str]:
    names = {str(p.get("tradableInstrumentId")): str(p.get("symbol")) for p in positions or []
             if p.get("tradableInstrumentId") is not None and p.get("symbol")}
    if all(str(o.get("tradableInstrumentId") or "") in names for o in orders or []) or adapter is None:
        return names
    try:
        for inst in await adapter._instruments() or []:
            iid, name = inst.get("tradableInstrumentId"), str(inst.get("name") or inst.get("symbol") or "").strip()
            if iid is not None and name:
                names.setdefault(str(iid), name)
    except Exception as exc:  # unresolved symbol -> no spec -> UNKNOWN -> blocks
        logger.warning("FUNDED_EXPOSURE_TL_INSTRUMENTS_UNAVAILABLE error_type=%s", type(exc).__name__)
    return names


# --------------------------------------------------------------------------- cTrader


def normalize_ctrader(positions: list[dict], orders: list[dict]) -> Snapshot:
    reasons: list[str] = []
    out_pos, out_ord = [], []
    for p in positions or []:
        pid = _ref(p.get("broker_position_id") or p.get("position_id"))
        if not pid:
            reasons.append("cTrader position without id")
            continue
        lot_size = dec((p.get("_full_symbol") or {}).get("lotSize")) if isinstance(p.get("_full_symbol"), dict) else None
        volume = dec(p.get("protocol_volume"))
        verified = lot_size is not None and lot_size > 0 and volume is not None and volume > 0
        out_pos.append({
            "broker_position_id": pid, "symbol": str(p.get("symbol") or ""), "side": p.get("side"),
            # Never the adapter's /100 fallback: an unverified volume unit is UNKNOWN.
            "qty": volume / lot_size if verified else None,
            "quantity_unit": "LOTS" if verified else "UNVERIFIED",
            "entry_price": p.get("price_open"), "stop_loss": p.get("sl"),
            "mark_price": None, "unrealized_pnl": None,  # not reported per position -> UNKNOWN
        })
    for o in orders or []:
        oid = _ref(o.get("broker_order_id") or o.get("order_id") or o.get("orderId") or o.get("id"))
        status = str(o.get("status") or "").strip().upper()
        if not oid:
            reasons.append("cTrader order without id")
            continue
        if status in CT_FINAL:
            continue
        if status not in CT_WORKING:
            reasons.append(f"cTrader order {oid} has unrecognised status {status or 'missing'}")
            continue
        out_ord.append({"broker_order_id": oid, "symbol": str(o.get("symbol") or ""), "side": o.get("side"),
                        "qty": None, "quantity_unit": "UNVERIFIED", "entry_price": None,
                        "stop_loss": None})  # cTrader order rows lack stop and order type
    return Snapshot(positions=out_pos, orders=out_ord, complete=not reasons, reason="; ".join(reasons) or None)


def build_snapshot(provider_code: str, *, positions: list[dict], orders: list[dict], orders_ok: bool,
                   instrument_names: dict[str, str] | None = None, source: str = "DEPLOYMENT_SYNC") -> Snapshot:
    code = str(provider_code or "").upper()
    if code == "TRADELOCKER":
        return normalize_tradelocker(positions, orders, orders_ok=orders_ok, instrument_names=instrument_names)
    if code in {"CTRADER", "CTRADER_API"}:
        if source != "DEPLOYMENT_SYNC":
            return Snapshot(positions=[], orders=[], complete=False,
                            reason="cTrader persistent-gateway snapshot shape is not verified for funded exposure")
        snap = normalize_ctrader(positions, orders)
        if not orders_ok:
            snap["complete"], snap["reason"] = False, "; ".join(filter(None, [snap["reason"], "cTrader orders unavailable"]))
        return snap
    if code == "MT5":
        return Snapshot(positions=[], orders=[], complete=False,
                        reason="MT5 pending orders are not reported and positions are per-symbol; funded exposure unverified")
    return Snapshot(positions=[], orders=[], complete=False, reason=f"{code or 'Unknown'} broker is not supported for funded exposure")


# --------------------------------------------------------------------------- LiveOrder -> reservation bridge


def _position_ref(order: LiveOrder) -> str | None:
    raw = order.raw_response if isinstance(order.raw_response, dict) else {}
    for source in (raw.get("broker_sync") if isinstance(raw.get("broker_sync"), dict) else {}, raw):
        for key in ("positionId", "position_id", "broker_position_id"):
            if _ref(source.get(key)):
                return _ref(source.get(key))
    return None


def _filled_qty(order: LiveOrder) -> Decimal | None:
    raw = order.raw_response if isinstance(order.raw_response, dict) else {}
    synced = raw.get("broker_sync") if isinstance(raw.get("broker_sync"), dict) else {}
    filled = dec(synced.get("filledQty"))
    return filled if filled is not None and filled > 0 else dec(order.qty)


def live_order_events(reservation: FundedRiskReservation, order: LiveOrder, event_at: datetime) -> list[dict]:
    """Broker-confirmed facts recorded on a LiveOrder, as stable, idempotent Phase 1C events."""
    events: list[dict] = []
    status = str(order.status or "").upper()
    base = {"reservation_id": str(reservation.id), "broker_event_at": event_at}
    if order.broker_order_id and reservation.broker_order_id != str(order.broker_order_id) \
            and reservation.status in ("RESERVED", "SUBMITTED", "UNKNOWN") and status != "SKIPPED":
        events.append({**base, "event_type": "ORDER_ACKNOWLEDGED", "broker_order_id": str(order.broker_order_id),
                       "event_key": f"liveorder:{order.id}:ack:{order.broker_order_id}"})
    if status == "FILLED" and dec(order.executed_price) and dec(order.executed_price) > 0:
        qty = _filled_qty(order)
        if qty is not None and qty > 0:
            events.append({**base, "event_type": "ORDER_FILLED", "cumulative_filled_qty": qty,
                           "fill_price": order.executed_price, "broker_position_id": _position_ref(order),
                           "event_key": f"liveorder:{order.id}:filled:{qty}"})
    elif status in {"REJECTED", "CANCELLED"} and order.broker_order_id:
        # Only rows reconcile_orders updated from the broker carry a broker order id with these statuses.
        events.append({**base, "event_type": f"ORDER_{status}", "event_key": f"liveorder:{order.id}:{status.lower()}"})
    return events


async def bridge_live_orders(db, *, broker_account_id: Any, observed_at: datetime, spec_cache: dict) -> dict[str, int]:
    from .funded_reservation_service import FundedReservationError, apply_broker_event

    state_id = (await db.execute(select(FundedBrokerAccountState.id).where(
        FundedBrokerAccountState.broker_account_id == broker_account_id))).scalar_one_or_none()
    stats = {"applied": 0, "duplicate": 0, "ignored": 0, "failed": 0}
    if state_id is None:
        return stats
    reservations = (await db.execute(select(FundedRiskReservation).where(
        FundedRiskReservation.account_state_id == state_id,
        FundedRiskReservation.status.in_(ACTIVE_RESERVATION_STATUSES)))).scalars().all()
    if not reservations:
        return stats
    by_key = {r.idempotency_key: r for r in reservations}
    orders = (await db.execute(select(LiveOrder).where(
        LiveOrder.broker_account_id == broker_account_id, LiveOrder.client_order_id.in_(list(by_key))))).scalars().all()
    # Strictly before the snapshot time so the same sync's position snapshot can refine the row.
    event_at = observed_at - timedelta(microseconds=1)
    for order in orders:
        reservation = by_key.get(order.client_order_id)
        for event in live_order_events(reservation, order, event_at):
            try:
                async with db.begin_nested():
                    result = await apply_broker_event(db, broker_account_id=broker_account_id, event=event,
                                                      spec_cache=spec_cache)
                stats[result.outcome.lower() if result.outcome.lower() in stats else "ignored"] += 1
            except FundedReservationError as exc:
                stats["failed"] += 1  # reservation stays held: fail closed, needs reconciliation
                logger.warning("FUNDED_BRIDGE_EVENT_REFUSED reservation=%s event=%s reason=%s",
                               reservation.id, event["event_type"], exc)
    return stats


# --------------------------------------------------------------------------- TradeLocker reservation resolution


def tradelocker_strategy_tag(idempotency_key: str) -> str:
    """The strategyId the TradeLocker adapter stamps on an order (and its position) for this key."""
    import hashlib

    return "AX-" + hashlib.sha256(str(idempotency_key).encode()).hexdigest()[:28]


TL_CANCEL_WORDS = {"cancelled", "canceled", "expired", "removed"}


def tradelocker_reservation_events(reservations, *, active_orders: list[dict], history_rows: list[dict],
                                   positions: list[dict], event_at: datetime) -> list[dict]:
    """Broker facts for each active reservation, matched by broker order id OR by its strategyId tag.

    Finality is taken from the ENDPOINT, not the status word: TradeLocker documents /ordersHistory as
    "orders with a final status (rejected, filled, canceled)" and /orders as non-final. A history row
    with less than the requested quantity filled therefore ends the order: the filled part becomes
    exposure and the rest is released (Refused/Rejected/Unplaced -> ORDER_REJECTED; Cancelled/Expired/
    Removed -> ORDER_CANCELLED). Nothing is ever released from an absence or a timeout.
    """
    events: list[dict] = []

    def index(rows):
        by_id, by_tag = {}, {}
        for row in rows or []:
            if _ref(row.get("id")):
                by_id[_ref(row.get("id"))] = row
            if _ref(row.get("strategyId")):
                by_tag.setdefault(_ref(row.get("strategyId")), []).append(row)
        return by_id, by_tag

    act_id, act_tag = index(active_orders)
    hist_id, hist_tag = index(history_rows)
    pos_tag: dict[str, list[dict]] = {}
    for p in positions or []:
        if _ref(p.get("strategyId")):
            pos_tag.setdefault(_ref(p.get("strategyId")), []).append(p)

    def one(rows):
        return rows[0] if rows and len(rows) == 1 else None  # a tag shared by several rows: no guess

    for r in reservations:
        tag = tradelocker_strategy_tag(r.idempotency_key)
        oid = _ref(r.broker_order_id)
        active = act_id.get(oid) if oid else None
        active = active or one(act_tag.get(tag))
        final = hist_id.get(oid) if oid else None
        final = final or one(hist_tag.get(tag))
        base = {"reservation_id": str(r.id), "broker_event_at": event_at}
        order_row = final or active
        if order_row is not None and not oid and _ref(order_row.get("id")):
            oid = _ref(order_row.get("id"))
            events.append({**base, "event_type": "ORDER_ACKNOWLEDGED", "broker_order_id": oid,
                           "event_key": f"tl:{r.id}:ack:{oid}"})
        cumulative, price, position_ref = Decimal("0"), None, None
        if order_row is not None:
            filled, avg = dec(order_row.get("filledQty")), dec(order_row.get("avgPrice"))
            if filled is None and final is not None and str(final.get("status") or "").lower() == "filled":
                filled = dec(final.get("qty"))
            if filled is not None and filled > 0 and avg is not None and avg > 0:
                cumulative, price, position_ref = filled, avg, _ref(order_row.get("positionId")) or None
        pos = one(pos_tag.get(tag))
        if pos is not None:  # the broker position carrying this order's tag proves at least its qty filled
            pq, pp = dec(pos.get("qty")), dec(pos.get("avgPrice"))
            if pq is not None and pp is not None and pp > 0 and pq > cumulative:
                cumulative, price = pq, (price or pp)
            position_ref = position_ref or _ref(pos.get("id") or pos.get("broker_position_id")) or None
        if cumulative > 0 and cumulative > dec(r.filled_qty or 0):
            events.append({**base, "event_type": "ORDER_FILLED", "cumulative_filled_qty": cumulative,
                           "fill_price": price, "broker_position_id": position_ref, "broker_order_id": oid or None,
                           "event_key": f"tl:{r.id}:filled:{cumulative}"})
        if final is not None and cumulative < dec(r.requested_qty):
            word = str(final.get("status") or "").strip().lower()
            etype = "ORDER_CANCELLED" if word in TL_CANCEL_WORDS else "ORDER_REJECTED"
            events.append({**base, "event_type": etype, "broker_status": word or None,
                           "event_key": f"tl:{r.id}:final:{word or 'none'}:{cumulative}"})
    return events


async def _tradelocker_history_for(adapter, reservations, active_orders, history_rows, positions) -> list[dict]:
    """Fetch final history only for reservations the current rows do not already resolve."""
    seen_ids = {_ref(x.get("id")) for x in list(active_orders or []) + list(history_rows or [])}
    seen_tags = {_ref(x.get("strategyId")) for x in list(active_orders or []) + list(history_rows or []) + list(positions or [])}
    ids, tags = [], []
    for r in reservations:
        tag = tradelocker_strategy_tag(r.idempotency_key)
        if (r.broker_order_id and _ref(r.broker_order_id) in seen_ids) or tag in seen_tags:
            continue
        if r.broker_order_id:
            ids.append(str(r.broker_order_id))
        tags.append(tag)
    if not tags or adapter is None or not hasattr(adapter, "get_order_history"):
        return []
    try:
        return list(await adapter.get_order_history(ids, strategy_ids=tags) or [])
    except Exception as exc:  # reservation simply stays held
        logger.warning("FUNDED_TL_HISTORY_UNAVAILABLE error_type=%s", type(exc).__name__)
        return []


async def bridge_tradelocker(db, *, broker_account_id: Any, observed_at: datetime, spec_cache: dict, adapter,
                             active_orders: list[dict], history_rows: list[dict], positions: list[dict]) -> dict[str, int]:
    from .funded_reservation_service import FundedReservationError, apply_broker_event

    stats = {"applied": 0, "duplicate": 0, "ignored": 0, "failed": 0}
    state_id = (await db.execute(select(FundedBrokerAccountState.id).where(
        FundedBrokerAccountState.broker_account_id == broker_account_id))).scalar_one_or_none()
    if state_id is None:
        return stats
    reservations = (await db.execute(select(FundedRiskReservation).where(
        FundedRiskReservation.account_state_id == state_id,
        FundedRiskReservation.status.in_(ACTIVE_RESERVATION_STATUSES)))).scalars().all()
    if not reservations:
        return stats
    history = list(history_rows or [])
    history += await _tradelocker_history_for(adapter, reservations, active_orders, history, positions)
    for event in tradelocker_reservation_events(reservations, active_orders=active_orders, history_rows=history,
                                                positions=positions, event_at=observed_at - timedelta(microseconds=1)):
        try:
            async with db.begin_nested():
                result = await apply_broker_event(db, broker_account_id=broker_account_id, event=event, spec_cache=spec_cache)
            stats[result.outcome.lower() if result.outcome.lower() in stats else "ignored"] += 1
        except FundedReservationError as exc:
            stats["failed"] += 1
            logger.warning("FUNDED_TL_EVENT_REFUSED reservation=%s event=%s reason=%s",
                           event.get("reservation_id"), event["event_type"], exc)
    return stats


# --------------------------------------------------------------------------- broker-sync hook


async def _refresh_equity_after_positions(db, adapter, account_id, info: dict | None = None) -> str | None:
    """Re-read balance/equity AFTER positions/orders were fetched. The sync reads /state first, so a
    position that closed in between would leave older (higher) equity next to newer (smaller) exposure.
    Equity read later already contains anything realized since: never under-counts. Never raises.

    This read is a new broker observation. It is published through the single account-level
    path (metadata account_snapshot + funded state, same observation, same transaction).
    Recording it into the funded state alone left the published account_snapshot one read
    behind, so the funded guard evaluated right after every deployment sync compared two
    different observations and blocked (and, for purpose=SYNC, auto-paused) the deployment.

    `info` is a read the caller already made after the positions/orders; then nothing is requested here."""
    from .account_snapshot_service import publish_verified_observation

    try:
        if not (isinstance(info, dict) and info.get("connected")):
            info = await adapter.get_account_info()
    except Exception as exc:
        logger.warning("FUNDED_TL_EQUITY_REFRESH_FAILED error_type=%s", type(exc).__name__)
        return "UNAVAILABLE"
    try:
        async with db.begin_nested():  # a failed write rolls back this observation only
            published = await publish_verified_observation(
                db, broker_account_id=account_id, info=info, provider="TRADELOCKER",
                source="FUNDED_POST_EXPOSURE", now=datetime.now(timezone.utc))
    except Exception as exc:
        logger.warning("FUNDED_TL_EQUITY_PUBLISH_FAILED account_suffix=%s error_type=%s",
                       str(account_id)[-4:], type(exc).__name__)
        return "ERROR"
    return published["funded_outcome"]


async def sync_funded_exposure_safely(db, *, deployment, provider_code: str, positions: list[dict] | None,
                                      orders: list[dict] | None, orders_ok: bool, observed_at: datetime,
                                      adapter=None, source: str = "DEPLOYMENT_SYNC",
                                      history_rows: list[dict] | None = None,
                                      account_info: dict | None = None) -> dict[str, Any] | None:
    """FUNDED only. Bridge LiveOrder outcomes, then reconcile the account-wide exposure snapshot.

    Never raises. On failure the account is marked incomplete (or, failing that, its exposure
    snapshot simply goes stale): either way new funded risk is blocked.
    """
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        return None
    from .funded_account_state_service import account_state_schema_ready
    from .funded_reservation_service import reconcile_broker_snapshot

    account_id = deployment.broker_account_id
    try:
        if not await account_state_schema_ready(db):
            return {"outcome": "NO_FUNDED_STATE", "reason": "Funded account state schema not migrated"}
        exists = (await db.execute(select(FundedBrokerAccountState.id).where(
            FundedBrokerAccountState.broker_account_id == account_id))).scalar_one_or_none()
        if exists is None:
            return {"outcome": "NO_FUNDED_STATE"}
        names = None
        if str(provider_code or "").upper() == "TRADELOCKER":
            names = await tradelocker_instrument_names(adapter, orders or [], positions or [])
        snap = build_snapshot(provider_code, positions=positions or [], orders=orders or [], orders_ok=orders_ok,
                              instrument_names=names, source=source)
        spec_cache: dict = {}
        is_tl = str(provider_code or "").upper() == "TRADELOCKER"
        async with db.begin_nested():
            bridged = await bridge_live_orders(db, broker_account_id=account_id, observed_at=observed_at,
                                               spec_cache=spec_cache)
            if is_tl:
                bridged = {"live_orders": bridged, "tradelocker": await bridge_tradelocker(
                    db, broker_account_id=account_id, observed_at=observed_at, spec_cache=spec_cache, adapter=adapter,
                    active_orders=orders or [], history_rows=history_rows or [], positions=positions or [])}
            result = await reconcile_broker_snapshot(
                db, broker_account_id=account_id, observed_at=observed_at, complete=bool(snap["complete"]),
                positions=snap["positions"], orders=snap["orders"], incomplete_reason=snap["reason"],
                spec_cache=spec_cache)
        equity_after = None
        if is_tl and adapter is not None and snap["complete"]:
            equity_after = await _refresh_equity_after_positions(db, adapter, account_id, account_info)
            if equity_after not in VERIFIED_SNAPSHOT_OUTCOMES:
                async with db.begin_nested():  # equity not re-verified after this exposure read: block
                    await reconcile_broker_snapshot(
                        db, broker_account_id=account_id, observed_at=observed_at + timedelta(microseconds=1),
                        complete=False, incomplete_reason=f"Equity not re-verified after the exposure read ({equity_after})")
        return {**result, "complete": bool(snap["complete"]), "incomplete_reason": snap["reason"], "bridge": bridged,
                **({"equity_after_positions": equity_after} if equity_after is not None else {})}
    except Exception as exc:
        logger.warning("FUNDED_EXPOSURE_SYNC_FAILED account_suffix=%s error_type=%s", str(account_id)[-4:],
                       type(exc).__name__)
        try:
            async with db.begin_nested():
                await reconcile_broker_snapshot(db, broker_account_id=account_id, observed_at=observed_at,
                                                complete=False, incomplete_reason=f"Exposure sync failed: {type(exc).__name__}")
        except Exception:
            pass  # exposure snapshot goes stale -> still blocks new funded risk
        return {"outcome": "ERROR", "reason": type(exc).__name__}
