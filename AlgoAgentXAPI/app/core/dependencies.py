from typing import Dict, Any
from datetime import datetime, timedelta
from typing import Optional
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import String, cast, select, text

from .security import SAFE_METHODS, csrf_valid, extract_token, get_user_from_token, is_jti_revoked
from ..db.session import async_session
from ..db.models import Plan
from ..services.subscriptions import SubscriptionLifecycleService, SubscriptionLifecycleState
from ..services.subscriptions.entitlements import resolve_plan_features

security = HTTPBearer(auto_error=False)


async def get_db() -> AsyncSession:
    session = async_session()
    try:
        yield session
    finally:
        await session.close()


def _unauthorized(code: str = "INVALID_SESSION", message: str = "Invalid authentication credentials") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": code, "message": message} if code != "INVALID_SESSION" else message,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> dict:
    """Verify the session (HttpOnly cookie or bearer header) AND the account behind it.

    A valid signature is not enough:
      * cookie sessions must present the CSRF token on state-changing requests;
      * a logged-out session (revoked jti) or a stale session_version gets 401;
      * deleted accounts get 401, deactivated accounts 403;
      * the role comes from the database, and admin privileges additionally require a
        session that was issued to an admin through MFA (claim ``adm``). A session issued
        while the account was a normal user never gains admin rights.
    """
    from .account_status import DEACTIVATED_DETAIL, load_account_state

    token, source = extract_token(request)
    claims = get_user_from_token(token) if token else None
    if not claims or not claims.get("user_id"):
        raise _unauthorized()

    if source == "cookie" and request.method.upper() not in SAFE_METHODS and not csrf_valid(request, claims):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={"code": "CSRF_FAILED", "message": "Missing or invalid CSRF token"})

    if await is_jti_revoked(claims.get("jti")):
        raise _unauthorized("SESSION_REVOKED", "Your session has ended. Please sign in again.")

    try:
        account = await load_account_state(db, claims["user_id"])
        # Read-only check on the request's shared session: end its implicit transaction
        # so the endpoint starts from a clean session, exactly as before this check.
        await db.rollback()
    except Exception:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to verify account")
    if not account.exists:
        raise _unauthorized()
    if int(claims.get("session_version", -1)) != int(account.session_version):
        raise _unauthorized("SESSION_REVOKED", "Your session has ended. Please sign in again.")
    if not account.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={"code": "ACCOUNT_DEACTIVATED", "message": DEACTIVATED_DETAIL})

    if account.role == "admin":
        if not (claims.get("adm") and claims.get("mfa")):
            # Promoted after this session was issued, or an admin session without MFA.
            raise _unauthorized("SESSION_REVOKED", "Please sign in again through the admin login.")
        role = "admin"
    else:
        role = "user"

    return {
        "user_id": claims["user_id"],
        "email": claims.get("email"),
        "role": role,
        "mfa": bool(claims.get("mfa")),
        "mfa_at": claims.get("mfa_at"),
        "jti": claims.get("jti"),
        "exp": claims.get("exp"),
        "session_version": account.session_version,
    }


