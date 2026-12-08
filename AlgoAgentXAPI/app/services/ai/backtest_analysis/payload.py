"""Deterministic, compact analysis input for one completed backtest (Phase 4).

Everything the model may talk about is computed here, server-side, from the stored metrics row
and the saved trades. The result is a flat ``facts`` map of stable keys (``side.long.win_rate_pct``,
``exit.SL.net_pnl`` ...). The model must cite these keys as evidence, and the server checks every
cited key and value against this map, so a finding can only rest on numbers that really exist.

Deliberately NOT included: candles, trade-level rows, prices, strategy code/description, free-text
trade reasons, user/account identifiers, broker data or anything that looks like a credential.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from typing import Any, Iterable, Optional

from app.utils.timezone import ensure_utc, to_kolkata

PROMPT_VERSION = "bt-analysis-v1"

MIN_TRADES_FOR_ANALYSIS = 5  # below this an analysis is refused (nothing meaningful to say)
INSUFFICIENT_SAMPLE_TRADES = 30  # below this: explicit "insufficient sample" warning, confidence capped low
LIMITED_SAMPLE_TRADES = 100  # below this: "limited sample" warning, confidence capped medium
MIN_SUBGROUP_TRADES = 20  # side / exit-type / weekday buckets smaller than this are flagged
MAX_EXIT_TYPES = 8
MAX_MONTHS = 24
MAX_TRADES_LOADED = 20000

RUNTIME_SECTIONS = ("risk", "sl_tp", "execution", "trade_management", "strategy_params")
_MAX_SETTINGS_PER_SECTION = 25
_SAFE_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
_SENSITIVE_KEY = re.compile(
    r"key|token|secret|pass(word|wd)?|credential|auth|account|login|email|phone|webhook|url|api|broker|user",
    re.IGNORECASE,
)
_SAFE_LABEL = re.compile(r"[^A-Za-z0-9 ._/+:-]")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass
class BacktestContext:
    """What the loader read for one owned backtest (no secrets, no candles)."""

    backtest_id: str
    status: str
    currency: str
    strategy_name: Optional[str] = None
    instrument: Optional[str] = None
    timeframe: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    metrics: dict[str, Any] = field(default_factory=dict)
    runtime_config: Optional[dict[str, Any]] = None
    trades: list[dict[str, Any]] = field(default_factory=list)
    trades_truncated: bool = False


@dataclass(frozen=True)
class AnalysisInput:
    payload: dict[str, Any]
    facts: dict[str, Any]
    sample: dict[str, Any]
    fingerprint: str
    trade_count: int


# ------------------------------------------------------------------ small helpers

def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _money(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 2)


def _ratio(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 3)


def _pct(part: float, whole: float) -> Optional[float]:
    return round(100.0 * part / whole, 2) if whole else None


def _label(value: Any, limit: int = 60) -> Optional[str]:
    """Short, single-line, markup-free label (names reach the prompt as data only)."""
    if value is None:
        return None
    text = _SAFE_LABEL.sub("", str(value)).strip()
    return text[:limit] or None


def _profit_factor(gross_profit: float, gross_loss: float) -> Optional[float]:
    return _ratio(gross_profit / abs(gross_loss)) if gross_loss < 0 else None


def _side(value: Any) -> str:
    side = str(value or "").strip().upper()
    if side in {"LONG", "BUY", "B"}:
        return "long"
    if side in {"SHORT", "SELL", "S"}:
        return "short"
    return "unknown"


def _exit_type(value: Any) -> str:
    cleaned = re.sub(r"[^A-Z0-9_]", "_", str(value or "").strip().upper()).strip("_")
    return cleaned[:24] or "UNKNOWN"


def _max_streak(flags: Iterable[bool]) -> int:
    best = current = 0
    for flag in flags:
        current = current + 1 if flag else 0
        best = max(best, current)
    return best


# ------------------------------------------------------------------ trades

def normalise_trades(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Closed trades only (a PnL is required), sorted by close time."""
    trades = []
    for row in rows or []:
        pnl = _num(row.get("pnl"))
        if pnl is None:
            continue
        entry = ensure_utc(row.get("entry_time"))
        exit_ = ensure_utc(row.get("exit_time"))
        r_multiple = _num(row.get("r_multiple"))
        risk_amount = _num(row.get("risk_amount"))
        if r_multiple is None and risk_amount and risk_amount > 0:
            r_multiple = pnl / risk_amount
        trades.append({
            "pnl": pnl,
            "side": _side(row.get("side")),
            "exit_type": _exit_type(row.get("exit_type") or row.get("exit_reason")),
            "r": r_multiple,
            "entry": entry,
            "exit": exit_ or entry,
        })
    # Fully deterministic order (ties on close time must not depend on DB row order: the
    # fingerprint and the streak/drawdown facts would change between identical requests).
    trades.sort(key=lambda t: (
        t["exit"].timestamp() if t["exit"] else 0.0,
        t["entry"].timestamp() if t["entry"] else 0.0,
        t["pnl"], t["side"], t["exit_type"], t["r"] if t["r"] is not None else float("-inf"),
    ))
    return trades


