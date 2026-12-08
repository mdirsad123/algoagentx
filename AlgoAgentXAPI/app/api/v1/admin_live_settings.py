from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import ensure_recent_admin_mfa, get_admin_user, get_db
from ...db.models import LiveOrder, PlatformTradingSettings
from ...db.models.knowledge_base import AdminAuditLog
from ...services.live.trading_safety import get_platform_trading_settings
from ...services.support_kb.audit import record_audit
from ...utils.api_response import success_response

router = APIRouter()

KILL_SWITCH_ENTITY = "platform_kill_switch"
KILL_SWITCH_CONFIRMATIONS = {True: "ACTIVATE KILL SWITCH", False: "DEACTIVATE KILL SWITCH"}
# Orders that may still be in flight at the broker: the switch is not retroactive.
IN_FLIGHT_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PLACED", "ACCEPTED", "PENDING_DEMO")
# Hard ceiling for the platform demo order caps (null = unlimited, as before).
MAX_DEMO_ORDER_CAP = 100_000


class PlatformTradingSettingsIn(BaseModel):
    paper_trading_enabled: Optional[bool] = None
    demo_trading_enabled: Optional[bool] = None
    live_trading_enabled: Optional[bool] = None
    global_kill_switch: Optional[bool] = None
    max_global_demo_orders_per_day: Optional[int] = Field(default=None, ge=0, le=MAX_DEMO_ORDER_CAP)
    max_user_demo_orders_per_day: Optional[int] = Field(default=None, ge=0, le=MAX_DEMO_ORDER_CAP)
    upstox_order_execution_enabled: Optional[bool] = None
    broker_auto_sync_enabled: Optional[bool] = None
    min_broker_sync_interval_seconds: Optional[int] = Field(default=None, ge=5, le=300)
    default_broker_sync_interval_seconds: Optional[int] = Field(default=None, ge=5, le=300)
    max_broker_sync_interval_seconds: Optional[int] = Field(default=None, ge=5, le=300)


def _admin_id(current_user: dict) -> UUID:
    return UUID(str(current_user["user_id"]))


def _out(row: PlatformTradingSettings) -> dict:
    return {
        "id": str(row.id),
        "paper_trading_enabled": bool(row.paper_trading_enabled),
        "demo_trading_enabled": bool(row.demo_trading_enabled),
        "live_trading_enabled": bool(row.live_trading_enabled),
        "global_kill_switch": bool(row.global_kill_switch),
        "max_global_demo_orders_per_day": row.max_global_demo_orders_per_day,
        "max_user_demo_orders_per_day": row.max_user_demo_orders_per_day,
        "upstox_order_execution_enabled": bool(getattr(row, "upstox_order_execution_enabled", False)),
        "broker_auto_sync_enabled": bool(getattr(row, "broker_auto_sync_enabled", True)),
        "min_broker_sync_interval_seconds": int(getattr(row, "min_broker_sync_interval_seconds", 5) or 5),
        "default_broker_sync_interval_seconds": int(getattr(row, "default_broker_sync_interval_seconds", 10) or 10),
        "max_broker_sync_interval_seconds": int(getattr(row, "max_broker_sync_interval_seconds", 300) or 300),
        "updated_by": str(row.updated_by) if row.updated_by else None,
        "updated_at": row.updated_at,
    }