async def get_user_entitlements(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    user_id = str(current_user["user_id"])
    try:
        cycle = await SubscriptionLifecycleService.ensure_user_subscription_cycle(
            db,
            user_id,
            for_update=False,
            auto_commit=False,
        )
        subscription = cycle.get("subscription")
        plan: Plan | None = cycle.get("plan")
        lifecycle_state = str(cycle.get("lifecycle_state") or SubscriptionLifecycleState.NONE.value)

        if subscription and lifecycle_state in {
            SubscriptionLifecycleState.ACTIVE.value,
            SubscriptionLifecycleState.TRIAL.value,
        }:
            plan_code = str(getattr(subscription, "plan_code_snapshot", None) or getattr(plan, "code", None) or "FREE").upper()
            billing_period = str(getattr(subscription, "billing_period_snapshot", None) or getattr(plan, "billing_period", None) or "NONE").upper()
            features = resolve_plan_features(plan_code, getattr(plan, "features", None) or {})
            subscription_state = "TRIAL" if lifecycle_state == SubscriptionLifecycleState.TRIAL.value else "ACTIVE"
            return {
                "plan_code": plan_code,
                "billing_period": billing_period,
                "price_inr": int(getattr(subscription, "plan_price_inr", None) or getattr(plan, "price_inr", 0) or 0),
                "included_credits": int(cycle.get("included_remaining") or 0),
                "included_credits_total": int(cycle.get("included_total") or 0),
                "next_credit_refill_at": cycle.get("next_refill_at"),
                "last_credit_refill_at": cycle.get("last_refill_at"),
                "features": features,
                "subscription_id": str(subscription.id),
                "subscription_status": subscription_state,
                "subscription_state": subscription_state,
                "trial_remaining_days": 0,
                "is_trial": lifecycle_state == SubscriptionLifecycleState.TRIAL.value,
                "is_premium": plan_code != "FREE",
            }
    except Exception:
        pass

    free_plan = (
        await db.execute(
            select(Plan)
            .where(cast(Plan.code, String).ilike("FREE"), Plan.is_active == True)
            .order_by(Plan.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    free_features = resolve_plan_features("FREE", getattr(free_plan, "features", None) or {})
    return {
        "plan_code": "FREE",
        "billing_period": "NONE",
        "price_inr": 0,
        "included_credits": 0,
        "included_credits_total": int(getattr(free_plan, "included_credits", 0) or 0),
        "next_credit_refill_at": None,
        "last_credit_refill_at": None,
        "features": free_features,
        "subscription_id": None,
        "subscription_status": "EXPIRED",
        "subscription_state": "EXPIRED",
        "trial_remaining_days": 0,
        "is_trial": False,
        "is_premium": False,
    }


async def count_backtests_today(db: AsyncSession, user_id: str) -> int:
    """Standard backtests the user started today (UTC): queued, running or finished.

    Counted from the durable job rows written by /backtests/run, so repeated API calls cannot
    bypass the limit. Jobs that failed or were cancelled do not count against the quota.
    """
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    result = await db.execute(
        text("""
            SELECT COUNT(*) FROM job_status
            WHERE CAST(user_id AS TEXT) = :user_id
              AND job_type = 'backtest'
              AND created_at >= :start_date
              AND LOWER(COALESCE(status, '')) NOT IN ('failed', 'cancelled', 'canceled', 'error')
        """),
        {"user_id": str(user_id), "start_date": today_start},
    )
    return int(result.scalar() or 0)


ACTIVE_BACKTEST_JOB_STATUSES = ("queued", "pending", "running", "retry", "processing")


async def count_active_backtests(db: AsyncSession, user_id: str) -> int:
    """Standard backtest jobs of this user that are queued or running right now.

    Rows older than 24h are ignored so an orphaned job row can never lock a user out; the
    existing recovery/reconciliation logic owns those.
    """
    result = await db.execute(
        text("""
            SELECT COUNT(*) FROM job_status
            WHERE CAST(user_id AS TEXT) = :user_id
              AND job_type = 'backtest'
              AND LOWER(COALESCE(status, '')) IN ('queued', 'pending', 'running', 'retry', 'processing')
              AND created_at >= :since
        """),
        {"user_id": str(user_id), "since": datetime.utcnow() - timedelta(hours=24)},
    )
    return int(result.scalar() or 0)


def backtest_limits_from_features(features: Dict[str, Any]) -> Dict[str, int]:
    resolved = features or {}
    return {
        "max_backtests_per_day": int(resolved.get("daily_backtests") or resolved.get("backtests_per_day") or 5),
        "max_date_range_days": int(resolved.get("max_date_range_days") or 30),
        "max_concurrent_backtests": int(resolved.get("max_concurrent_backtests") or 1),
    }


async def enforce_backtest_plan_limits(
    db: AsyncSession,
    *,
    user_id: str,
    entitlements: Dict[str, Any],
    start_date: Any,
    end_date: Any,
) -> Dict[str, Any]:
    """Server-side plan limits for a new standard backtest: date range, daily and concurrent jobs.

    Takes a per-user transaction advisory lock first; it is held until the caller commits the
    new job row, so concurrent submissions are serialised and cannot exceed the quotas.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"backtest-plan-quota:{user_id}"},
    )
    limits = backtest_limits_from_features((entitlements or {}).get("features") or {})
    plan_code = str((entitlements or {}).get("plan_code") or "FREE").upper()
    try:
        start = datetime.fromisoformat(str(start_date)[:10])
        end = datetime.fromisoformat(str(end_date)[:10])
        span_days = (end - start).days
    except (TypeError, ValueError):
        span_days = None
    if span_days is not None and span_days > limits["max_date_range_days"]:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": "PLAN_DATE_RANGE_LIMIT",
                "plan_code": plan_code,
                "max_date_range_days": limits["max_date_range_days"],
                "requested_days": span_days,
                "upgrade_url": "/pricing",
                "message": f"Your {plan_code.title()} plan allows backtests up to {limits['max_date_range_days']} days. Shorten the range or upgrade your plan.",
            },
        )
    daily_count = await count_backtests_today(db, user_id)
    if daily_count >= limits["max_backtests_per_day"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "PLAN_DAILY_BACKTEST_LIMIT",
                "plan_code": plan_code,
                "max_backtests_per_day": limits["max_backtests_per_day"],
                "daily_backtest_count": daily_count,
                "upgrade_url": "/pricing",
                "message": f"Daily backtest limit reached. Your {plan_code.title()} plan allows {limits['max_backtests_per_day']} backtests per day.",
            },
        )
    active_count = await count_active_backtests(db, user_id)
    if active_count >= limits["max_concurrent_backtests"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "PLAN_CONCURRENT_BACKTEST_LIMIT",
                "plan_code": plan_code,
                "max_concurrent_backtests": limits["max_concurrent_backtests"],
                "active_backtests": active_count,
                "upgrade_url": "/pricing",
                "message": (
                    f"You already have {active_count} backtest(s) queued or running. Your {plan_code.title()} plan allows "
                    f"{limits['max_concurrent_backtests']} at a time; a new one can start as soon as a current job finishes."
                ),
            },
        )
    return {**limits, "daily_backtest_count": daily_count, "active_backtests": active_count, "can_run_backtest": True}


async def check_backtest_limits(
    current_user: dict = Depends(get_current_user),
    entitlements: Dict[str, Any] = Depends(get_user_entitlements),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Backward-compatible limit helper for existing modules (daily count only)."""
    limits = backtest_limits_from_features(entitlements.get("features", {}))
    try:
        daily_count = await count_backtests_today(db, str(current_user["user_id"]))
    except Exception:
        daily_count = 0
    if daily_count >= limits["max_backtests_per_day"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Daily backtest limit exceeded. Plan allows {limits['max_backtests_per_day']} backtests per day.",
        )
    return {**limits, "daily_backtest_count": daily_count, "can_run_backtest": True}


async def check_ai_screener_limits(
    current_user: dict = Depends(get_current_user),
    entitlements: Dict[str, Any] = Depends(get_user_entitlements),
    db: AsyncSession = Depends(get_db),
    mode: str | None = None,
    depth: str | None = None,
) -> Dict[str, Any]:
    """Backward-compatible AI screener limit helper for existing routers."""
    plan_features = entitlements.get("features", {})
    max_ai_runs_per_day = int(plan_features.get("ai_runs_per_day", 3) or 3)
    plan_code = str(entitlements.get("plan_code") or "FREE").upper()

    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    try:
        result = await db.execute(
            text("""
                SELECT COUNT(*) AS count
                FROM credit_transactions
                WHERE CAST(user_id AS TEXT) = :user_id
                  AND type = 'DEBIT'
                  AND reason LIKE '%AI%'
                  AND created_at >= :start_date
                  AND created_at < :end_date
            """),
            {"user_id": str(current_user["user_id"]), "start_date": today_start, "end_date": today_end},
        )
        daily_count = int(result.scalar() or 0)
    except Exception:
        daily_count = 0

    if daily_count >= max_ai_runs_per_day:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Daily AI screener limit exceeded. Plan allows {max_ai_runs_per_day} runs per day.",
        )

    is_trial = bool(entitlements.get("is_trial", False))
    if mode and depth:
        if plan_code == "FREE" and (mode != "basic" or depth != "light"):
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "detail": "Upgrade required",
                    "code": "PLAN_REQUIRED",
                    "message": "Advanced AI screener features require a premium subscription. Free users can only use basic mode with light depth.",
                },
            )
        elif is_trial and (mode not in ["basic", "advanced"] or depth not in ["light", "medium"]):
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "detail": "Upgrade required",
                    "code": "PLAN_REQUIRED",
                    "message": "Deep analysis and premium features require a paid subscription. Trial users can access basic and advanced modes with light and medium depth.",
                },
            )

    return {
        "daily_ai_runs_count": daily_count,
        "max_ai_runs_per_day": max_ai_runs_per_day,
        "can_run_ai_screener": True,
        "plan_code": plan_code,
        "is_trial": is_trial,
        "allowed_modes": ["basic"] if plan_code == "FREE" else (["basic", "advanced"] if is_trial else ["basic", "advanced", "premium"]),
        "allowed_depths": ["light"] if plan_code == "FREE" else (["light", "medium"] if is_trial else ["light", "medium", "deep"]),
    }


