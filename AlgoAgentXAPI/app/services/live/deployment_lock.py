"""Shared PostgreSQL advisory-lock helpers for one live deployment.

The event pipeline has several independent processes (strategy, reconcile and API
sync requests) that may touch the same deployment/order/position rows.  They all
must use the same lock key so a slow reconciliation cannot interleave with the
strategy transaction and create PostgreSQL deadlocks.
"""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from functools import wraps
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def deployment_lock_key(deployment_id: UUID | str) -> int:
    """Return a stable signed 64-bit PostgreSQL advisory lock key."""
    digest = hashlib.sha256(str(deployment_id).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def deployment_worker_index(deployment_id: UUID | str, workers: int) -> int:
    if workers < 1:
        raise ValueError("Worker count must be positive")
    return deployment_lock_key(deployment_id) % workers


@asynccontextmanager
async def deployment_run_lock(db: AsyncSession, deployment_id: UUID | str):
    # Dedicated session lock survives commits inside broker/copy execution.
    # Separate namespace avoids conflicting with the existing transaction lock.
    engine = db.bind
    async with engine.connect() as connection:
        key = deployment_lock_key(f"runner:{deployment_id}")
        try:
            acquired = bool((await connection.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": key},
            )).scalar())
            await connection.commit()
            yield acquired
        finally:
            try:
                await connection.rollback()
                await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                await connection.commit()
            except BaseException:
                # Never return a possibly locked socket to the connection pool.
                await connection.invalidate()
                raise


def serialize_deployment_run(run):
    @wraps(run)
    async def guarded(db, deployment_id, *args, **kwargs):
        async with deployment_run_lock(db, deployment_id) as acquired:
            if not acquired:
                return {"success": True, "deployment_id": str(deployment_id),
                        "executed": False, "duplicate": True, "final_action": "LOCK_SKIPPED",
                        "message": "Another runner is already processing this deployment."}
            try:
                return await run(db, deployment_id, *args, **kwargs)
            except BaseException:
                from .retained_strategy_state import retained_states
                retained_states.invalidate(str(deployment_id), 'runner_aborted')
                raise
    return guarded


async def try_deployment_xact_lock(db: AsyncSession, deployment_id: UUID | str) -> bool:
    """Try to serialize DB state changes for a deployment in this transaction."""
    return bool(
        (
            await db.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": deployment_lock_key(deployment_id)},
            )
        ).scalar()
    )


# --- Shared broker-account execution lock ---------------------------------
# Primary and copy executions that target the same broker account must not
# pass the same account-level exposure/risk checks concurrently. The lock is a
# PostgreSQL *session* advisory lock on a dedicated, tiny connection pool:
# it survives the commits made by the durable order reservation, holds no
# transaction open while waiting on the broker, and never competes with the
# main application pool.
# Per event loop: asyncpg connections can never be reused across loops (Celery
# tasks call asyncio.run() per job). A finished loop's pools are dropped with it.
import weakref
_LOCK_ENGINES: "weakref.WeakKeyDictionary[object, dict[str, object]]" = weakref.WeakKeyDictionary()


def account_execution_lock_key(broker_account_id: UUID | str) -> int:
    return deployment_lock_key(f"account-exec:{broker_account_id}")


def _lock_engine(bind):
    from sqlalchemy.ext.asyncio import create_async_engine
    import asyncio
    url = bind.url
    key = url.render_as_string(hide_password=False)
    per_loop = _LOCK_ENGINES.setdefault(asyncio.get_running_loop(), {})
    engine = per_loop.get(key)
    if engine is None:
        engine = create_async_engine(url, pool_size=1, max_overflow=4, pool_pre_ping=True, pool_recycle=1800)
        per_loop[key] = engine
    return engine


@asynccontextmanager
async def account_execution_lock(db: AsyncSession, broker_account_id: UUID | str, *, wait_seconds: float,
                                 poll_seconds: float = 0.05):
    """Yield True once the account lock is held, False after a bounded wait.

    Bounded waiting (never an unbounded pg_advisory_lock) guarantees that a
    cross-session wait cycle can only delay, never deadlock, execution.
    """
    import asyncio
    import time as _time
    engine = _lock_engine(db.bind)
    key = account_execution_lock_key(broker_account_id)
    async with engine.connect() as connection:
        acquired = False
        try:
            deadline = _time.monotonic() + max(0.0, float(wait_seconds))
            delay = max(0.01, float(poll_seconds))
            while True:
                acquired = bool((await connection.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": key})).scalar())
                await connection.commit()
                if acquired or _time.monotonic() >= deadline:
                    break
                await asyncio.sleep(min(delay, max(0.0, deadline - _time.monotonic())))
                delay = min(delay * 2, 0.1)
            yield acquired
        finally:
            if acquired:
                try:
                    await connection.rollback()
                    await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    await connection.commit()
                except BaseException:
                    # Never return a possibly locked socket to the pool.
                    await connection.invalidate()
                    raise