def _group_stats(trades: list[dict[str, Any]], prefix: str, facts: dict[str, Any]) -> None:
    count = len(trades)
    if not count:
        return
    pnls = [t["pnl"] for t in trades]
    wins = sum(1 for p in pnls if p > 0)
    gross_profit = sum(p for p in pnls if p > 0)
    gross_loss = sum(p for p in pnls if p < 0)
    facts[f"{prefix}.trades"] = count
    facts[f"{prefix}.win_rate_pct"] = _pct(wins, count)
    facts[f"{prefix}.net_pnl"] = _money(sum(pnls))
    facts[f"{prefix}.avg_pnl"] = _money(sum(pnls) / count)
    facts[f"{prefix}.profit_factor"] = _profit_factor(gross_profit, gross_loss)
    rs = [t["r"] for t in trades if t["r"] is not None]
    facts[f"{prefix}.avg_r"] = _ratio(sum(rs) / len(rs)) if rs else None


def _trade_facts(trades: list[dict[str, Any]], initial_capital: Optional[float], facts: dict[str, Any]) -> None:
    pnls = [t["pnl"] for t in trades]
    count = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit, gross_loss = sum(wins), sum(losses)
    facts["trades.count"] = count
    facts["trades.wins"] = len(wins)
    facts["trades.losses"] = len(losses)
    facts["trades.breakeven"] = count - len(wins) - len(losses)
    facts["trades.win_rate_pct"] = _pct(len(wins), count)
    facts["trades.gross_profit"] = _money(gross_profit)
    facts["trades.gross_loss"] = _money(gross_loss)
    facts["trades.net_pnl"] = _money(sum(pnls))
    facts["trades.profit_factor"] = _profit_factor(gross_profit, gross_loss)
    facts["trades.expectancy"] = _money(sum(pnls) / count) if count else None
    facts["trades.avg_win"] = _money(gross_profit / len(wins)) if wins else None
    facts["trades.avg_loss"] = _money(gross_loss / len(losses)) if losses else None
    facts["trades.largest_win"] = _money(max(wins)) if wins else None
    facts["trades.largest_loss"] = _money(min(losses)) if losses else None
    if wins and losses:
        facts["trades.payoff_ratio"] = _ratio((gross_profit / len(wins)) / abs(gross_loss / len(losses)))
    facts["trades.max_consecutive_wins"] = _max_streak(p > 0 for p in pnls)
    facts["trades.max_consecutive_losses"] = _max_streak(p < 0 for p in pnls)

    # Closed-trade equity drawdown (independent of the stored engine metric, which may be mark-to-market).
    equity = peak = initial_capital or 0.0
    max_dd = max_dd_pct = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        drawdown = peak - equity
        max_dd = max(max_dd, drawdown)
        if peak > 0:
            max_dd_pct = max(max_dd_pct, 100.0 * drawdown / peak)
    facts["trades.max_drawdown_closed"] = _money(max_dd)
    if initial_capital:
        facts["trades.max_drawdown_closed_pct"] = round(max_dd_pct, 2)

    holds = [(t["exit"] - t["entry"]).total_seconds() / 60.0 for t in trades if t["entry"] and t["exit"] and t["exit"] >= t["entry"]]
    if holds:
        facts["trades.avg_holding_minutes"] = round(sum(holds) / len(holds), 1)
        facts["trades.median_holding_minutes"] = round(statistics.median(holds), 1)

    # R-multiple distribution.
    rs = [t["r"] for t in trades if t["r"] is not None]
    if rs:
        facts["r.trades_with_r"] = len(rs)
        facts["r.avg"] = _ratio(sum(rs) / len(rs))
        facts["r.median"] = _ratio(statistics.median(rs))
        facts["r.total"] = _ratio(sum(rs))
        facts["r.best"] = _ratio(max(rs))
        facts["r.worst"] = _ratio(min(rs))
        buckets = Counter(
            "le_minus_1" if r <= -1 else "minus_1_to_0" if r < 0 else "0_to_1" if r < 1 else "1_to_2" if r < 2 else "ge_2"
            for r in rs
        )
        for name in ("le_minus_1", "minus_1_to_0", "0_to_1", "1_to_2", "ge_2"):
            facts[f"r.bucket.{name}"] = buckets.get(name, 0)

    # Sides.
    by_side: dict[str, list] = defaultdict(list)
    for t in trades:
        by_side[t["side"]].append(t)
    for side in ("long", "short", "unknown"):
        _group_stats(by_side.get(side, []), f"side.{side}", facts)

    # Exit reasons (top N by count; the rest merged into OTHER).
    by_exit: dict[str, list] = defaultdict(list)
    for t in trades:
        by_exit[t["exit_type"]].append(t)
    ranked = sorted(by_exit.items(), key=lambda item: (-len(item[1]), item[0]))
    other: list = []
    for index, (name, group) in enumerate(ranked):
        if index < MAX_EXIT_TYPES:
            _group_stats(group, f"exit.{name}", facts)
        else:
            other.extend(group)
    _group_stats(other, "exit.OTHER", facts)

    # Entry hour and weekday (Asia/Kolkata, the platform display timezone).
    by_hour: dict[int, list] = defaultdict(list)
    by_weekday: dict[str, list] = defaultdict(list)
    for t in trades:
        local = to_kolkata(t["entry"] or t["exit"])
        if local is None:
            continue
        by_hour[local.hour].append(t)
        by_weekday[WEEKDAYS[local.weekday()]].append(t)
    for hour in sorted(by_hour):
        _group_stats(by_hour[hour], f"hour_ist.{hour:02d}", facts)
    for day in WEEKDAYS:
        _group_stats(by_weekday.get(day, []), f"weekday.{day}", facts)


