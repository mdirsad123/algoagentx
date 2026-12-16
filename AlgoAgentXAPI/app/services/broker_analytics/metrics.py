"""Account statistics from saved broker trades. Pure functions, Decimal only, no I/O.

Definitions (section 7 of broker-upgrade-plan.md):

* Trade: one position. Partial closes (and, for MT5, the entry deal's commission) are added together;
  the trade counts on the calendar day of its final close.
* Net P&L = profit + commission + swap (fees are negative).
* Win / loss / breakeven: net P&L above / below / equal to 0. Win rate = wins / all trades.
* Profit factor = total of winning trades / |total of losing trades|, after fees; None without losses.
  profit_factor_before_fees uses gross P&L instead (what GFT shows).
* Max drawdown: biggest fall from a peak of cumulative closed net P&L (open trades excluded).
* Average day = net P&L / days with a closed trade. Week = Monday to Sunday.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable

ZERO = Decimal("0")
CENT = Decimal("0.01")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except Exception:
        return None
    return parsed if parsed.is_finite() else None


def money(value: Decimal | None) -> Decimal | None:
    return None if value is None else value.quantize(CENT)


def _ratio(numerator: Decimal, denominator: Decimal, places: str = "0.01") -> Decimal | None:
    if denominator == 0:
        return None
    return (numerator / denominator).quantize(Decimal(places))


@dataclass
class Trade:
    """One position built from one or more saved broker rows."""

    id: str
    symbol: str | None
    side: str | None
    quantity: Decimal | None
    open_price: Decimal | None
    close_price: Decimal | None
    opened_at: datetime | None
    closed_at: datetime
    trade_date: date
    gross_pnl: Decimal
    commission: Decimal
    swap: Decimal
    net_pnl: Decimal
    closes: int = 1
    row_ids: list[str] = field(default_factory=list)
    # Journal and combined-view context (not part of any formula).
    note: str | None = None
    tags: list[str] = field(default_factory=list)
    account_id: str | None = None
    account_label: str | None = None

    @property
    def outcome(self) -> str:
        return "WIN" if self.net_pnl > 0 else "LOSS" if self.net_pnl < 0 else "BREAKEVEN"

    @property
    def hold_seconds(self) -> float | None:
        if self.opened_at is None or self.closed_at is None:
            return None
        return max(0.0, (self.closed_at - self.opened_at).total_seconds())

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "symbol": self.symbol, "side": self.side, "quantity": self.quantity,
            "open_price": self.open_price, "close_price": self.close_price,
            "opened_at": self.opened_at.isoformat() if self.opened_at else None,
            "closed_at": self.closed_at.isoformat(), "trade_date": self.trade_date.isoformat(),
            "gross_pnl": money(self.gross_pnl), "commission": money(self.commission), "swap": money(self.swap),
            "net_pnl": money(self.net_pnl), "closes": self.closes, "outcome": self.outcome,
            "hold_seconds": self.hold_seconds, "note": self.note, "tags": list(self.tags),
            "account_id": self.account_id, "account_label": self.account_label,
        }


def _get(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def _vwap(pairs: list[tuple[Decimal | None, Decimal | None]]) -> Decimal | None:
    """Volume-weighted price; plain average when quantities are missing; None when no price is known."""
    priced = [(p, q) for p, q in pairs if p is not None]
    if not priced:
        return None
    if all(q is not None and q > 0 for _, q in priced):
        total = sum((q for _, q in priced), ZERO)
        return sum((p * q for p, q in priced), ZERO) / total
    return sum((p for p, _ in priced), ZERO) / len(priced)


def build_trades(rows: Iterable[Any]) -> list[Trade]:
    """Group saved rows by position into trades; only positions with at least one CLOSE row count."""
    groups: "OrderedDict[str, list[Any]]" = OrderedDict()
    for row in rows:
        key = str(_get(row, "position_id") or _get(row, "external_trade_id"))
        groups.setdefault(key, []).append(row)
    trades: list[Trade] = []
    for key, items in groups.items():
        closes = [r for r in items if str(_get(r, "deal_kind") or "CLOSE").upper() == "CLOSE"]
        if not closes:
            continue  # MT5 position still open: its entry commission counts once it closes
        opens = [r for r in items if r not in closes]
        closes.sort(key=lambda r: (_get(r, "closed_at"), str(_get(r, "external_trade_id"))))
        last = closes[-1]
        symbol = next((_get(r, "symbol") for r in closes + opens if _get(r, "symbol")), None)
        side = next((_get(r, "side") for r in closes + opens if _get(r, "side")), None)
        close_qty = [dec(_get(r, "quantity")) for r in closes]
        quantity = sum(close_qty, ZERO) if close_qty and all(q is not None for q in close_qty) else None
        if opens:
            open_price = _vwap([(dec(_get(r, "open_price")), dec(_get(r, "quantity"))) for r in opens])
        else:
            open_price = _vwap([(dec(_get(r, "open_price")), dec(_get(r, "quantity"))) for r in closes])
        close_price = _vwap([(dec(_get(r, "close_price")), dec(_get(r, "quantity"))) for r in closes])
        opened = [t for t in (_get(r, "opened_at") for r in items) if t is not None]
        gross = sum((dec(_get(r, "gross_pnl")) or ZERO for r in items), ZERO)
        commission = sum((dec(_get(r, "commission")) or ZERO for r in items), ZERO)
        swap = sum((dec(_get(r, "swap")) or ZERO for r in items), ZERO)
        net = sum((dec(_get(r, "net_pnl")) or ZERO for r in items), ZERO)
        trades.append(Trade(
            id=key, symbol=symbol, side=(str(side).upper() if side else None), quantity=quantity,
            open_price=open_price, close_price=close_price, opened_at=min(opened) if opened else None,
            closed_at=_get(last, "closed_at"), trade_date=_get(last, "trade_date"),
            gross_pnl=gross, commission=commission, swap=swap, net_pnl=net, closes=len(closes),
            row_ids=[str(_get(r, "external_trade_id")) for r in items],
        ))
    trades.sort(key=lambda t: (t.closed_at, t.id))
    return trades


@dataclass
class TradeFilter:
    date_from: date | None = None
    date_to: date | None = None
    symbol: str | None = None
    side: str | None = None  # LONG / SHORT
    tag: str | None = None   # journal tag

    def matches(self, trade: Trade) -> bool:
        if self.tag and self.tag.lower() not in {t.lower() for t in trade.tags}:
            return False
        if self.date_from and trade.trade_date < self.date_from:
            return False
        if self.date_to and trade.trade_date > self.date_to:
            return False
        if self.symbol and (trade.symbol or "").upper() != self.symbol.upper():
            return False
        if self.side and (trade.side or "").upper() != self.side.upper():
            return False
        return True


def filter_trades(trades: Iterable[Trade], flt: TradeFilter | None) -> list[Trade]:
    return [t for t in trades if flt is None or flt.matches(t)]


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _bucket() -> dict[str, Any]:
    return {"pnl": ZERO, "trades": 0, "wins": 0, "losses": 0}


def _add(bucket: dict[str, Any], trade: Trade) -> None:
    bucket["pnl"] += trade.net_pnl
    bucket["trades"] += 1
    if trade.net_pnl > 0:
        bucket["wins"] += 1
    elif trade.net_pnl < 0:
        bucket["losses"] += 1


def _longest_streaks(signs: list[int]) -> tuple[int, int]:
    """Longest run of +1 and of -1; a 0 (breakeven / flat) breaks both."""
    best_win = best_loss = run = 0
    current = 0
    for sign in signs:
        if sign != 0 and sign == current:
            run += 1
        else:
            current, run = sign, (1 if sign != 0 else 0)
        if current > 0:
            best_win = max(best_win, run)
        elif current < 0:
            best_loss = max(best_loss, run)
    return best_win, best_loss


def _sign(value: Decimal) -> int:
    return 1 if value > 0 else -1 if value < 0 else 0


def _best_worst(buckets: dict[Any, dict[str, Any]], label) -> dict[str, Any]:
    if not buckets:
        return {"best": None, "worst": None}
    best_key = max(buckets, key=lambda k: (buckets[k]["pnl"], k))
    worst_key = min(buckets, key=lambda k: (buckets[k]["pnl"], k))
    return {"best": {"period": label(best_key), "pnl": money(buckets[best_key]["pnl"]), "trades": buckets[best_key]["trades"]},
            "worst": {"period": label(worst_key), "pnl": money(buckets[worst_key]["pnl"]), "trades": buckets[worst_key]["trades"]}}


def _breakdown(trades: list[Trade], key) -> list[dict[str, Any]]:
    buckets: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for trade in trades:
        _add(buckets.setdefault(key(trade), _bucket()), trade)
    return [{"key": k, "pnl": money(b["pnl"]), "trades": b["trades"], "wins": b["wins"], "losses": b["losses"],
             "win_rate": _ratio(Decimal(b["wins"]) * 100, Decimal(b["trades"]))} for k, b in buckets.items()]


def _tag_breakdown(trades: list[Trade]) -> list[dict[str, Any]]:
    """A trade with several tags counts once under each of them; untagged trades are not listed."""
    buckets: dict[str, dict[str, Any]] = {}
    names: dict[str, str] = {}
    for trade in trades:
        for key in dict.fromkeys(t.lower() for t in trade.tags if t):
            names.setdefault(key, next(t for t in trade.tags if t.lower() == key))
            _add(buckets.setdefault(names[key], _bucket()), trade)
    rows = [{"key": k, "pnl": money(b["pnl"]), "trades": b["trades"], "wins": b["wins"], "losses": b["losses"],
             "win_rate": _ratio(Decimal(b["wins"]) * 100, Decimal(b["trades"]))} for k, b in buckets.items()]
    return sorted(rows, key=lambda r: (-r["trades"], r["key"]))


def compute_statistics(trades: list[Trade]) -> dict[str, Any]:
    """Every closed-trade statistic of the overview page, for already-filtered trades."""
    trades = sorted(trades, key=lambda t: (t.closed_at, t.id))
    total = len(trades)
    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl < 0]
    breakeven = total - len(wins) - len(losses)
    net = sum((t.net_pnl for t in trades), ZERO)
    gross = sum((t.gross_pnl for t in trades), ZERO)
    commission = sum((t.commission for t in trades), ZERO)
    swap = sum((t.swap for t in trades), ZERO)
    win_total = sum((t.net_pnl for t in wins), ZERO)
    loss_total = sum((t.net_pnl for t in losses), ZERO)
    gross_win = sum((t.gross_pnl for t in trades if t.gross_pnl > 0), ZERO)
    gross_loss = sum((t.gross_pnl for t in trades if t.gross_pnl < 0), ZERO)
    avg_win = win_total / len(wins) if wins else None
    avg_loss = loss_total / len(losses) if losses else None

    days: "OrderedDict[date, dict[str, Any]]" = OrderedDict()
    weeks: "OrderedDict[date, dict[str, Any]]" = OrderedDict()
    months: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for trade in trades:
        _add(days.setdefault(trade.trade_date, _bucket()), trade)
        _add(weeks.setdefault(week_start(trade.trade_date), _bucket()), trade)
        _add(months.setdefault(trade.trade_date.strftime("%Y-%m"), _bucket()), trade)
    days = OrderedDict(sorted(days.items()))
    weeks = OrderedDict(sorted(weeks.items()))
    months = OrderedDict(sorted(months.items()))
    winning_days = [d["pnl"] for d in days.values() if d["pnl"] > 0]
    losing_days = [d["pnl"] for d in days.values() if d["pnl"] < 0]

    # Max drawdown over cumulative closed net P&L, peak starting at 0 (before the first trade).
    peak = cumulative = ZERO
    max_dd = ZERO
    for trade in trades:
        cumulative += trade.net_pnl
        peak = max(peak, cumulative)
        max_dd = max(max_dd, peak - cumulative)

    holds = [t.hold_seconds for t in trades if t.hold_seconds is not None]
    trade_win_streak, trade_loss_streak = _longest_streaks([_sign(t.net_pnl) for t in trades])
    day_win_streak, day_loss_streak = _longest_streaks([_sign(d["pnl"]) for d in days.values()])

    cumulative_series, running = [], ZERO
    for day, bucket in days.items():
        running += bucket["pnl"]
        cumulative_series.append({"date": day.isoformat(), "pnl": money(bucket["pnl"]), "cumulative": money(running),
                                  "trades": bucket["trades"]})

    weekday_buckets = {name: _bucket() for name in WEEKDAYS}
    for trade in trades:
        _add(weekday_buckets[WEEKDAYS[trade.trade_date.weekday()]], trade)

    best_trade = max(trades, key=lambda t: (t.net_pnl, t.closed_at)) if trades else None
    worst_trade = min(trades, key=lambda t: (t.net_pnl, t.closed_at)) if trades else None

    return {
        "summary": {
            "net_pnl": money(net), "gross_pnl": money(gross),
            "total_trades": total, "winning_trades": len(wins), "losing_trades": len(losses),
            "breakeven_trades": breakeven,
            "win_rate": _ratio(Decimal(len(wins)) * 100, Decimal(total)) if total else None,
            "profit_factor": _ratio(win_total, -loss_total) if losses else None,
            "profit_factor_before_fees": _ratio(gross_win, -gross_loss) if gross_loss < 0 else None,
            "avg_win": money(avg_win), "avg_loss": money(avg_loss),
            "avg_win_loss_ratio": _ratio(avg_win, -avg_loss) if avg_win is not None and avg_loss is not None else None,
            "max_drawdown": money(max_dd),
        },
        "pnl": {
            "average_day": money(net / len(days)) if days else None,
            "average_trade": money(net / total) if total else None,
            "average_winning_trade": money(avg_win), "average_losing_trade": money(avg_loss),
            "average_winning_day": money(sum(winning_days, ZERO) / len(winning_days)) if winning_days else None,
            "average_losing_day": money(sum(losing_days, ZERO) / len(losing_days)) if losing_days else None,
        },
        "activity": {
            "total_trades": total, "winning_trades": len(wins), "losing_trades": len(losses),
            "breakeven_trades": breakeven, "trading_days": len(days),
            "winning_days": len(winning_days), "losing_days": len(losing_days),
            "trades_per_day": _ratio(Decimal(total), Decimal(len(days))) if days else None,
            "average_hold_seconds": round(sum(holds) / len(holds), 1) if holds else None,
        },
        "streaks": {
            "longest_winning_trades": trade_win_streak, "longest_losing_trades": trade_loss_streak,
            "longest_winning_days": day_win_streak, "longest_losing_days": day_loss_streak,
        },
        "costs": {"commission": money(commission), "swap": money(swap), "total_fees": money(commission + swap)},
        "best_worst": {
            "trade": {"best": best_trade.as_dict() if best_trade else None,
                      "worst": worst_trade.as_dict() if worst_trade else None},
            "day": _best_worst(days, lambda k: k.isoformat()),
            "week": _best_worst(weeks, lambda k: k.isoformat()),
            "month": _best_worst(months, lambda k: k),
        },
        "breakdowns": {
            "weekday": [{"key": name, "pnl": money(b["pnl"]), "trades": b["trades"], "wins": b["wins"],
                         "losses": b["losses"], "win_rate": _ratio(Decimal(b["wins"]) * 100, Decimal(b["trades"]))}
                        for name, b in weekday_buckets.items()],
            "symbol": sorted(_breakdown(trades, lambda t: t.symbol or "—"), key=lambda r: -r["trades"]),
            "side": _breakdown(trades, lambda t: t.side or "UNKNOWN"),
            "tag": _tag_breakdown(trades),
        },
        "calendar": {
            "days": [{"date": d.isoformat(), "pnl": money(b["pnl"]), "trades": b["trades"], "wins": b["wins"],
                      "losses": b["losses"]} for d, b in days.items()],
            "weeks": [{"week_start": d.isoformat(), "pnl": money(b["pnl"]), "trades": b["trades"]} for d, b in weeks.items()],
            "months": [{"month": m, "pnl": money(b["pnl"]), "trades": b["trades"]} for m, b in months.items()],
        },
        "charts": {"daily": cumulative_series},
    }


def today_pnl(trades: Iterable[Trade], today: date) -> dict[str, Any]:
    """Net P&L of saved trades closed on the account's calendar 'today' (as of the last sync)."""
    todays = [t for t in trades if t.trade_date == today]
    return {"date": today.isoformat(), "pnl": money(sum((t.net_pnl for t in todays), ZERO)), "trades": len(todays)}
