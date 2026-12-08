"""Backtest AI analysis endpoints (Phase 4).

* ``GET  /backtests/{id}/ai-analysis``            latest saved analysis + eligibility + quota (no AI call)
* ``POST /backtests/{id}/ai-analysis``            generate, or return the cached analysis for identical input
* ``POST /backtests/{id}/ai-analysis/regenerate`` explicitly produce a fresh analysis (uses quota/credits)

Every request re-checks that the backtest belongs to the caller (404 otherwise). These endpoints
only read backtests, trades and strategies; they never modify them.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_current_user, get_db, require_feature
from ...services.ai.backtest_analysis.service import BacktestAIAnalysisService
from ...services.ai.providers import ProviderRouter, get_provider_router
from ...utils.api_response import success_response

router = APIRouter()


def get_backtest_ai_analysis_service(
    db: AsyncSession = Depends(get_db),
    provider_router: ProviderRouter = Depends(get_provider_router),
) -> BacktestAIAnalysisService:
    return BacktestAIAnalysisService(db, provider_router)


@router.get("/{backtest_id}/ai-analysis")
async def get_backtest_ai_analysis(
    backtest_id: str,
    current_user: dict = Depends(get_current_user),
    service: BacktestAIAnalysisService = Depends(get_backtest_ai_analysis_service),
):
    return success_response(await service.get(str(current_user["user_id"]), backtest_id))


@router.post("/{backtest_id}/ai-analysis", dependencies=[Depends(require_feature("backtest_ai_analysis"))])
async def generate_backtest_ai_analysis(
    backtest_id: str,
    response: Response,
    current_user: dict = Depends(get_current_user),
    service: BacktestAIAnalysisService = Depends(get_backtest_ai_analysis_service),
):
    analysis, created = await service.generate(str(current_user["user_id"]), backtest_id, regenerate=False)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return success_response(analysis)


@router.post("/{backtest_id}/ai-analysis/regenerate", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_feature("backtest_ai_analysis"))])
async def regenerate_backtest_ai_analysis(
    backtest_id: str,
    current_user: dict = Depends(get_current_user),
    service: BacktestAIAnalysisService = Depends(get_backtest_ai_analysis_service),
):
    analysis, _ = await service.generate(str(current_user["user_id"]), backtest_id, regenerate=True)
    return success_response(analysis)
