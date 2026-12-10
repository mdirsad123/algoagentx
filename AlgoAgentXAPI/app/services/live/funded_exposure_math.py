"""Downside-risk arithmetic for funded exposure (Phase 1C). Pure functions, no I/O except the spec lookup.

Accounting rule: broker equity already contains floating P&L, so an open position's committed
risk is only the REMAINING downside from where it is now to its stop:
    mark price known      -> value(mark -> stop)
    else broker P&L known  -> value(entry -> stop) + unrealized P&L   (same quantity, no double count)
    else                   -> UNKNOWN
A pending entry order risks value(entry -> stop). Anything that cannot be valued reliably (no stop,
stop on the wrong side, unknown contract spec, currency mismatch, unknown quantity unit) is
UNKNOWN -- never zero -- and blocks additional funded risk.

Money conversion reuses the trading cost model: LOTS -> (distance / tick_size) * tick_value_per_lot * lots.
Costs (spread, slippage, commission) are added only from explicit instrument data.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import or_, select

from ..trading.cost_model import CostModelError, LotSpec

ZERO = Decimal("0")
UNIT_MODES = {"UNITS", "SHARES", "CONTRACTS"}


@dataclass(frozen=True)
class RiskValue:
    amount: Decimal | None          # None => unknown
    reason: str | None = None       # why unknown
    costs_included: bool = False
    detail: dict | None = None

    @property
    def known(self) -> bool:
        return self.amount is not None


def unknown(reason: str) -> RiskValue:
    return RiskValue(None, reason)


def dec(value: Any) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def side_of(value: Any) -> str | None:
    s = str(value or "").strip().upper()
    return {"BUY": "LONG", "LONG": "LONG", "SELL": "SHORT", "SHORT": "SHORT"}.get(s)


async def load_instrument_spec(db, symbol: str) -> dict[str, Any] | None:
    """Exact match on instrument symbol or broker symbol only (no fuzzy prefix matching for risk)."""
    from ...db.models import Instrument

    sym = str(symbol or "").strip()
    if not sym:
        return None
    rows = (await db.execute(select(Instrument).where(
        or_(Instrument.symbol == sym.upper(), Instrument.broker_symbol == sym)))).scalars().all()
    if not rows and "." in sym:
        # TradeLocker account-specific suffix ("XAUUSD.X"): broker positions/orders carry the broker name,
        # the master row the canonical symbol. Only the exact part before the suffix, never fuzzy.
        rows = (await db.execute(select(Instrument).where(
            Instrument.symbol == sym.split(".", 1)[0].strip().upper()))).scalars().all()
    if len(rows) != 1:  # none, or ambiguous
        return None
    row = rows[0]
    keys = ("symbol", "broker_symbol", "quantity_mode", "tick_size", "tick_value_per_lot", "contract_size",
            "quote_currency", "account_currency", "default_spread_price", "default_slippage_price",
            "commission_per_lot_round_turn")
    return {k: getattr(row, k, None) for k in keys}


def _value_per_price(spec: dict | None, qty: Decimal, quantity_unit: str | None, account_currency: str) -> tuple[Any, str | None]:
    """Return a callable distance -> money, or (None, reason)."""
    if not spec:
        return None, "Instrument contract specification unavailable"
    mode = str(spec.get("quantity_mode") or "").upper()
    if quantity_unit and str(quantity_unit).upper() != mode:
        return None, f"Quantity unit {quantity_unit} does not match instrument mode {mode or 'unknown'}"
    if not quantity_unit:
        return None, "Broker quantity unit unknown"
    acct = str(account_currency or "").upper()
    if mode == "LOTS":
        if str(spec.get("account_currency") or "").upper() != acct:
            return None, f"Tick value currency {spec.get('account_currency')} does not match account currency {acct}"
        try:
            lot = LotSpec.from_instrument_spec({**spec, "quantity_mode": "LOTS"})
        except CostModelError as exc:
            return None, f"Instrument contract specification invalid: {exc}"
        return (lambda distance: lot.money(distance, qty)), None
    if mode in UNIT_MODES:
        if str(spec.get("quote_currency") or "").upper() != acct:
            return None, f"Quote currency {spec.get('quote_currency')} does not match account currency {acct}"
        size = dec(spec.get("contract_size"))
        if mode == "CONTRACTS" and (size is None or size <= 0):
            return None, "Contract size unavailable"
        size = size if size and size > 0 else Decimal("1")
        return (lambda distance: distance * qty * size), None
    return None, f"Unsupported quantity mode {mode or 'unknown'}"


def _costs(spec: dict, value, qty: Decimal, *, entry: bool) -> tuple[Decimal, bool]:
    """Slippage at the stop + commission (+ spread and entry slippage for a pending entry).
    Returns (money, all_cost_fields_present)."""
    spread, slip = dec(spec.get("default_spread_price")), dec(spec.get("default_slippage_price"))
    commission = dec(spec.get("commission_per_lot_round_turn"))
    mode = str(spec.get("quantity_mode") or "").upper()
    total = ZERO
    if slip is not None:
        total += value(slip) * (2 if entry else 1)
    if entry and spread is not None:
        total += value(spread)
    if commission is not None and mode == "LOTS":
        total += commission * qty
    complete = slip is not None and (spread is not None or not entry) and (commission is not None or mode != "LOTS")
    return max(ZERO, total), complete


def _stop_distance(side: str, from_price: Decimal, stop: Decimal) -> Decimal:
    return from_price - stop if side == "LONG" else stop - from_price


def entry_risk(spec: dict | None, *, side: Any, qty: Any, quantity_unit: str | None, entry: Any, stop: Any,
               account_currency: str) -> RiskValue:
    s, q, e, sl = side_of(side), dec(qty), dec(entry), dec(stop)
    if s is None or q is None or q <= 0:
        return unknown("Order side or quantity invalid")
    if sl is None or sl <= 0:
        return unknown("Stop loss unknown")
    if e is None or e <= 0:
        return unknown("Entry price unknown")
    distance = _stop_distance(s, e, sl)
    if distance <= 0:
        return unknown("Stop loss is not on the losing side of the entry")
    value, reason = _value_per_price(spec, q, quantity_unit, account_currency)
    if value is None:
        return unknown(reason)
    base = value(distance)
    costs, complete = _costs(spec, value, q, entry=True)
    return RiskValue(base + costs, None, complete, {"stop_distance": str(distance), "base": str(base), "costs": str(costs)})


def position_downside(spec: dict | None, *, side: Any, qty: Any, quantity_unit: str | None, entry: Any,
                      stop: Any, mark: Any = None, unrealized_pnl: Any = None, account_currency: str) -> RiskValue:
    s, q, e, sl, m, u = side_of(side), dec(qty), dec(entry), dec(stop), dec(mark), dec(unrealized_pnl)
    if s is None or q is None or q <= 0:
        return unknown("Position side or quantity invalid")
    if sl is None or sl <= 0:
        return unknown("Stop loss unknown")
    value, reason = _value_per_price(spec, q, quantity_unit, account_currency)
    if value is None:
        return unknown(reason)
    if m is not None and m > 0:
        remaining, basis = value(_stop_distance(s, m, sl)), "MARK_TO_STOP"
    elif e is not None and e > 0 and u is not None:
        remaining, basis = value(_stop_distance(s, e, sl)) + u, "ENTRY_TO_STOP_PLUS_FLOATING"
    else:
        return unknown("Neither a reliable mark price nor broker floating P&L is available")
    costs, complete = _costs(spec, value, q, entry=False)
    return RiskValue(max(ZERO, remaining) + costs, None, complete,
                     {"basis": basis, "remaining": str(remaining), "costs": str(costs)})
