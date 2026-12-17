"""Owner-private live deployment for TRUSTED, allowlisted authors.

Default platform rule (unchanged): only PUBLIC strategies enabled in the admin
Deployment Gate can be deployed, and user-authored code (engine_mode USER_SANDBOX)
is never loaded by live workers.

Opt-in exception, OFF by default (settings.live_owner_private_deploy_enabled):
a user whose id is in settings.live_owner_private_deploy_user_ids may deploy a
strategy only when ALL of these hold:

  * the strategy is NOT public (it stays private; nobody else can list or deploy it),
  * the deployment owner created it (strategy.created_by == deployment owner),
  * it is user-authored and its CURRENT content passed verification
    (lifecycle BACKTEST_READY and the content hash recomputed from what will run
    equals the verified hash; any edit resets verification and blocks it again),
  * the requested mode is listed in settings.live_owner_private_deploy_modes.

Allowlisted users' code runs inside the live worker process, exactly like
admin-created strategies. Only list users whose code you trust as much as admin code.
"""
from __future__ import annotations

from typing import Any

from ...core.config import settings
from ..user_strategy_service import content_is_verified, is_user_authored, latest_verification
from ..strategy_sandbox.contract import RUN_PASSED

# engine_mode used for DB source that is trusted to load in-process (admin strategies).
TRUSTED_ENGINE_MODE = "DYNAMIC_DB"


def _csv(value: Any) -> set[str]:
    return {part.strip().lower() for part in str(value or "").split(",") if part.strip()}


def feature_enabled() -> bool:
    return bool(getattr(settings, "live_owner_private_deploy_enabled", False))


def trusted_user(user_id: Any) -> bool:
    if not feature_enabled() or user_id in (None, ""):
        return False
    return str(user_id).strip().lower() in _csv(getattr(settings, "live_owner_private_deploy_user_ids", ""))


def allowed_modes() -> set[str]:
    return {m.upper() for m in _csv(getattr(settings, "live_owner_private_deploy_modes", "DEMO,LIVE"))} & {"DEMO", "LIVE"}


def ineligibility_reason(strategy: Any, owner_user_id: Any, mode: str | None = None) -> str | None:
    """None when eligible; otherwise a short, user-facing reason. Pure (no DB)."""
    if strategy is None:
        return "Strategy not found."
    if str(getattr(strategy, "visibility", "") or "").upper() == "PUBLIC":
        return "Strategy is public; the published Deployment Gate rule applies."
    if not trusted_user(owner_user_id):
        return "Private strategies can only be deployed by allowlisted owners."
    if str(getattr(strategy, "created_by", "") or "").lower() != str(owner_user_id).lower():
        return "Only the strategy's creator can deploy a private strategy."
    if not is_user_authored(strategy):
        return "Only user-authored strategies use owner-private deployment."
    if not content_is_verified(strategy):
        return "Verify the strategy first: its current version has not passed verification."
    if mode is not None and str(mode).upper() not in allowed_modes():
        return f"Owner-private deployment is not enabled for {str(mode).upper()} mode."
    return None


def is_eligible(strategy: Any, owner_user_id: Any, mode: str | None = None) -> bool:
    return ineligibility_reason(strategy, owner_user_id, mode) is None


async def ineligibility_reason_db(db, strategy: Any, owner_user_id: Any, mode: str | None = None) -> str | None:
    """Same as ineligibility_reason plus: the latest verification run PASSED for exactly this hash."""
    reason = ineligibility_reason(strategy, owner_user_id, mode)
    if reason is not None:
        return reason
    run = await latest_verification(db, strategy)
    if run is None or run.status != RUN_PASSED or run.content_sha256 != strategy.content_sha256 \
            or str(run.strategy_id) != str(strategy.id):
        return "Verify the strategy first: no passed verification record for its current version."
    return None


def eligible_modes(strategy: Any, owner_user_id: Any) -> list[str]:
    return sorted(m for m in allowed_modes() if is_eligible(strategy, owner_user_id, m))


def live_parameters(strategy: Any, owner_user_id: Any) -> dict[str, Any]:
    """Parameters to hand to resolve_strategy() for a live deployment.

    Eligible owner-private strategy: a COPY marked as trusted DB source so the
    dynamic loader may load it. Everything else: the stored parameters unchanged,
    so resolve_strategy() keeps refusing user-authored code.
    """
    params = strategy.parameters if isinstance(getattr(strategy, "parameters", None), dict) else {}
    if not is_eligible(strategy, owner_user_id):
        return params
    trusted = dict(params)
    trusted["engine_mode"] = TRUSTED_ENGINE_MODE
    return trusted