@router.get("")
async def get_live_settings(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    row = await get_platform_trading_settings(db)
    await db.commit()
    return success_response(_out(row))


@router.patch("")
async def update_live_settings(payload: PlatformTradingSettingsIn, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    row = await get_platform_trading_settings(db)
    values = payload.model_dump(exclude_unset=True)
    if "global_kill_switch" in values:
        # The kill switch changes only through its audited endpoints (reason, confirmation,
        # recent MFA). Re-sending the current value is accepted and ignored for compatibility.
        if values["global_kill_switch"] is not None and bool(values["global_kill_switch"]) != bool(row.global_kill_switch):
            raise HTTPException(status_code=409, detail="Use the kill switch control (reason and confirmation required) to change the global kill switch.")
        values.pop("global_kill_switch")
    if values.get("live_trading_enabled"):
        values["live_trading_enabled"] = False
    if "min_broker_sync_interval_seconds" in values:
        values["min_broker_sync_interval_seconds"] = max(5, min(300, int(values["min_broker_sync_interval_seconds"] or 5)))
    if "max_broker_sync_interval_seconds" in values:
        values["max_broker_sync_interval_seconds"] = max(5, min(300, int(values["max_broker_sync_interval_seconds"] or 300)))
    if "default_broker_sync_interval_seconds" in values:
        min_s = int(values.get("min_broker_sync_interval_seconds") or getattr(row, "min_broker_sync_interval_seconds", 5) or 5)
        max_s = int(values.get("max_broker_sync_interval_seconds") or getattr(row, "max_broker_sync_interval_seconds", 300) or 300)
        values["default_broker_sync_interval_seconds"] = max(min_s, min(max_s, int(values["default_broker_sync_interval_seconds"] or 10)))
    _validate_settings_combination(row, values)
    changed = {key: value for key, value in values.items() if getattr(row, key, None) != value}
    for key, value in values.items():
        setattr(row, key, value)
    row.updated_by = _admin_id(current_user)
    row.updated_at = datetime.now(timezone.utc)
    if changed:
        await record_audit(
            db, actor_id=current_user.get("user_id"), action="live_settings.update",
            entity_type="platform_trading_settings", entity_id=row.id,
            details={k: (v if isinstance(v, (bool, int)) or v is None else str(v)) for k, v in changed.items()},
        )
    await db.commit()
    await db.refresh(row)
    return success_response(_out(row), "Live trading safety settings updated")


def _validate_settings_combination(row: PlatformTradingSettings, values: dict) -> None:
    """Reject contradictory limits instead of silently saving them."""
    def merged(key: str):
        return values[key] if key in values else getattr(row, key, None)

    global_cap = merged("max_global_demo_orders_per_day")
    user_cap = merged("max_user_demo_orders_per_day")
    if global_cap is not None and user_cap is not None and int(user_cap) > int(global_cap):
        raise HTTPException(status_code=422, detail="Max demo orders per user per day cannot exceed the global daily demo order limit.")
    min_s, max_s = merged("min_broker_sync_interval_seconds"), merged("max_broker_sync_interval_seconds")
    if min_s is not None and max_s is not None and int(min_s) > int(max_s):
        raise HTTPException(status_code=422, detail="Minimum broker sync interval cannot exceed the maximum interval.")


class KillSwitchActionIn(BaseModel):
    confirmation: str = Field(..., max_length=40)
    reason: str = Field(..., min_length=10, max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason_text(cls, value: str) -> str:
        value = " ".join(str(value or "").split())
        if len(value) < 10:
            raise ValueError("Give a reason of at least 10 characters.")
        return value


async def _in_flight_orders(db: AsyncSession) -> int:
    return int((await db.execute(
        select(func.count(LiveOrder.id)).where(LiveOrder.status.in_(IN_FLIGHT_ORDER_STATUSES))
    )).scalar() or 0)


async def _kill_switch_history(db: AsyncSession, limit: int) -> list[dict]:
    rows = (await db.execute(
        select(AdminAuditLog)
        .where(AdminAuditLog.entity_type == KILL_SWITCH_ENTITY)
        .order_by(AdminAuditLog.id.desc())
        .limit(limit)
    )).scalars().all()
    return [{
        "action": row.action,
        "actor_id": row.actor_id,
        "reason": (row.details or {}).get("reason"),
        "in_flight_orders": (row.details or {}).get("in_flight_orders"),
        "created_at": row.created_at,
    } for row in rows]


async def _kill_switch_status(db: AsyncSession, row: PlatformTradingSettings, limit: int = 10) -> dict:
    history = await _kill_switch_history(db, limit)
    active = bool(row.global_kill_switch)
    last = next((h for h in history if h["action"] == ("live.kill_switch.activate" if active else "live.kill_switch.deactivate")), None)
    return {
        "global_kill_switch": active,
        "state": "ACTIVE" if active else "INACTIVE",
        "effect": (
            "New order submissions and copy-trade submissions are blocked on every execution path. "
            "Open positions are not closed; monitoring, reconciliation, broker SL/TP and EXIT closes continue."
            if active else "New order submissions are allowed, subject to all other safety checks."
        ),
        "since": last["created_at"] if last else None,
        "changed_by": last["actor_id"] if last else (str(row.updated_by) if row.updated_by else None),
        "reason": last["reason"] if last else None,
        "in_flight_orders": await _in_flight_orders(db),
        "required_confirmation": KILL_SWITCH_CONFIRMATIONS[not active],
        "history": history,
    }


@router.get("/kill-switch")
async def get_kill_switch(limit: int = Query(default=10, ge=1, le=50), db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    row = await get_platform_trading_settings(db)
    data = await _kill_switch_status(db, row, limit)
    await db.commit()
    return success_response(data)


async def _set_kill_switch(db: AsyncSession, current_user: dict, payload: KillSwitchActionIn, enable: bool) -> dict:
    ensure_recent_admin_mfa(current_user)
    expected = KILL_SWITCH_CONFIRMATIONS[enable]
    if payload.confirmation.strip().upper() != expected:
        raise HTTPException(status_code=400, detail=f"Type {expected} to confirm.")
    await get_platform_trading_settings(db)  # create the default row if this is a new install
    # Row lock serialises concurrent toggles so each change is audited exactly once.
    locked = (await db.execute(
        select(PlatformTradingSettings.id, PlatformTradingSettings.global_kill_switch).limit(1).with_for_update()
    )).one()
    row = (await db.execute(
        select(PlatformTradingSettings).where(PlatformTradingSettings.id == locked.id).execution_options(populate_existing=True)
    )).scalar_one()
    if bool(locked.global_kill_switch) == enable:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"The global kill switch is already {'ON' if enable else 'OFF'}.")
    in_flight = await _in_flight_orders(db)
    row.global_kill_switch = enable
    row.updated_by = _admin_id(current_user)
    row.updated_at = datetime.now(timezone.utc)
    await record_audit(
        db, actor_id=current_user.get("user_id"),
        action="live.kill_switch.activate" if enable else "live.kill_switch.deactivate",
        entity_type=KILL_SWITCH_ENTITY, entity_id=row.id,
        details={"reason": payload.reason, "previous": not enable, "new": enable, "in_flight_orders": in_flight},
    )
    await db.commit()
    await db.refresh(row)
    return {**_out(row), "kill_switch": await _kill_switch_status(db, row)}


@router.post("/kill-switch/on")
async def kill_switch_on(payload: KillSwitchActionIn, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    data = await _set_kill_switch(db, current_user, payload, True)
    return success_response(data, "Global kill switch enabled: new orders are blocked")


@router.post("/kill-switch/off")
async def kill_switch_off(payload: KillSwitchActionIn, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    data = await _set_kill_switch(db, current_user, payload, False)
    return success_response(data, "Global kill switch disabled")


