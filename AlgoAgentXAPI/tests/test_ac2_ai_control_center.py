"""AC-2: Centralized AI Control Center.

Runtime master / per-operation switches, provider enablement, operation routing (model, explicit
fallback only, bounded retries), token limits, global / per-operation / per-user request caps,
AI Screener controls, dated pricing, the usage & cost report, the admin API (permissions, MFA,
credential privacy) and the Copilot's use of the shared controls.

Every provider is a fake or ``httpx.MockTransport``: no network and no paid API calls. In-memory
SQLite only.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, Request
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import admin_ai_control as control_api
from app.core.dependencies import get_admin_user, get_db
from app.db.base import Base
from app.db.models import JobStatus, User
from app.db.models.admin_copilot import AdminCopilotUsage
from app.db.models.ai_usage import AIUsageLog, AIUsageStatus
from app.services.ai import control
from app.services.ai.admin_copilot import AdminCopilotService
from app.services.ai.admin_copilot import settings as ai_settings
from app.services.ai.admin_copilot.service import CopilotError, estimate_cost
from app.services.ai.admin_copilot.settings import (
    AdminAIConfig,
    AdminAISettingsUpdate,
    FeatureControl,
    load_config,
    price_for,
    save_config,
)
from app.services.ai.control_usage import control_usage_report
from app.services.ai.gateway import FEATURE_BACKTEST_AI_ANALYSIS, FEATURE_SUPPORT_AI, AIGateway
from app.services.ai.providers import (
    AIRequestRejected,
    AllProvidersFailed,
    ChatMessage,
    CompletionRequest,
    CompletionResult,
    ProviderError,
    ProviderRouter,
)

TABLES = ["users", "credit_transactions", "job_status", "ai_usage_logs", "support_tickets", "admin_ai_settings", "admin_copilot_usage"]
SECRET = "sk-test-AC2-NEVER-SHOWN-000111222333"
BASE = "/api/v1/admin/ai-control"


# ------------------------------------------------------------------ fakes / helpers

class FakeProvider:
    def __init__(self, name, *, fail=None, configured=True):
        self.name = name
        self.model = f"{name}-default"
        self.timeout = 30.0
        self.fail = list(fail or [])
        self.configured = configured
        self.calls: list[CompletionRequest] = []
        self.models_used: list[str] = []

    def is_configured(self):
        return self.configured

    async def complete(self, request):
        # Copies made by the routed router append to the SAME lists (shallow copy).
        self.calls.append(request)
        self.models_used.append(self.model)
        if self.fail:
            kind = self.fail.pop(0)
            raise ProviderError(self.name, kind, 503 if kind == "server_error" else None)
        return CompletionResult(text="ok", provider=self.name, model=self.model, input_tokens=1000, output_tokens=500, latency_ms=40)


class FakeCredits:
    def __init__(self):
        self.consumed, self.restored = [], []

    async def consume_credits_for_backtest(self, db, user_id, cost, *, description, job_id, auto_commit):
        self.consumed.append(job_id)

    async def restore_consumed_credits(self, db, user_id, *, job_id, description, auto_commit):
        self.restored.append(job_id)


def make_env(**overrides):
    base = dict(
        ai_provider_order="openai,anthropic,cohere", ai_fallback_enabled=True, ai_provider_timeout_seconds=30.0,
        openai_api_key=SecretStr(SECRET), openai_model="gpt-env", openai_base_url="https://api.openai.test/v1",
        anthropic_api_key=SecretStr(SECRET), anthropic_model="claude-env", anthropic_base_url="https://api.anthropic.test/v1",
        cohere_api_key=SecretStr(""), cohere_model="command-env", cohere_base_url="https://api.cohere.test/v2",
        backtest_ai_analysis_enabled=True, backtest_ai_analysis_provider="", backtest_ai_analysis_max_output_tokens=1200,
        support_ai_enabled=True, support_ai_provider="", support_ai_max_output_tokens=600,
        admin_copilot_enabled=True, ai_screener_enabled=False, admin_ai_config_admins="manager@example.test",
        ai_provider_max_retries=0, ai_retry_backoff_seconds=0, ai_max_concurrent_requests=4,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _ent(limit=50):
    return SimpleNamespace(plan_code="PRO", features={
        "backtest_ai_analysis_access": True, "monthly_backtest_ai_analyses": limit,
        "support_ai_access": True, "support_ai_daily_messages": limit,
    })


def _request(text="Analyse this", history=(), max_tokens=900):
    return CompletionRequest(system="sys", messages=[*history, ChatMessage("user", text)], max_output_tokens=max_tokens)


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in TABLES]))
    yield sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def env(monkeypatch):
    value = make_env()
    monkeypatch.setattr(ai_settings, "_env", lambda: value)
    monkeypatch.setattr(control, "_env", lambda: value)
    return value


@pytest_asyncio.fixture
async def users(factory):
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "manager", "viewer", "admin")}
    async with factory() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.test", role="admin" if name in ("manager", "viewer", "admin") else "user",
                        email_verified=True))
        await db.commit()
    return {k: str(v) for k, v in ids.items()}


@pytest.fixture
def providers():
    return {"openai": FakeProvider("openai"), "anthropic": FakeProvider("anthropic"), "cohere": FakeProvider("cohere", configured=False)}


def gateway(db, providers, env, *, cost=0, credits=None, retries=0):
    async def loader(_db, _uid):
        return _ent()

    async def cost_lookup(_db, _op):
        return cost

    router = ProviderRouter(list(providers.values()), fallback_enabled=True, max_retries=retries)
    return AIGateway(db, router, config=env, entitlements_loader=loader, cost_lookup=cost_lookup, credits=credits or FakeCredits())


async def configure(factory, env, **changes):
    async with factory() as db:
        return await save_config(db, AdminAISettingsUpdate(**changes), None, env)


async def run(factory, providers, env, user, feature=FEATURE_BACKTEST_AI_ANALYSIS, request=None, **kw):
    async with factory() as db:
        return await gateway(db, providers, env, **kw).run(feature, user, request or _request(), idempotency_key=str(uuid.uuid4()))


async def usage_rows(factory):
    async with factory() as db:
        return (await db.execute(select(AIUsageLog).order_by(AIUsageLog.created_at))).scalars().all()


def calls(providers):
    return {name: len(p.calls) for name, p in providers.items()}


# ------------------------------------------------------------------ defaults keep pre-AC-2 behaviour

def test_default_config_routes_exactly_like_the_deployment_router(env, providers):
    base = ProviderRouter(list(providers.values()))
    router, provider = control.routed_router(base, AdminAIConfig(), FEATURE_SUPPORT_AI, env)
    assert router is base and provider is None
    env.support_ai_provider = "anthropic"
    router, provider = control.routed_router(base, AdminAIConfig(), FEATURE_SUPPORT_AI, env)
    assert router is base and provider == "anthropic"


@pytest.mark.asyncio
async def test_no_settings_row_means_everything_enabled(factory, env, providers, users):
    result = await run(factory, providers, env, users["alice"])
    assert result.usage["provider"] == "openai"
    assert calls(providers) == {"openai": 1, "anthropic": 0, "cohere": 0}


# ------------------------------------------------------------------ switches

@pytest.mark.asyncio
async def test_master_switch_blocks_new_requests_but_keeps_history(factory, env, providers, users):
    await run(factory, providers, env, users["alice"])
    await configure(factory, env, master_enabled=False)
    for feature in (FEATURE_BACKTEST_AI_ANALYSIS, FEATURE_SUPPORT_AI):
        with pytest.raises(HTTPException) as exc:
            await run(factory, providers, env, users["alice"], feature=feature)
        assert exc.value.status_code == 503 and exc.value.detail["code"] == "AI_DISABLED"
    rows = await usage_rows(factory)
    assert len(rows) == 1 and rows[0].status == AIUsageStatus.SUCCESS  # history untouched, nothing new
    assert calls(providers)["openai"] == 1


@pytest.mark.asyncio
async def test_operation_switch_only_blocks_that_operation(factory, env, providers, users):
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(enabled=False)})
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"])
    assert exc.value.detail["code"] == "AI_FEATURE_DISABLED"
    assert (await run(factory, providers, env, users["alice"], feature=FEATURE_SUPPORT_AI)).text == "ok"


@pytest.mark.asyncio
async def test_runtime_switch_cannot_enable_a_deployment_disabled_feature(factory, env, providers, users):
    env.backtest_ai_analysis_enabled = False
    await configure(factory, env, master_enabled=True, features={"backtest_ai_analysis": FeatureControl(enabled=True)})
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"])
    assert exc.value.status_code == 503
    assert control.feature_state(await _config(factory, env), "backtest_ai_analysis", env)["reason"] == "deployment_disabled"


async def _config(factory, env):
    async with factory() as db:
        return await load_config(db, env)


@pytest.mark.asyncio
async def test_gateway_status_reports_runtime_disabled(factory, env, providers, users):
    await configure(factory, env, features={"support_ai": FeatureControl(enabled=False)})
    async with factory() as db:
        status = await gateway(db, providers, env).status(FEATURE_SUPPORT_AI, users["alice"])
    assert status["enabled"] is False and status["disabled_reason"] == "AI_FEATURE_DISABLED"


# ------------------------------------------------------------------ routing, models, fallback, retries

@pytest.mark.asyncio
async def test_operation_routing_uses_its_own_provider_and_model(factory, env, providers, users):
    await configure(factory, env, features={
        "support_ai": FeatureControl(primary_provider="anthropic", models={"anthropic": "claude-support-x"}),
        "backtest_ai_analysis": FeatureControl(primary_provider="openai", models={"openai": "gpt-backtest-y"}),
    })
    support = await run(factory, providers, env, users["alice"], feature=FEATURE_SUPPORT_AI)
    backtest = await run(factory, providers, env, users["alice"])
    assert (support.usage["provider"], support.usage["model"]) == ("anthropic", "claude-support-x")
    assert (backtest.usage["provider"], backtest.usage["model"]) == ("openai", "gpt-backtest-y")
    # The shared adapters keep their deployment models (overrides apply to per-request copies).
    assert providers["openai"].model == "openai-default" and providers["anthropic"].model == "anthropic-default"


@pytest.mark.asyncio
async def test_fallback_only_to_the_explicit_enabled_fallback_on_temporary_failure(factory, env, providers, users):
    providers["cohere"].configured = True
    providers["openai"].fail = ["server_error"]
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(
        primary_provider="openai", fallback_provider="anthropic", fallback_enabled=True)})
    result = await run(factory, providers, env, users["alice"])
    assert result.usage["provider"] == "anthropic" and result.usage["fallback_from"] == "openai"
    assert calls(providers) == {"openai": 1, "anthropic": 1, "cohere": 0}
    assert (await usage_rows(factory))[-1].fallback_used is True


@pytest.mark.asyncio
async def test_no_fallback_when_not_configured_even_if_other_providers_exist(factory, env, providers, users):
    providers["openai"].fail = ["timeout"]
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(primary_provider="openai")})
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"])
    assert exc.value.status_code == 503
    assert calls(providers) == {"openai": 1, "anthropic": 0, "cohere": 0}
    assert (await usage_rows(factory))[-1].status == AIUsageStatus.FAILED  # released, refundable


@pytest.mark.asyncio
async def test_permanent_errors_never_fail_over(factory, env, providers, users):
    providers["openai"].fail = ["auth"]
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(
        primary_provider="openai", fallback_provider="anthropic", fallback_enabled=True)})
    with pytest.raises(HTTPException):
        await run(factory, providers, env, users["alice"])
    assert calls(providers)["anthropic"] == 0


@pytest.mark.asyncio
async def test_fallback_must_be_enabled_provider(factory, env, providers, users):
    providers["openai"].fail = ["server_error"]
    await configure(factory, env, provider_enabled={"anthropic": False}, features={"backtest_ai_analysis": FeatureControl(
        primary_provider="openai", fallback_provider="anthropic", fallback_enabled=True)})
    with pytest.raises(HTTPException):
        await run(factory, providers, env, users["alice"])
    assert calls(providers) == {"openai": 1, "anthropic": 0, "cohere": 0}


@pytest.mark.asyncio
async def test_disabled_primary_makes_operation_unavailable_without_silent_switch(factory, env, providers, users):
    await configure(factory, env, provider_enabled={"openai": False}, features={"backtest_ai_analysis": FeatureControl(
        primary_provider="openai", fallback_provider="anthropic", fallback_enabled=True)})
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"])
    assert exc.value.detail["code"] == "AI_UNAVAILABLE"
    assert calls(providers) == {"openai": 0, "anthropic": 0, "cohere": 0}
    assert await usage_rows(factory) == []  # refused before any reservation or charge


@pytest.mark.asyncio
async def test_disabled_provider_skipped_in_deployment_routing(factory, env, providers, users):
    await configure(factory, env, provider_enabled={"openai": False})
    result = await run(factory, providers, env, users["alice"])
    assert result.usage["provider"] == "anthropic" and calls(providers)["openai"] == 0


@pytest.mark.asyncio
async def test_unconfigured_credential_is_never_used(factory, env, providers, users):
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(primary_provider="cohere")})
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"])
    assert exc.value.detail["code"] == "AI_UNAVAILABLE" and calls(providers)["cohere"] == 0


@pytest.mark.asyncio
async def test_retries_are_bounded_per_operation(factory, env, providers, users):
    providers["openai"].fail = ["timeout"] * 10
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(primary_provider="openai", max_retries=2)})
    with pytest.raises(HTTPException):
        await run(factory, providers, env, users["alice"])
    assert calls(providers)["openai"] == 3  # 1 + 2 retries, never unlimited
    with pytest.raises(ValidationError):
        FeatureControl(max_retries=4)


def test_routed_router_shares_the_process_concurrency_slot(env, providers):
    base = ProviderRouter(list(providers.values()), max_concurrency=2)
    config = AdminAIConfig(features={"support_ai": FeatureControl(primary_provider="anthropic")})
    routed, _ = control.routed_router(base, config, FEATURE_SUPPORT_AI, env)
    assert routed is not base and routed._semaphore is base._semaphore and routed.max_concurrency == 2


def test_never_simultaneous_calls_one_provider_at_a_time(env, providers):
    config = AdminAIConfig(features={"support_ai": FeatureControl(primary_provider="openai", fallback_provider="anthropic", fallback_enabled=True)})
    routed, _ = control.routed_router(ProviderRouter(list(providers.values())), config, FEATURE_SUPPORT_AI, env)
    assert [p.name for p in routed.plan()] == ["openai", "anthropic"]  # sequential plan, primary first


# ------------------------------------------------------------------ token limits

@pytest.mark.asyncio
async def test_output_token_cap_and_input_cap(factory, env, providers, users):
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(max_output_tokens=200, max_input_tokens=100)})
    await run(factory, providers, env, users["alice"], request=_request("short", max_tokens=900))
    assert providers["openai"].calls[-1].max_output_tokens == 200
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"], request=_request("x" * 2000))
    assert exc.value.status_code == 413
    assert len(providers["openai"].calls) == 1
    assert (await usage_rows(factory))[-1].status == AIUsageStatus.FAILED


def test_context_limit_trims_oldest_history_first():
    history = [ChatMessage("user", "a" * 400), ChatMessage("assistant", "b" * 400), ChatMessage("user", "c" * 400), ChatMessage("assistant", "d" * 400)]
    request = _request("question", history=history)
    trimmed = control.apply_request_limits(request, FeatureControl(max_context_tokens=200))  # 800 chars of history
    assert [m.content[0] for m in trimmed.messages] == ["c", "d", "q"]
    assert trimmed.messages[0].role == "user"
    with pytest.raises(ValidationError):
        FeatureControl(max_context_tokens=500, max_input_tokens=200)


def test_input_cap_raises_request_rejected():
    with pytest.raises(AIRequestRejected):
        control.apply_request_limits(_request("y" * 1000), FeatureControl(max_input_tokens=100))


# ------------------------------------------------------------------ request limits

@pytest.mark.asyncio
async def test_per_user_daily_cap_is_enforced_before_any_credit_charge(factory, env, providers, users):
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(daily_per_user=1)})
    credits = FakeCredits()
    await run(factory, providers, env, users["alice"], credits=credits)
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"], cost=5, credits=credits)
    assert exc.value.status_code == 429 and exc.value.detail["code"] == "AI_USER_DAILY_LIMIT"
    assert credits.consumed == []  # refused requests are never charged
    await run(factory, providers, env, users["bob"])  # other users unaffected


@pytest.mark.asyncio
async def test_failed_requests_do_not_consume_caps(factory, env, providers, users):
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(daily_per_user=1, primary_provider="openai")})
    providers["openai"].fail = ["timeout"]
    with pytest.raises(HTTPException):
        await run(factory, providers, env, users["alice"])
    assert (await run(factory, providers, env, users["alice"])).text == "ok"


@pytest.mark.asyncio
async def test_operation_daily_cap_counts_all_users(factory, env, providers, users):
    await configure(factory, env, features={"support_ai": FeatureControl(daily_global=1)})
    await run(factory, providers, env, users["alice"], feature=FEATURE_SUPPORT_AI)
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["bob"], feature=FEATURE_SUPPORT_AI)
    assert exc.value.detail["code"] == "AI_OPERATION_DAILY_LIMIT"
    await run(factory, providers, env, users["bob"])  # other operation unaffected


@pytest.mark.asyncio
async def test_per_minute_cap(factory, env, providers, users):
    await configure(factory, env, features={"support_ai": FeatureControl(per_minute_per_user=2)})
    for _ in range(2):
        await run(factory, providers, env, users["alice"], feature=FEATURE_SUPPORT_AI)
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"], feature=FEATURE_SUPPORT_AI)
    assert exc.value.detail["code"] == "AI_RATE_LIMITED"


async def _pending(factory, user, feature=FEATURE_SUPPORT_AI, age=timedelta(0)):
    async with factory() as db:
        db.add(AIUsageLog(id=uuid.uuid4(), user_id=uuid.UUID(user), feature=feature, status=AIUsageStatus.PENDING,
                          request_key=str(uuid.uuid4()), created_at=datetime.now(timezone.utc) - age))
        await db.commit()


@pytest.mark.asyncio
async def test_concurrency_cap_counts_running_requests_across_processes(factory, env, providers, users):
    await configure(factory, env, features={"support_ai": FeatureControl(max_concurrent=1)})
    await _pending(factory, users["bob"])
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["alice"], feature=FEATURE_SUPPORT_AI)
    assert exc.value.detail["code"] == "AI_BUSY"


@pytest.mark.asyncio
async def test_stale_pending_rows_do_not_block_concurrency(factory, env, providers, users):
    await configure(factory, env, global_limits={"max_concurrent": 1})
    await _pending(factory, users["bob"], age=timedelta(hours=1))
    assert (await run(factory, providers, env, users["alice"], feature=FEATURE_SUPPORT_AI)).text == "ok"


@pytest.mark.asyncio
async def test_global_daily_cap_spans_customer_ai_and_copilot_without_merging_records(factory, env, providers, users):
    await configure(factory, env, global_limits={"daily_requests": 2})
    async with factory() as db:
        db.add(AdminCopilotUsage(id=uuid.uuid4(), admin_id=uuid.UUID(users["admin"]), operation="ticket_summary", status="success",
                                 request_key="k1", created_at=datetime.now(timezone.utc)))
        await db.commit()
    await run(factory, providers, env, users["alice"])
    with pytest.raises(HTTPException) as exc:
        await run(factory, providers, env, users["bob"], feature=FEATURE_SUPPORT_AI)
    assert exc.value.detail["code"] == "AI_GLOBAL_DAILY_LIMIT"
    # The Copilot is held to the same global cap ...
    config = await _config(factory, env)
    async with factory() as db:
        with pytest.raises(CopilotError) as cexc:
            await control.enforce_global_limits(db, config, error=lambda s, c, m, **e: CopilotError(s, c, m, **e))
    assert cexc.value.code == "AI_GLOBAL_DAILY_LIMIT"
    # ... while usage stays in separate tables (Copilot never counts against customer quotas).
    rows = await usage_rows(factory)
    assert len(rows) == 1 and rows[0].feature == FEATURE_BACKTEST_AI_ANALYSIS


@pytest.mark.asyncio
async def test_plan_allowance_still_applies_with_runtime_limits(factory, env, providers, users):
    await configure(factory, env, features={"backtest_ai_analysis": FeatureControl(daily_per_user=100)})

    async def loader(_db, _uid):
        return _ent(limit=1)

    async with factory() as db:
        gw = gateway(db, providers, env)
        gw._entitlements = loader
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, users["alice"], _request(), idempotency_key="a")
        with pytest.raises(HTTPException) as exc:
            await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, users["alice"], _request(), idempotency_key="b")
    assert exc.value.detail["code"] == "AI_MONTHLY_LIMIT"


# ------------------------------------------------------------------ AI Screener (no provider)

async def _screener_job(factory, user, status="COMPLETED", age=timedelta(0)):
    async with factory() as db:
        db.add(JobStatus(id=str(uuid.uuid4()), user_id=uuid.UUID(user), job_type="AI_SCREENER", status=status, progress=0,
                         created_at=datetime.now(timezone.utc) - age))
        await db.commit()


@pytest.mark.asyncio
async def test_screener_runtime_switch_and_limits(factory, env, users):
    async with factory() as db:
        await control.enforce_screener_controls(db, users["alice"], env)  # defaults: allowed
    await configure(factory, env, features={"ai_screener": FeatureControl(enabled=False)})
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await control.enforce_screener_controls(db, users["alice"], env)
    assert exc.value.status_code == 503
    await configure(factory, env, features={"ai_screener": FeatureControl(enabled=True, daily_per_user=1, max_concurrent=5)})
    await _screener_job(factory, users["alice"])
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await control.enforce_screener_controls(db, users["alice"], env)
        assert exc.value.detail["code"] == "AI_USER_DAILY_LIMIT"
        await control.enforce_screener_controls(db, users["bob"], env)


def test_screener_rejects_provider_settings():
    with pytest.raises(ValidationError):
        AdminAIConfig(features={"ai_screener": FeatureControl(primary_provider="openai")})
    with pytest.raises(ValidationError):
        AdminAIConfig(features={"ai_screener": FeatureControl(max_output_tokens=100)})


def test_screener_run_route_has_control_dependency():
    from app.api.v1 import ai_screener

    route = next(r for r in ai_screener.router.routes if r.path == "/run")
    names = [getattr(d.call, "__qualname__", "") for d in route.dependant.dependencies]
    assert any("build_screener_dependency" in n for n in names)


# ------------------------------------------------------------------ settings validation

def test_settings_validation():
    with pytest.raises(ValidationError):
        FeatureControl(primary_provider="openai", fallback_provider="openai", fallback_enabled=True)
    with pytest.raises(ValidationError):
        FeatureControl(primary_provider="mistral")
    with pytest.raises(ValidationError):
        AdminAIConfig(features={"unknown_feature": FeatureControl()})
    with pytest.raises(ValidationError):
        AdminAISettingsUpdate.model_validate({"openai_api_key": "sk-x"})  # no credential fields exist
    with pytest.raises(ValidationError):
        AdminAISettingsUpdate.model_validate({"features": {"support_ai": {"api_key": "sk-x"}}})


@pytest.mark.asyncio
async def test_partial_feature_updates_merge_and_null_resets(factory, env):
    await configure(factory, env, features={"support_ai": FeatureControl(primary_provider="anthropic", daily_per_user=5)})
    await configure(factory, env, features={"support_ai": {"daily_global": 50}})
    config = await _config(factory, env)
    assert config.features["support_ai"].primary_provider == "anthropic"
    assert (config.features["support_ai"].daily_per_user, config.features["support_ai"].daily_global) == (5, 50)
    await configure(factory, env, features={"support_ai": {"daily_per_user": None}})
    assert (await _config(factory, env)).features["support_ai"].daily_per_user is None


@pytest.mark.asyncio
async def test_control_changes_do_not_require_copilot_keys(factory, env):
    env.openai_api_key = SecretStr("")
    env.anthropic_api_key = SecretStr("")
    config = await configure(factory, env, master_enabled=False, budget={"daily_threshold_usd": 5})
    assert config.master_enabled is False and config.copilot_enabled is True


# ------------------------------------------------------------------ dated pricing and costs

def test_dated_prices_pick_the_price_in_effect():
    config = AdminAIConfig(pricing={
        "openai:gpt-x": {"input_per_1m": 1, "output_per_1m": 2},
        "openai:gpt-x@2026-06-01": {"input_per_1m": 3, "output_per_1m": 4, "source": "price page 2026-05-30"},
        "openai:gpt-x@2026-11-01": {"input_per_1m": 5, "output_per_1m": 6},
    })
    assert price_for(config, "openai", "gpt-x", date(2026, 1, 1))[1].input_per_1m == 1
    assert price_for(config, "openai", "gpt-x", date(2026, 7, 1))[1].input_per_1m == 3
    assert price_for(config, "openai", "gpt-x", date(2026, 12, 1))[1].input_per_1m == 5
    assert price_for(config, "openai", "gpt-other", date(2026, 12, 1)) is None  # never invented
    assert config.pricing["openai:gpt-x@2026-06-01"].effective_date == date(2026, 6, 1)
    with pytest.raises(ValidationError):
        AdminAIConfig(pricing={"openai:gpt-x@2026-06-01": {"input_per_1m": 1, "output_per_1m": 1, "effective_date": "2026-07-01"}})
    cost, status = estimate_cost(config, "openai", "gpt-x", 1_000_000, 0, True)
    assert status == "estimated" and float(cost) == 5.0


@pytest.mark.asyncio
async def test_usage_report_estimates_costs_by_operation_provider_and_budget(factory, env, providers, users):
    today = datetime.now(timezone.utc).date().isoformat()
    await configure(factory, env, pricing={
        f"openai:openai-default@{today}": {"input_per_1m": 10, "output_per_1m": 20, "source": "test"},
    }, budget={"daily_threshold_usd": 0.02, "monthly_threshold_usd": 100})
    await run(factory, providers, env, users["alice"])  # openai: 1000 in, 500 out -> 0.01 + 0.01 = 0.02
    await configure(factory, env, features={"support_ai": FeatureControl(primary_provider="anthropic")})
    await run(factory, providers, env, users["bob"], feature=FEATURE_SUPPORT_AI)  # anthropic: no price
    providers["anthropic"].fail = ["auth"]
    with pytest.raises(HTTPException):
        await run(factory, providers, env, users["bob"], feature=FEATURE_SUPPORT_AI)
    async with factory() as db:
        db.add(AdminCopilotUsage(id=uuid.uuid4(), admin_id=uuid.UUID(users["admin"]), operation="ticket_summary", status="success",
                                 provider="openai", model="gpt-env", input_tokens=10, output_tokens=5, total_tokens=15,
                                 estimated_cost_usd=0.5, cost_status="estimated", request_key="c1", created_at=datetime.now(timezone.utc)))
        await db.commit()
    await _screener_job(factory, users["alice"])
    config = await _config(factory, env)
    async with factory() as db:
        report = await control_usage_report(db, config, days=7)

    ops = {o["key"]: o for o in report["by_operation"]}
    assert ops["backtest_ai_analysis"]["estimated_cost_usd"] == pytest.approx(0.02)
    assert ops["support_ai"]["requests"] == 2 and ops["support_ai"]["failed"] == 1 and ops["support_ai"]["unpriced_requests"] == 1
    assert ops["admin_copilot"]["estimated_cost_usd"] == pytest.approx(0.5) and ops["admin_copilot"]["usage_scope"] == "internal"
    assert ops["ai_screener"]["requests"] == 1 and ops["ai_screener"]["estimated_cost_usd"] is None and ops["ai_screener"]["uses_llm"] is False
    assert report["totals"]["requests"] == 4  # LLM requests only: 1 backtest + 2 support + 1 copilot
    assert report["totals"]["estimated_cost_usd"] == pytest.approx(0.52)
    pm = {(r["provider"], r["model"]): r for r in report["by_provider_model"]}
    assert pm[("openai", "openai-default")]["current_price"]["source"] == "test"
    assert pm[("anthropic", "anthropic-default")]["current_price"] is None
    codes = {w["code"] for w in report["budget"]["warnings"]}
    assert {"daily_budget_exceeded", "unpriced_usage"} <= codes
    assert "estimate" in report["estimate_note"].lower()
    blob = json.dumps(report)
    for uid in users.values():
        assert uid not in blob  # aggregates only: no user identities
    assert "example.test" not in blob


# ------------------------------------------------------------------ Copilot uses the shared controls

@pytest.mark.asyncio
async def test_copilot_respects_master_switch_and_disabled_providers(factory, env, users):
    await configure(factory, env, primary_provider="openai", fallback_provider="anthropic", fallback_enabled=True)
    async with factory() as db:
        service = AdminCopilotService(db, env=env, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
        _, names = service.build_router(await load_config(db, env))
        assert names == ["openai", "anthropic"]
        config = await save_config(db, AdminAISettingsUpdate(provider_enabled={"anthropic": False}), None, env)
        assert service.build_router(config)[1] == ["openai"]
        await save_config(db, AdminAISettingsUpdate(master_enabled=False), None, env)
        status = await service.status({"user_id": users["manager"], "email": "manager@example.test"})
        assert status["enabled"] is False
        with pytest.raises(CopilotError) as exc:
            await service.run({"user_id": users["manager"], "email": "manager@example.test"}, uuid.uuid4(),
                              __import__("app.services.ai.admin_copilot", fromlist=["CopilotRequest"]).CopilotRequest(operation="ticket_summary"))
        assert exc.value.code == "AI_DISABLED"


# ------------------------------------------------------------------ admin API

@pytest_asyncio.fixture
async def client(factory, users, env):
    app = FastAPI()
    app.include_router(control_api.router, prefix=BASE)

    async def override_db():
        async with factory() as db:
            yield db

    def admin(request: Request):
        name = request.headers.get("x-test-user")
        if name not in users:
            raise HTTPException(status_code=401, detail="no")
        if name not in ("manager", "viewer", "admin"):
            raise HTTPException(status_code=403, detail="Admin access required")
        stale = request.headers.get("x-stale-mfa") == "1"
        return {"user_id": users[name], "role": "admin", "mfa": True, "mfa_at": time.time() - (99999 if stale else 0)}

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_admin_user] = admin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http


def H(name, **extra):
    return {"x-test-user": name, **extra}


@pytest.mark.asyncio
async def test_api_permissions(client, factory, env, users):
    assert (await client.get(f"{BASE}/overview", headers=H("alice"))).status_code == 403  # customers
    assert (await client.get(f"{BASE}/overview", headers=H("admin"))).status_code == 403  # admin without AI permission
    await configure(factory, env, permissions={"usage_viewer_ids": [users["viewer"]]})
    assert (await client.get(f"{BASE}/usage", headers=H("viewer"))).status_code == 200
    assert (await client.put(f"{BASE}/settings", json={"master_enabled": False}, headers=H("viewer"))).status_code == 403
    stale = await client.put(f"{BASE}/settings", json={"master_enabled": False}, headers=H("manager", **{"x-stale-mfa": "1"}))
    assert stale.status_code == 403 and stale.json()["detail"]["code"] == "ADMIN_REAUTH_REQUIRED"
    ok = await client.put(f"{BASE}/settings", json={"master_enabled": False}, headers=H("manager"))
    assert ok.status_code == 200 and ok.json()["data"]["settings"]["master_enabled"] is False
    assert (await _config(factory, env)).master_enabled is False


@pytest.mark.asyncio
async def test_api_rejects_credentials_and_copilot_fields(client):
    for body in ({"openai_api_key": SECRET}, {"primary_provider": "openai"}, {"features": {"support_ai": {"api_key": SECRET}}}):
        resp = await client.put(f"{BASE}/settings", json=body, headers=H("manager"))
        assert resp.status_code == 422, body
        assert SECRET not in resp.text


@pytest.mark.asyncio
async def test_api_overview_shows_credential_status_never_values(client, factory, env):
    resp = await client.get(f"{BASE}/overview", headers=H("manager"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert SECRET not in resp.text
    status = {p["provider"]: p["credential_configured"] for p in data["providers"]}
    assert status == {"openai": True, "anthropic": True, "cohere": False}
    ops = {o["key"]: o for o in data["operations"]}
    assert set(ops) == {"backtest_ai_analysis", "support_ai", "ai_screener", "admin_copilot"}
    assert ops["support_ai"]["routing"]["primary_provider"] == "openai" and ops["support_ai"]["routing"]["source"] == "deployment"
    assert ops["ai_screener"]["routing"] == {"uses_provider": False}
    settings_resp = await client.get(f"{BASE}/settings", headers=H("manager"))
    assert settings_resp.status_code == 200 and SECRET not in settings_resp.text
    assert set(settings_resp.json()["data"]["settings"]) == {"budget", "features", "global_limits", "master_enabled", "pricing", "provider_enabled"}


@pytest.mark.asyncio
async def test_api_update_features_and_pricing(client, factory, env):
    body = {
        "features": {"support_ai": {"primary_provider": "anthropic", "fallback_provider": "openai", "fallback_enabled": True,
                                     "models": {"anthropic": "claude-x"}, "max_output_tokens": 500, "daily_per_user": 20}},
        "pricing": {"anthropic:claude-x@2026-12-01": {"input_per_1m": 3, "output_per_1m": 15, "source": "Anthropic pricing page"}},
        "global_limits": {"daily_requests": 1000, "max_concurrent": 20},
        "budget": {"daily_threshold_usd": 10, "monthly_threshold_usd": 200},
    }
    resp = await client.put(f"{BASE}/settings", json=body, headers=H("manager"))
    assert resp.status_code == 200, resp.text
    config = await _config(factory, env)
    assert config.features["support_ai"].models == {"anthropic": "claude-x"}
    assert config.pricing["anthropic:claude-x@2026-12-01"].effective_date == date(2026, 12, 1)
    bad = await client.put(f"{BASE}/settings", json={"features": {"ai_screener": {"primary_provider": "openai"}}}, headers=H("manager"))
    assert bad.status_code == 422
