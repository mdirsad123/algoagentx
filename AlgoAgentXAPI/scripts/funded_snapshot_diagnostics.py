"""Read-only funded financial-observation reconciliation report.

For every FUNDED deployment (or the ids given), prints one JSON line with the published broker
observation, the funded account state's verified observation, their comparison and the entry
eligibility that the guard/UI would compute from them. No broker call, no write: the session is
rolled back. Never prints credentials or broker payloads.

    docker compose exec -T api python scripts/funded_snapshot_diagnostics.py [deployment_id ...]
"""
from __future__ import annotations

import asyncio
import json
import sys

from sqlalchemy import func, select


async def main(ids: list[str]) -> int:
    from app.db.models import BrokerAccount, FundedBrokerAccountState, FundedLiveRiskDecision, FundedLiveState, StrategyDeployment
    from app.db.session import async_session
    from app.services.live.account_snapshot_service import runtime_identity
    from app.services.live.funded_account_state_service import account_history_verified
    from app.services.live.funded_guard_service import broker_funded_state, build_entry_eligibility, snapshot_reconciliation

    exit_code = 0
    async with async_session() as db:
        try:
            query = select(StrategyDeployment).where(
                func.upper(func.coalesce(StrategyDeployment.account_policy_type, "STANDARD")) == "FUNDED")
            if ids:
                query = query.where(StrategyDeployment.id.in_(ids))
            for deployment in (await db.execute(query)).scalars().all():
                broker_row = await db.get(BrokerAccount, deployment.broker_account_id) if deployment.broker_account_id else None
                state = (await db.execute(select(FundedBrokerAccountState).where(
                    FundedBrokerAccountState.broker_account_id == deployment.broker_account_id))).scalar_one_or_none()
                if state is not None and state.status == "CLOSED":
                    continue
                broker = broker_funded_state(broker_row) if broker_row is not None else None
                diag = snapshot_reconciliation(state, broker)
                guard = (await db.execute(select(FundedLiveState).where(
                    FundedLiveState.deployment_id == deployment.id))).scalar_one_or_none()
                decision = (await db.execute(select(FundedLiveRiskDecision).where(
                    FundedLiveRiskDecision.deployment_id == deployment.id).order_by(
                    FundedLiveRiskDecision.evaluated_at.desc()).limit(1))).scalar_one_or_none()
                verified = await account_history_verified(db, state) if state is not None else False
                eligibility = build_entry_eligibility(
                    deployment=deployment, account_state=state, broker_row=broker_row, broker=broker,
                    guard_state=guard, history_verified=verified, latest_risk_decision=decision)
                if not diag["reconciled"]:
                    exit_code = 2
                print(json.dumps({
                    "deployment_id": str(deployment.id), "deployment_status": deployment.status,
                    "auto_trade_enabled": bool(deployment.auto_trade_enabled),
                    "funded_assignment_id": str(state.id) if state is not None else None,
                    "account_state_status": state.status if state is not None else None,
                    "broker_sync_pending": (state.qualification_json or {}).get("broker_sync_pending") if state is not None else None,
                    "reconciliation": {k: v for k, v in diag.items() if k != "reconciled"},
                    "entry_eligibility": eligibility["status"], "blocking_reasons": eligibility["reasons"],
                    "qualification_status": eligibility["qualification_status"],
                    "guard_status": eligibility["guard_status"],
                    **runtime_identity(),
                }, default=str))
        finally:
            await db.rollback()
    return exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