def _daily_facts(trades: list[dict[str, Any]], facts: dict[str, Any]) -> None:
    days: dict[str, dict[str, float]] = {}
    for t in trades:
        local = to_kolkata(t["exit"] or t["entry"])
        if local is None:
            continue
        day = days.setdefault(local.date().isoformat(), {"pnl": 0.0, "trades": 0})
        day["pnl"] += t["pnl"]
        day["trades"] += 1
    if not days:
        return
    ordered = sorted(days.items())
    pnls = [d["pnl"] for _, d in ordered]
    facts["days.count"] = len(ordered)
    facts["days.profitable"] = sum(1 for p in pnls if p > 0)
    facts["days.losing"] = sum(1 for p in pnls if p < 0)
    facts["days.win_rate_pct"] = _pct(facts["days.profitable"], len(ordered))
    facts["days.avg_pnl"] = _money(sum(pnls) / len(pnls))
    best = max(ordered, key=lambda item: item[1]["pnl"])
    worst = min(ordered, key=lambda item: item[1]["pnl"])
    facts["days.best_date"], facts["days.best_pnl"] = best[0], _money(best[1]["pnl"])
    facts["days.worst_date"], facts["days.worst_pnl"] = worst[0], _money(worst[1]["pnl"])
    facts["days.max_consecutive_losing_days"] = _max_streak(p < 0 for p in pnls)
    facts["days.max_trades_per_day"] = int(max(d["trades"] for _, d in ordered))
    if len(pnls) > 1:
        facts["days.pnl_stdev"] = _money(statistics.pstdev(pnls))

    months: dict[str, dict[str, float]] = {}
    for key, day in ordered:
        month = months.setdefault(key[:7], {"pnl": 0.0, "trades": 0})
        month["pnl"] += day["pnl"]
        month["trades"] += day["trades"]
    facts["months.count"] = len(months)
    facts["months.profitable"] = sum(1 for m in months.values() if m["pnl"] > 0)
    for key in sorted(months)[-MAX_MONTHS:]:
        facts[f"month.{key}.net_pnl"] = _money(months[key]["pnl"])
        facts[f"month.{key}.trades"] = int(months[key]["trades"])


