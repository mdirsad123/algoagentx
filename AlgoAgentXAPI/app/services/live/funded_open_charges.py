"""Commission and swap the broker books on a position while it is still open.

TradeLocker debits an entry's commission from the balance when the order fills and books swap on the open
position at the daily rollover (5 PM New York). Both appear in the close report only as part of the trade's
netProfit, after it closes. Observed on a GFT XAUUSD.X 0.03 lot trade, 2026-12-14:

    21:01 filled      4884.14 -> 4883.93   commission -0.21
    22:00 rollover    4883.93 -> 4884.80   swap       +0.87
    00:14 closed      4884.80 -> 4863.59   profit    -21.21   (report: netProfit -20.55)

So a balance change is reconciled against a fixed base:

    balance = base balance + netProfit of every close after the base + charges on positions still open

The base is the last balance that was explained by closed trades alone. It does not move while charges are
outstanding, so a close the broker reports late is still found, and once the account is flat the charges must be
fully explained by netProfit again: a deposit, withdrawal or adjustment is then still rejected to the cent.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

LEDGER_KEY = "open_position_charges"
TOLERANCE = Decimal("0.01")
# Largest charge accepted as commission/swap, per lot. Observed: 7 commission and 29 swap per night (three
# nights are booked at once on one weekday, hence the two extra nights).
MAX_COMMISSION_PER_LOT = Decimal("25")
MAX_SWAP_PER_LOT_NIGHT = Decimal("100")
DAY_MS = 86_400_000


@dataclass(frozen=True)
class Base:
    balance: Decimal
    since_ms: int
    has_open_charges: bool = False


def base_of(state, *, balance: Decimal, at: datetime) -> Base:
    """The stored base while charges are outstanding, otherwise the last verified snapshot."""
    stored = (getattr(state, "qualification_json", None) or {}).get(LEDGER_KEY)
    if isinstance(stored, dict):
        try:
            return Base(Decimal(str(stored["base_balance"])), int(stored["since_ms"]), True)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            pass
    return Base(balance, int(at.timestamp() * 1000))


def ledger(base: Base, charges: Decimal) -> dict[str, Any] | None:
    """What to store after a reconciled balance: nothing once closed trades explain it completely."""
    if abs(charges) <= TOLERANCE:
        return None
    return {"base_balance": format(base.balance, "f"), "since_ms": base.since_ms, "amount": format(charges, "f")}


def store(qualification: dict[str, Any], value: dict[str, Any] | None) -> None:
    if value:
        qualification[LEDGER_KEY] = dict(value)
    else:
        qualification.pop(LEDGER_KEY, None)


def charge_limit(open_rows: Iterable[Any], now: datetime) -> Decimal:
    """The most that commission and swap on these open positions can plausibly amount to."""
    now_ms = int(now.astimezone(timezone.utc).timestamp() * 1000)
    total = Decimal("0")
    for row in open_rows or ():
        try:
            lots, opened_ms = abs(Decimal(str(row["qty"]))), int(Decimal(str(row["openDate"])))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue  # an unreadable position explains nothing
        if not lots.is_finite() or opened_ms <= 0:
            continue
        nights = max(0, now_ms - opened_ms) // DAY_MS + 3
        total += lots * (MAX_COMMISSION_PER_LOT + MAX_SWAP_PER_LOT_NIGHT * nights)
    return total


def explained(charges: Decimal, open_rows: Iterable[Any], now: datetime) -> bool:
    return abs(charges) <= TOLERANCE or abs(charges) <= charge_limit(open_rows, now)
