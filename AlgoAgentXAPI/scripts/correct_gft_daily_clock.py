"""One-time correction: move existing Goat Funded Trader accounts to the 5:00 PM New York daily reset.

Their stored reset clock was copied from the profile before funded_daily_rule existed. Run it once per
database with the API and live workers stopped, then start them on the new code:

    python -m scripts.correct_gft_daily_clock            # dry run, changes nothing
    python -m scripts.correct_gft_daily_clock --apply

Safe to repeat (already corrected accounts are skipped). All accounts are corrected together or none: it
stops unless every account was flat and had no closed trade since the new funded day began, because only
then are the stored opening balance and equity also the values at the 5:00 PM reset. Nothing is deleted,
and each change is recorded as a DAILY_RULE_CLOCK_CORRECTED account event.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select, update


async def correct(db, *, now: datetime | None = None) -> list[dict]:
    """Correct every account that still has another clock (caller commits). Raises ValueError if one is not provable."""
    from app.db.models import BrokerAccount, FundedBrokerAccountState as State, FundedLiveState, LivePosition, StrategyDeployment
    from app.services.live.funded_account_state_service import _emit, _lock_state, daily_floor_of, rule_date_for
    from app.services.live.funded_daily_rule import daily_clock, is_gft
    from app.services.live.funded_in_progress_state import rule_window
    now = now or datetime.now(timezone.utc)
    done = []
    for account_id in (await db.execute(select(State.broker_account_id).order_by(State.broker_account_id))).scalars().all():
        state = await _lock_state(db, account_id)
        if state is None or state.status == "CLOSED" or not is_gft(state.profile_snapshot):
            continue
        old = (state.rule_timezone, state.daily_reset_time)
        tz_name, reset = daily_clock(state.profile_snapshot)
        if old == (tz_name, reset):
            continue
        label = (await db.get(BrokerAccount, account_id)).account_label
        row = {"account": label, "from": " ".join(old), "to": f"{tz_name} {reset}", "old_floor": daily_floor_of(state)}
        day, reset_at = rule_window(now, tz_name, reset)
        if state.daily_rule_date is not None:
            values = {Decimal(str(v)) for v in (state.daily_baseline_balance, state.daily_baseline_equity,
                                                state.last_verified_balance, state.last_verified_equity) if v is not None}
            last_close = int(((state.qualification_json or {}).get("closed_trade_days") or {}).get("cursor_ms") or 0)
            open_positions = (await db.execute(select(func.count(LivePosition.id)).where(
                LivePosition.broker_account_id == account_id, LivePosition.status != "CLOSED"))).scalar()
            if (len(values) != 1 or last_close >= int(reset_at.timestamp() * 1000) or open_positions
                    or (state.qualification_json or {}).get("broker_sync_pending")
                    or state.daily_rule_date != rule_date_for(now, *old)
                    or Decimal(str(state.open_exposure_risk or 0)) or Decimal(str(state.reserved_risk or 0))):
                raise ValueError(f"{label}: the balance and equity at the 5:00 PM New York reset cannot be proven. "
                                 "Nothing was changed; run again when the account is flat.")
        # Read before the state is changed: one change, one version, one event.
        guards = (await db.execute(select(FundedLiveState).join(
            StrategyDeployment, StrategyDeployment.id == FundedLiveState.deployment_id)
            .where(StrategyDeployment.broker_account_id == account_id))).scalars().all()
        # The ORM refuses rule changes on a verified account; this audited correction is the one exception.
        await db.execute(update(State.__table__).where(State.__table__.c.id == state.id)
                         .values(rule_timezone=tz_name, daily_reset_time=reset))
        await db.refresh(state, ["rule_timezone", "daily_reset_time"])
        if state.daily_rule_date is not None:
            previous = {"rule_date": state.daily_rule_date.isoformat(), "reset_at": state.daily_baseline_at.isoformat()}
            state.daily_rule_date, state.daily_baseline_at = day, reset_at
            for guard in guards:
                guard.rule_date, guard.rule_timezone, guard.daily_reset_time = day, tz_name, reset
        else:
            previous = {}
        await _emit(db, state, "DAILY_RULE_CLOCK_CORRECTED", {"previous": {"rule_timezone": old[0], "daily_reset_time": old[1], **previous}})
        done.append({**row, "rule_date": str(state.daily_rule_date), "new_floor": daily_floor_of(state)})
    return done


async def main(apply: bool) -> None:
    from app.db.session import async_session
    async with async_session() as db:
        for row in await correct(db):
            print(row)
        if apply:
            await db.commit()
        else:
            await db.rollback()
    print("APPLIED" if apply else "DRY RUN: nothing changed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    asyncio.run(main(parser.parse_args().apply))
