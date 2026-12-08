"""One-time free starter credits (Phase E).

Every new account receives the FREE plan allocation exactly once, as wallet
credits recorded in the normal ``credit_transactions`` ledger (no parallel
credit system). The amount is configuration, not code: it is the live FREE
plan's ``included_credits`` (editable in Admin -> Pricing). Only when no FREE
plan row exists at all does it fall back to the catalog default.

Idempotency: ``user_starter_credit_grants`` has PK ``user_id`` and the grant is
claimed with ``INSERT ... ON CONFLICT DO NOTHING RETURNING``. Whichever path
(email signup, Google signup, admin-created user, first FREE activation)
claims the row first grants; every later or concurrent call is a no-op. The
ledger credit and the claim row are written in the caller's transaction, so
either both persist or neither does.

Users who already consumed a FREE allocation through the legacy FREE
subscription path get a zero-amount marker, never a second allocation.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import String, cast, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...billing.plan_catalog import PlanCatalog
from ...db.models import CreditTransactionType, Plan, UserStarterCreditGrant, UserSubscription
from .management import CreditManagementService

logger = logging.getLogger(__name__)

STARTER_CREDIT_SOURCE = "starter_grant"

SOURCE_SIGNUP = "signup"
SOURCE_GOOGLE_SIGNUP = "google_signup"
SOURCE_ADMIN_CREATE = "admin_create"
SOURCE_FREE_ACTIVATION = "free_plan_activation"
SOURCE_LEGACY_FREE_PLAN = "legacy_free_plan"


@dataclass(frozen=True)
class StarterCreditConfig:
    amount: int
    plan_id: Optional[str]
    origin: str  # "plan" | "plan_inactive" | "catalog_default"


@dataclass(frozen=True)
class StarterGrantResult:
    granted: bool
    amount: int
    source: str
    already_provisioned: bool
    credit_transaction_id: Optional[str] = None


async def resolve_starter_credit_config(db: AsyncSession) -> StarterCreditConfig:
    """The starter amount comes from the live FREE plan row (admin-configurable).

    - Active FREE plan row: its ``included_credits`` (0 disables the grant).
    - FREE plan row exists but every one is inactive: the free tier is disabled -> 0.
    - No FREE plan row at all (fresh database): the catalog default.
    """
    rows = (
        await db.execute(
            select(Plan)
            .where(func.upper(Plan.code) == "FREE")
            .order_by(Plan.is_active.desc(), Plan.created_at.desc())
        )
    ).scalars().all()
    if rows:
        none_period = [r for r in rows if str(r.billing_period or "").upper() == "NONE"]
        candidates = none_period or rows
        active = [r for r in candidates if r.is_active]
        if not active:
            return StarterCreditConfig(amount=0, plan_id=str(candidates[0].id), origin="plan_inactive")
        plan = active[0]
        return StarterCreditConfig(amount=max(0, int(plan.included_credits or 0)), plan_id=str(plan.id), origin="plan")
    return StarterCreditConfig(
        amount=max(0, int(PlanCatalog.get_included_credits("FREE", "NONE") or 0)),
        plan_id=None,
        origin="catalog_default",
    )


async def _had_legacy_free_subscription(db: AsyncSession, user_id: str) -> bool:
    """True when the user already received a FREE subscription allocation earlier."""
    free_plan_ids = select(cast(Plan.id, String)).where(func.upper(Plan.code) == "FREE")
    row = (
        await db.execute(
            select(UserSubscription.id)
            .where(
                cast(UserSubscription.user_id, String) == str(user_id),
                (func.upper(func.coalesce(UserSubscription.plan_code_snapshot, "")) == "FREE")
                | (cast(UserSubscription.plan_id, String).in_(free_plan_ids)),
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def get_starter_grant(db: AsyncSession, user_id: str) -> Optional[UserStarterCreditGrant]:
    return (
        await db.execute(
            select(UserStarterCreditGrant).where(cast(UserStarterCreditGrant.user_id, String) == str(user_id))
        )
    ).scalar_one_or_none()


async def ensure_starter_credits(
    db: AsyncSession,
    user_id: str,
    *,
    source: str,
    actor_user_id: Optional[str] = None,
) -> StarterGrantResult:
    """Grant the starter allocation once per user. Never commits; the caller does.

    Also initialises the wallet row so every provisioned account has one.
    """
    user_id = str(user_id)

    # Serialise per user (same lock order as every wallet mutation: users -> user_credits).
    await CreditManagementService._lock_user(db, user_id)
    await CreditManagementService._ensure_credit_row(db, user_id, for_update=True)

    existing = await get_starter_grant(db, user_id)
    if existing is not None:
        return StarterGrantResult(
            granted=False,
            amount=int(existing.amount or 0),
            source=str(existing.source),
            already_provisioned=True,
            credit_transaction_id=existing.credit_transaction_id,
        )

    config = await resolve_starter_credit_config(db)
    legacy = await _had_legacy_free_subscription(db, user_id)
    claim_source = SOURCE_LEGACY_FREE_PLAN if legacy else source
    amount = 0 if legacy else int(config.amount)
    if amount <= 0 and not legacy:
        # Free tier disabled or configured to 0: do not consume the user's one-time
        # claim, so re-enabling the FREE allocation later still reaches them.
        logger.info("[STARTER] user=%s no starter grant (amount=0 origin=%s)", user_id, config.origin)
        return StarterGrantResult(granted=False, amount=0, source=source, already_provisioned=False)

    claimed = (
        await db.execute(
            pg_insert(UserStarterCreditGrant)
            .values(
                user_id=user_id,
                amount=amount,
                source=claim_source,
                plan_id=config.plan_id,
                granted_by=str(actor_user_id) if actor_user_id else None,
            )
            .on_conflict_do_nothing(index_elements=["user_id"])
            .returning(UserStarterCreditGrant.user_id)
        )
    ).first()
    if claimed is None:
        # A concurrent transaction claimed it first.
        row = await get_starter_grant(db, user_id)
        return StarterGrantResult(
            granted=False,
            amount=int(getattr(row, "amount", 0) or 0),
            source=str(getattr(row, "source", claim_source)),
            already_provisioned=True,
            credit_transaction_id=getattr(row, "credit_transaction_id", None),
        )

    if amount <= 0:
        logger.info("[STARTER] user=%s marked without grant (source=%s origin=%s)", user_id, claim_source, config.origin)
        return StarterGrantResult(granted=False, amount=0, source=claim_source, already_provisioned=False)

    txn = await CreditManagementService.create_transaction(
        db,
        user_id=user_id,
        transaction_type=CreditTransactionType.CREDIT,
        amount=amount,
        description=f"Free starter credits ({amount} credits, FREE plan allocation, one-time)",
        source=STARTER_CREDIT_SOURCE,
        actor_user_id=str(actor_user_id) if actor_user_id else None,
        auto_commit=False,
    )
    grant_row = await get_starter_grant(db, user_id)
    if grant_row is not None:
        grant_row.credit_transaction_id = str(txn.id)
    await db.flush()
    logger.info("[STARTER] user=%s granted %s starter credits via %s (origin=%s)", user_id, amount, source, config.origin)
    return StarterGrantResult(
        granted=True,
        amount=amount,
        source=claim_source,
        already_provisioned=False,
        credit_transaction_id=str(txn.id),
    )


async def provision_new_user_safely(
    db: AsyncSession,
    user_id: str,
    *,
    source: str,
    actor_user_id: Optional[str] = None,
) -> Optional[StarterGrantResult]:
    """Account-creation hook: grant inside a SAVEPOINT so a provisioning fault
    (for example the migration not applied yet) never blocks account creation.
    The user can still receive the allocation later on FREE plan activation."""
    try:
        async with db.begin_nested():
            return await ensure_starter_credits(db, user_id, source=source, actor_user_id=actor_user_id)
    except Exception:
        logger.exception("[STARTER] starter credit provisioning failed for user=%s source=%s", user_id, source)
        return None
