"""Clear entry orders that never reached the broker (TradeLocker).

An entry is stored as PENDING, and its funded risk reserved, BEFORE the broker request. If the process dies
or the save after the request fails, that PENDING row and reservation stay behind and block every later
signal on the account. Each TradeLocker order carries our unique strategyId, so the broker can answer
whether it ever received the order. A row is cleared only when all of these hold:

  * it is older than any signal deadline (MIN_AGE), so no execution can still be working on it;
  * it has no broker order id;
  * its tag is in none of three SUCCESSFUL broker reads: open positions, active orders, final order history
    (which covers two days; MAX_AGE stays inside it).

A failed read clears nothing. A cleared order is never sent again.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_, select

from ...db.models import FundedRiskReservation, LiveOrder

logger = logging.getLogger(__name__)

MIN_AGE, MAX_AGE = timedelta(minutes=10), timedelta(hours=46)
REASON = "Never received by the broker (absent from positions, active orders and order history); cleared"


async def recover_unsent_entries(db, *, deployment_id: Any, broker_account_id: Any, adapter: Any,
                                 positions: list[dict], active_orders: list[dict],
                                 now: datetime | None = None) -> list[dict]:
    """Clear this account's never-received entries. Returns history rows of those the broker DOES know, so
    the caller reconciles them normally. Caller commits."""
    from .funded_broker_exposure import tradelocker_strategy_tag
    from .funded_reservation_service import release_never_received

    now = now or datetime.now(timezone.utc)
    oldest, newest = now - MAX_AGE, now - MIN_AGE
    orders = (await db.execute(select(LiveOrder).where(
        LiveOrder.deployment_id == deployment_id, LiveOrder.broker_account_id == broker_account_id,
        LiveOrder.status == "PENDING", LiveOrder.broker_order_id.is_(None), LiveOrder.client_order_id.is_not(None),
        or_(LiveOrder.action.is_(None), LiveOrder.action == "ENTRY"),
        LiveOrder.created_at > oldest, LiveOrder.updated_at < newest))).scalars().all()
    reservations = (await db.execute(select(FundedRiskReservation).where(
        FundedRiskReservation.deployment_id == deployment_id,
        FundedRiskReservation.broker_account_id == broker_account_id,
        FundedRiskReservation.status.in_(("RESERVED", "UNKNOWN")), FundedRiskReservation.broker_order_id.is_(None),
        FundedRiskReservation.reserved_at > oldest, FundedRiskReservation.reserved_at < newest))).scalars().all()
    tags = {key: tradelocker_strategy_tag(key) for key in
            {o.client_order_id for o in orders} | {r.idempotency_key for r in reservations}}
    if not tags:
        return []
    history = await adapter.get_order_history([], strategy_ids=list(tags.values()))
    if not isinstance(history, list):
        raise RuntimeError("TradeLocker order history unavailable")
    known = {str(row.get("strategyId") or "") for row in [*history, *(active_orders or []), *(positions or [])]}
    absent = {key for key, tag in tags.items() if tag not in known}
    for order in orders:
        if order.client_order_id in absent:
            order.status, order.error_message = "SKIPPED", REASON
            order.raw_response = {**(order.raw_response or {}), "requires_reconciliation": False,
                                  "never_received_by_broker": True, "cleared_at": now.isoformat()}
    for reservation in reservations:
        if reservation.idempotency_key in absent:
            await release_never_received(db, reservation.id, reason=REASON, now=now)
    if absent:
        logger.warning("UNSENT_ENTRIES_CLEARED account_suffix=%s count=%s", str(broker_account_id)[-4:], len(absent))
    return history
