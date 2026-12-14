"""Funded daily-loss capacity for NEW entries, anchored on the broker's verified day P&L.

Why: the stored daily baseline is the first verified balance/equity observed after the funded
rule-day reset. When nothing observed the account at the reset (no running deployment, a
deployment created mid-day, worker downtime), that first observation can come after losses were
already taken, so `equity - floor` overstates what is left for the day.

TradeLocker /state reports the broker's own day P&L: todayNet == todayGross - todayFees (realized,
fees already included once; the balance moves by todayNet). For the current rule day:

    broker_day_start_balance = verified balance - todayNet
    broker floor            = live_daily_floor(mode, start = broker_day_start_balance)
    entry floor             = max(observed rule-day floor, broker floor)      # stricter only
    remaining (for entry)   = verified equity - entry floor                    # floating P&L inside equity

This is used ONLY to size/authorize new risk. Breach detection and protection keep the observed
rule-day floor: the broker's day boundary is not proven to equal the profile's reset time, and a
stricter floor there could force-close positions on a false breach. If the broker day starts before
the rule reset, entry capacity can only be smaller (never larger) until the broker day rolls.
A rule with one fixed reference per day (HIGHER_OF_BALANCE_EQUITY) uses only that reference: it was
verified against broker history for the firm's own reset, and the broker's day P&L never replaces it.
Nothing here writes; nothing here is used by STANDARD deployments.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...core.config import settings
from .account_snapshot_service import snapshot_from_metadata
from .funded_daily_rule import HIGHER_OF_BALANCE_EQUITY, live_daily_floor

BROKER_DAY_SOURCE = "BROKER_DAY_NET_PNL"


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _reset(tz_name: str | None, reset_text: str | None) -> tuple[ZoneInfo, time]:
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid funded rule timezone: {tz_name}") from exc
    hh, mm = [int(x) for x in str(reset_text or "00:00")[:5].split(":", 1)]
    return tz, time(hour=hh, minute=mm)


def rule_day_of(moment: datetime, tz_name: str | None, reset_text: str | None) -> date:
    tz, reset = _reset(tz_name, reset_text)
    local = moment.astimezone(tz)
    return local.date() - timedelta(days=1) if local.time() < reset else local.date()


def rule_day_window(rule_day: date, tz_name: str | None, reset_text: str | None) -> tuple[datetime, datetime]:
    """[start, end) of a funded rule day, in UTC."""
    tz, reset = _reset(tz_name, reset_text)
    start = datetime.combine(rule_day, reset, tzinfo=tz)
    end = datetime.combine(rule_day + timedelta(days=1), reset, tzinfo=tz)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def broker_day_baseline(meta: Any, *, tz_name: str | None, reset_text: str | None, now: datetime | None = None,
                        max_age_seconds: int | None = None) -> dict[str, Any] | None:
    """Broker-verified start-of-day balance for the CURRENT rule day, or None when not provable.

    Requires a stored account snapshot that is fresh, taken inside the current rule day, and carries
    a verified balance plus the broker's realized day P&L (net of fees).
    """
    now = now or datetime.now(timezone.utc)
    snap = snapshot_from_metadata(meta)
    if not snap:
        return None
    taken = _parse(snap.get("snapshot_at"))
    balance, net = _dec(snap.get("balance")), _dec(snap.get("today_net_pnl"))
    if taken is None or balance is None or net is None or balance <= 0:
        return None
    stale = int(max_age_seconds or getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300)
    if (now - taken).total_seconds() > stale or taken > now + timedelta(minutes=2):
        return None
    if rule_day_of(taken, tz_name, reset_text) != rule_day_of(now, tz_name, reset_text):
        return None
    return {
        "start_balance": balance - net,
        "balance": balance,
        "equity": _dec(snap.get("account_equity")),
        "today_net_pnl": net,
        "today_gross_pnl": _dec(snap.get("today_gross_pnl")),
        "today_fees": _dec(snap.get("today_fees")),
        "open_pnl": _dec(snap.get("open_gross_pnl")),
        "snapshot_at": taken.isoformat(),
        "pnl_day_boundary": snap.get("pnl_day_boundary"),
        "source": BROKER_DAY_SOURCE,
    }


def entry_daily_floor(*, mode: Any, initial_balance: Any, drawdown_pct: Any, observed_floor: Decimal | None,
                      broker_baseline: dict[str, Any] | None) -> tuple[Decimal | None, str]:
    """(floor used for NEW entries, source). Never lower than the observed rule-day floor."""
    if observed_floor is None:
        return None, "UNINITIALIZED"
    if not broker_baseline or mode is None or drawdown_pct is None or str(mode).upper() == HIGHER_OF_BALANCE_EQUITY:
        return observed_floor, "OBSERVED_RULE_DAY_BASELINE"
    start = broker_baseline["start_balance"]
    broker_floor = live_daily_floor(mode, initial_balance=initial_balance, start_balance=start,
                                    start_equity=start, drawdown_pct=drawdown_pct)
    if broker_floor > observed_floor:
        return broker_floor, BROKER_DAY_SOURCE
    return observed_floor, "OBSERVED_RULE_DAY_BASELINE"


def daily_capacity_breakdown(*, mode: Any, initial_balance: Any, drawdown_pct: Any, equity: Any,
                             observed_floor: Decimal | None, broker_baseline: dict[str, Any] | None,
                             safety_buffer_pct: Any = None) -> dict[str, Any]:
    """Explainable numbers for UI/diagnostics: allowance, day loss, remaining, after buffer."""
    floor, source = entry_daily_floor(mode=mode, initial_balance=initial_balance, drawdown_pct=drawdown_pct,
                                      observed_floor=observed_floor, broker_baseline=broker_baseline)
    eq = _dec(equity)
    initial, pct = _dec(initial_balance), _dec(drawdown_pct)
    allowance = initial * pct if initial is not None and pct is not None and str(mode).upper() == "STATIC_INITIAL_BALANCE" else None
    if floor is not None and pct is not None and str(mode).upper() == HIGHER_OF_BALANCE_EQUITY:
        allowance = floor / (Decimal("1") - pct) - floor   # % of the day's reference
    start = None if floor is None or allowance is None else floor + allowance
    remaining = None if floor is None or eq is None else max(Decimal("0"), eq - floor)
    buffer = _dec(safety_buffer_pct) or Decimal("0")
    return {
        "daily_drawdown_mode": mode, "daily_allowance": allowance, "rule_day_start_equity": start,
        "rule_day_loss": None if start is None or eq is None else max(Decimal("0"), start - eq),
        "entry_floor": floor, "floor_source": source, "observed_floor": observed_floor,
        "remaining_daily_capacity": remaining, "safety_buffer_pct": buffer,
        "remaining_after_buffer": None if remaining is None else remaining * (Decimal("1") - buffer),
        "broker_day": broker_baseline,
    }


async def funded_daily_views(db, rows, *, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """Read-only funded rule-day view per broker account that has a funded account state."""
    from sqlalchemy import select
    from ...db.models import FundedBrokerAccountState
    from .funded_account_state_service import daily_floor_of, daily_mode_of
    now = now or datetime.now(timezone.utc)
    by_id = {str(r.id): r for r in rows}
    if not by_id:
        return {}
    try:
        states = (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id.in_(list(by_id))))).scalars().all()
    except Exception:
        await db.rollback()
        return {}
    out: dict[str, dict[str, Any]] = {}
    for st in states:
        row = by_id.get(str(st.broker_account_id))
        if row is None:
            continue
        rules = st.phase_rules_snapshot or {}
        try:
            current_day = rule_day_of(now, st.rule_timezone, st.daily_reset_time)
            start, end = rule_day_window(current_day, st.rule_timezone, st.daily_reset_time)
            baseline = broker_day_baseline(row.metadata_json, tz_name=st.rule_timezone,
                                           reset_text=st.daily_reset_time, now=now)
        except ValueError:
            continue
        observed = daily_floor_of(st) if st.daily_rule_date == current_day else None
        equity = (baseline or {}).get("equity") or _dec(st.last_verified_equity)
        if observed is None and baseline:
            # Observed baseline not captured yet for this rule day: show the broker-anchored floor only.
            observed = live_daily_floor(daily_mode_of(st), initial_balance=st.initial_account_size,
                                        start_balance=baseline["start_balance"], start_equity=baseline["start_balance"],
                                        drawdown_pct=rules.get("daily_drawdown_pct"))
        view = daily_capacity_breakdown(mode=daily_mode_of(st), initial_balance=st.initial_account_size,
                                        drawdown_pct=rules.get("daily_drawdown_pct"), equity=equity,
                                        observed_floor=observed, broker_baseline=baseline)
        view.update({
            "status": st.status, "rule_date": current_day.isoformat(), "rule_timezone": st.rule_timezone or "UTC",
            "daily_reset_time": st.daily_reset_time or "00:00", "rule_day_start_at": start.isoformat(),
            "rule_day_end_at": end.isoformat(), "observed_baseline_equity": _dec(st.daily_baseline_equity)
            if st.daily_rule_date == current_day else None,
            "observed_baseline_at": st.daily_baseline_at.isoformat() if st.daily_baseline_at and st.daily_rule_date == current_day else None,
            "max_loss_floor": _dec(st.max_loss_floor),
            "remaining_max_capacity": None if equity is None or st.max_loss_floor is None else max(Decimal("0"), equity - _dec(st.max_loss_floor)),
            "last_verified_at": st.broker_snapshot_at.isoformat() if st.broker_snapshot_at else None,
        })
        out[str(st.broker_account_id)] = view
    return out