def sanitise_runtime_settings(runtime_config: Any) -> dict[str, Any]:
    """Whitelisted, scalar-only runtime settings (``settings.<section>.<key>``)."""
    out: dict[str, Any] = {}
    if not isinstance(runtime_config, dict):
        return out
    for section in RUNTIME_SECTIONS:
        values = runtime_config.get(section)
        if not isinstance(values, dict):
            continue
        kept = 0
        for key in sorted(values):
            if kept >= _MAX_SETTINGS_PER_SECTION:
                break
            if not isinstance(key, str) or not _SAFE_KEY.match(key) or _SENSITIVE_KEY.search(key):
                continue
            value = values[key]
            if isinstance(value, bool):
                pass
            elif isinstance(value, (int, float)):
                if not math.isfinite(float(value)):
                    continue
                value = round(float(value), 6) if isinstance(value, float) else value
            elif isinstance(value, str):
                value = _label(value, 40)
                if value is None:
                    continue
            else:
                continue  # nested structures, lists and None are not sent
            out[f"settings.{section}.{key}"] = value
            kept += 1
    return out


# ------------------------------------------------------------------ sample size

def assess_sample(facts: dict[str, Any]) -> dict[str, Any]:
    count = int(facts.get("trades.count") or 0)
    if count < MIN_TRADES_FOR_ANALYSIS:
        level = "too_small"
    elif count < INSUFFICIENT_SAMPLE_TRADES:
        level = "insufficient"
    elif count < LIMITED_SAMPLE_TRADES:
        level = "limited"
    else:
        level = "adequate"
    warnings: list[str] = []
    if level in {"too_small", "insufficient"}:
        warnings.append(
            f"Insufficient sample: only {count} closed trades (fewer than {INSUFFICIENT_SAMPLE_TRADES}). "
            "Results can be driven by chance; treat every finding as a weak hypothesis."
        )
    elif level == "limited":
        warnings.append(
            f"Limited sample: {count} closed trades (fewer than {LIMITED_SAMPLE_TRADES}). "
            "Findings need confirmation on more data before relying on them."
        )
    small = [
        f"{side} ({facts[f'side.{side}.trades']} trades)"
        for side in ("long", "short")
        if 0 < int(facts.get(f"side.{side}.trades") or 0) < MIN_SUBGROUP_TRADES
    ]
    if small:
        warnings.append(f"Small side sub-sample: {', '.join(small)}. Side comparisons are unreliable.")
    days = int(facts.get("days.count") or 0)
    if 0 < days < 20:
        warnings.append(f"Only {days} trading days are covered; daily and weekday patterns are unreliable.")
    if int(facts.get("months.count") or 0) == 1:
        warnings.append("The backtest covers a single calendar month; market-regime dependence cannot be judged.")
    confidence_cap = {"too_small": "low", "insufficient": "low", "limited": "medium", "adequate": "high"}[level]
    return {
        "level": level,
        "trade_count": count,
        "eligible": level != "too_small",
        "min_trades_required": MIN_TRADES_FOR_ANALYSIS,
        "confidence_cap": confidence_cap,
        "warnings": warnings,
    }


