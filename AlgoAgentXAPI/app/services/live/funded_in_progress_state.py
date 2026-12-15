"""Automatic funded account state from verified broker history (read-only).

The values an in-progress funded account needs (today's start balance/equity, historical
high-water values, completed trading/qualifying days) are derived from the broker's own
records, never guessed:

* History is trusted only if it is complete AND reconciles: profile initial size + the sum of
  every closed trade's netProfit must equal the current broker balance. That proves there were
  no deposits, withdrawals, resets or missing rows that the trade report cannot show.
* today_start_balance = current balance - net realized P&L (profit + commission + swap, i.e.
  netProfit, fees counted once) of closes at/after the profile's daily reset instant.
* today_start_equity is reconstructed only when no position was open across the reset instant
  (then equity == balance at that instant). Unrealized P&L at the reset is not in broker
  history and no reset-time equity snapshot is stored, so otherwise it is UNAVAILABLE.
* High-water balance is the running maximum of the reconciled balance path. High-water equity
  (intratrade peaks) is not recoverable from closed-trade history: UNAVAILABLE when required.
* Trading days follow the live account state (a rule day on which a new position opened);
  MIN_PROFIT_DAY qualification follows close_funded_day (traded and the day's net realized
  result >= initial size x minimum pct). Only phase-1 / instant histories can be scoped.

Anything that cannot be verified is reported in `missing` and the overall status is INCOMPLETE:
callers must fail closed. Nothing here places, modifies or cancels orders.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .funded_open_charges import LEDGER_KEY, Base, explained, ledger

logger = logging.getLogger(__name__)

AUTO_DERIVATION_BROKERS = frozenset({"TRADELOCKER"})
TRAILING_BALANCE_MODES = frozenset({"TRAILING_BALANCE", "HIGH_WATER_MARK"})
TRAILING_EQUITY_MODES = frozenset({"TRAILING_EQUITY", "HIGH_WATER_MARK"})
RECONCILE_TOLERANCE = Decimal("0.01")
SOURCE = "TRADELOCKER_BROKER_HISTORY"
DERIVED_KEYS = ("today_start_balance", "today_start_equity", "existing_high_water_balance",
                "existing_high_water_equity", "completed_trading_days", "completed_qualifying_days")


class InProgressHistoryError(ValueError):
    """Broker history rows that cannot be parsed; the whole history is then untrusted."""


@dataclass(frozen=True)
class StageRules:
    initial: Decimal
    currency: str
    timezone: str
    reset: str
    daily_mode: str
    max_mode: str
    qualifying_mode: str
    min_profit_pct: Decimal | None
    phase_number: int | None
    instant: bool


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _money(value: Decimal | None) -> str | None:
    return None if value is None else format(value.quantize(Decimal("0.01")), "f")


def _utc_ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _broker_snapshot_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def stage_rules(profile_snapshot: dict, phase_number: int | None) -> StageRules:
    """The same stage config the create-deployment validation uses (INSTANT: profile rules)."""
    profile = dict((profile_snapshot or {}).get("profile") or {})
    rules = dict(profile.get("rules_json") or {})
    instant = str(profile.get("challenge_type") or "").upper() == "INSTANT"
    if instant:
        stage = {**rules, **dict(profile.get("payout_config") or {})}
    else:
        stage = next((dict(p) for p in (profile_snapshot or {}).get("phases") or []
                      if int(p.get("phase_number") or 0) == int(phase_number or 0)), None)
        if stage is None:
            raise ValueError(f"Funded profile has no phase {phase_number}")
    initial = _dec(profile.get("account_size"))
    if initial is None or initial <= 0:
        raise ValueError("Funded profile account size must be greater than 0")
    from .funded_daily_rule import daily_clock, daily_mode
    tz_name, reset_text = daily_clock(profile_snapshot)
    return StageRules(
        initial=initial, currency=str(profile.get("account_currency") or "USD").upper(),
        timezone=tz_name, reset=reset_text,
        daily_mode=daily_mode(profile_snapshot, stage.get("daily_drawdown_mode")),
        max_mode=str(stage.get("max_drawdown_mode") or "").upper(),
        qualifying_mode=str(stage.get("qualifying_day_mode") or "ANY_TRADE_DAY").upper(),
        min_profit_pct=_dec(stage.get("minimum_qualifying_day_profit_pct")),
        phase_number=None if instant else int(phase_number or 1), instant=instant,
    )


def rule_window(now: datetime, tz_name: str, reset_text: str) -> tuple[date, datetime]:
    """(current funded rule day, its reset instant in UTC) — same convention as rule_date_for."""
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid funded rule timezone: {tz_name}") from exc
    try:
        hh, mm = [int(x) for x in str(reset_text or "00:00")[:5].split(":", 1)]
        reset = time(hour=hh, minute=mm)
    except Exception as exc:
        raise ValueError(f"Invalid funded daily_reset_time: {reset_text}") from exc
    local = now.astimezone(tz)
    day = local.date() - timedelta(days=1) if local.time() < reset else local.date()
    return day, datetime.combine(day, reset, tzinfo=tz).astimezone(timezone.utc)


def _rule_day(moment: datetime, tz_name: str, reset_text: str) -> date:
    return rule_window(moment, tz_name, reset_text)[0]


def _parse_closed(rows: list[dict]) -> list[dict]:
    """Normalize closed rows and de-duplicate by broker closeTradeId.

    Repeated pages/response rows must not double-count P&L or qualifying days. An
    identical duplicate is ignored; conflicting values for the same broker ID make
    the history untrusted rather than choosing one copy.
    """
    parsed_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise InProgressHistoryError("closed-trade history contains a non-object row")
        close_id = str(row.get("closeTradeId") or "").strip()
        if not close_id:
            raise InProgressHistoryError("closed trade row has no broker closeTradeId")
        try:
            open_ms, close_ms = int(row["openMilliseconds"]), int(row["closeMilliseconds"])
            net, profit = Decimal(str(row["netProfit"])), Decimal(str(row["profit"]))
            commission = Decimal(str(row.get("commission") or "0"))
            swap = Decimal(str(row.get("swap") or "0"))
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise InProgressHistoryError(f"closed trade {close_id} has unparseable values") from exc
        if not all(value.is_finite() for value in (net, profit, commission, swap)):
            raise InProgressHistoryError(f"closed trade {close_id} contains a non-finite financial value")
        if open_ms <= 0 or close_ms < open_ms:
            raise InProgressHistoryError(f"closed trade {close_id} has invalid open/close timestamps")
        if profit + commission + swap != net:
            raise InProgressHistoryError(f"closed trade {close_id}: netProfit != profit + commission + swap")
        position_id = str(row.get("positionId") or close_id).strip()
        item = {"id": close_id, "position_id": position_id, "open_ms": open_ms,
                "close_ms": close_ms, "net": net, "commission": commission}
        previous = parsed_by_id.get(close_id)
        if previous is not None:
            if previous != item:
                raise InProgressHistoryError(f"duplicate closeTradeId {close_id} has conflicting broker values")
            continue
        parsed_by_id[close_id] = item
    parsed = list(parsed_by_id.values())
    parsed.sort(key=lambda r: (r["close_ms"], r["id"]))
    return parsed


def _parse_open(rows: list[dict]) -> list[dict]:
    """Normalize current open positions, deduplicating by broker position ID."""
    parsed_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise InProgressHistoryError("open-position snapshot contains a non-object row")
        position_id = str(row.get("id") or "").strip()
        if not position_id:
            raise InProgressHistoryError("open position has no broker position ID")
        raw = row.get("openDate")
        try:
            open_ms = int(Decimal(str(raw)))
        except (TypeError, ValueError, InvalidOperation) as exc:
            raise InProgressHistoryError(f"open position {position_id} has no parseable openDate") from exc
        if open_ms <= 0:
            raise InProgressHistoryError(f"open position {position_id} has an invalid openDate")
        item = {"position_id": position_id, "open_ms": open_ms}
        previous = parsed_by_id.get(position_id)
        if previous is not None and previous != item:
            raise InProgressHistoryError(f"duplicate open position {position_id} has conflicting broker values")
        parsed_by_id[position_id] = item
    return list(parsed_by_id.values())


def _field(value: Any, status: str, source: str, *, required: bool, detail: str | None = None) -> dict:
    return {"value": value, "status": status, "source": source, "required": required, "detail": detail}


def compute_in_progress_state(*, closed_rows: list[dict], open_rows: list[dict], history_complete: bool,
                              balance: Any, equity: Any, currency: str | None, rules: StageRules,
                              now: datetime, synced_at: datetime) -> dict:
    """Pure derivation (unit-testable). Returns fields, values, missing and an overall status."""
    bal, eq = _dec(balance), _dec(equity)
    rule_day, start = rule_window(now, rules.timezone, rules.reset)
    start_ms = int(start.timestamp() * 1000)
    fields: dict[str, dict] = {}
    missing: list[dict] = []
    history_issue: str | None = None
    closed: list[dict] = []
    opened: list[dict] = []

    if bal is None or bal <= 0:
        history_issue = "The broker returned no positive balance"
    elif str(currency or "").upper() != rules.currency:
        history_issue = f"Broker currency {currency or 'UNKNOWN'} does not match profile currency {rules.currency}"
    elif not history_complete:
        history_issue = "TradeLocker closed-trade history was not read completely (page cap reached)"
    else:
        try:
            closed, opened = _parse_closed(closed_rows), _parse_open(open_rows)
        except InProgressHistoryError as exc:
            history_issue = f"TradeLocker history is not usable: {exc}"

    total_net = sum((r["net"] for r in closed), Decimal("0"))
    expected = rules.initial + total_net
    diff = (bal - expected) if bal is not None else None
    # Commission and swap of a position still open are in the balance but not yet in any closed trade.
    reconciled = history_issue is None and diff is not None and explained(diff, open_rows if opened else (), now)
    open_charges = diff if reconciled and abs(diff) > RECONCILE_TOLERANCE else Decimal("0")
    if history_issue is None and not reconciled:
        history_issue = (f"Closed-trade history does not reconcile to the broker balance: initial {_money(rules.initial)} "
                         f"+ net realized {_money(total_net)} = {_money(expected)}, broker balance {_money(bal)} "
                         f"(difference {_money(diff)}). Deposits, withdrawals, resets or missing history cannot be excluded")
    reconciliation = {"initial_account_size": _money(rules.initial), "closed_trades": len(closed),
                      "net_realized_total": _money(total_net), "expected_balance": _money(expected),
                      "broker_balance": _money(bal), "difference": _money(diff), "reconciled": reconciled,
                      "history_complete": bool(history_complete)}

    def unavailable(key: str, reason: str, *, required: bool = True):
        fields[key] = _field(None, "UNAVAILABLE", SOURCE, required=required, detail=reason)
        if required:
            missing.append({"field": key, "reason": reason})

    # ---- today_start_balance / today_start_equity
    since = [r for r in closed if r["close_ms"] >= start_ms]
    start_balance = None
    if not reconciled:
        unavailable("today_start_balance", history_issue)
        unavailable("today_start_equity", history_issue)
    else:
        day_net = sum((r["net"] for r in since), Decimal("0"))
        start_balance = bal - day_net + sum((r["commission"] for r in since if r["open_ms"] < start_ms), Decimal("0"))
        if not any(p["open_ms"] < start_ms for p in opened):
            start_balance -= open_charges  # charged on positions opened after the reset
        if start_balance <= 0:
            unavailable("today_start_balance", "Derived start balance is not positive")
            unavailable("today_start_equity", "Derived start balance is not positive")
            start_balance = None
        else:
            fields["today_start_balance"] = _field(
                _money(start_balance), "VERIFIED", SOURCE, required=True,
                detail=(f"Broker balance {_money(bal)} minus net realized P&L {_money(day_net)} "
                        f"(profit + commission + swap; fees {_money(sum((r['commission'] for r in since), Decimal('0')))} counted once) "
                        f"of {len(since)} close(s) since the reset at {start.isoformat()}"))
            across = sorted({r["position_id"] for r in closed if r["open_ms"] < start_ms <= r["close_ms"]}
                            | {p["position_id"] for p in opened if p["open_ms"] < start_ms})
            equity_baseline_required = rules.daily_mode != "START_OF_DAY_BALANCE"
            if across:
                reason = (f"{len(across)} position(s) were open across the daily reset at {start.isoformat()} "
                          f"({', '.join(across[:5])}); their unrealized P&L at that instant is not in broker history "
                          "and no reset-time equity snapshot is stored")
                if equity_baseline_required:
                    unavailable("today_start_equity", reason)
                else:
                    fields["today_start_equity"] = _field(
                        None, "NOT_REQUIRED", SOURCE, required=False,
                        detail=reason + "; the selected START_OF_DAY_BALANCE rule does not use reset-time equity")
            else:
                fields["today_start_equity"] = _field(
                    _money(start_balance), "VERIFIED", SOURCE + "_FLAT_AT_RESET", required=equity_baseline_required,
                    detail=(f"No position was open at the reset instant {start.isoformat()} (checked {len(closed)} closed "
                            f"trade(s) and {len(opened)} open position(s)), so equity equalled the start balance"))

    # ---- high-water balance / equity
    phase_scoped = rules.instant or rules.phase_number == 1
    scope_issue = None if phase_scoped else (
        f"Phase {rules.phase_number} start is not recorded in broker history, so phase-scoped history cannot be separated")
    hwb_required = rules.max_mode in TRAILING_BALANCE_MODES
    if not reconciled or scope_issue:
        unavailable("existing_high_water_balance", history_issue or scope_issue, required=hwb_required)
        if not hwb_required:
            fields["existing_high_water_balance"]["status"] = "NOT_REQUIRED"
    else:
        running = high = rules.initial
        for r in closed:
            running += r["net"]
            high = max(high, running)
        fields["existing_high_water_balance"] = _field(
            _money(high), "VERIFIED" if hwb_required else "NOT_REQUIRED", SOURCE, required=hwb_required,
            detail=f"Running maximum of the reconciled balance path over {len(closed)} close(s)"
                   + ("" if hwb_required else f"; not used by the {rules.max_mode} maximum-drawdown rule"))
    hwe_required = rules.max_mode in TRAILING_EQUITY_MODES
    if hwe_required:
        # A genuinely untouched account has no unobserved intratrade peak: complete
        # empty history, no open positions and balance/equity still equal to the
        # funded starting size prove the current equity is the historical high.
        fresh_flat = (reconciled and not closed and not opened and bal is not None and eq is not None
                      and abs(bal - rules.initial) <= RECONCILE_TOLERANCE
                      and abs(eq - bal) <= RECONCILE_TOLERANCE)
        if fresh_flat:
            fields["existing_high_water_equity"] = _field(
                _money(max(rules.initial, eq)), "VERIFIED", SOURCE + "_FRESH_FLAT_ACCOUNT", required=True,
                detail="Complete broker history is empty, no positions are open, and balance equals equity at the funded starting size")
        else:
            unavailable("existing_high_water_equity",
                        "Intratrade equity peaks are not in TradeLocker closed-trade history and AlgoAgentX stores only "
                        "the latest equity snapshot, not a continuous equity history")
    else:
        fields["existing_high_water_equity"] = _field(None, "NOT_REQUIRED", SOURCE, required=False,
                                                      detail=f"Not used by the {rules.max_mode} maximum-drawdown rule")

    # ---- trading / qualifying days
    today_traded = None
    values_traded_rule_dates: list[str] = []
    values_qualifying_rule_dates: list[str] = []
    closed_trade_days: dict | None = None
    if not reconciled or (scope_issue and closed):
        # Day counts are qualification reporting. When only they are unavailable (a later phase whose start
        # is not in the history), the financial derivation stays usable and the days are UNVERIFIED.
        reason = history_issue or scope_issue
        unavailable("completed_trading_days", reason, required=not reconciled)
        unavailable("completed_qualifying_days", reason, required=not reconciled)
    else:
        # A trading day is a funded rule date with a CLOSED trade (broker exit time); open positions never count.
        traded_days = {_rule_day(_utc_ms(r["close_ms"]), rules.timezone, rules.reset) for r in closed}
        from .funded_trading_days import build_cache
        closed_trade_days = build_cache(closed, tz_name=rules.timezone, reset=rules.reset)
        past = sorted(d for d in traded_days if d < rule_day)
        today_traded = rule_day in traded_days
        values_traded_rule_dates = sorted(d.isoformat() for d in traded_days)
        fields["completed_trading_days"] = _field(
            len(past), "VERIFIED", SOURCE, required=True,
            detail=(f"Completed funded days before {rule_day.isoformat()} on which a trade closed "
                    f"({len(closed)} closed trade(s)); today traded: {'yes' if today_traded else 'no'}"))
        if rules.qualifying_mode == "MIN_PROFIT_DAY":
            if rules.min_profit_pct is None:
                unavailable("completed_qualifying_days", "Profile MIN_PROFIT_DAY rule has no minimum_qualifying_day_profit_pct")
            else:
                threshold = rules.initial * rules.min_profit_pct
                day_net: dict[date, Decimal] = {}
                for r in closed:
                    d = _rule_day(_utc_ms(r["close_ms"]), rules.timezone, rules.reset)
                    day_net[d] = day_net.get(d, Decimal("0")) + r["net"]
                qualifying = [d for d in past if day_net.get(d, Decimal("0")) >= threshold]
                values_qualifying_rule_dates = sorted(d.isoformat() for d in qualifying)
                fields["completed_qualifying_days"] = _field(
                    len(qualifying), "VERIFIED", SOURCE, required=True,
                    detail=(f"Traded days whose net realized result reached {_money(threshold)} "
                            f"({rules.min_profit_pct * 100:.2f}% of {_money(rules.initial)})"))
        else:
            values_qualifying_rule_dates = sorted(d.isoformat() for d in past)
            fields["completed_qualifying_days"] = _field(len(past), "VERIFIED", SOURCE, required=True,
                                                         detail=f"{rules.qualifying_mode}: every traded day qualifies")

    status = "VERIFIED" if not missing else "INCOMPLETE"
    values: dict[str, Any] = {}
    if status == "VERIFIED":
        for key in DERIVED_KEYS:
            f = fields.get(key) or {}
            if f.get("status") == "VERIFIED" and f.get("required"):
                values[key] = f["value"]
        if open_charges:
            since_ms = max((r["close_ms"] for r in closed), default=min(p["open_ms"] for p in opened) - 1)
            values[LEDGER_KEY] = ledger(Base(expected, since_ms), open_charges)
        if closed_trade_days is not None:
            values["today_traded"] = bool(today_traded)
            values["traded_rule_dates"] = values_traded_rule_dates
            values["qualifying_rule_dates"] = values_qualifying_rule_dates
            values["closed_trade_days"] = closed_trade_days
    daily_baseline = {"STATIC_INITIAL_BALANCE": "today_start_equity minus a fixed allowance of initial size x daily %",
                      "START_OF_DAY_BALANCE": "today_start_balance x (1 - daily %)",
                      "START_OF_DAY_EQUITY": "today_start_equity x (1 - daily %)",
                      "START_OF_DAY_HIGHER_OF_BALANCE_OR_EQUITY": "the higher of today_start_balance and today_start_equity x (1 - daily %)"}.get(rules.daily_mode, "unsupported")
    return {
        "supported": True, "status": status, "values": values, "fields": fields, "missing": missing,
        "synced_at": synced_at.isoformat(),
        "rule": {"timezone": rules.timezone, "daily_reset_time": rules.reset, "rule_date": rule_day.isoformat(),
                 "window_start": start.isoformat(), "daily_drawdown_mode": rules.daily_mode,
                 "daily_floor_basis": daily_baseline, "max_drawdown_mode": rules.max_mode,
                 "qualifying_day_mode": rules.qualifying_mode, "phase_number": rules.phase_number},
        "broker": {"balance": _money(bal), "equity": _money(eq), "currency": currency,
                   "open_positions": len(opened), "reconciliation": reconciliation},
    }


async def _read(call, attempts: int = 3):
    """Read-only broker call with a short back-off on TradeLocker rate limiting (HTTP 429/cooldown)."""
    for attempt in range(attempts):
        try:
            return await call()
        except RuntimeError as exc:
            text = str(exc).lower()
            if attempt + 1 >= attempts or ("429" not in text and "rate limit" not in text):
                raise
            await asyncio.sleep(4 * (attempt + 1))


def initialization_json(derived: dict) -> dict:
    """funded_initialization_json for a VERIFIED derivation (server-generated, never client input)."""
    if derived.get("status") != "VERIFIED":
        raise ValueError("Only a VERIFIED in-progress derivation can initialize a funded account")
    return {**derived["values"], "auto_derivation": {
        "source": SOURCE, "synced_at": derived["synced_at"], "rule_date": derived["rule"]["rule_date"],
        "window_start": derived["rule"]["window_start"], "reconciliation": derived["broker"]["reconciliation"],
        "fields": {k: {"source": v.get("source"), "status": v.get("status")} for k, v in derived["fields"].items()},
    }}


def derivation_rule_date(init_cfg: dict | None) -> str | None:
    return ((init_cfg or {}).get("auto_derivation") or {}).get("rule_date")


async def derive_in_progress_state(db, broker, profile_snapshot: dict, phase_number: int | None, *,
                                   now: datetime | None = None, persist_snapshot: bool = False,
                                   info_sink: dict | None = None) -> dict:
    """Fresh broker read (same /state sync as Standard Live) + complete closed-trade history -> derivation.

    info_sink (optional) receives the fresh account read of a successful derivation, so a caller in the
    same request can reuse it instead of repeating the /state read.
    """
    from ..brokers.factory import get_broker_adapter, get_broker_code
    from .account_snapshot_service import build_account_snapshot, persist_account_snapshot

    code = get_broker_code(broker)
    if code not in AUTO_DERIVATION_BROKERS:
        return {"supported": False, "status": "UNSUPPORTED", "broker_code": code, "values": {}, "fields": {},
                "missing": [], "message": f"Automatic in-progress state is available for TradeLocker only (broker {code})."}
    rules = stage_rules(profile_snapshot, phase_number)
    synced_at = datetime.now(timezone.utc)
    try:
        adapter = get_broker_adapter(broker, db)
        # Read complete history and positions first, then sample current financials last.
        # A slow history walk must never make an earlier balance/equity read look current.
        history = await _read(adapter.get_closed_trades_history, attempts=1)
        open_rows = await _read(adapter.get_open_positions_raw)
        info = await _read(adapter.get_account_info)
        if not isinstance(info, dict) or not info.get("connected"):
            raise RuntimeError(str((info or {}).get("message") if isinstance(info, dict) else "") or "Broker is not connected")
        broker_sample_at = _broker_snapshot_time(info.get("snapshot_at"))
        wall_now = datetime.now(timezone.utc)
        if broker_sample_at is None or (wall_now - broker_sample_at).total_seconds() > 300 or broker_sample_at > wall_now + timedelta(seconds=30):
            raise RuntimeError("Broker did not provide a fresh, verifiable financial snapshot timestamp")
        # Rule-date math and persisted snapshot provenance use the broker's own sample
        # time, not the worker's earlier poll-start time.
        synced_at = broker_sample_at
        if info_sink is not None:
            info_sink.clear()
            info_sink.update(info)
        if persist_snapshot:
            # Last, and never from create/validate/start: this bulk UPDATE expires the loaded
            # BrokerAccount row, and those paths read it again synchronously afterwards.
            snapshot = build_account_snapshot(info, provider="TRADELOCKER", now=synced_at)
            if snapshot is not None:
                await persist_account_snapshot(db, broker.id, snapshot)
    except Exception as exc:  # fail closed: nothing derived from a failed or partial read
        logger.warning("FUNDED_IN_PROGRESS_DERIVE broker=%s outcome=read_failed error_type=%s", broker.id, type(exc).__name__)
        reason = f"Broker history could not be read: {exc}"
        return {"supported": True, "status": "INCOMPLETE", "values": {}, "fields": {},
                "missing": [{"field": k, "reason": reason} for k in ("today_start_balance", "today_start_equity",
                                                                       "completed_trading_days", "completed_qualifying_days")],
                "synced_at": synced_at.isoformat(), "rule": {"timezone": rules.timezone, "daily_reset_time": rules.reset},
                "broker": {}}
    equity = info.get("equity") if info.get("equity") is not None else info.get("account_equity")
    return compute_in_progress_state(
        closed_rows=history.get("rows") or [], open_rows=open_rows or [], history_complete=bool(history.get("complete")),
        balance=info.get("balance"), equity=equity, currency=info.get("currency"), rules=rules,
        now=synced_at, synced_at=synced_at)
