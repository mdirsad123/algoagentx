"""Phase 3: shared multi-provider AI infrastructure.

Covers the provider registry/router (one primary per request, bounded retries, fallback only on
temporary failures, request limits, normalised usage), secret handling, the AI gateway
(kill switch, entitlements, daily limits, idempotency, credits, refunds, content-free usage
logs), Pricing Master / credit-rule wiring and the read-only AI endpoints.

No test makes a network call: provider adapters only ever see ``httpx.MockTransport`` or fakes.
Database tests use in-memory SQLite.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import ai as ai_api
from app.api.v1.admin_credit_rules import CreditRulePayload
from app.api.v1.admin_pricing import STRUCTURED_FEATURE_KEYS, PlanUpdateRequest, _build_features_payload
from app.core.config import Settings
from app.core.dependencies import get_admin_user, get_current_user, get_db
from app.db.base import Base
from app.db.models import JobStatus, User
from app.db.models.ai_usage import AIUsageLog, AIUsageStatus
from app.services.ai import providers as prov
from app.services.ai.gateway import (
    AI_CREDIT_OPERATIONS,
    FEATURE_BACKTEST_AI_ANALYSIS,
    FEATURE_SUPPORT_AI,
    AIGateway,
    request_key,
)
from app.services.ai.providers import (
    PROVIDER_REGISTRY,
    AIRequestRejected,
    AllProvidersFailed,
    ChatMessage,
    CompletionRequest,
    CompletionResult,
    ProviderError,
    ProviderRouter,
    build_router_from_settings,
    get_provider_router,
)
from app.services.subscriptions.entitlements import resolve_plan_features

SECRET = "sk-test-DO-NOT-LEAK-0123456789"
PROMPT = "PRIVATE-PROMPT: my account balance is 12345"
TABLES = ["users", "credit_transactions", "job_status", "ai_usage_logs"]


# ------------------------------------------------------------------ fakes

class FakeProvider:
    def __init__(self, name="fake", *, fail=None, reply="analysis done", configured=True):
        self.name = name
        self.model = f"{name}-model"
        self.fail = list(fail or [])  # error kinds raised on successive calls, then success
        self.reply = reply
        self.configured = configured
        self.calls: list[CompletionRequest] = []

    def is_configured(self) -> bool:
        return self.configured

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        self.calls.append(request)
        if self.fail:
            kind = self.fail.pop(0)
            raise ProviderError(self.name, kind, 503 if kind == "server_error" else None)
        return CompletionResult(text=self.reply, provider=self.name, model=self.model, input_tokens=100, output_tokens=20, latency_ms=7)


class FakeCredits:
    def __init__(self, insufficient=False):
        self.insufficient = insufficient
        self.consumed: list[dict] = []
        self.restored: list[dict] = []

    async def consume_credits_for_backtest(self, db, user_id, total_cost, *, description, job_id, auto_commit):
        if self.insufficient:
            raise ValueError("Insufficient credits")
        self.consumed.append({"user_id": user_id, "cost": total_cost, "job_id": job_id, "auto_commit": auto_commit})

    async def restore_consumed_credits(self, db, user_id, *, job_id, description, auto_commit):
        self.restored.append({"user_id": user_id, "job_id": job_id})


def _adapter(name, key, model, transport=None):
    return PROVIDER_REGISTRY[name](api_key=key, model=model, base_url=f"https://{name}.provider.test", transport=transport)


def _request(text="Summarise this backtest", max_tokens=600):
    return CompletionRequest(system="You analyse backtests.", messages=[ChatMessage("user", text)], max_output_tokens=max_tokens)


def _cfg(**overrides):
    base = dict(
        backtest_ai_analysis_enabled=True, backtest_ai_analysis_provider="", backtest_ai_analysis_max_output_tokens=1200,
        support_ai_enabled=True, support_ai_provider="", support_ai_max_output_tokens=600, ai_provider_timeout_seconds=30.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _ent(access=True, limit=3, plan="PRO"):
    return SimpleNamespace(plan_code=plan, features={
        "backtest_ai_analysis_access": access, "monthly_backtest_ai_analyses": limit,
        "support_ai_access": access, "support_ai_daily_messages": limit,
    })


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


# ------------------------------------------------------------------ registry / router

def test_registry_has_the_three_providers():
    assert {"openai", "anthropic", "cohere"} <= set(PROVIDER_REGISTRY)
    assert prov._PROVIDER_CLASSES is PROVIDER_REGISTRY


@pytest.mark.asyncio
async def test_one_primary_per_request_and_requested_provider_wins():
    a, b = FakeProvider("anthropic"), FakeProvider("openai")
    router = ProviderRouter([a, b])
    result = await router.complete(_request())
    assert result.provider == "anthropic" and len(a.calls) == 1 and b.calls == []
    result = await router.complete(_request(), provider="openai")
    assert result.provider == "openai" and len(a.calls) == 1 and len(b.calls) == 1
    assert result.attempts == 1 and result.fallback_from is None


@pytest.mark.asyncio
async def test_unconfigured_provider_is_skipped():
    a, b = FakeProvider("anthropic", configured=False), FakeProvider("cohere")
    result = await ProviderRouter([a, b]).complete(_request(), provider="anthropic")
    assert result.provider == "cohere" and a.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["timeout", "network", "rate_limited", "server_error"])
async def test_fallback_on_temporary_failure(kind):
    a, b = FakeProvider("anthropic", fail=[kind]), FakeProvider("openai")
    result = await ProviderRouter([a, b]).complete(_request())
    assert result.provider == "openai"
    assert result.fallback_from == "anthropic"
    assert result.attempts == 2
    assert result.usage()["fallback_from"] == "anthropic"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["auth", "bad_request"])
async def test_permanent_failure_stops_without_fallback(kind):
    a, b = FakeProvider("anthropic", fail=[kind]), FakeProvider("openai")
    with pytest.raises(AllProvidersFailed) as exc:
        await ProviderRouter([a, b], max_retries=2).complete(_request())
    assert b.calls == [] and len(a.calls) == 1
    assert exc.value.error_kind == kind


@pytest.mark.asyncio
async def test_no_fallback_when_disabled():
    a, b = FakeProvider("anthropic", fail=["timeout"]), FakeProvider("openai")
    with pytest.raises(AllProvidersFailed):
        await ProviderRouter([a, b], fallback_enabled=False).complete(_request())
    assert b.calls == []


@pytest.mark.asyncio
async def test_retries_are_bounded():
    a = FakeProvider("anthropic", fail=["timeout"] * 10)
    with pytest.raises(AllProvidersFailed):
        await ProviderRouter([a], max_retries=2, retry_backoff_seconds=0).complete(_request())
    assert len(a.calls) == 3  # first try + 2 retries

    b = FakeProvider("openai", fail=["rate_limited"])
    result = await ProviderRouter([b], max_retries=1, retry_backoff_seconds=0).complete(_request())
    assert result.provider == "openai" and result.attempts == 2 and result.fallback_from is None


@pytest.mark.asyncio
async def test_adapter_bug_is_sanitised():
    class Broken(FakeProvider):
        async def complete(self, request):
            raise RuntimeError(PROMPT)

    with pytest.raises(AllProvidersFailed) as exc:
        await ProviderRouter([Broken("anthropic")]).complete(_request())
    assert PROMPT not in str(exc.value)


@pytest.mark.asyncio
async def test_no_provider_configured():
    with pytest.raises(AllProvidersFailed) as exc:
        await ProviderRouter([FakeProvider(configured=False)]).complete(_request())
    assert exc.value.error_kind == "not_configured"


@pytest.mark.asyncio
async def test_input_limit_rejects_before_any_call_and_output_is_clamped():
    a = FakeProvider("anthropic")
    router = ProviderRouter([a], max_input_chars=50, max_output_tokens=300)
    with pytest.raises(AIRequestRejected) as exc:
        await router.complete(_request("x" * 100))
    assert exc.value.code == "AI_INPUT_TOO_LARGE" and a.calls == []
    await router.complete(_request("short", max_tokens=5000))
    assert a.calls[-1].max_output_tokens == 300


@pytest.mark.asyncio
async def test_concurrency_limit_reports_busy():
    gate = asyncio.Event()

    class Slow(FakeProvider):
        async def complete(self, request):
            await gate.wait()
            return await super().complete(request)

    router = ProviderRouter([Slow("anthropic")], max_concurrency=1, queue_timeout_seconds=0.05)
    first = asyncio.create_task(router.complete(_request()))
    await asyncio.sleep(0)
    with pytest.raises(AIRequestRejected) as exc:
        await router.complete(_request())
    assert exc.value.code == "AI_BUSY"
    gate.set()
    assert (await first).provider == "anthropic"


def test_usage_is_normalised_and_content_free():
    usage = CompletionResult(text=PROMPT, provider="openai", model="m", input_tokens=3, output_tokens=4, latency_ms=9).usage()
    assert usage == {"provider": "openai", "model": "m", "input_tokens": 3, "output_tokens": 4, "total_tokens": 7,
                     "latency_ms": 9, "attempts": 1, "fallback_from": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,body", [
    ("openai", {"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}),
    ("anthropic", {"content": [{"type": "text", "text": "hi"}], "usage": {"input_tokens": 5, "output_tokens": 2}}),
    ("cohere", {"message": {"content": [{"type": "text", "text": "hi"}]}, "usage": {"tokens": {"input_tokens": 5, "output_tokens": 2}}}),
])
async def test_http_adapters_normalise_responses(name, body):
    seen = {}

    def handler(request: httpx.Request):
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, json=body)

    adapter = _adapter(name, SECRET, "m", transport=httpx.MockTransport(handler))
    result = await adapter.complete(_request())
    assert (result.text, result.provider, result.input_tokens, result.output_tokens) == ("hi", name, 5, 2)
    assert SECRET in " ".join(seen["headers"].values())  # sent to the provider only


@pytest.mark.asyncio
@pytest.mark.parametrize("status,kind", [(401, "auth"), (429, "rate_limited"), (503, "server_error"), (400, "bad_request")])
async def test_http_errors_are_classified_without_body(status, kind, caplog):
    transport = httpx.MockTransport(lambda r: httpx.Response(status, json={"error": f"{SECRET} {PROMPT}"}))
    adapter = _adapter("openai", SECRET, "m", transport=transport)
    with caplog.at_level(logging.DEBUG), pytest.raises(ProviderError) as exc:
        await adapter.complete(_request(PROMPT))
    assert exc.value.kind == kind
    assert SECRET not in str(exc.value) and PROMPT not in str(exc.value)
    assert SECRET not in caplog.text and PROMPT not in caplog.text


@pytest.mark.asyncio
async def test_timeout_is_temporary():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    adapter = _adapter("anthropic", SECRET, "m", transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError) as exc:
        await adapter.complete(_request())
    assert exc.value.kind == "timeout" and exc.value.retryable


# ------------------------------------------------------------------ settings / secrets

def test_keys_are_secret_and_router_reads_them(caplog):
    cfg = Settings(_env_file=None, openai_api_key=SECRET, anthropic_api_key="", cohere_api_key="",
                   ai_provider_order="anthropic,openai,cohere", ai_provider_max_retries=2, ai_max_input_chars=1000)
    assert isinstance(cfg.openai_api_key, SecretStr)
    assert SECRET not in repr(cfg) and SECRET not in str(cfg.model_dump())
    with caplog.at_level(logging.DEBUG):
        router = build_router_from_settings(cfg)
    assert [p.name for p in router.configured()] == ["openai"]
    assert (router.max_retries, router.max_input_chars) == (2, 1000)
    assert SECRET not in caplog.text and SECRET not in repr(router)


def test_settings_bound_retries_and_limits():
    with pytest.raises(ValueError):
        Settings(_env_file=None, ai_provider_max_retries=9)
    with pytest.raises(ValueError):
        Settings(_env_file=None, ai_max_input_chars=10)
    # Non-validated config objects are clamped by the router builder as well.
    router = build_router_from_settings(SimpleNamespace(ai_provider_order="openai", openai_api_key=SECRET,
                                                        openai_model="m", ai_provider_max_retries=9))
    assert router.max_retries == 3


def test_settings_defaults_keep_backtest_ai_off():
    cfg = Settings(_env_file=None)
    assert cfg.backtest_ai_analysis_enabled is False
    assert cfg.openai_api_key.get_secret_value() == "" or isinstance(cfg.openai_api_key, SecretStr)


# ------------------------------------------------------------------ gateway (SQLite)

@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in TABLES]))
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def user_id(db):
    uid = uuid.uuid4()
    db.add(User(id=uid, email="ai-user@example.test", role="user", email_verified=True))
    await db.commit()
    return str(uid)


def _gateway(db, providers=None, *, cfg=None, ent=None, cost=0, credits=None, **router_kwargs):
    async def loader(_db, _uid):
        return ent if ent is not None else _ent()

    async def cost_lookup(_db, _op):
        return cost

    router = ProviderRouter(providers if providers is not None else [FakeProvider("anthropic")], **router_kwargs)
    return AIGateway(db, router, config=cfg or _cfg(), entitlements_loader=loader, cost_lookup=cost_lookup,
                     credits=credits or FakeCredits())


async def _rows(db):
    db.expire_all()
    return (await db.execute(select(AIUsageLog).order_by(AIUsageLog.created_at))).scalars().all()


@pytest.mark.asyncio
async def test_disabled_feature_is_503_and_never_calls_provider(db, user_id):
    provider = FakeProvider()
    gw = _gateway(db, [provider], cfg=_cfg(backtest_ai_analysis_enabled=False))
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k1")
    assert exc.value.status_code == 503 and exc.value.detail["code"] == "AI_FEATURE_DISABLED"
    assert provider.calls == [] and await _rows(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ent", [_ent(access=False, limit=10), _ent(access=True, limit=0)])
async def test_not_entitled_is_403(db, user_id, ent):
    provider = FakeProvider()
    with pytest.raises(HTTPException) as exc:
        await _gateway(db, [provider], ent=ent).run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k")
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "AI_FEATURE_NOT_INCLUDED"
    assert provider.calls == []


@pytest.mark.asyncio
async def test_success_logs_usage_without_prompt_text(db, user_id, caplog):
    provider = FakeProvider("anthropic", reply="SECRET-COMPLETION")
    with caplog.at_level(logging.DEBUG):
        result = await _gateway(db, [provider]).run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(PROMPT), idempotency_key="k1")
    assert result.text == "SECRET-COMPLETION" and result.credits_charged == 0
    (row,) = await _rows(db)
    assert row.status == AIUsageStatus.SUCCESS and row.provider == "anthropic" and row.model == "anthropic-model"
    assert (row.input_tokens, row.output_tokens, row.latency_ms, row.attempts) == (100, 20, 7, 1)
    assert row.input_chars == len("You analyse backtests.") + len(PROMPT)
    assert row.output_chars == len("SECRET-COMPLETION") and row.fallback_used is False
    stored = " ".join(str(getattr(row, c.name)) for c in AIUsageLog.__table__.columns)
    assert PROMPT not in stored and "SECRET-COMPLETION" not in stored
    assert PROMPT not in caplog.text and "SECRET-COMPLETION" not in caplog.text and user_id not in caplog.text


@pytest.mark.asyncio
async def test_feature_output_cap_and_provider_setting_are_applied(db, user_id):
    a, b = FakeProvider("anthropic"), FakeProvider("cohere")
    gw = _gateway(db, [a, b], cfg=_cfg(backtest_ai_analysis_provider="cohere", backtest_ai_analysis_max_output_tokens=150))
    await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(max_tokens=4000), idempotency_key="k")
    assert a.calls == [] and b.calls[0].max_output_tokens == 150


@pytest.mark.asyncio
async def test_monthly_limit_counts_pending_and_success_not_failures(db, user_id):
    provider = FakeProvider(fail=["auth"])
    gw = _gateway(db, [provider], ent=_ent(limit=2))
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="fail-1")
    assert exc.value.status_code == 503 and "not charged" in exc.value.detail["message"]
    provider.fail = []
    await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="ok-1")
    await gw.reserve(FEATURE_BACKTEST_AI_ANALYSIS, user_id, idempotency_key="pending-1")  # in flight
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="ok-2")
    assert exc.value.status_code == 429 and exc.value.detail["code"] == "AI_MONTHLY_LIMIT"
    statuses = sorted(r.status for r in await _rows(db))
    assert statuses == sorted([AIUsageStatus.FAILED, AIUsageStatus.SUCCESS, AIUsageStatus.PENDING])
    status = await gw.status(FEATURE_BACKTEST_AI_ANALYSIS, user_id)
    assert (status["limit"], status["used"], status["remaining"], status["limit_period"]) == (2, 2, 0, "month")


@pytest.mark.asyncio
async def test_limits_are_per_feature(db, user_id):
    gw = _gateway(db, ent=_ent(limit=1))
    await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="a")
    await gw.run(FEATURE_SUPPORT_AI, user_id, _request(), idempotency_key="a")  # separate quota
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_SUPPORT_AI, user_id, _request(), idempotency_key="b")
    assert exc.value.status_code == 429


async def _use_allowance(gw, user_id, feature=FEATURE_BACKTEST_AI_ANALYSIS):
    """Spend the (1-request) plan allowance; a covered request is never charged (AC-1)."""
    result = await gw.run(feature, user_id, _request(), idempotency_key="covered-by-plan")
    assert result.credits_charged == 0
    return result


@pytest.mark.asyncio
async def test_request_covered_by_allowance_is_never_charged_even_when_priced(db, user_id):
    credits = FakeCredits()
    gw = _gateway(db, cost=5, credits=credits, ent=_ent(limit=2))
    for key in ("a", "b"):
        assert (await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key=key)).credits_charged == 0
    assert credits.consumed == [] and all(r.credits_charged == 0 for r in await _rows(db))
    assert (await db.execute(select(JobStatus))).scalars().all() == []


@pytest.mark.asyncio
async def test_unpriced_request_beyond_allowance_is_still_429(db, user_id):
    gw = _gateway(db, cost=0, ent=_ent(limit=1))
    await _use_allowance(gw, user_id)
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="over")
    assert exc.value.status_code == 429 and exc.value.detail["code"] == "AI_MONTHLY_LIMIT"


@pytest.mark.asyncio
async def test_duplicate_request_is_409_and_not_charged_twice(db, user_id):
    credits = FakeCredits()
    gw = _gateway(db, cost=5, credits=credits, ent=_ent(limit=1))
    await _use_allowance(gw, user_id)
    await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="same")
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="same")
    assert exc.value.status_code == 409 and exc.value.detail["code"] == "AI_REQUEST_DUPLICATE"
    assert len(credits.consumed) == 1


@pytest.mark.asyncio
async def test_no_credit_rule_means_no_charge(db, user_id):
    credits = FakeCredits()
    result = await _gateway(db, cost=0, credits=credits).run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k")
    assert result.credits_charged == 0 and credits.consumed == []
    assert (await db.execute(select(JobStatus))).scalars().all() == []


@pytest.mark.asyncio
async def test_priced_request_charges_with_deterministic_job_id(db, user_id):
    credits = FakeCredits()
    gw = _gateway(db, cost=4, credits=credits, ent=_ent(limit=1))
    await _use_allowance(gw, user_id)
    result = await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k")
    key = request_key(user_id, FEATURE_BACKTEST_AI_ANALYSIS, "k")
    assert result.credits_charged == 4  # paid overage: the allowance is used up
    assert credits.consumed == [{"user_id": user_id, "cost": 4, "job_id": key, "auto_commit": False}]
    job = await db.get(JobStatus, key)
    assert job.job_type == "ai_backtest_ai_analysis" and job.status == "completed"
    row = (await _rows(db))[-1]
    assert row.credits_charged == 4 and row.request_key == key


@pytest.mark.asyncio
async def test_failed_priced_request_is_refunded(db, user_id):
    credits = FakeCredits()
    gw = _gateway(db, cost=4, credits=credits, ent=_ent(limit=1))
    await _use_allowance(gw, user_id)
    gw.router = ProviderRouter([FakeProvider(fail=["server_error"])])
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k")
    assert exc.value.detail["code"] == "AI_PROVIDER_UNAVAILABLE"
    key = request_key(user_id, FEATURE_BACKTEST_AI_ANALYSIS, "k")
    assert credits.restored == [{"user_id": user_id, "job_id": key}]
    row = (await _rows(db))[-1]
    assert row.status == AIUsageStatus.FAILED and row.error_kind == "server_error"
    assert (await db.get(JobStatus, key)).status == "failed"
    # A failed request frees its key: the client may retry with the same idempotency key.
    gw.router = ProviderRouter([FakeProvider()])
    await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k")


@pytest.mark.asyncio
async def test_insufficient_credits_is_402_without_provider_call(db, user_id):
    provider = FakeProvider()
    gw = _gateway(db, [provider], cost=4, credits=FakeCredits(insufficient=True), ent=_ent(limit=1))
    await _use_allowance(gw, user_id)  # covered: succeeds although the wallet is empty
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k")
    assert exc.value.status_code == 402 and exc.value.detail["credits_required"] == 4
    assert len(provider.calls) == 1 and len(await _rows(db)) == 1


@pytest.mark.asyncio
async def test_rejected_input_is_413_and_refunded(db, user_id):
    credits = FakeCredits()
    gw = _gateway(db, cost=2, credits=credits, ent=_ent(limit=1), max_input_chars=10_000)
    await _use_allowance(gw, user_id)
    gw.router = ProviderRouter([FakeProvider("anthropic")], max_input_chars=10)
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request("x" * 100), idempotency_key="k")
    assert exc.value.status_code == 413 and len(credits.restored) == 1


@pytest.mark.asyncio
async def test_no_provider_is_503_before_reserving(db, user_id):
    gw = _gateway(db, [FakeProvider(configured=False)])
    with pytest.raises(HTTPException) as exc:
        await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, user_id, _request(), idempotency_key="k")
    assert exc.value.detail["code"] == "AI_UNAVAILABLE" and await _rows(db) == []


# ------------------------------------------------------------------ entitlements / pricing / credit rules

def test_ai_entitlements_are_independent_of_screener():
    for code in ("FREE", "BASIC", "PRO", "PREMIUM", "ULTIMATE"):
        f = resolve_plan_features(code, {})
        assert "backtest_ai_analysis_access" in f and "support_ai_access" in f and "ai_screener_access" in f
    pro = resolve_plan_features("PRO", {"backtest_ai_analysis_access": False, "ai_screener_access": True})
    assert pro["backtest_ai_analysis_access"] is False and pro["monthly_backtest_ai_analyses"] == 0
    assert pro["ai_screener_access"] is True
    free = resolve_plan_features("FREE", {"backtest_ai_analysis_access": True, "monthly_backtest_ai_analyses": 4})
    assert free["backtest_ai_analysis_access"] is True and free["monthly_backtest_ai_analyses"] == 4
    assert free["support_ai_access"] == resolve_plan_features("FREE", {})["support_ai_access"]


def test_pricing_master_updates_only_sent_ai_keys():
    for key in ("support_ai_access", "support_ai_daily_messages", "backtest_ai_analysis_access", "monthly_backtest_ai_analyses"):
        assert key in STRUCTURED_FEATURE_KEYS
    existing = {"ai_screener_access": True, "daily_ai_screener_runs": 7, "support_ai_access": True, "support_ai_daily_messages": 20}
    payload = PlanUpdateRequest(backtest_ai_analysis_access=True, monthly_backtest_ai_analyses=12)
    features = _build_features_payload(request_payload=payload, fields_set=payload.model_fields_set,
                                       existing_features=existing, plan_code="PRO")
    assert features["backtest_ai_analysis_access"] is True and features["monthly_backtest_ai_analyses"] == 12
    assert features["support_ai_access"] is True and features["support_ai_daily_messages"] == 20
    assert features["ai_screener_access"] is True and features["daily_ai_screener_runs"] == 7


def test_pricing_master_rejects_out_of_range_limits():
    with pytest.raises(ValueError):
        PlanUpdateRequest(monthly_backtest_ai_analyses=-1)


def test_credit_rules_accept_ai_operations():
    assert set(AI_CREDIT_OPERATIONS) == {"BACKTEST_AI_ANALYSIS", "SUPPORT_AI"}
    for op in AI_CREDIT_OPERATIONS:
        assert CreditRulePayload(name="AI", operation_type=op.lower()).operation_type == op
    with pytest.raises(ValueError):
        CreditRulePayload(name="AI", operation_type="NOT_AN_OP")


# ------------------------------------------------------------------ endpoints

@pytest_asyncio.fixture
async def api(db, user_id, monkeypatch):
    async def loader(_db, _uid):
        return _ent(limit=5)

    monkeypatch.setattr("app.services.ai.gateway._default_entitlements", loader)
    app = FastAPI()
    app.include_router(ai_api.router, prefix="/api/v1/ai")
    app.include_router(ai_api.admin_router, prefix="/api/v1/admin/ai")
    router = ProviderRouter([_adapter("openai", SECRET, "gpt-x"), _adapter("cohere", "", "c")])

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user_id, "role": "user"}
    app.dependency_overrides[get_admin_user] = lambda: {"user_id": user_id, "role": "admin"}
    app.dependency_overrides[get_provider_router] = lambda: router
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
async def test_feature_status_endpoint_has_no_secrets(api):
    response = await api.get("/api/v1/ai/features")
    assert response.status_code == 200
    body = response.text
    assert SECRET not in body and "api_key" not in body
    data = response.json()["data"]
    assert set(data) == {FEATURE_BACKTEST_AI_ANALYSIS, FEATURE_SUPPORT_AI}
    assert data[FEATURE_SUPPORT_AI]["access"] is True and data[FEATURE_SUPPORT_AI]["credits_per_request"] == 0


@pytest.mark.asyncio
async def test_admin_provider_overview_has_no_secrets(api):
    response = await api.get("/api/v1/admin/ai/providers")
    assert response.status_code == 200
    assert SECRET not in response.text and SECRET[:8] not in response.text and "api_key" not in response.text
    providers = {p["name"]: p for p in response.json()["data"]["providers"]}
    assert providers["openai"]["configured"] is True and providers["openai"]["default_primary"] is True
    assert providers["cohere"]["configured"] is False


@pytest.mark.asyncio
async def test_admin_usage_aggregates(api, db, user_id):
    gw = _gateway(db)
    await gw.run(FEATURE_SUPPORT_AI, user_id, _request(PROMPT), idempotency_key="u1")
    response = await api.get("/api/v1/admin/ai/usage?days=1")
    assert response.status_code == 200 and PROMPT not in response.text
    (item,) = response.json()["data"]["items"]
    assert item["feature"] == FEATURE_SUPPORT_AI and item["requests"] == 1 and item["input_tokens"] == 100