# ------------------------------------------------------------------ assembly

_METRIC_FACTS = {
    "initial_capital": _money,
    "final_capital": _money,
    "net_profit": _money,
    "return_pct": lambda v: None if v is None else round(v, 2),
    "max_drawdown": _ratio,
    "sharpe_ratio": _ratio,
    "sortino_ratio": _ratio,
    "calmar_ratio": _ratio,
    "win_rate": lambda v: None if v is None else round(v, 2),
    "profit_factor": _ratio,
    "expectancy": _money,
    "avg_win": _money,
    "avg_loss": _money,
    "total_trades": lambda v: None if v is None else int(v),
    "winning_trades": lambda v: None if v is None else int(v),
    "losing_trades": lambda v: None if v is None else int(v),
}


def fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps({"prompt_version": PROMPT_VERSION, "payload": payload}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Optional breakdowns dropped (in this order) when the payload would exceed the input budget.
_TRIM_ORDER = ("hour_ist.", "month.", "weekday.", "exit.")


def build_analysis_input(ctx: BacktestContext, *, max_chars: Optional[int] = None) -> AnalysisInput:
    facts: dict[str, Any] = {
        "context.currency": _label(ctx.currency, 8),
        "context.instrument": _label(ctx.instrument),
        "context.timeframe": _label(ctx.timeframe, 16),
        "context.start_date": _label(ctx.start_date, 10),
        "context.end_date": _label(ctx.end_date, 10),
        "context.strategy": _label(ctx.strategy_name),
    }
    for key, convert in _METRIC_FACTS.items():
        facts[f"metrics.{key}"] = convert(_num(ctx.metrics.get(key)))

    trades = normalise_trades(ctx.trades)
    if trades:
        _trade_facts(trades, _num(ctx.metrics.get("initial_capital")), facts)
        _daily_facts(trades, facts)
    else:
        facts["trades.count"] = 0
    facts.update(sanitise_runtime_settings(ctx.runtime_config))

    unavailable = sorted(key for key, value in facts.items() if value is None)
    facts = {key: value for key, value in facts.items() if value is not None}
    sample = assess_sample(facts)

    notes = [
        "metrics.* are the engine's stored results; trades.*, r.*, side.*, exit.*, hour_ist.*, weekday.*, days.*, month.* are recomputed from saved closed trades.",
        "metrics.max_drawdown is as stored by the engine (unit not guaranteed); trades.max_drawdown_closed* uses closed-trade equity only.",
        "Times are Asia/Kolkata. Amounts are in context.currency.",
    ]
    if ctx.trades_truncated:
        notes.append(f"Only the first {MAX_TRADES_LOADED} trades were analysed.")
    if not any(key.startswith("settings.") for key in facts):
        notes.append("No runtime settings snapshot is available for this backtest.")

    payload = {
        "facts": facts,
        "unavailable_metrics": unavailable,
        "sample_size": {k: sample[k] for k in ("level", "trade_count", "confidence_cap", "warnings")},
        "notes": notes,
    }
    if max_chars:
        for prefix in _TRIM_ORDER:
            if len(json.dumps(payload, separators=(",", ":"), default=str)) <= max_chars:
                break
            for key in [k for k in facts if k.startswith(prefix)]:
                del facts[key]
            notes.append(f"{prefix}* breakdown omitted to keep the request small.")
    return AnalysisInput(payload=payload, facts=facts, sample=sample, fingerprint=fingerprint(payload), trade_count=sample["trade_count"])
