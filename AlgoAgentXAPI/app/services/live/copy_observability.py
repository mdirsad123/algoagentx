"""Resolve a copy account's outcome when it has no LiveOrder row.

A copy target can legitimately end without a LiveOrder: the primary fill was
never verified, the deferred copy was skipped (window expired, superseded, the
primary position already closed), or a pre-submit validation failed. Each of
those paths writes a durable LiveTradeLog event. Reporting such an account as
NOT_RECORDED hid the actual execution stage, so readers use these events.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import LiveTradeLog

COPY_LIFECYCLE_EVENTS = (
    'COPY_ACCOUNT_RESULT',
    'COPY_ACCOUNT_ERROR',
    'COPY_DEFERRED_SKIPPED',
    'COPY_WAITING_FOR_PRIMARY_FILL',
    'COPY_DISPATCH_READY',
)

# Text authored by the execution engine (never broker response bodies).
_SAFE_SKIP_REASONS = {
    'EXPIRED': 'Copy window elapsed before the primary fill could be confirmed',
    'SUPERSEDED': 'Superseded by a newer signal before the primary fill was confirmed',
    'PRIMARY_POSITION_NOT_OPEN': 'Primary position already closed when its fill was confirmed',
}


def _event_accounts(metadata: dict[str, Any]) -> set[str]:
    accounts = {str(metadata.get('broker_account_id') or '')}
    for key in ('accounts', 'broker_account_ids'):
        value = metadata.get(key)
        if isinstance(value, list):
            accounts.update(str(x) for x in value if x)
    accounts.discard('')
    return accounts


def resolve_copy_status_from_events(account_id: str,
                                    events: Iterable[tuple[str, dict[str, Any]]]) -> Optional[dict[str, Any]]:
    """Return ``{status, reason, reason_safe, event_type}`` from the NEWEST event.

    ``events`` must be ordered newest first and already scoped to one signal.
    ``reason_safe`` is False when the reason may contain broker text.
    """
    account_id = str(account_id)
    for event_type, metadata in events:
        data = metadata if isinstance(metadata, dict) else {}
        if account_id not in _event_accounts(data):
            continue
        if event_type == 'COPY_ACCOUNT_ERROR':
            if data.get('submitted_at'):
                # Missing order after a possible POST must NEVER become FAILED.
                return {'status': 'UNCERTAIN', 'event_type': event_type, 'reason_safe': True,
                        'reason': 'Submission may have occurred; broker reconciliation required'}
            return {'status': 'SKIPPED', 'event_type': event_type, 'reason_safe': False,
                    'reason': data.get('reason') or data.get('error_type') or 'Copy pre-submit validation failed'}
        if event_type == 'COPY_ACCOUNT_RESULT':
            status = str(data.get('order_status') or 'SKIPPED').upper()
            return {'status': status, 'event_type': event_type, 'reason_safe': False,
                    'reason': data.get('copy_rejection_reason')}
        if event_type == 'COPY_DEFERRED_SKIPPED':
            code = str(data.get('skip_code') or '')
            safe = _SAFE_SKIP_REASONS.get(code)
            return {'status': 'SKIPPED', 'event_type': event_type, 'reason_safe': True,
                    'reason': safe or data.get('reason') or 'Deferred copy skipped', 'skip_code': code or None}
        if event_type == 'COPY_WAITING_FOR_PRIMARY_FILL':
            return {'status': 'WAITING_PRIMARY_FILL', 'event_type': event_type, 'reason_safe': False,
                    'reason': data.get('reason') or 'Primary broker fill not yet confirmed'}
        if event_type == 'COPY_DISPATCH_READY':
            return {'status': 'DISPATCHING', 'event_type': event_type, 'reason_safe': True,
                    'reason': 'Primary fill verified; copy dispatch in progress'}
    return None


async def load_copy_events(db: AsyncSession, deployment_id, signal_id,
                           since: Optional[datetime] = None) -> list[tuple[str, dict[str, Any]]]:
    """Copy lifecycle events for one signal, newest first."""
    query = select(LiveTradeLog.event_type, LiveTradeLog.metadata_json).where(
        LiveTradeLog.deployment_id == deployment_id,
        LiveTradeLog.event_type.in_(COPY_LIFECYCLE_EVENTS),
        LiveTradeLog.metadata_json['signal_id'].astext == str(signal_id),
    )
    if since is not None:
        query = query.where(LiveTradeLog.created_at >= since)
    rows = (await db.execute(query.order_by(LiveTradeLog.created_at.desc()).limit(200))).all()
    return [(event_type, metadata if isinstance(metadata, dict) else {}) for event_type, metadata in rows]
