"""Feature access: single source of truth for gated product features (AC-1 feature matrix).

PERMISSION-RESOLUTION POLICY (evaluated top to bottom; the first rule that denies wins, and no
lower layer can re-enable what a higher layer denied):

1. Operational hard disable   - server-side kill switches (e.g. ``support_ai_enabled``) and live
                                safety controls. Never overridden by a plan or an individual grant.
2. Global mode ``disabled``   - nobody gets access; individual grants are kept but ignored.
3. Individual block           - an active ``enabled=false`` override denies the user.
4. Global mode                - ``everyone``: allowed unless blocked (3);
                                ``selected``: allowed only with an active ``enabled=true`` grant.
5. Plan entitlement           - for plan-gated features the active subscription's plan (else FREE)
                                must include the feature. An individual grant does NOT bypass the
                                plan; it only satisfies the admin layer (rules 2-4).
6. Quotas and safety          - per-API limits (credits, daily/monthly quotas, approvals, risk
                                limits, kill switch) still apply after access is granted.

Overrides may be temporary: an override whose ``expires_at`` has passed is treated exactly like no
override (the user falls back to the global mode). Admin role does NOT change a user's stored
grants; DB-verified admins pass API gates only because admin-portal screens reuse user endpoints.

This is *feature availability* only. It never bypasses execution safety settings, strategy or
execution approval, risk limits, environment restrictions or the kill switch, and it never
enables broker providers or creates alerts.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models.users import User
from ..db.models.user_feature_access import (
    FeatureAccessGlobalAudit,
    FeatureAccessGlobalSetting,
    UserFeatureAccess,
    UserFeatureAccessAudit,
)

FEATURE_BROKERS = "brokers"
FEATURE_LIVE_TRADING = "live_trading"
FEATURE_ALERTS = "alerts"
# AC-1 feature matrix additions.
FEATURE_BACKTESTING = "backtesting"
FEATURE_FUNDED_BACKTESTING = "funded_backtesting"
FEATURE_BACKTEST_AI_ANALYSIS = "backtest_ai_analysis"
FEATURE_AI_SCREENER = "ai_screener"
FEATURE_SUPPORT_AI = "support_ai"
FEATURE_STRATEGY_BUILDER = "strategy_builder"
FEATURE_STRATEGY_PUBLISHING = "strategy_publishing"
FEATURE_ADVANCED_EXPORTS = "advanced_exports"
FEATURE_COMMUNITY_STRATEGIES = "community_strategies"

# The three original features keep their position (and their 'selected' default).
LEGACY_FEATURE_KEYS: tuple[str, ...] = (FEATURE_BROKERS, FEATURE_LIVE_TRADING, FEATURE_ALERTS)

# Order is the display order used by the admin UI.
FEATURE_KEYS: tuple[str, ...] = LEGACY_FEATURE_KEYS + (
    FEATURE_BACKTESTING,
    FEATURE_FUNDED_BACKTESTING,
    FEATURE_BACKTEST_AI_ANALYSIS,
    FEATURE_AI_SCREENER,
    FEATURE_SUPPORT_AI,
    FEATURE_STRATEGY_BUILDER,
    FEATURE_STRATEGY_PUBLISHING,
    FEATURE_ADVANCED_EXPORTS,
    FEATURE_COMMUNITY_STRATEGIES,
)

FEATURE_LABELS: dict[str, str] = {
    FEATURE_BROKERS: "Brokers",
    FEATURE_LIVE_TRADING: "Live Trading",
    FEATURE_ALERTS: "Alerts",
    FEATURE_BACKTESTING: "Backtesting",
    FEATURE_FUNDED_BACKTESTING: "Funded Backtesting",
    FEATURE_BACKTEST_AI_ANALYSIS: "Backtest AI Analysis",
    FEATURE_AI_SCREENER: "AI Screener",
    FEATURE_SUPPORT_AI: "User AI Support",
    FEATURE_STRATEGY_BUILDER: "Strategy Builder",
    FEATURE_STRATEGY_PUBLISHING: "Strategy Publishing",
    FEATURE_ADVANCED_EXPORTS: "Advanced Exports",
    FEATURE_COMMUNITY_STRATEGIES: "Community Strategies",
}

FEATURE_DESCRIPTIONS: dict[str, str] = {
    FEATURE_BROKERS: "Connect and manage broker accounts, MT5 agent.",
    FEATURE_LIVE_TRADING: "Deployments, live orders, positions, signals and runner.",
    FEATURE_ALERTS: "Price alerts, notification channels, live trade notifications.",
    FEATURE_BACKTESTING: "Start standard backtests.",
    FEATURE_FUNDED_BACKTESTING: "Preview and run funded-account backtests.",
    FEATURE_BACKTEST_AI_ANALYSIS: "Generate AI analysis of a backtest.",
    FEATURE_AI_SCREENER: "Run the AI screener.",
    FEATURE_SUPPORT_AI: "Chat with the AI support assistant.",
    FEATURE_STRATEGY_BUILDER: "Create, edit, duplicate and verify own strategies.",
    FEATURE_STRATEGY_PUBLISHING: "Publish own strategies to the community.",
    FEATURE_ADVANCED_EXPORTS: "Excel / PDF / CSV report exports.",
    FEATURE_COMMUNITY_STRATEGIES: "Browse strategies published by other users.",
}


MODE_DISABLED = "disabled"
MODE_SELECTED = "selected"
MODE_EVERYONE = "everyone"
ACCESS_MODES: tuple[str, ...] = (MODE_DISABLED, MODE_SELECTED, MODE_EVERYONE)
DEFAULT_MODE = MODE_SELECTED

# Mode used while no global row exists. The original three stay 'selected' (unchanged
# behaviour). Every AC-1 feature was available to all users before it joined the matrix, so it
# defaults to 'everyone': adding it to the matrix changes nothing until an admin acts.
FEATURE_DEFAULT_MODES: dict[str, str] = {
    key: (MODE_SELECTED if key in LEGACY_FEATURE_KEYS else MODE_EVERYONE) for key in FEATURE_KEYS
}

MODE_LABELS: dict[str, str] = {
    MODE_DISABLED: "Disabled for everyone",
    MODE_SELECTED: "Selected users only",
    MODE_EVERYONE: "Enabled for everyone",
}

# Rule 1 (operational hard disable): server settings that switch a feature off platform-wide.
OPERATIONAL_SWITCHES: dict[str, str] = {
    FEATURE_BACKTEST_AI_ANALYSIS: "backtest_ai_analysis_enabled",
    FEATURE_SUPPORT_AI: "support_ai_enabled",
}

ACTION_GRANT = "grant"
ACTION_BLOCK = "block"
ACTION_CLEAR = "clear"
OVERRIDE_ACTIONS: tuple[str, ...] = (ACTION_GRANT, ACTION_BLOCK, ACTION_CLEAR)


def default_mode_for(feature_key: Optional[str]) -> str:
    return FEATURE_DEFAULT_MODES.get(feature_key or "", DEFAULT_MODE)


def normalize_mode(value: Any, feature_key: Optional[str] = None) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in ACCESS_MODES else default_mode_for(feature_key)


def resolve_access(mode: Any, override: Optional[bool], feature_key: Optional[str] = None) -> bool:
    """Admin layer (rules 2-4) for an ordinary user from the global mode and their active override."""
    mode = normalize_mode(mode, feature_key)
    if mode == MODE_DISABLED:
        return False
    if mode == MODE_EVERYONE:
        return override is not False
    return override is True


def operationally_enabled(feature_key: str, config: Any = None) -> bool:
    """Rule 1: False when a server kill switch has turned the feature off."""
    setting = OPERATIONAL_SWITCHES.get(feature_key)
    if setting is None:
        return True
    if config is None:
        from ..core.config import settings as config
    return bool(getattr(config, setting, False))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def override_is_active(expires_at: Optional[datetime], now: Optional[datetime] = None) -> bool:
    if expires_at is None:
        return True
    now = now or _utcnow()
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > now


def _active_override_clause():
    return or_(UserFeatureAccess.expires_at.is_(None), UserFeatureAccess.expires_at > func.now())


def parse_user_uuid(value: Any) -> Optional[uuid.UUID]:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def default_feature_map() -> dict[str, bool]:
    return {key: False for key in FEATURE_KEYS}


async def get_feature_map(db: AsyncSession, user_id: Any) -> dict[str, bool]:
    """Active stored grants (absent or expired = False). Kept for backward compatibility."""
    result = default_feature_map()
    for key, value in (await get_override_map(db, user_id)).items():
        result[key] = value is True
    return result


async def get_global_modes(db: AsyncSession) -> dict[str, str]:
    modes = {key: default_mode_for(key) for key in FEATURE_KEYS}
    rows = (await db.execute(select(FeatureAccessGlobalSetting.feature_key, FeatureAccessGlobalSetting.mode))).all()
    for key, mode in rows:
        if key in modes:
            modes[key] = normalize_mode(mode, key)
    return modes


async def get_override_map(db: AsyncSession, user_id: Any) -> dict[str, Optional[bool]]:
    """Active per-user overrides: True = granted, False = blocked, None = none (or expired)."""
    result: dict[str, Optional[bool]] = {key: None for key in FEATURE_KEYS}
    uid = parse_user_uuid(user_id)
    if uid is None:
        return result
    rows = (
        await db.execute(
            select(UserFeatureAccess.feature_key, UserFeatureAccess.enabled)
            .where(UserFeatureAccess.user_id == uid)
            .where(_active_override_clause())
        )
    ).all()
    for key, enabled in rows:
        if key in result:
            result[key] = bool(enabled)
    return result


async def get_override_details(db: AsyncSession, user_id: Any) -> dict[str, Optional[dict[str, Any]]]:
    """Stored override rows (including lapsed ones) for the admin view."""
    result: dict[str, Optional[dict[str, Any]]] = {key: None for key in FEATURE_KEYS}
    uid = parse_user_uuid(user_id)
    if uid is None:
        return result
    rows = (
        await db.execute(
            select(UserFeatureAccess, User.email)
            .outerjoin(User, User.id == UserFeatureAccess.updated_by)
            .where(UserFeatureAccess.user_id == uid)
        )
    ).all()
    now = _utcnow()
    for row, email in rows:
        if row.feature_key not in result:
            continue
        result[row.feature_key] = {
            "enabled": bool(row.enabled),
            "active": override_is_active(row.expires_at, now),
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
            "reason": row.reason,
            "updated_by_email": email,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
    return result


def effective_map(modes: Mapping[str, str], overrides: Mapping[str, Optional[bool]]) -> dict[str, bool]:
    return {key: resolve_access(modes.get(key), overrides.get(key), key) for key in FEATURE_KEYS}


async def get_effective_feature_map(db: AsyncSession, user_id: Any) -> dict[str, bool]:
    """What the user can use at the admin layer (global mode + active individual override)."""
    if parse_user_uuid(user_id) is None:
        return default_feature_map()
    return effective_map(await get_global_modes(db), await get_override_map(db, user_id))


async def has_feature(db: AsyncSession, user_id: Any, feature_key: str) -> bool:
    if feature_key not in FEATURE_KEYS:
        return False
    return (await get_effective_feature_map(db, user_id))[feature_key]


async def is_api_access_allowed(db: AsyncSession, user_id: Any, feature_key: str) -> bool:
    """API gate decision: admin layer (global mode + active override), or a staff account whose
    *database* role is admin.

    The admin exemption exists only because admin-portal screens (market-data cTrader feed,
    deployment compatibility checks, runner tick) reuse these endpoints. It is governed by the
    existing admin authorization, is independent of the global mode, does not change the admin's
    stored grants, and admin accounts cannot open the user workspace.
    """
    if feature_key not in FEATURE_KEYS:
        return False
    uid = parse_user_uuid(user_id)
    if uid is None:
        return False
    row = (
        await db.execute(
            select(User.role, UserFeatureAccess.enabled, FeatureAccessGlobalSetting.mode)
            .select_from(User)
            .outerjoin(
                UserFeatureAccess,
                and_(
                    UserFeatureAccess.user_id == User.id,
                    UserFeatureAccess.feature_key == feature_key,
                    _active_override_clause(),
                ),
            )
            .outerjoin(FeatureAccessGlobalSetting, FeatureAccessGlobalSetting.feature_key == feature_key)
            .where(User.id == uid)
        )
    ).first()
    if row is None:
        return False
    role, enabled, mode = row
    if str(role or "").lower() == "admin":
        return True
    return resolve_access(mode, None if enabled is None else bool(enabled), feature_key)


# --- Plan-aware access states -------------------------------------------------------------
# The admin layer above (global mode + individual override) is unchanged. These helpers add
# the subscription-plan layer on top of it. A global enable never bypasses a plan restriction,
# and a paid plan never bypasses a global disable or an individual block.

STATE_AVAILABLE = "available"
STATE_UPGRADE_REQUIRED = "upgrade_required"
STATE_ACCESS_RESTRICTED = "access_restricted"
STATE_UNAVAILABLE = "unavailable"

LIVE_REQUIRES_SUBSCRIPTION_KEY = "billing_live_trading_requires_subscription"


async def _optional_scalar(db: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[bool, Any]:
    """Run a read against a table that may not exist yet. ``(ok, value)``.

    Uses a SAVEPOINT, so a missing table cannot abort the caller's transaction (PostgreSQL would
    otherwise reject every later statement in the same request).
    """
    from sqlalchemy import text

    try:
        async with db.begin_nested():
            return True, (await db.execute(text(sql), params)).scalar()
    except Exception:
        return False, None


async def live_trading_plan_required(db: AsyncSession) -> bool:
    """Read-only view of the existing admin billing switch (missing/unreadable -> required)."""
    ok, value = await _optional_scalar(db, "SELECT value FROM app_settings WHERE key = :key LIMIT 1", {"key": LIVE_REQUIRES_SUBSCRIPTION_KEY})
    if not ok:
        return True
    raw = str(value if value is not None else "true").strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


async def plan_allows_feature(db: AsyncSession, entitlements: Any, feature_key: str) -> bool:
    """Rule 5. Features without a plan entitlement (FEATURE_TO_ENTITLEMENT maps them to None)
    are not plan-gated here; their plan rules, if any, stay in their own endpoint."""
    from .subscriptions.entitlements import FEATURE_TO_ENTITLEMENT

    if feature_key not in FEATURE_TO_ENTITLEMENT:
        return False
    entitlement_key = FEATURE_TO_ENTITLEMENT[feature_key]
    if entitlement_key is None:
        return True
    if feature_key == FEATURE_LIVE_TRADING and not await live_trading_plan_required(db):
        return True
    return bool(entitlements.allows(entitlement_key))


async def user_has_feature_data(db: AsyncSession, user_id: Any, feature_key: str) -> bool:
    """Whether the user already owns records for a feature (kept viewable after a downgrade)."""
    uid = parse_user_uuid(user_id)
    if uid is None:
        return False
    table = {
        FEATURE_BROKERS: "broker_accounts",
        FEATURE_ALERTS: "price_alerts",
        FEATURE_LIVE_TRADING: "strategy_deployments",
    }.get(feature_key)
    if table is None:
        return False
    ok, value = await _optional_scalar(db, f"SELECT EXISTS (SELECT 1 FROM {table} WHERE user_id = :uid)", {"uid": uid})
    return bool(value) if ok else False


def resolve_feature_state(
    feature_key: str,
    *,
    operational: bool,
    mode: str,
    override: Optional[bool],
    plan_ok: bool,
) -> str:
    """The resolution policy (module docstring) as one pure function: the first denial wins."""
    if not operational or normalize_mode(mode, feature_key) == MODE_DISABLED:
        return STATE_UNAVAILABLE  # rules 1-2: never overridden by a plan or a grant
    if not resolve_access(mode, override, feature_key):
        return STATE_ACCESS_RESTRICTED  # rules 3-4
    if not plan_ok:
        return STATE_UPGRADE_REQUIRED  # rule 5: a grant does not bypass the plan
    return STATE_AVAILABLE


async def get_feature_states(db: AsyncSession, user_id: Any) -> dict[str, Any]:
    """Full per-feature decision for the user UI (and messaging): admin layer + plan layer."""
    from .subscriptions.entitlements import FEATURE_TO_ENTITLEMENT, get_user_entitlements, minimum_plan_for

    modes = await get_global_modes(db)
    overrides = await get_override_map(db, user_id)
    admin_map = effective_map(modes, overrides)
    entitlements = await get_user_entitlements(db, user_id)
    states: dict[str, dict[str, Any]] = {}
    required_cache: dict[str, str] = {}
    for key in FEATURE_KEYS:
        plan_ok = await plan_allows_feature(db, entitlements, key)
        admin_ok = admin_map[key]
        operational = operationally_enabled(key)
        entitlement_key = FEATURE_TO_ENTITLEMENT.get(key)
        required_plan = None
        if entitlement_key is not None:
            if entitlement_key not in required_cache:
                required_cache[entitlement_key] = await minimum_plan_for(db, entitlement_key)
            required_plan = required_cache[entitlement_key]
        state = resolve_feature_state(key, operational=operational, mode=modes[key], override=overrides[key], plan_ok=plan_ok)
        # Legacy precedence for messaging: a missing plan is reported before a missing grant, so
        # users know to upgrade first (the decision itself is identical: both deny).
        if state == STATE_ACCESS_RESTRICTED and not plan_ok:
            state = STATE_UPGRADE_REQUIRED
        if state == STATE_UNAVAILABLE:
            message = f"{FEATURE_LABELS[key]} is temporarily unavailable."
        elif state == STATE_UPGRADE_REQUIRED:
            message = f"{FEATURE_LABELS[key]} requires the {(required_plan or 'PRO').title()} plan or higher."
        elif state == STATE_ACCESS_RESTRICTED:
            message = (
                f"{FEATURE_LABELS[key]} is included in your plan, but access has not been enabled for your account yet."
                if overrides[key] is not False
                else f"{FEATURE_LABELS[key]} has been restricted for your account."
            )
        else:
            message = None
        read_only = False
        if state == STATE_UPGRADE_REQUIRED and admin_ok:
            # Existing records stay viewable (and removable) after a downgrade or expiry.
            read_only = await user_has_feature_data(db, user_id, key)
        states[key] = {
            "state": state,
            "available": state == STATE_AVAILABLE,
            "admin_allowed": admin_ok,
            "plan_allowed": plan_ok,
            "operational": operational,
            "plan_gated": entitlement_key is not None,
            "required_plan": required_plan,
            "read_only_access": read_only,
            "message": message,
        }
    return {
        "features": {key: states[key]["available"] for key in FEATURE_KEYS},
        "states": states,
        "global_modes": modes,
        "plan": {
            "code": entitlements.plan_code,
            "billing_period": entitlements.billing_period,
            "subscription_active": entitlements.subscription_active,
            "end_at": entitlements.end_at.isoformat() if entitlements.end_at else None,
        },
    }


async def get_override_counts(db: AsyncSession) -> dict[str, dict[str, int]]:
    """Active individual grants/blocks per feature (lapsed temporary overrides excluded)."""
    counts = {key: {"granted": 0, "blocked": 0} for key in FEATURE_KEYS}
    rows = (
        await db.execute(
            select(UserFeatureAccess.feature_key, UserFeatureAccess.enabled, func.count())
            .join(User, User.id == UserFeatureAccess.user_id)
            .where(func.lower(func.coalesce(User.role, "")) != "admin")
            .where(_active_override_clause())
            .group_by(UserFeatureAccess.feature_key, UserFeatureAccess.enabled)
        )
    ).all()
    for key, enabled, count in rows:
        if key in counts:
            counts[key]["granted" if enabled else "blocked"] += int(count or 0)
    return counts


async def set_global_mode(db: AsyncSession, feature_key: str, mode: str, actor_user_id: Any = None) -> bool:
    """Set a feature's global mode; writes an audit row when it actually changes. Does not commit.

    Individual grants/blocks are never modified, so switching modes is fully reversible.
    Returns True when the mode changed.
    """
    if feature_key not in FEATURE_KEYS:
        raise ValueError(f"Unknown feature key: {feature_key}")
    if mode not in ACCESS_MODES:
        raise ValueError(f"Unknown access mode: {mode}")
    actor = parse_user_uuid(actor_user_id)
    row = (
        await db.execute(
            select(FeatureAccessGlobalSetting)
            .where(FeatureAccessGlobalSetting.feature_key == feature_key)
            .with_for_update()
        )
    ).scalar_one_or_none()
    old = normalize_mode(row.mode if row is not None else None, feature_key)
    if old == mode:
        return False
    if row is None:
        db.add(FeatureAccessGlobalSetting(feature_key=feature_key, mode=mode, updated_by=actor))
    else:
        row.mode = mode
        row.updated_by = actor
    db.add(FeatureAccessGlobalAudit(feature_key=feature_key, old_mode=old, new_mode=mode, changed_by=actor))
    await db.flush()
    return True


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def set_features(
    db: AsyncSession,
    user_id: uuid.UUID,
    changes: Mapping[str, bool],
    actor_user_id: Any = None,
    *,
    reason: Optional[str] = None,
    expires_at: Optional[datetime] = None,
) -> dict[str, bool]:
    """Grant (True) or block (False) features, optionally until ``expires_at``. Does not commit.

    The caller validates keys and that ``expires_at`` lies in the future. An audit row is written
    for every real change (value, expiry or a lapsed override being renewed); a repeated identical
    save writes nothing.
    """
    actor = parse_user_uuid(actor_user_id)
    expires_at = _aware(expires_at)
    reason = (reason or "").strip() or None
    existing = {
        row.feature_key: row
        for row in (
            await db.execute(
                select(UserFeatureAccess).where(UserFeatureAccess.user_id == user_id).with_for_update()
            )
        ).scalars().all()
    }
    now = _utcnow()
    for key, enabled in changes.items():
        enabled = bool(enabled)
        row = existing.get(key)
        old = bool(row.enabled) if row is not None and override_is_active(row.expires_at, now) else None
        old_expiry = _aware(row.expires_at) if row is not None and old is not None else None
        changed = old != enabled or old_expiry != expires_at
        if row is None:
            row = UserFeatureAccess(user_id=user_id, feature_key=key, enabled=enabled, updated_by=actor,
                                    expires_at=expires_at, reason=reason)
            db.add(row)
        elif changed:
            row.enabled = enabled
            row.expires_at = expires_at
            row.reason = reason
            row.updated_by = actor
        if changed:
            db.add(
                UserFeatureAccessAudit(
                    user_id=user_id,
                    feature_key=key,
                    old_enabled=old,
                    new_enabled=enabled,
                    action=ACTION_GRANT if enabled else ACTION_BLOCK,
                    reason=reason,
                    expires_at=expires_at,
                    changed_by=actor,
                )
            )
    await db.flush()
    return await get_feature_map(db, user_id)


async def clear_feature_override(
    db: AsyncSession,
    user_id: uuid.UUID,
    feature_key: str,
    actor_user_id: Any = None,
    *,
    reason: Optional[str] = None,
) -> bool:
    """Remove a user's individual setting so the feature follows its global mode again.

    Writes an audit row when a row existed. Does not commit. Returns True when something changed.
    """
    if feature_key not in FEATURE_KEYS:
        raise ValueError(f"Unknown feature key: {feature_key}")
    row = (
        await db.execute(
            select(UserFeatureAccess)
            .where(UserFeatureAccess.user_id == user_id, UserFeatureAccess.feature_key == feature_key)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    old = bool(row.enabled) if override_is_active(row.expires_at) else None
    await db.delete(row)
    db.add(
        UserFeatureAccessAudit(
            user_id=user_id,
            feature_key=feature_key,
            old_enabled=old,
            new_enabled=None,
            action=ACTION_CLEAR,
            reason=(reason or "").strip() or None,
            expires_at=None,
            changed_by=parse_user_uuid(actor_user_id),
        )
    )
    await db.flush()
    return True
