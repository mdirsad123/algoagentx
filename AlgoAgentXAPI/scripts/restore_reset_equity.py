"""Give a stuck funded account the broker equity that was logged around a daily reset.

When a position was open across the reset and the account state refused snapshots at that moment, the reading
exists only in the worker log (FUNDED_OBSERVATION_PUBLISHED). This stores the closest logged reading before and
after the reset; the normal daily reconciliation then verifies the balance with the broker and starts the day.
It changes no balance, floor, status or rule itself. (Since 2026-12-15 the application stores these readings.)

    docker logs algoagentx_live_reconcile_worker 2>&1 | grep FUNDED_OBSERVATION_PUBLISHED \
      | docker exec -i algoagentx_live_reconcile_worker python -m scripts.restore_reset_equity 2026-12-14T22:00:00+00:00 [--apply]
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal


def readings(lines, reset_at: datetime, max_gap: int) -> dict[str, list[list[str]]]:
    from app.services.live.funded_daily_rule import closest_around_reset
    found: dict[str, list[list[str]]] = {}
    for line in lines:
        try:
            row = json.loads(line[line.index("{"):])
            at = datetime.fromisoformat(row["broker_snapshot_at"])
            equity = format(Decimal(str(row["broker_equity"])), "f")
        except (ValueError, KeyError, ArithmeticError):
            continue
        if abs((at - reset_at).total_seconds()) <= max_gap:
            found.setdefault(str(row["broker_account_id"]), []).append([at.isoformat(), equity])
    return {account: closest_around_reset(reset_at, seen) for account, seen in found.items()}


async def main(reset_at: datetime, apply: bool) -> None:
    import app.db.models  # noqa: F401
    from app.core.config import settings
    from app.db.session import async_session
    from app.services.live import funded_account_state_service as service
    gap = int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300)
    for account, seen in sorted(readings(sys.stdin, reset_at, gap).items()):
        async with async_session() as db:
            state = await service._lock_state(db, service._uuid(account))
            due = (state is not None and state.status in ("ACTIVE", "DAY_PAUSED", "TARGET_PENDING_QUALIFICATION")
                   and state.daily_rule_date is not None
                   and service.rule_date_for(reset_at, state.rule_timezone, state.daily_reset_time) > state.daily_rule_date)
            print(account[-4:], "apply" if due and apply else "would apply" if due else "skip", seen)
            if due and apply:
                qualification = dict(state.qualification_json or {})
                qualification[service.RESET_EQUITY_KEY] = {"reset_at": reset_at.isoformat(), "seen": seen}
                # The retry timer belongs to the failed attempts; let the next cycle try at once.
                qualification["daily_sync"] = {**(qualification.get("daily_sync") or {}), "next_retry_at": None}
                state.qualification_json = qualification
                await service._emit(db, state, "RESET_EQUITY_OBSERVED", {"reset_at": reset_at.isoformat(), "source": "WORKER_LOG"})
                await db.commit()
            else:
                await db.rollback()


if __name__ == "__main__":
    asyncio.run(main(datetime.fromisoformat(sys.argv[1]).astimezone(timezone.utc), "--apply" in sys.argv))
