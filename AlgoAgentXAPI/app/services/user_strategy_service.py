"""User-authored strategies: lifecycle, serialization and backtest-compatibility verification.

Invariant: ``lifecycle_status == BACKTEST_READY`` only while the latest PASSED
verification pinned the exact current ``content_sha256``. Every content change resets
the strategy to DRAFT in the same transaction, and verification results are recorded
with a compare-and-set that discards results for superseded content.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Strategy, StrategyVerification
from .strategy_sandbox.contract import (
    CONTRACT_VERSION,
    ENGINE_MODE_USER_SANDBOX,
    LIFECYCLE_ARCHIVED,
    LIFECYCLE_BACKTEST_READY,
    LIFECYCLE_DRAFT,
    LIFECYCLE_VERIFICATION_FAILED,
    LIFECYCLE_VERIFICATION_PENDING,
    LIFECYCLE_VERIFICATION_RUNNING,
    RUN_ACTIVE,
    RUN_ERROR,
    RUN_FAILED,
    RUN_PASSED,
    RUN_QUEUED,
    RUN_RUNNING,
    compute_content_sha256,
    content_sha256_for_row,
    validate_builder_config,
)

logger = logging.getLogger(__name__)

VERIFY_TASK_NAME = "app.tasks.run_user_strategy_verification"
VERIFY_QUEUE = "strategy_verify"
STALE_AFTER = timedelta(minutes=int(os.getenv("STRATEGY_VERIFY_STALE_MINUTES", "15") or 15))


def is_user_authored(row: Strategy) -> bool:
    return bool(getattr(row, "creation_method", None))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- serialization

def _iso(value: Any) -> str | None:
    return value.isoformat() if value else None


def serialize_verification(run: StrategyVerification | None, current_sha: str | None = None) -> dict[str, Any] | None:
    if run is None:
        return None
    report = run.report if isinstance(run.report, dict) else {}
    return {
        "id": str(run.id),
        "status": run.status,
        "contractVersion": run.contract_version,
        "contentSha256": run.content_sha256,
        "isCurrent": bool(current_sha and run.content_sha256 == current_sha),
        "errors": list(run.errors or []),
        "warnings": list(run.warnings or []),
        "checks": report.get("checks") or [],
        "stats": report.get("stats") or {},
        "isolation": report.get("isolation") or {},
        "startedAt": _iso(run.started_at),
        "completedAt": _iso(run.completed_at),
        "createdAt": _iso(run.created_at),
    }


def serialize_public(row: Strategy, creator_name: str | None = None) -> dict[str, Any]:
    """Metadata only. Never includes source code, builder configuration or parameters."""
    params = row.parameters if isinstance(row.parameters, dict) else {}
    return {
        "id": str(row.id),
        "name": row.name,
        "description": row.description or "",
        "strategyType": params.get("strategy_type"),
        "market": params.get("market"),
        "timeframe": params.get("timeframe"),
        "creationMethod": row.creation_method,
        "visibility": row.visibility,
        "lifecycleStatus": row.lifecycle_status,
        "creatorName": creator_name,
        "verifiedAt": _iso(row.verified_at),
        "createdAt": _iso(row.created_at),
        "updatedAt": _iso(row.updated_at),
    }


def serialize_owner(row: Strategy, latest: StrategyVerification | None) -> dict[str, Any]:
    """Full view for the owner (or an admin through admin endpoints)."""
    params = row.parameters if isinstance(row.parameters, dict) else {}
    authoring = params.get("authoring") if isinstance(params.get("authoring"), dict) else {}
    data = serialize_public(row, getattr(getattr(row, "creator", None), "fullname", None))
    data.update({
        "createdBy": str(row.created_by) if row.created_by else None,
        "sourceCode": params.get("source_code") or "",
        "strategyParams": params.get("strategy_params") or {},
        "builder": authoring.get("builder"),
        "sourceFileName": authoring.get("source_file_name"),
        "authoringSchemaVersion": authoring.get("schema_version"),
        "defaultRuntimeConfig": row.default_runtime_config,
        "contentSha256": row.content_sha256,
        "backtestReady": row.lifecycle_status == LIFECYCLE_BACKTEST_READY,
        "verification": serialize_verification(latest, row.content_sha256),
    })
    return data


# --------------------------------------------------------------------------- content

def apply_content(row: Strategy, *, source_code: str, creation_method: str, strategy_params: dict, builder: dict | None,
                  source_file_name: str | None, default_runtime_config: dict | None, metadata: dict[str, Any]) -> bool:
    """Write content + metadata. Returns True when executable content changed (verification invalidated)."""
    params = dict(row.parameters) if isinstance(row.parameters, dict) else {}
    for key in ("strategy_type", "market", "timeframe"):
        if key in metadata:
            params[key] = metadata[key]
    authoring: dict[str, Any] = {"schema_version": 1, "method": creation_method}
    if creation_method == "INDICATOR_BUILDER" and builder is not None:
        authoring["builder"] = builder
    if creation_method == "PYTHON_UPLOAD" and source_file_name:
        authoring["source_file_name"] = source_file_name
    params.update({
        "source_code": source_code,
        "engine_mode": ENGINE_MODE_USER_SANDBOX,
        "strategy_params": strategy_params or {},
        "authoring": authoring,
    })
    row.parameters = params
    row.creation_method = creation_method
    row.default_runtime_config = default_runtime_config
    new_sha = content_sha256_for_row(params, default_runtime_config)
    changed = new_sha != row.content_sha256
    row.content_sha256 = new_sha
    if changed:
        invalidate_verification(row)
    return changed


def invalidate_verification(row: Strategy) -> bool:
    """Content changed: back to DRAFT. A public strategy is unpublished. Returns True if unpublished."""
    if row.lifecycle_status != LIFECYCLE_ARCHIVED:
        row.lifecycle_status = LIFECYCLE_DRAFT
    row.verified_at = None
    row.sandbox_passed_at = None
    if (row.visibility or "").upper() == "PUBLIC":
        row.visibility = "PRIVATE"
        return True
    return False


def restored_lifecycle(row: Strategy, latest: StrategyVerification | None) -> str:
    if latest is not None and latest.status == RUN_PASSED and latest.content_sha256 == row.content_sha256:
        return LIFECYCLE_BACKTEST_READY
    return LIFECYCLE_DRAFT


def content_is_verified(row: Strategy) -> bool:
    """Defence in depth for backtests: recompute the hash from what will actually execute."""
    return (
        is_user_authored(row)
        and row.lifecycle_status == LIFECYCLE_BACKTEST_READY
        and bool(row.content_sha256)
        and content_sha256_for_row(row.parameters, row.default_runtime_config) == row.content_sha256
    )


# --------------------------------------------------------------------------- versions (Phase D)
#
# A backtest of a user-authored strategy is pinned to one verified version:
#
#     {"strategy_id", "content_sha256", "verification_id", "contract_version", "creation_method"}
#
# The pin is created by the API from the database (never from the browser), stored in
# the durable job row, re-validated by the worker, and resolved to the immutable
# snapshot held by that verification run. The snapshot is re-hashed before execution.

class StrategyVersionError(RuntimeError):
    """The requested strategy version is not a valid, verified version of that strategy."""


def content_snapshot(row: Strategy) -> dict[str, Any]:
    """Everything that changes backtest behaviour, in the shape compute_content_sha256 hashes."""
    params = row.parameters if isinstance(row.parameters, dict) else {}
    authoring = params.get("authoring") if isinstance(params.get("authoring"), dict) else {}
    return {
        "source_code": str(params.get("source_code") or ""),
        "strategy_params": dict(params.get("strategy_params")) if isinstance(params.get("strategy_params"), dict) else {},
        "builder": authoring.get("builder") if isinstance(authoring.get("builder"), dict) else None,
        "default_runtime_config": row.default_runtime_config if isinstance(row.default_runtime_config, dict) else None,
        "creation_method": row.creation_method,
    }


def snapshot_sha256(snapshot: dict[str, Any] | None) -> str | None:
    if not isinstance(snapshot, dict):
        return None
    return compute_content_sha256(
        str(snapshot.get("source_code") or ""),
        snapshot.get("strategy_params") if isinstance(snapshot.get("strategy_params"), dict) else {},
        snapshot.get("builder") if isinstance(snapshot.get("builder"), dict) else None,
        snapshot.get("default_runtime_config") if isinstance(snapshot.get("default_runtime_config"), dict) else None,
    )


def _pin_from(row: Strategy, run: StrategyVerification) -> dict[str, Any]:
    return {
        "strategy_id": str(row.id),
        "content_sha256": run.content_sha256,
        "verification_id": str(run.id),
        "contract_version": run.contract_version,
        "creation_method": row.creation_method,
    }


async def current_backtest_pin(db: AsyncSession, row: Strategy) -> dict[str, Any]:
    """Pin the strategy's current version. It must be verified (lifecycle + recomputed hash
    + latest run PASSED for exactly this hash)."""
    if not content_is_verified(row):
        raise StrategyVersionError("This strategy's current version has not passed backtest-compatibility verification.")
    run = await latest_verification(db, row)
    if run is None or run.status != RUN_PASSED or run.content_sha256 != row.content_sha256 or str(run.strategy_id) != str(row.id):
        raise StrategyVersionError("This strategy's current version has no passed verification record.")
    return _pin_from(row, run)


def _parse_uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


async def resolve_pinned_content(db: AsyncSession, row: Strategy, pin: dict[str, Any] | None) -> dict[str, Any]:
    """Return the immutable executable snapshot for ``pin``, or raise StrategyVersionError.

    Every field of the pin is checked against the database: the verification run must
    belong to this strategy, have PASSED, and have verified exactly the pinned hash; the
    snapshot itself must hash to that value. A pin can therefore never select another
    strategy's code, an unverified version, or tampered content.
    """
    if not isinstance(pin, dict):
        raise StrategyVersionError("Backtest has no strategy version.")
    if str(pin.get("strategy_id")) != str(row.id):
        raise StrategyVersionError("Backtest strategy version does not belong to this strategy.")
    run_id = _parse_uuid(pin.get("verification_id"))
    sha = str(pin.get("content_sha256") or "")
    run = await db.get(StrategyVerification, run_id) if run_id else None
    if (
        run is None
        or str(run.strategy_id) != str(row.id)
        or run.status != RUN_PASSED
        or not sha
        or run.content_sha256 != sha
    ):
        raise StrategyVersionError("The pinned strategy version is not a passed verification of this strategy.")
    snapshot = run.content_snapshot if isinstance(run.content_snapshot, dict) else None
    if snapshot is not None:
        if snapshot_sha256(snapshot) != sha:
            raise StrategyVersionError("The pinned strategy version failed its integrity check.")
        return dict(snapshot, creation_method=snapshot.get("creation_method") or row.creation_method)
    # Pre-snapshot run: usable only while the strategy row still holds exactly that content.
    current = content_snapshot(row)
    if row.content_sha256 != sha or snapshot_sha256(current) != sha:
        raise StrategyVersionError(
            "The strategy changed after this backtest was requested and the requested version is no longer available."
        )
    return current


# --------------------------------------------------------------------------- verification lifecycle

async def latest_verification(db: AsyncSession, row: Strategy) -> StrategyVerification | None:
    if not row.latest_verification_id:
        return None
    return await db.get(StrategyVerification, row.latest_verification_id)


async def expire_if_stale(db: AsyncSession, row: Strategy, run: StrategyVerification | None) -> StrategyVerification | None:
    """A run nobody picked up / finished within STALE_AFTER becomes ERROR (no worker, crashed worker)."""
    if run is None or run.status not in RUN_ACTIVE:
        return run
    created = run.started_at or run.created_at
    if created is None:
        return run
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if now_utc() - created < STALE_AFTER:
        return run
    await _finish(db, run.id, RUN_ERROR, errors=["Verification did not complete in time (no verification worker available). Please try again."],
                  warnings=[], report=None)
    await db.refresh(row)
    return await db.get(StrategyVerification, run.id)


async def create_verification(db: AsyncSession, row: Strategy, user_id: UUID) -> StrategyVerification:
    snapshot = content_snapshot(row)
    run = StrategyVerification(
        strategy_id=row.id, requested_by=user_id, status=RUN_QUEUED,
        content_sha256=row.content_sha256, contract_version=CONTRACT_VERSION, errors=[], warnings=[],
        # Only a snapshot that hashes to the pinned content is stored; otherwise the
        # run would claim to verify something it does not hold.
        content_snapshot=snapshot if snapshot_sha256(snapshot) == row.content_sha256 else None,
    )
    db.add(run)
    await db.flush()
    row.latest_verification_id = run.id
    row.lifecycle_status = LIFECYCLE_VERIFICATION_PENDING
    row.verified_at = None
    await db.commit()
    await db.refresh(run)
    return run


_LOCAL_TASKS: set[asyncio.Task] = set()


def dispatch_verification(verification_id: str, session_factory: Callable[[], AsyncSession]) -> str:
    """Hand the run to the configured executor. Returns the mode used.

    celery: dedicated ``strategy_verify`` queue (production; isolated container).
    local : background task in this process that *spawns* the sandbox child process
            (development). User code still never runs inside this interpreter.
    """
    mode = (os.getenv("STRATEGY_VERIFY_EXECUTOR") or "local").strip().lower()
    if mode == "celery":
        from ..backtest_celery import backtest_app
        backtest_app.send_task(VERIFY_TASK_NAME, args=[verification_id], queue=VERIFY_QUEUE)
        return "celery"
    task = asyncio.get_running_loop().create_task(run_verification(verification_id, session_factory))
    _LOCAL_TASKS.add(task)
    task.add_done_callback(_LOCAL_TASKS.discard)
    return "local"


async def _finish(db: AsyncSession, verification_id: Any, status: str, *, errors: list, warnings: list, report: dict | None) -> bool:
    """Record a terminal result. CAS on run status; strategy lifecycle changes only if still current."""
    finished = await db.execute(
        update(StrategyVerification)
        .where(StrategyVerification.id == verification_id, StrategyVerification.status.in_(RUN_ACTIVE))
        .values(status=status, errors=errors[:50], warnings=warnings[:50], report=report, completed_at=now_utc())
        .returning(StrategyVerification.strategy_id, StrategyVerification.content_sha256)
    )
    row = finished.first()
    if row is None:
        await db.commit()
        return False
    strategy_id, sha = row
    lifecycle = LIFECYCLE_BACKTEST_READY if status == RUN_PASSED else LIFECYCLE_VERIFICATION_FAILED
    values: dict[str, Any] = {"lifecycle_status": lifecycle}
    if status == RUN_PASSED:
        values.update(verified_at=now_utc(), sandbox_passed_at=now_utc())
    await db.execute(
        update(Strategy)
        .where(
            Strategy.id == strategy_id,
            Strategy.latest_verification_id == verification_id,
            Strategy.content_sha256 == sha,
            Strategy.lifecycle_status.in_((LIFECYCLE_VERIFICATION_PENDING, LIFECYCLE_VERIFICATION_RUNNING)),
        )
        .values(**values)
    )
    await db.commit()
    return True


async def run_verification(verification_id: str, session_factory: Callable[[], Any]) -> None:
    """Execute one queued verification run. Safe to call more than once (claim is CAS)."""
    from .strategy_sandbox.executor import SandboxUnavailableError, isolation_report, run_sandbox, verification_limits

    async with session_factory() as db:
        claimed = await db.execute(
            update(StrategyVerification)
            .where(StrategyVerification.id == UUID(str(verification_id)), StrategyVerification.status == RUN_QUEUED)
            .values(status=RUN_RUNNING, started_at=now_utc())
            .returning(StrategyVerification.strategy_id, StrategyVerification.content_sha256)
        )
        claim = claimed.first()
        if claim is None:
            await db.commit()
            return
        strategy_id, sha = claim
        await db.execute(
            update(Strategy)
            .where(Strategy.id == strategy_id, Strategy.latest_verification_id == UUID(str(verification_id)),
                   Strategy.lifecycle_status == LIFECYCLE_VERIFICATION_PENDING)
            .values(lifecycle_status=LIFECYCLE_VERIFICATION_RUNNING)
        )
        await db.commit()
        row = await db.get(Strategy, strategy_id)
        if row is None or row.content_sha256 != sha:
            await _finish(db, UUID(str(verification_id)), RUN_ERROR, errors=["Strategy content changed before verification started."], warnings=[], report=None)
            return
        run = await db.get(StrategyVerification, UUID(str(verification_id)))
        # Verify exactly the snapshot backtests will later execute for this run.
        snapshot = run.content_snapshot if run is not None and isinstance(run.content_snapshot, dict) else None
        if snapshot is None or snapshot_sha256(snapshot) != sha:
            snapshot = content_snapshot(row)

    # Non-executing checks run here; everything that executes user code runs in the sandbox child.
    builder_errors: list[str] = []
    if row.creation_method == "INDICATOR_BUILDER":
        builder_errors = validate_builder_config(snapshot.get("builder"))
    limits = verification_limits()
    request = {
        "mode": "verify",
        "source_code": snapshot["source_code"],
        "strategy_params": snapshot["strategy_params"],
        "runtime_config": snapshot["default_runtime_config"] or {},
    }
    try:
        result = await asyncio.to_thread(run_sandbox, request, limits)
    except SandboxUnavailableError as exc:
        result = {"ok": False, "error": str(exc), "code": "sandbox_unavailable"}
    except Exception:  # noqa: BLE001
        logger.exception("Strategy verification sandbox failed verification=%s", verification_id)
        result = {"ok": False, "error": "Verification sandbox failed unexpectedly.", "code": "internal"}

    isolation = isolation_report(limits)
    isolation["rlimits"] = bool(result.get("rlimits_applied", isolation["rlimits"]))
    checks = list(result.get("checks") or [])
    if row.creation_method == "INDICATOR_BUILDER":
        checks.insert(0, {
            "id": "builder", "label": "Indicator configuration", "status": "fail" if builder_errors else "pass",
            "detail": " ".join(builder_errors[:5]) if builder_errors else "Indicators, conditions, exits and risk settings are valid.",
        })
    errors = [f"Indicator configuration: {e}" for e in builder_errors] + list(result.get("errors") or [])
    warnings = list(result.get("warnings") or [])

    if result.get("ok"):
        status = RUN_PASSED if (result.get("passed") and not builder_errors) else RUN_FAILED
    elif result.get("code") in {"timeout", "crashed", "response_too_large", "invalid_response"}:
        # Caused by the strategy itself (infinite loop, memory blow-up, output abuse).
        status = RUN_FAILED
        errors.append(str(result.get("error")))
        checks.append({"id": "limits", "label": "Execution limits", "status": "fail", "detail": str(result.get("error"))})
    else:
        status = RUN_ERROR
        errors.append(str(result.get("error") or "Verification could not run."))

    report = {"checks": checks, "stats": result.get("stats") or {}, "isolation": isolation, "elapsed_s": result.get("elapsed_s")}
    async with session_factory() as db:
        await _finish(db, UUID(str(verification_id)), status, errors=errors, warnings=warnings, report=report)


async def run_verification_in_worker(verification_id: str) -> None:
    """Celery entry point: fresh engine per task (the worker's event loop is per task)."""
    from ..tasks import _fresh_async_engine_and_sessionmaker

    engine, factory = _fresh_async_engine_and_sessionmaker()
    try:
        await run_verification(verification_id, factory)
    finally:
        await engine.dispose()

