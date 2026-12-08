"""AI Usage & Costs report for the AI Control Center (AC-2).

Reads the existing, content-free usage records and never writes:

* ``ai_usage_logs``: customer AI (Backtest AI Analysis, User Support AI). Costs are ESTIMATED here
  from the admin-entered, dated model prices that applied on each request's UTC day. Requests
  whose model has no configured price are counted as "unpriced", never guessed.
* ``admin_copilot_usage``: Admin Support Copilot, with the estimate stored when the request ran.
  It stays a separate line: Copilot usage is internal and never counts against customer quotas.
* ``job_status`` rows of type ``AI_SCREENER``: request counts only (no provider call, no tokens).

Only aggregates are returned: no user ids, emails, ticket ids, prompts or responses.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ai.admin_copilot.settings import CONTROL_FEATURE_LABELS, AdminAIConfig, price_for

ESTIMATE_NOTE = (
    "Costs are estimates calculated from admin-entered model prices and provider-reported token counts. "
    "They are not invoices; check each provider's billing console for actual charges. "
    "Requests on models without a configured price are shown as unpriced and are not included in spend."
)
COPILOT_KEY = "admin_copilot"
SCREENER_KEY = "ai_screener"
OPERATION_LABELS = {**CONTROL_FEATURE_LABELS, COPILOT_KEY: "Admin Support Copilot"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_postgres(db: AsyncSession) -> bool:
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


def _day(db: AsyncSession, column: Any) -> Any:
    return func.date(func.timezone("UTC", column)) if _is_postgres(db) else func.date(column)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


async def _rows(db: AsyncSession, stmt: Any) -> list[Any]:
    """Rows, or none when the table is unavailable (never poisons the caller's transaction)."""
    try:
        async with db.begin_nested():
            return list((await db.execute(stmt)).all())
    except Exception:
        return []


def _bucket() -> dict[str, Any]:
    return {
        "requests": 0, "success": 0, "failed": 0, "pending": 0, "input_tokens": 0, "output_tokens": 0,
        "latency_sum": 0, "latency_count": 0, "fallback_count": 0, "cost": Decimal(0), "unpriced_requests": 0,
        "usage_unreported": 0,
    }


def _finish(b: dict[str, Any]) -> dict[str, Any]:
    done = b["success"] + b["failed"]
    out = {k: v for k, v in b.items() if k not in ("latency_sum", "latency_count", "cost")}
    out["total_tokens"] = b["input_tokens"] + b["output_tokens"]
    out["avg_latency_ms"] = round(b["latency_sum"] / b["latency_count"]) if b["latency_count"] else None
    out["success_rate"] = round(b["success"] / done, 4) if done else None
    out["fallback_rate"] = round(b["fallback_count"] / b["requests"], 4) if b["requests"] else None
    out["estimated_cost_usd"] = float(b["cost"].quantize(Decimal("0.000001")))
    return out


def _add(b: dict[str, Any], r: dict[str, Any]) -> None:
    for key in ("requests", "success", "failed", "pending", "input_tokens", "output_tokens", "latency_sum",
                "latency_count", "fallback_count", "unpriced_requests", "usage_unreported"):
        b[key] += int(r.get(key) or 0)
    b["cost"] += r.get("cost") or Decimal(0)


async def _customer(db: AsyncSession, config: AdminAIConfig, since: datetime) -> list[dict[str, Any]]:
    from app.db.models.ai_usage import AIUsageLog, AIUsageStatus

    day = _day(db, AIUsageLog.created_at)
    stmt = (
        select(
            AIUsageLog.feature, AIUsageLog.status, AIUsageLog.provider, AIUsageLog.model, day,
            func.count(), func.coalesce(func.sum(AIUsageLog.input_tokens), 0), func.coalesce(func.sum(AIUsageLog.output_tokens), 0),
            func.coalesce(func.sum(AIUsageLog.latency_ms), 0), func.count(AIUsageLog.latency_ms),
            func.coalesce(func.sum(case((AIUsageLog.fallback_used.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(case(((AIUsageLog.input_tokens + AIUsageLog.output_tokens) == 0, 1), else_=0)), 0),
        )
        .where(AIUsageLog.created_at >= since)
        .group_by(AIUsageLog.feature, AIUsageLog.status, AIUsageLog.provider, AIUsageLog.model, day)
    )
    out = []
    for feature, status, provider, model, d, n, tin, tout, lat, latn, fb, no_usage in await _rows(db, stmt):
        n, tin, tout = int(n), int(tin), int(tout)
        row = {
            "source": "customer", "operation": str(feature), "provider": provider or None, "model": model or None,
            "day": _as_date(d), "requests": n, "input_tokens": tin, "output_tokens": tout,
            "latency_sum": int(lat), "latency_count": int(latn), "fallback_count": int(fb),
            "success": n if status == AIUsageStatus.SUCCESS else 0,
            "failed": n if status == AIUsageStatus.FAILED else 0,
            "pending": n if status == AIUsageStatus.PENDING else 0,
            "cost": Decimal(0), "unpriced_requests": 0, "usage_unreported": 0, "price_key": None,
        }
        if status == AIUsageStatus.SUCCESS and provider and model:
            reported = n - int(no_usage)
            row["usage_unreported"] = int(no_usage)
            found = price_for(config, provider, model, row["day"])
            if found is None:
                row["unpriced_requests"] = reported
            else:
                key, price = found
                row["price_key"] = key
                row["cost"] = (Decimal(str(price.input_per_1m)) * tin + Decimal(str(price.output_per_1m)) * tout) / Decimal(1_000_000)
        out.append(row)
    return out


async def _copilot(db: AsyncSession, since: datetime) -> list[dict[str, Any]]:
    from app.db.models.admin_copilot import AdminCopilotUsage as U, CopilotUsageStatus as S

    day = _day(db, U.created_at)
    stmt = (
        select(
            U.status, U.provider, U.model, day, func.count(),
            func.coalesce(func.sum(U.input_tokens), 0), func.coalesce(func.sum(U.output_tokens), 0),
            func.coalesce(func.sum(U.latency_ms), 0), func.count(U.latency_ms),
            func.coalesce(func.sum(case((U.fallback_used.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(U.estimated_cost_usd), 0),
            func.coalesce(func.sum(case((U.cost_status == "no_pricing", 1), else_=0)), 0),
            func.coalesce(func.sum(case((U.cost_status == "usage_unavailable", 1), else_=0)), 0),
        )
        .where(U.created_at >= since)
        .group_by(U.status, U.provider, U.model, day)
    )
    out = []
    for status, provider, model, d, n, tin, tout, lat, latn, fb, cost, unpriced, unreported in await _rows(db, stmt):
        n = int(n)
        out.append({
            "source": "copilot", "operation": COPILOT_KEY, "provider": provider or None, "model": model or None,
            "day": _as_date(d), "requests": n, "input_tokens": int(tin), "output_tokens": int(tout),
            "latency_sum": int(lat), "latency_count": int(latn), "fallback_count": int(fb),
            "success": n if status == S.SUCCESS else 0,
            "failed": n if status in (S.FAILED, S.INVALID_OUTPUT) else 0,
            "pending": n if status == S.PENDING else 0,
            "cost": Decimal(str(cost or 0)), "unpriced_requests": int(unpriced), "usage_unreported": int(unreported),
            "price_key": None,
        })
    return out


async def _screener(db: AsyncSession, since: datetime) -> list[dict[str, Any]]:
    from app.db.models import JobStatus

    day = _day(db, JobStatus.created_at)
    stmt = (
        select(JobStatus.status, day, func.count())
        .where(JobStatus.job_type == "AI_SCREENER", JobStatus.created_at >= since)
        .group_by(JobStatus.status, day)
    )
    out = []
    for status, d, n in await _rows(db, stmt):
        s = str(status or "").lower()
        n = int(n)
        out.append({
            "source": "screener", "operation": SCREENER_KEY, "provider": None, "model": None, "day": _as_date(d),
            "requests": n, "success": n if s in ("completed", "success", "succeeded") else 0,
            "failed": n if s in ("failed", "error", "cancelled") else 0,
            "pending": n if s in ("pending", "running", "queued", "retry") else 0,
        })
    return out


def _budget(config: AdminAIConfig, today_cost: Decimal, month_cost: Decimal, unpriced_month: int) -> dict[str, Any]:
    warnings: list[dict[str, str]] = []

    def check(period: str, spent: Decimal, threshold: float) -> None:
        if threshold <= 0:
            return
        ratio = float(spent) / threshold
        if ratio >= 1:
            warnings.append({"level": "critical", "code": f"{period}_budget_exceeded",
                             "message": f"Estimated {period} AI spend (${float(spent):.2f}) has reached the ${threshold:.2f} threshold."})
        elif ratio >= 0.8:
            warnings.append({"level": "warning", "code": f"{period}_budget_near",
                             "message": f"Estimated {period} AI spend (${float(spent):.2f}) is at {ratio:.0%} of the ${threshold:.2f} threshold."})

    check("daily", today_cost, float(config.budget.daily_threshold_usd))
    check("monthly", month_cost, float(config.budget.monthly_threshold_usd))
    if unpriced_month:
        warnings.append({"level": "info", "code": "unpriced_usage",
                         "message": f"{unpriced_month} request(s) this month used a model without a configured price, so spend is understated."})
    return {
        "today_estimated_usd": float(today_cost.quantize(Decimal("0.000001"))),
        "month_to_date_estimated_usd": float(month_cost.quantize(Decimal("0.000001"))),
        "daily_threshold_usd": float(config.budget.daily_threshold_usd),
        "monthly_threshold_usd": float(config.budget.monthly_threshold_usd),
        "warnings": warnings,
    }


async def control_usage_report(db: AsyncSession, config: AdminAIConfig, days: int = 30) -> dict[str, Any]:
    now = _utcnow()
    today = now.date()
    start_day = today - timedelta(days=max(int(days), 1) - 1)
    month_start = today.replace(day=1)
    since_day = min(start_day, month_start)
    since = datetime(since_day.year, since_day.month, since_day.day, tzinfo=timezone.utc)

    rows = await _customer(db, config, since) + await _copilot(db, since) + await _screener(db, since)

    totals, by_op, by_pm, daily = _bucket(), defaultdict(_bucket), defaultdict(_bucket), defaultdict(_bucket)
    prices: dict[tuple[str, str], set[str]] = defaultdict(set)
    today_cost = month_cost = Decimal(0)
    unpriced_month = 0
    for r in rows:
        r.setdefault("cost", Decimal(0))
        if r["day"] >= month_start:
            month_cost += r["cost"]
            unpriced_month += int(r.get("unpriced_requests") or 0)
        if r["day"] == today:
            today_cost += r["cost"]
        if r["day"] < start_day:
            continue
        _add(by_op[r["operation"]], r)
        _add(daily[r["day"].isoformat()], r)
        if r["source"] != "screener":  # AI Screener requests make no provider call
            _add(totals, r)
            if r.get("provider"):
                _add(by_pm[(r["provider"], r.get("model") or "")], r)
                if r.get("price_key"):
                    prices[(r["provider"], r.get("model") or "")].add(r["price_key"])

    operations = []
    for key in ("backtest_ai_analysis", "support_ai", COPILOT_KEY, SCREENER_KEY):
        item = _finish(by_op.get(key, _bucket()))
        item.update(key=key, label=OPERATION_LABELS[key], uses_llm=key != SCREENER_KEY,
                    usage_scope="internal" if key == COPILOT_KEY else "customer")
        if key == SCREENER_KEY:
            for field in ("input_tokens", "output_tokens", "total_tokens", "avg_latency_ms", "fallback_count",
                          "fallback_rate", "estimated_cost_usd", "unpriced_requests", "usage_unreported"):
                item[field] = None
        operations.append(item)

    provider_models = []
    for (provider, model), bucket in sorted(by_pm.items()):
        item = _finish(bucket)
        current = price_for(config, provider, model, today) if model else None
        item.update(provider=provider, model=model or None, price_keys=sorted(prices.get((provider, model), set())),
                    current_price=(current[1].model_dump(mode="json") | {"key": current[0]}) if current else None)
        provider_models.append(item)

    series = []
    for offset in range((today - start_day).days + 1):
        d = (start_day + timedelta(days=offset)).isoformat()
        b = _finish(daily.get(d, _bucket()))
        series.append({"date": d, "requests": b["requests"], "success": b["success"], "failed": b["failed"],
                       "estimated_cost_usd": b["estimated_cost_usd"]})

    return {
        "period": {"days": int(days), "start": start_day.isoformat(), "end": today.isoformat(), "timezone": "UTC"},
        "estimate_note": ESTIMATE_NOTE,
        "currency": "USD",
        "totals": _finish(totals),
        "by_operation": operations,
        "by_provider_model": provider_models,
        "daily": series,
        "budget": _budget(config, today_cost, month_cost, unpriced_month),
    }


async def today_counts(db: AsyncSession) -> dict[str, int]:
    """Requests counted today toward the global caps (customer + Copilot), for the overview."""
    from app.db.models.admin_copilot import AdminCopilotUsage
    from app.db.models.ai_usage import AIUsageLog
    from app.services.ai.control import _copilot_counted, _copilot_running, _customer_counted, _customer_running, _scalar

    now = _utcnow()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    customer = await _scalar(db, select(func.count()).select_from(AIUsageLog).where(_customer_counted(start, now)))
    copilot = await _scalar(db, select(func.count()).select_from(AdminCopilotUsage).where(_copilot_counted(start, now)))
    running = await _scalar(db, select(func.count()).select_from(AIUsageLog).where(_customer_running(now)))
    running += await _scalar(db, select(func.count()).select_from(AdminCopilotUsage).where(_copilot_running(now)))
    return {"customer_today": customer, "copilot_today": copilot, "total_today": customer + copilot, "running": running}

