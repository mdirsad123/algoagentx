"""Broker-history-driven funded account initialization and daily reconciliation.

Deployment creation only assigns the account/profile. This worker performs the slower,
provider-specific history reconciliation and is the only path allowed to activate a
PENDING_VERIFICATION account. For active TradeLocker accounts it fetches *delta* history
from the last verified broker snapshot, so daily resets do not repeatedly walk all history.
Unsupported/incomplete capabilities fail closed; no financial values are fabricated.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timezone, timedelta, time
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Any

from sqlalchemy import select, func

from ...db.models import BrokerAccount, FundedBrokerAccountState, StrategyDeployment
from ...db.session import async_session
from ..brokers.factory import get_broker_adapter, get_broker_code
from .funded_account_state_service import (
    account_state_schema_ready, daily_mode_of, funded_followers_of_account, record_broker_snapshot_safely, record_daily_broker_reconciliation, rule_date_for, RESET_EQUITY_KEY,
)
from .funded_daily_rule import HIGHER_OF_BALANCE_EQUITY, equity_at_reset
from .funded_open_charges import TOLERANCE, base_of, explained, ledger

logger = logging.getLogger(__name__)

INACTIVE_DEPLOYMENTS = ("ARCHIVED", "DELETED")
DAILY_STATUSES = ("ACTIVE", "DAY_PAUSED", "TARGET_PENDING_QUALIFICATION")
TRANSIENT_MARKERS = (
    "broker history could not be read", "broker is not connected", "timed out", "timeout",
    "temporarily unavailable", "rate limit", "too many requests", "429", "http 500", "http 502", "http 503",
    "http 504", "server error", "gateway", "connection reset", "connection refused", "connection aborted",
    # TradeLocker shared request limiter
    "cooldown", "request pacing", "route allowance", "request coordinator", "read deferred",
)
# A failed daily reconciliation is always tried again this soon. Waiting for the next reset cost whole trading days.
DAILY_RETRY_SECONDS = 900


def _utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _retry_delay(attempt: int) -> int:
    return min(900, 15 * (2 ** max(0, min(int(attempt) - 1, 6))))


def _transient(reason: str) -> bool:
    lowered = str(reason or "").lower()
    return any(marker in lowered for marker in TRANSIENT_MARKERS)


async def _assignments(db, state: FundedBrokerAccountState) -> list:
    """Every deployment and funded copy follower bound to this account's assignment, oldest first.

    Both carry the same funded_initialization_json column, so the callers treat them alike."""
    deployments = (await db.execute(
        select(StrategyDeployment)
        .where(
            StrategyDeployment.broker_account_id == state.broker_account_id,
            func.upper(func.coalesce(StrategyDeployment.account_policy_type, "STANDARD")) == "FUNDED",
            StrategyDeployment.funded_profile_id == state.profile_id,
            func.coalesce(StrategyDeployment.funded_phase_number, 1) == state.phase_number,
            StrategyDeployment.status.notin_(INACTIVE_DEPLOYMENTS),
        )
        .order_by(StrategyDeployment.created_at.asc())
    )).scalars().all()
    followers = [f for f in await funded_followers_of_account(db, state.broker_account_id)
                 if str(f.funded_profile_id) == str(state.profile_id)
                 and int(f.funded_phase_number or 1) == int(state.phase_number)]
    return [*deployments, *followers]


async def _assignment(db, state: FundedBrokerAccountState):
    return next(iter(await _assignments(db, state)), None)


async def _pending_candidate(db, now: datetime):
    """Claim a due pending account; a backoff row cannot starve other accounts."""
    states = (await db.execute(
        select(FundedBrokerAccountState)
        .where(FundedBrokerAccountState.status == "PENDING_VERIFICATION")
        .order_by(FundedBrokerAccountState.updated_at.asc())
        .limit(50)
        .with_for_update(skip_locked=True, of=FundedBrokerAccountState)
    )).scalars().all()
    for state in states:
        deployment = await _assignment(db, state)
        # Keep the account-level assignment/history when its deployment is deleted, but do
        # not spin on an orphan. A later deployment can reuse the same pending assignment.
        if deployment is None:
            continue
        current = dict(deployment.funded_initialization_json or {})
        status = str(current.get("status") or "INITIALIZING").upper()
        if status in {"READY", "BLOCKED", "ERROR"}:
            continue
        next_retry = _utc(current.get("next_retry_at"))
        if next_retry and now < next_retry:
            continue
        return state, deployment, await db.get(BrokerAccount, state.broker_account_id)
    return None, None, None


def _earlier_cycle(daily_meta: dict, state, day: date) -> bool:
    """The stored retry metadata belongs to a finished or earlier funded day, so it must not delay this one."""
    if str(daily_meta.get("status") or "").upper() == "READY":
        return True
    last_attempt = _utc(daily_meta.get("last_attempt_at"))
    return last_attempt is not None and rule_date_for(last_attempt, state.rule_timezone, state.daily_reset_time) < day


async def _daily_candidate(db, now: datetime, *, broker_account_id: Any = None):
    """Claim an active funded account whose broker-reconciled rule date is behind.

    `broker_account_id` restricts the claim to one account (same locking and backoff rules)."""
    query = select(FundedBrokerAccountState).where(FundedBrokerAccountState.status.in_(DAILY_STATUSES))
    if broker_account_id is not None:
        query = query.where(FundedBrokerAccountState.broker_account_id == broker_account_id)
    states = (await db.execute(
        query
        .order_by(FundedBrokerAccountState.daily_rule_date.asc().nullsfirst())
        .limit(50)
        .with_for_update(skip_locked=True, of=FundedBrokerAccountState)
    )).scalars().all()
    for state in states:
        if state.daily_rule_date is None or state.broker_snapshot_at is None:
            continue
        try:
            day = rule_date_for(now, state.rule_timezone, state.daily_reset_time)
        except Exception:
            continue
        if state.daily_rule_date >= day:
            continue
        deployment = await _assignment(db, state)
        # Retry metadata is persisted on the account state as well as mirrored to
        # deployments. A deleted/stopped deployment must not cause an orphaned
        # funded account to hammer broker history every worker tick.
        daily_meta = dict((state.qualification_json or {}).get("daily_sync") or {})
        if deployment is not None:
            deployment_meta = dict((deployment.funded_initialization_json or {}).get("daily_sync") or {})
            if _utc(deployment_meta.get("last_attempt_at")) and (
                    not _utc(daily_meta.get("last_attempt_at")) or
                    _utc(deployment_meta.get("last_attempt_at")) > _utc(daily_meta.get("last_attempt_at"))):
                daily_meta = deployment_meta
        next_retry = _utc(daily_meta.get("next_retry_at"))
        if next_retry and now < next_retry and not _earlier_cycle(daily_meta, state, day):
            continue
        return state, deployment, await db.get(BrokerAccount, state.broker_account_id)
    return None, None, None


async def process_one(db, *, now: datetime | None = None) -> dict[str, Any]:
    """Process one initialization or daily reconciliation inside the caller transaction."""
    now = now or datetime.now(timezone.utc)
    state, deployment, broker = await _pending_candidate(db, now)
    if state is not None:
        return await _initialize_one(db, state, deployment, broker, now)
    state, deployment, broker = await _daily_candidate(db, now)
    if state is None:
        return {"outcome": "IDLE"}
    return await _reconcile_daily_one(db, state, deployment, broker, now)


async def reconcile_daily_before_sync(broker_account_id: Any, *, now: datetime | None = None) -> str:
    """Establish a due funded rule-day baseline before that account's deployment sync runs.

    Until the new rule day is reconciled the guard blocks entries (the engine keeps running). Doing
    it before the first sync after the reset keeps that window short; it changes no guard rule.

    Uses its own transaction; callers must hold no row locks. Returns:
      UP_TO_DATE   nothing due (or not an active funded account)
      IN_PROGRESS  another worker is reconciling this account now: defer this sync cycle
      BACKOFF      a previous attempt failed and its retry is not due: sync normally (guard blocks)
      otherwise    the outcome of the reconciliation attempt (DAILY_RECONCILED, SYNC_PENDING, ...)
    """
    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        async def rule_day_behind() -> bool:
            row = (await db.execute(select(
                FundedBrokerAccountState.daily_rule_date, FundedBrokerAccountState.broker_snapshot_at,
                FundedBrokerAccountState.rule_timezone, FundedBrokerAccountState.daily_reset_time,
            ).where(FundedBrokerAccountState.broker_account_id == broker_account_id,
                    FundedBrokerAccountState.status.in_(DAILY_STATUSES)))).one_or_none()
            if row is None or row.daily_rule_date is None or row.broker_snapshot_at is None:
                return False
            return row.daily_rule_date < rule_date_for(now, row.rule_timezone, row.daily_reset_time)

        if not await account_state_schema_ready(db) or not await rule_day_behind():
            return "UP_TO_DATE"
        state, deployment, broker = await _daily_candidate(db, now, broker_account_id=broker_account_id)
        if state is None:
            unlocked = (await db.execute(
                select(FundedBrokerAccountState.id)
                .where(FundedBrokerAccountState.broker_account_id == broker_account_id)
                .with_for_update(skip_locked=True, of=FundedBrokerAccountState))).scalar_one_or_none()
            behind = await rule_day_behind()
            await db.rollback()
            if not behind:
                return "UP_TO_DATE"
            return "BACKOFF" if unlocked is not None else "IN_PROGRESS"
        result = await _reconcile_daily_one(db, state, deployment, broker, now)
        await db.commit()
        outcome = str(result.get("outcome") or "UNKNOWN")
        logger.info("FUNDED_DAILY_BEFORE_SYNC account_suffix=%s outcome=%s", str(broker_account_id)[-4:], outcome)
        return outcome


async def _initialize_one(db, state, deployment, broker, now: datetime) -> dict[str, Any]:
    if deployment is None:
        return {"outcome": "ORPHANED", "broker_account_id": str(state.broker_account_id)}

    current = dict(deployment.funded_initialization_json or {})
    attempt = int(current.get("attempts") or 0) + 1
    broker_code = get_broker_code(broker).upper() if broker is not None else "UNKNOWN"
    if broker is None or broker.status != "CONNECTED":
        reason = "Selected broker account is not connected; funded initialization remains pending."
        await _mark_initialization(db, state, "SYNC_PENDING", reason, broker_code, attempt, now, retry=True)
        return {"outcome": "SYNC_PENDING", "reason": reason}

    from .funded_in_progress_state import AUTO_DERIVATION_BROKERS, derive_in_progress_state, initialization_json

    if broker_code not in AUTO_DERIVATION_BROKERS:
        reason = (
            f"{broker_code} does not yet expose a complete funded trade-history adapter in AlgoAgentX. "
            "Balance/equity alone cannot establish daily baselines, historical high-water marks or completed "
            "trading days. Trading remains disabled; no values were fabricated."
        )
        await _mark_initialization(db, state, "BLOCKED", reason, broker_code, attempt, now, retry=False)
        return {"outcome": "BLOCKED", "reason": reason}

    info: dict[str, Any] = {}
    try:
        derived = await asyncio.wait_for(
            derive_in_progress_state(
                db, broker, deployment.funded_profile_snapshot or {}, deployment.funded_phase_number,
                persist_snapshot=True, info_sink=info,
            ),
            timeout=180,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        retry = isinstance(exc, (TimeoutError, ConnectionError, OSError)) or _transient(str(exc))
        status = "SYNC_PENDING" if retry else "ERROR"
        reason = f"Broker-history synchronization failed ({type(exc).__name__}). " + (
            "A bounded retry is scheduled." if retry else "An unexpected synchronization error requires investigation."
        )
        await _mark_initialization(db, state, status, reason, broker_code, attempt, now, retry=retry)
        return {"outcome": status, "reason": reason}

    if derived.get("status") != "VERIFIED":
        missing = derived.get("missing") or []
        reasons = "; ".join(f"{item.get('field')}: {item.get('reason')}" for item in missing) or derived.get("message") or "Broker history is incomplete"
        if _transient(reasons):
            await _mark_initialization(db, state, "SYNC_PENDING", reasons, broker_code, attempt, now, retry=True)
            return {"outcome": "SYNC_PENDING", "reason": reasons}
        await _mark_initialization(db, state, "BLOCKED", reasons, broker_code, attempt, now, retry=False)
        return {"outcome": "BLOCKED", "reason": reasons}

    init = initialization_json(derived)
    init.update({"status": "INITIALIZING", "attempts": attempt, "last_attempt_at": now.isoformat(),
                 "broker_code": broker_code})
    fresh_info = dict(info)
    broker_sample_at = _utc(fresh_info.get("snapshot_at"))
    if broker_sample_at is None:
        reason = "Broker did not provide a verifiable account snapshot timestamp; funded entries remain disabled."
        await _mark_initialization(db, state, "BLOCKED", reason, broker_code, attempt, now, retry=False)
        return {"outcome": "BLOCKED", "reason": reason}
    try:
        sampled_rule_date = rule_date_for(broker_sample_at, state.rule_timezone, state.daily_reset_time)
    except Exception as exc:
        reason = f"Funded profile reset timezone is invalid ({type(exc).__name__}); initialization is blocked."
        await _mark_initialization(db, state, "BLOCKED", reason, broker_code, attempt, now, retry=False)
        return {"outcome": "BLOCKED", "reason": reason}
    if str((init.get("auto_derivation") or {}).get("rule_date") or "") != sampled_rule_date.isoformat():
        reason = "The funded rule date changed during broker-history synchronization; initialization will be retried against the new rule day."
        await _mark_initialization(db, state, "SYNC_PENDING", reason, broker_code, attempt, now, retry=True)
        return {"outcome": "SYNC_PENDING", "reason": reason}
    result = await record_broker_snapshot_safely(
        db, broker_account_id=state.broker_account_id, info=fresh_info,
        observed_at=broker_sample_at, source="FUNDED_INITIALIZATION", initialization=init,
    )
    if result.outcome != "ACTIVATED":
        reason = result.reason or f"Verified initialization could not activate account (state={result.status or result.outcome})."
        await _mark_initialization(db, state, "BLOCKED", reason, broker_code, attempt, now, retry=False)
        return {"outcome": "BLOCKED", "reason": reason, "snapshot_outcome": result.outcome}

    ready = {**init, "status": "READY", "initialized_at": now.isoformat(), "next_retry_at": None,
             "reason": None, "broker_code": broker_code}
    await _write_init_for_assignment(db, state, ready)
    return {"outcome": "READY", "broker_account_id": str(state.broker_account_id), "state_version": result.state_version}


def _readings_near(state, reset_at: datetime) -> list[tuple[datetime | None, Any]]:
    """Equity readings kept around this reset while the account state could not accept them."""
    stored = (state.qualification_json or {}).get(RESET_EQUITY_KEY) or {}
    if _utc(stored.get("reset_at")) != reset_at:
        return []
    return [(_utc(at), equity) for at, equity in stored.get("seen") or []]


async def _reconcile_daily_one(db, state, deployment, broker, now: datetime) -> dict[str, Any]:
    broker_code = get_broker_code(broker).upper() if broker is not None else "UNKNOWN"
    current_meta = dict((deployment.funded_initialization_json or {}) if deployment is not None else {})
    daily_meta = dict(current_meta.get("daily_sync") or {})
    today = rule_date_for(now, state.rule_timezone, state.daily_reset_time)
    attempt = 1 if _earlier_cycle(daily_meta, state, today) else int(daily_meta.get("attempts") or 0) + 1

    def fail(status: str, reason: str, *, retry: bool):
        return _mark_daily_status(db, state, status, reason, broker_code, attempt, now, retry=retry)

    if broker is None or broker.status != "CONNECTED":
        reason = "Broker account is disconnected; daily funded reconciliation is pending and entries remain blocked."
        await fail("SYNC_PENDING", reason, retry=True)
        return {"outcome": "SYNC_PENDING", "reason": reason}
    if broker_code != "TRADELOCKER":
        reason = f"{broker_code} has no verified delta-history capability for daily funded reconciliation; entries remain blocked."
        await fail("BLOCKED", reason, retry=False)
        return {"outcome": "BLOCKED", "reason": reason}

    from .funded_in_progress_state import _parse_closed, _parse_open, _rule_day, _utc_ms, rule_window
    from .funded_trading_days import history_since_ms
    try:
        adapter = get_broker_adapter(broker, db)
        previous_at = _utc(state.broker_snapshot_at)
        previous_balance = Decimal(str(state.last_verified_balance))
        if previous_at is None:
            raise ValueError("last verified broker snapshot timestamp is missing")
        base = base_of(state, balance=previous_balance, at=previous_at)
        since_ms = base.since_ms
        daily_mode = daily_mode_of(state)
        # STATIC_INITIAL_BALANCE: floor = start-of-day equity - fixed allowance. An account that was flat
        # before the reset and is still flat with the same balance proves that equity without history.
        was_flat = (daily_mode in ("STATIC_INITIAL_BALANCE", HIGHER_OF_BALANCE_EQUITY) and state.last_verified_equity is not None
                    and Decimal(str(state.last_verified_equity)) == previous_balance and not base.has_open_charges)
        history, open_rows = await asyncio.gather(
            asyncio.wait_for(adapter.get_closed_trades_history(since_ms=history_since_ms(state, since_ms)),
                             timeout=60 if was_flat else 180),
            asyncio.wait_for(adapter.get_open_positions_raw(), timeout=30),
            return_exceptions=True,
        )
        if isinstance(open_rows, BaseException):
            raise open_rows
        if isinstance(history, BaseException) and (not was_flat or not isinstance(history, Exception)):
            raise history
        # Sample balance/equity after the delta history walk, never before a potentially
        # slow paginated read. The provider timestamp remains the sole financial time.
        info = await asyncio.wait_for(adapter.get_account_info(), timeout=30)
        if not isinstance(info, dict) or not info.get("connected"):
            raise RuntimeError("Broker is not connected")
        if not isinstance(history, Exception) and (not isinstance(history, dict) or not history.get("complete")):
            await fail("BLOCKED", "TradeLocker delta close-history is incomplete (page cap reached); daily risk state cannot be reconstructed safely.", retry=False)
            return {"outcome": "BLOCKED", "reason": "Incomplete delta close-history"}
        if not isinstance(open_rows, list):
            await fail("BLOCKED", "TradeLocker open-position history is unavailable; daily equity baseline cannot be verified.", retry=False)
            return {"outcome": "BLOCKED", "reason": "Open-position history unavailable"}
        currency = str(info.get("currency") or "").upper()
        if currency != str(state.account_currency or "").upper():
            await fail("BLOCKED", f"Broker currency {currency or 'UNKNOWN'} does not match funded profile currency {state.account_currency}.", retry=False)
            return {"outcome": "BLOCKED", "reason": "Broker currency mismatch"}
        balance = Decimal(str(info.get("balance")))
        equity_raw = info.get("equity") if info.get("equity") is not None else info.get("account_equity")
        equity = Decimal(str(equity_raw))
        if not balance.is_finite() or not equity.is_finite() or balance <= 0 or equity < 0:
            raise ValueError("Broker returned invalid balance/equity")
        snapshot_at = _utc(info.get("snapshot_at"))
        wall_now = datetime.now(timezone.utc)
        if snapshot_at is None or (wall_now - snapshot_at).total_seconds() > 300 or snapshot_at > wall_now + timedelta(seconds=30):
            await fail("BLOCKED", "Broker did not provide a fresh, valid timestamp for the current financial snapshot.", retry=False)
            return {"outcome": "BLOCKED", "reason": "Invalid or stale broker snapshot timestamp"}
        snapshot_now = snapshot_at
        max_mode = str(state.max_drawdown_mode or (state.phase_rules_snapshot or {}).get("max_drawdown_mode") or "").upper()
        if max_mode in {"TRAILING_EQUITY", "HIGH_WATER_MARK"}:
            from ...core.config import settings
            max_reference_gap = int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300)
            if (snapshot_now - previous_at).total_seconds() > max_reference_gap:
                await fail(
                    "BLOCKED",
                    "The broker equity snapshot gap exceeded the configured freshness limit. A trailing-equity/high-water peak may have occurred while snapshots were unavailable, so the historical equity reference cannot be verified. Manual broker reconciliation is required; no peak was guessed.",
                    retry=False,
                )
                return {"outcome": "BLOCKED", "reason": "Trailing-equity reference gap is unverified"}
        opened = _parse_open(open_rows)
        history_available = not isinstance(history, Exception)
        if not history_available:
            from ...core.config import settings
            gap = (snapshot_now - previous_at).total_seconds()
            if opened or balance != previous_balance or equity != balance \
                    or gap > int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300):
                raise history
            logger.warning("FUNDED_DAILY_FLAT_BASELINE account_suffix=%s history_error=%s gap_s=%.0f",
                           str(state.broker_account_id)[-4:], type(history).__name__, gap)
        history_rows = _parse_closed(history.get("rows") or []) if history_available else []
        closed = [row for row in history_rows if row["close_ms"] > since_ms]
        delta_net = sum((row["net"] for row in closed), Decimal("0"))
        # What closed trades do not explain is commission/swap already booked on positions still open.
        difference = balance - (base.balance + delta_net)
        if not explained(difference, open_rows, snapshot_now):
            await fail(
                "BLOCKED",
                f"Broker balance delta does not reconcile to closed-trade net P&L: previous balance {base.balance} + "
                f"closed-trade net {delta_net} != current broker balance {balance} (difference {difference}). "
                "A deposit, withdrawal, adjustment or missing history cannot be excluded.",
                retry=True,  # a close is often reported a few seconds after the balance moved
            )
            return {"outcome": "BLOCKED", "reason": "Balance/history delta mismatch"}

        current_day, reset_at = rule_window(snapshot_now, state.rule_timezone, state.daily_reset_time)
        if current_day <= state.daily_rule_date:
            return {"outcome": "UP_TO_DATE"}
        gap_days = (current_day - state.daily_rule_date).days
        if gap_days > 366:
            await fail("BLOCKED", f"Funded daily state is {gap_days} rule days behind; manual reconciliation is required.", retry=False)
            return {"outcome": "BLOCKED", "reason": "Daily history gap exceeds safe reconciliation window"}
        # Reconstruct each missed reset, not only today's reset. A position open
        # across any reset has unknown floating P&L at that instant; daily equity
        # must remain blocked rather than being replaced with balance.
        tz = ZoneInfo(state.rule_timezone or "UTC")
        hh, mm = [int(part) for part in str(state.daily_reset_time or "00:00")[:5].split(":", 1)]
        reset_points = []
        reset_day = state.daily_rule_date + timedelta(days=1)
        while reset_day <= current_day:
            reset_points.append(datetime.combine(reset_day, time(hh, mm), tzinfo=tz).astimezone(timezone.utc))
            reset_day += timedelta(days=1)
        crossing_closed = []
        crossing_open = []
        for boundary in reset_points:
            boundary_ms = int(boundary.timestamp() * 1000)
            crossing_closed.extend(row for row in closed if row["open_ms"] < boundary_ms <= row["close_ms"])
            crossing_open.extend(row for row in opened if row["open_ms"] < boundary_ms)
        max_mode = str(state.max_drawdown_mode or (state.phase_rules_snapshot or {}).get("max_drawdown_mode") or "").upper()
        needs_reset_equity = daily_mode != "START_OF_DAY_BALANCE"
        needs_trailing_equity = max_mode in {"TRAILING_EQUITY", "HIGH_WATER_MARK"}
        reset_equity = None
        if daily_mode == HIGHER_OF_BALANCE_EQUITY and not needs_trailing_equity:
            # Only today's reset sets today's reference. With a position open across it, use the broker equity
            # (floating P&L included) observed closest to the reset: the last reading before it or this one.
            reset_ms = int(reset_at.timestamp() * 1000)
            crossing_closed = [row for row in closed if row["open_ms"] < reset_ms <= row["close_ms"]]
            crossing_open = [row for row in opened if row["open_ms"] < reset_ms]
            if crossing_closed or crossing_open:
                from ...core.config import settings
                reset_equity = equity_at_reset(
                    reset_at, [(previous_at, state.last_verified_equity), (snapshot_now, equity),
                               *_readings_near(state, reset_at)],
                    max_gap_seconds=int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300))
        if (crossing_closed or crossing_open) and (needs_reset_equity or needs_trailing_equity) and reset_equity is None:
            affected = {row["position_id"] for row in crossing_closed + crossing_open}
            reason = (
                f"{len(affected)} position(s) crossed one or more missed funded daily resets. "
                "Reset-time equity or a continuous trailing-equity reference cannot be reconstructed from broker history. "
                f"Example position IDs: {', '.join(sorted(affected)[:5])}. Trading remains blocked pending verified reconciliation."
            )
            await fail("BLOCKED", reason, retry=False)
            return {"outcome": "BLOCKED", "reason": "Position crossed a funded daily reset"}

        net_by_day: dict[date, Decimal] = {}
        traded_days: set[date] = set()
        running_high = base.balance
        high_balance = Decimal(str(state.high_water_balance or state.initial_account_size))
        for row in closed:
            trade_day = _rule_day(_utc_ms(row["close_ms"]), state.rule_timezone, state.daily_reset_time)
            net_by_day[trade_day] = net_by_day.get(trade_day, Decimal("0")) + row["net"]
            traded_days.add(trade_day)
            running_high += row["net"]
            high_balance = max(high_balance, running_high)
        if any(day > current_day for day in traded_days) or any(day > current_day for day in net_by_day):
            raise ValueError("Broker history contains a future funded rule date")

        # Closed-trade deltas are authoritative for the balance path. Build each
        # missed day's closing balance in order for MIN_PROFIT_DAY qualification.
        running_balance = base.balance + sum((pnl for d, pnl in net_by_day.items() if d < state.daily_rule_date), Decimal("0"))
        day_closings: list[dict[str, Any]] = []
        day = state.daily_rule_date
        while day < current_day:
            running_balance += net_by_day.get(day, Decimal("0"))
            day_closings.append({"rule_date": day.isoformat(), "balance": str(running_balance)})
            day += timedelta(days=1)

        reset_ms = int(reset_at.timestamp() * 1000)
        current_day_net = sum((row["net"] for row in closed if row["close_ms"] >= reset_ms), Decimal("0"))
        daily_start_balance = balance - current_day_net
        # The balance at the reset already carried the commission of trades open across it and not yet that of
        # positions opened since.
        daily_start_balance += sum((row["commission"] for row in closed if row["open_ms"] < reset_ms <= row["close_ms"]), Decimal("0"))
        if abs(difference) > TOLERANCE and not any(row["open_ms"] < reset_ms for row in opened):
            daily_start_balance -= difference
        if daily_start_balance <= 0:
            raise ValueError("Derived daily starting balance is not positive")
        # Only START_OF_DAY_BALANCE can be reconstructed while a position spans the
        # reset: the other daily modes require an unavailable reset-time equity value.
        daily_start_equity = reset_equity if reset_equity is not None else None if (crossing_closed or crossing_open) and daily_mode == "START_OF_DAY_BALANCE" else daily_start_balance
        high_equity = max(Decimal(str(state.high_water_equity or state.initial_account_size)), equity)
        result = await record_daily_broker_reconciliation(
            db, broker_account_id=state.broker_account_id, expected_snapshot_at=previous_at,
            balance=balance, equity=equity, currency=currency, snapshot_at=snapshot_at,
            daily_rule_date=current_day, reset_at=reset_at,
            daily_baseline_balance=daily_start_balance, daily_baseline_equity=daily_start_equity,
            high_water_balance=high_balance, high_water_equity=high_equity,
            day_closings=day_closings, traded_rule_dates=sorted(d.isoformat() for d in traded_days),
            source="TRADELOCKER_DELTA_HISTORY" if history_available else "VERIFIED_FLAT_SNAPSHOTS", now=snapshot_now,
            closed_trades=history_rows if history_available else None, open_charges=ledger(base, difference),
        )
        if result.outcome not in {"UPDATED", "DAY_PAUSE_RESET", "TARGET_PENDING_QUALIFICATION", "PASS_READY",
                                  "TARGET_REACHED", "TARGET_PENDING_CLEARED", "BREACHED", "DAY_PAUSED"}:
            await fail("SYNC_PENDING", result.reason or f"Daily broker reconciliation returned {result.outcome}.", retry=True)
            return {"outcome": "SYNC_PENDING", "reason": result.reason or result.outcome}
        await _mark_daily_status(db, state, "READY", "Daily funded state reconciled from broker delta history."
                                 if history_available else "Daily funded state reconciled from unchanged flat broker snapshots.",
                                 broker_code, attempt, now, retry=False)
        # Persist the same verified broker snapshot shown in the account UI; it is
        # metadata cache only, not a second source of financial truth.
        from .account_snapshot_service import build_account_snapshot, persist_account_snapshot
        snap = build_account_snapshot(info, provider=broker_code, now=snapshot_now)
        # This transaction holds the funded state row while snapshot writers lock the broker row first: never
        # wait for it here (deadlock). The next sync publishes the same figures.
        if snap is not None and (await db.execute(
                select(BrokerAccount.id).where(BrokerAccount.id == broker.id)
                .with_for_update(skip_locked=True, key_share=True))).scalar_one_or_none() is not None:
            await persist_account_snapshot(db, broker.id, snap)
        return {"outcome": "DAILY_RECONCILED", "broker_account_id": str(state.broker_account_id),
                "rule_date": current_day.isoformat(), "state_version": result.state_version}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        retry = isinstance(exc, (TimeoutError, ConnectionError, OSError)) or _transient(str(exc))
        status = "SYNC_PENDING" if retry else "ERROR"
        reason = f"Broker delta-history reconciliation failed ({type(exc).__name__}); the funded account remains blocked."
        await fail(status, reason, retry=True)
        return {"outcome": status, "reason": reason}


async def _write_init_for_assignment(db, state, init: dict[str, Any]) -> None:
    rows = await _assignments(db, state)
    for row in rows:
        row.funded_initialization_json = dict(init)


async def _mark_initialization(db, state, status: str, reason: str, broker_code: str, attempt: int,
                               now: datetime, *, retry: bool) -> None:
    delay = _retry_delay(attempt) if retry else None
    init = {
        "status": status, "attempts": attempt, "last_attempt_at": now.isoformat(),
        "next_retry_at": (now + timedelta(seconds=delay)).isoformat() if delay else None,
        "reason": str(reason)[:2000], "broker_code": broker_code,
    }
    await _write_init_for_assignment(db, state, init)


async def _mark_daily_status(db, state, status: str, reason: str, broker_code: str, attempt: int,
                             now: datetime, *, retry: bool) -> None:
    delay = _retry_delay(attempt) if retry else None
    next_retry_at = (now + timedelta(seconds=delay)) if delay else None
    if not retry and status != "READY":
        next_retry_at = now + timedelta(seconds=DAILY_RETRY_SECONDS)
    rows = await _assignments(db, state)
    daily = {
        "status": status, "attempts": attempt, "last_attempt_at": now.isoformat(),
        "next_retry_at": next_retry_at.isoformat() if next_retry_at else None,
        "reason": str(reason)[:2000], "broker_code": broker_code,
    }
    # Durable account-level retry/sync metadata is independent of deployment life.
    qualification = dict(state.qualification_json or {})
    qualification["daily_sync"] = daily
    state.qualification_json = qualification
    for row in rows:
        init = dict(row.funded_initialization_json or {})
        init.setdefault("status", "READY")
        init["daily_sync"] = daily
        row.funded_initialization_json = init


async def initialization_loop(stop_event: asyncio.Event, *, interval_seconds: int = 15) -> None:
    """Long-running loop owned by live_reconcile_worker; failures never stop other loops."""
    while not stop_event.is_set():
        try:
            async with async_session() as db:
                result = await process_one(db)
                await db.commit()
                if result.get("outcome") not in {"IDLE", "SKIPPED", "UP_TO_DATE"}:
                    logger.info("FUNDED_SYNC outcome=%s", result.get("outcome"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("FUNDED_SYNC_LOOP_FAILED error_type=%s", type(exc).__name__)
        try:
            # Reporting only; separate transaction, so it can never affect the reconciliation above.
            from .funded_trading_days import refresh_one
            await refresh_one()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("FUNDED_TRADING_DAYS_FAILED error_type=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=max(5, int(interval_seconds)))
        except asyncio.TimeoutError:
            pass