async def get_admin_user(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Require an active admin account AND an admin session that passed MFA.

    get_current_user already checked the database role, session version and the
    session's ``adm``/``mfa`` claims; this re-reads the role uncached so a demotion is
    effective on the very next request, in every process.
    """
    from .account_status import load_account_state

    if current_user.get("role") != "admin" or not current_user.get("mfa"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    try:
        account = await load_account_state(db, current_user.get("user_id"), use_cache=False)
        await db.rollback()
    except Exception:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to verify admin session")
    if not account.exists or not account.is_active or account.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    if int(current_user.get("session_version", -1)) != account.session_version:
        raise _unauthorized("SESSION_REVOKED", "Your session has ended. Please sign in again.")
    return current_user


def admin_reauth_max_age_seconds() -> int:
    from .config import settings

    return int(getattr(settings, "admin_reauth_max_age_seconds", 900) or 900)


def ensure_recent_admin_mfa(current_user: dict) -> None:
    """Raise 403 ADMIN_REAUTH_REQUIRED unless this admin session completed MFA recently."""
    import time

    mfa_at = current_user.get("mfa_at")
    try:
        fresh = bool(current_user.get("mfa")) and mfa_at is not None and (time.time() - float(mfa_at)) <= admin_reauth_max_age_seconds()
    except (TypeError, ValueError):
        fresh = False
    if not fresh:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMIN_REAUTH_REQUIRED",
                "message": "For security, sign in again with your password and OTP before changing user privileges.",
            },
        )


async def get_recently_verified_admin(current_user: dict = Depends(get_admin_user)) -> dict:
    """Admin whose MFA was completed recently: required for privilege changes."""
    ensure_recent_admin_mfa(current_user)
    return current_user


# Router-level plan enforcement. Live Trading is intentionally NOT plan-gated at router level:
# its plan check runs on deploy/start/resume actions (live_subscription_gate), so an expired
# subscriber can always still view, pause, stop and close what is already running.
# Funded Backtesting (AC-1) is plan-gated on its gated (POST) routes only: run and preview.
# Advanced Exports (AC-3) follow the plan's export_results flag on every method: export endpoints
# are GETs, and ordinary report viewing is not behind this feature, so it stays available.
PLAN_GATED_ROUTER_FEATURES = frozenset({"brokers", "alerts", "funded_backtesting", "advanced_exports"})
_PLAN_GATED_ALL_METHODS = frozenset({"advanced_exports"})
# Without the plan, a user may still view and remove their existing records, nothing else.
_DOWNGRADED_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "DELETE"})


async def _plan_gate_detail(db: AsyncSession, user_id: Any, feature_key: str, request: Request) -> Optional[dict]:
    """None when the user's plan allows this request, else an UPGRADE_REQUIRED detail."""
    from ..services.feature_access import FEATURE_LABELS, plan_allows_feature
    from ..services.subscriptions.entitlements import (
        FEATURE_TO_ENTITLEMENT,
        get_user_entitlements,
        minimum_plan_for,
        upgrade_required_detail,
    )

    method = str(request.method or "").upper()
    path = str(request.url.path or "").lower()
    # Viewing/removing own records is allowed on every plan, so no plan lookup is needed.
    # Connect/OAuth start URLs are GETs but begin a broker connection: they need the plan.
    if feature_key not in _PLAN_GATED_ALL_METHODS and method in _DOWNGRADED_SAFE_METHODS and "connect" not in path and "redirect-uri" not in path:
        return None
    entitlements = await get_user_entitlements(db, user_id)
    if await plan_allows_feature(db, entitlements, feature_key):
        return None
    required = await minimum_plan_for(db, FEATURE_TO_ENTITLEMENT[feature_key])
    return upgrade_required_detail(
        feature=feature_key,
        label=FEATURE_LABELS[feature_key],
        plan_code=entitlements.plan_code,
        required_plan=required,
    )


def require_feature(feature_key: str):
    """Dependency factory: 403 unless the authenticated user has `feature_key` enabled in the database.

    Identity comes only from the verified bearer token. Staff accounts whose DATABASE role is
    admin pass (admin-portal screens reuse some of these endpoints); JWT role claims are ignored.
    Runs before the endpoint body, so a denied request cannot cause side effects.
    """
    from ..services.feature_access import FEATURE_KEYS, FEATURE_LABELS, is_api_access_allowed

    if feature_key not in FEATURE_KEYS:
        raise ValueError(f"Unknown feature key: {feature_key}")

    async def _require_feature(
        request: Request,
        current_user: dict = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> dict:
        upgrade_detail = None
        try:
            allowed = await is_api_access_allowed(db, current_user.get("user_id"), feature_key)
            if allowed and feature_key in PLAN_GATED_ROUTER_FEATURES and str(current_user.get("role") or "").lower() != "admin":
                upgrade_detail = await _plan_gate_detail(db, current_user.get("user_id"), feature_key, request)
            # End the read-only transaction so the endpoint receives the session in the same
            # clean state it had before this check existed (nothing was written).
            await db.rollback()
        except Exception:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to verify feature access")
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "FEATURE_DISABLED",
                    "feature": feature_key,
                    "message": f"{FEATURE_LABELS[feature_key]} is currently unavailable for your account.",
                },
            )
        if upgrade_detail is not None:
            raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=upgrade_detail)
        return current_user

    _require_feature.__name__ = f"require_feature_{feature_key}"
    return _require_feature
