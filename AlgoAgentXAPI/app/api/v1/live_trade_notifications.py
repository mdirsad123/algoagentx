"""Deployment-level Telegram trade alert settings and delivery history."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_current_user, get_db
from ...db.models import StrategyDeployment, LiveTradeNotificationSetting, LiveTradeNotificationEvent
from ...services.alerts.telegram import resolve_chat_id, telegram_configured
from ...utils.api_response import success_response

router = APIRouter()


def _user_id(current_user: dict) -> str:
    return str(current_user.get("user_id") or current_user.get("id") or "")


class LiveTradeToggle(BaseModel):
    telegram_enabled: bool


@router.get("")
async def list_trade_notifications(
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user_id = _user_id(current_user)
    deployments = (await db.execute(select(StrategyDeployment).where(
        StrategyDeployment.user_id == user_id,
        StrategyDeployment.mode.in_(("DEMO", "LIVE")),
    ).order_by(StrategyDeployment.created_at.desc()))).scalars().all()
    settings = (await db.execute(select(LiveTradeNotificationSetting).where(
        LiveTradeNotificationSetting.user_id == user_id,
    ))).scalars().all()
    by_id = {str(s.deployment_id): s for s in settings}
    destination, _ = await resolve_chat_id(db, user_id)
    return success_response({
        "telegram_configured": telegram_configured() and bool(destination),
        "deployments": [{
            "deployment_id": str(d.id), "name": d.name, "instrument": d.instrument,
            "mode": d.mode, "status": d.status,
            "telegram_enabled": bool(by_id[str(d.id)].telegram_enabled) if str(d.id) in by_id else False,
            "enabled_at": by_id[str(d.id)].enabled_at.isoformat() if str(d.id) in by_id and by_id[str(d.id)].enabled_at else None,
        } for d in deployments],
    })


@router.put("/{deployment_id}")
async def configure_trade_notification(
    deployment_id: UUID,
    payload: LiveTradeToggle,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user_id = _user_id(current_user)
    deployment = (await db.execute(select(StrategyDeployment).where(
        StrategyDeployment.id == deployment_id,
        StrategyDeployment.user_id == user_id,
    ))).scalar_one_or_none()
    if deployment is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    if str(deployment.mode).upper() not in {"LIVE", "DEMO"}:
        raise HTTPException(status_code=422, detail="Trade notifications require a broker DEMO or LIVE deployment")
    if payload.telegram_enabled:
        destination, _ = await resolve_chat_id(db, user_id)
        if not telegram_configured() or not destination:
            raise HTTPException(status_code=422, detail="Configure your existing Telegram bot and chat ID first")
    setting = (await db.execute(select(LiveTradeNotificationSetting).where(
        LiveTradeNotificationSetting.deployment_id == deployment_id,
        LiveTradeNotificationSetting.user_id == user_id,
    ).with_for_update())).scalar_one_or_none()
    if setting is None:
        setting = LiveTradeNotificationSetting(deployment_id=deployment.id, user_id=deployment.user_id)
        db.add(setting)
    was_enabled = bool(setting.telegram_enabled)
    setting.telegram_enabled = payload.telegram_enabled
    if payload.telegram_enabled and not was_enabled:
        # Opt-in is prospective, preventing alerts for historical imported orders.
        setting.enabled_at = datetime.now(timezone.utc)
        setting.last_discovered_at = None
        setting.last_discovered_order_id = None
    if not payload.telegram_enabled and was_enabled:
        # Disable queued deliveries as well. In-flight SENDING is already with provider.
        await db.execute(update(LiveTradeNotificationEvent)
            .where(LiveTradeNotificationEvent.deployment_id == deployment_id,
                   LiveTradeNotificationEvent.status.in_(("PENDING", "RETRYING")))
            .values(status="CANCELLED", error="User disabled trade alerts"))
    await db.commit()
    return success_response({"deployment_id": str(deployment_id), "telegram_enabled": payload.telegram_enabled},
                            "Live trade Telegram alerts updated")


@router.get("/{deployment_id}/history")
async def live_trade_notification_history(
    deployment_id: UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    rows = (await db.execute(select(LiveTradeNotificationEvent).where(
        LiveTradeNotificationEvent.user_id == _user_id(current_user),
        LiveTradeNotificationEvent.deployment_id == deployment_id,
    ).order_by(LiveTradeNotificationEvent.created_at.desc()).limit(50))).scalars().all()
    return success_response([{"id": str(x.id), "signal_id": str(x.signal_id), "kind": x.kind,
                              "status": x.status, "attempt": x.attempt,
                              "created_at": x.created_at.isoformat() if x.created_at else None,
                              "completed_at": x.completed_at.isoformat() if x.completed_at else None,
                              "error": x.error} for x in rows])
