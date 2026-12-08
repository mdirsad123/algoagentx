"""Subscription lifecycle sweep: reminders, expiry, entitlement-driven pausing, renewal restore.

Idempotent and auditable. Every action is re-derived from the database on each run, so running
it twice (or in several API processes at once, serialised by an advisory lock) changes nothing
the second time.

Live-trading safety rules (never relaxed here):
* Never closes broker positions and never cancels protective SL/TP orders.
* New strategy entries (DEMO and LIVE) are blocked in the execution engine the moment the plan
  stops including Live Trading (``live_entry_block_reason``), independent of this sweep.
* A deployment is only auto-paused when it has NO open positions. Pausing is exactly the
  existing user "Pause" action (status PAUSED + an audit log row); while positions are open,
  position management, reconciliation and strategy exits keep running (entries stay blocked),
  the deployment is flagged ``SUBSCRIPTION_EXPIRED_PENDING_FLAT`` and it is paused on the first
  sweep after it is flat. New deployments, starts and resumes are blocked by the live gate.
* LIVE-mode deployments are only auto-paused when ``subscription_expiry_pause_live_mode`` is
  enabled (validate in DEMO first); otherwise they are flagged for admin review. Either way
  their new entries are already blocked by the engine.
* Renewal never resumes a deployment: the user must start it again, which re-runs every gate
  (plan, global/individual access, approvals, risk and safety settings).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import String, cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import LivePosition, Notification, PriceAlert, StrategyDeployment, User, UserSubscription
from ..feature_access import (
    FEATURE_ALERTS,
    FEATURE_LIVE_TRADING,
    live_trading_plan_required,
    plan_allows_feature,
)
from .entitlements import PLAN_FREE, get_user_entitlements

logger = logging.getLogger(__name__)

REASON_SUBSCRIPTION_EXPIRED = "SUBSCRIPTION_EXPIRED"
EVENT_PAUSED = "SUBSCRIPTION_EXPIRED_PAUSED"
EVENT_PENDING_FLAT = "SUBSCRIPTION_EXPIRED_PENDING_FLAT"
EVENT_LIVE_REVIEW = "SUBSCRIPTION_EXPIRED_LIVE_REVIEW"
REMINDER_DAYS = (7, 3, 1)
SWEEP_LOCK_KEY = "subscription-lifecycle-sweep"
NOTIFICATION_TYPE = "SUBSCRIPTION"


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _notify_once(db: AsyncSession, user_id: Any, dedupe_key: str, title: str, message: str, *, severity: str = "info", action_url: str = "/pricing", dry_run: bool = False) -> bool:
    """Create a notification unless one with the same dedupe key already exists."""
    exists = (
        await db.execute(
            select(Notification.id)
            .where(cast(Notification.user_id, String) == str(user_id))
            .where(Notification.entity_type == "subscription_lifecycle")
            .where(Notification.entity_id == dedupe_key)
            .limit(1)
        )
    ).scalar_one_or_none()
    if exists is not None:
        return False
    if dry_run:
        return True
    from ..notification_service import NotificationService

    await NotificationService.create_notification_safely(
        db,
        str(user_id),
        title,
        message,
        NOTIFICATION_TYPE,
        severity=severity,
        entity_type="subscription_lifecycle",
        entity_id=dedupe_key[:120],
        action_url=action_url,
        metadata={"dedupe_key": dedupe_key},
        send_email=False,
    )
    return True


async def _has_logged(db: AsyncSession, deployment_id: Any, event_type: str, since: datetime) -> bool:
    from ...db.models import LiveTradeLog

    return (
        await db.execute(
            select(LiveTradeLog.id)
            .where(LiveTradeLog.deployment_id == deployment_id, LiveTradeLog.event_type == event_type, LiveTradeLog.created_at >= since)
            .limit(1)
        )
    ).scalar_one_or_none() is not None


async def send_expiry_reminders(db: AsyncSession, now: datetime, *, dry_run: bool = False) -> int:
    sent = 0
    rows = (
        await db.execute(
            select(UserSubscription)
            .where(func.upper(UserSubscription.status).in_(("ACTIVE", "TRIAL", "TRIALING")))
            .where(UserSubscription.end_at > now, UserSubscription.end_at <= now + timedelta(days=max(REMINDER_DAYS)))
            .where(func.upper(func.coalesce(UserSubscription.plan_code_snapshot, "")) != PLAN_FREE)
        )
    ).scalars().all()
    for sub in rows:
        days_left = (sub.end_at - now).total_seconds() / 86400
        # Send only the tightest due reminder; earlier ones are deduped by key.
        due = [d for d in REMINDER_DAYS if days_left <= d]
        if not due:
            continue
        day = min(due)
        key = f"reminder:{sub.id}:{sub.end_at.date().isoformat()}:{day}d"
        plan = str(sub.plan_code_snapshot or "").title() or "Your"
        ok = await _notify_once(
            db, sub.user_id, key,
            f"{plan} subscription expires in {day} day{'s' if day != 1 else ''}",
            f"Your {plan} plan ends on {sub.end_at.date().isoformat()}. Renew to keep paid features such as Brokers, Alerts and Live Trading without interruption.",
            severity="warning" if day <= 3 else "info",
            dry_run=dry_run,
        )
        sent += int(ok)
    return sent


async def mark_expired_subscriptions(db: AsyncSession, now: datetime, *, dry_run: bool = False) -> int:
    """Persist EXPIRED for paid rows past end_at (access is already denied by end_at checks)."""
    rows = (
        await db.execute(
            select(UserSubscription)
            .where(func.upper(UserSubscription.status).in_(("ACTIVE", "TRIAL", "TRIALING")))
            .where(UserSubscription.end_at <= now)
            .with_for_update(skip_locked=True)
        )
    ).scalars().all()
    count = 0
    for sub in rows:
        count += 1
        if dry_run:
            continue
        sub.status = "EXPIRED"
        if str(sub.plan_code_snapshot or "").upper() != PLAN_FREE:
            plan = str(sub.plan_code_snapshot or "").title() or "Your"
            await _notify_once(
                db, sub.user_id, f"expired:{sub.id}:{sub.end_at.date().isoformat()}",
                f"{plan} subscription expired",
                f"Your {plan} plan has expired. Purchased wallet credits remain available. Renew to restore paid features; "
                "live deployments are paused once they have no open positions and will need to be started again after renewal.",
                severity="warning",
            )
    return count


EVENT_ENTRY_BLOCKED = "SUBSCRIPTION_EXPIRED_ENTRY_BLOCKED"


async def live_entry_block_reason(db: AsyncSession, deployment: Any) -> str | None:
    """Read-only check run by the execution engine just before it adds NEW risk.

    Returns a rejection reason when the deployment owner's plan no longer includes Live Trading,
    else None. Same eligibility as the lifecycle sweep and the live API gate: admins are exempt and
    the admin "live trading requires subscription" switch is honoured, except for FUNDED deployments,
    which always need an eligible plan (as the funded API gate does). Applies to DEMO and LIVE.

    Only new entries are gated. Exits, reversal close legs, broker SL/TP, position management and
    emergency closes never call this, so existing positions are never closed or left unprotected.
    It writes nothing.
    """
    from .entitlements import ENT_LIVE_TRADING

    user_id = getattr(deployment, "user_id", None)
    if user_id is None:
        return f"{REASON_SUBSCRIPTION_EXPIRED}: deployment owner unknown; new entries blocked."
    role = (await db.execute(select(User.role).where(User.id == user_id))).scalar_one_or_none()
    if str(role or "").lower() == "admin":
        return None
    funded = str(getattr(deployment, "account_policy_type", "") or "").upper() == "FUNDED"
    if not funded and not await live_trading_plan_required(db):
        return None
    entitlements = await get_user_entitlements(db, user_id)
    if entitlements.subscription_active and entitlements.allows(ENT_LIVE_TRADING):
        return None
    plan = str(entitlements.plan_code or PLAN_FREE).title()
    return (
        f"{REASON_SUBSCRIPTION_EXPIRED}: the {plan} plan does not include Live Trading, so new strategy "
        "entries are blocked. Open positions keep their stop-loss/take-profit and exits still run."
    )


async def enforce_live_trading_entitlements(db: AsyncSession, now: datetime, *, dry_run: bool = False) -> dict[str, int]:
    result = {"paused": 0, "pending_flat": 0, "live_review": 0}
    if not await live_trading_plan_required(db):
        return result
    running = (
        await db.execute(
            select(StrategyDeployment)
            .join(User, User.id == StrategyDeployment.user_id)
            .where(StrategyDeployment.status == "RUNNING")
            .where(func.lower(func.coalesce(User.role, "")) != "admin")
        )
    ).unique().scalars().all()
    by_user: dict[str, list[StrategyDeployment]] = {}
    for dep in running:
        by_user.setdefault(str(dep.user_id), []).append(dep)
    day_ago = now - timedelta(hours=24)
    for user_id, deployments in by_user.items():
        entitlements = await get_user_entitlements(db, user_id)
        if await plan_allows_feature(db, entitlements, FEATURE_LIVE_TRADING) and entitlements.subscription_active:
            continue
        from ..live.trading_safety import write_live_log

        for dep in deployments:
            meta = {"reason": REASON_SUBSCRIPTION_EXPIRED, "plan_code": entitlements.plan_code, "mode": dep.mode}
            open_positions = int(
                (await db.execute(select(func.count(LivePosition.id)).where(LivePosition.deployment_id == dep.id, LivePosition.status == "OPEN"))).scalar() or 0
            )
            if str(dep.mode or "").upper() == "LIVE" and not settings.subscription_expiry_pause_live_mode:
                if not await _has_logged(db, dep.id, EVENT_LIVE_REVIEW, day_ago):
                    result["live_review"] += 1
                    if not dry_run:
                        await write_live_log(db, dep, EVENT_LIVE_REVIEW, "Subscription expired: LIVE deployment flagged for admin review (auto-pause of LIVE mode is disabled). New entries are blocked; open positions keep their protection.", "WARNING", {**meta, "open_positions": open_positions})
                continue
            if open_positions > 0:
                # Keep RUNNING so position management, reconciliation and strategy exits continue.
                if not await _has_logged(db, dep.id, EVENT_PENDING_FLAT, day_ago):
                    result["pending_flat"] += 1
                    if not dry_run:
                        await write_live_log(db, dep, EVENT_PENDING_FLAT, f"Subscription expired: new entries blocked; {open_positions} open position(s) kept under existing protection; deployment pauses once flat.", "WARNING", {**meta, "open_positions": open_positions})
                        await _notify_once(
                            db, user_id, f"pending-flat:{dep.id}:{now.date().isoformat()}",
                            "Live deployment will pause after open positions close",
                            f"Your subscription no longer includes Live Trading. '{dep.name}' has open positions that remain protected by their existing stop-loss/take-profit; it pauses automatically once flat.",
                            severity="warning", action_url="/live-trading",
                        )
                continue
            result["paused"] += 1
            if dry_run:
                continue
            dep.status = "PAUSED"
            await write_live_log(db, dep, EVENT_PAUSED, "Deployment paused: subscription no longer includes Live Trading (SUBSCRIPTION_EXPIRED). Renew, then start it again to revalidate.", "WARNING", meta)
            await _notify_once(
                db, user_id, f"paused:{dep.id}:{now.date().isoformat()}",
                "Live deployment paused",
                f"'{dep.name}' was paused because your subscription no longer includes Live Trading. Trade history is preserved. After renewing, start it again; all approvals and safety checks run again.",
                severity="warning", action_url="/live-trading",
            )
    return result


async def enforce_alert_entitlements(db: AsyncSession, *, dry_run: bool = False) -> dict[str, int]:
    """Pause ACTIVE alerts of users whose plan lacks Alerts; restore them after renewal."""
    result = {"alerts_paused": 0, "alerts_restored": 0}
    user_ids = (
        await db.execute(
            select(PriceAlert.user_id)
            .where(PriceAlert.status.in_(("ACTIVE", "PAUSED")))
            .distinct()
        )
    ).scalars().all()
    for user_id in user_ids:
        role = (await db.execute(select(User.role).where(User.id == user_id))).scalar_one_or_none()
        if str(role or "").lower() == "admin":
            continue
        entitlements = await get_user_entitlements(db, user_id)
        allowed = await plan_allows_feature(db, entitlements, FEATURE_ALERTS)
        alerts = (await db.execute(select(PriceAlert).where(PriceAlert.user_id == user_id, PriceAlert.status.in_(("ACTIVE", "PAUSED"))).order_by(PriceAlert.created_at.asc()))).scalars().all()
        if not allowed:
            for alert in alerts:
                if alert.status != "ACTIVE":
                    continue
                result["alerts_paused"] += 1
                if not dry_run:
                    alert.status = "PAUSED"
                    alert.metadata_json = {**(alert.metadata_json or {}), "paused_reason": REASON_SUBSCRIPTION_EXPIRED, "paused_at": _now().isoformat()}
            continue
        limit = entitlements.limit("max_active_alerts")
        active = sum(1 for a in alerts if a.status == "ACTIVE")
        for alert in alerts:
            if alert.status != "PAUSED" or (alert.metadata_json or {}).get("paused_reason") != REASON_SUBSCRIPTION_EXPIRED:
                continue
            if active >= limit:
                break
            result["alerts_restored"] += 1
            active += 1
            if not dry_run:
                meta = dict(alert.metadata_json or {})
                meta.pop("paused_reason", None)
                meta["restored_at"] = _now().isoformat()
                alert.metadata_json = meta
                alert.status = "ACTIVE"
                alert.runtime_state = "ARMED"
                alert.last_price = None
    return result


async def run_subscription_lifecycle_sweep(db: AsyncSession, *, dry_run: bool = False) -> dict[str, Any]:
    """One full sweep. Returns a summary; commits unless ``dry_run`` (then rolls back)."""
    got = (await db.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": SWEEP_LOCK_KEY})).scalar()
    if not got:
        await db.rollback()
        return {"skipped": True, "reason": "another sweep is running"}
    now = _now()
    summary: dict[str, Any] = {"dry_run": dry_run, "at": now.isoformat()}
    summary["reminders"] = await send_expiry_reminders(db, now, dry_run=dry_run)
    summary["expired_marked"] = await mark_expired_subscriptions(db, now, dry_run=dry_run)
    summary["live"] = await enforce_live_trading_entitlements(db, now, dry_run=dry_run)
    summary["alerts"] = await enforce_alert_entitlements(db, dry_run=dry_run)
    if dry_run:
        await db.rollback()
    else:
        await db.commit()
    return summary


async def subscription_lifecycle_loop() -> None:
    from ...db.session import async_session

    interval = max(60, int(settings.subscription_lifecycle_sweep_interval_seconds or 300))
    await asyncio.sleep(30)
    while True:
        try:
            async with async_session() as db:
                summary = await run_subscription_lifecycle_sweep(db)
                if any((summary.get("expired_marked"), (summary.get("live") or {}).get("paused"), (summary.get("alerts") or {}).get("alerts_paused"))):
                    logger.warning("Subscription lifecycle sweep: %s", summary)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Subscription lifecycle sweep failed")
        await asyncio.sleep(interval)
