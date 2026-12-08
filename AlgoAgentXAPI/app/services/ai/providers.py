"""Shared LLM provider router: OpenAI, Anthropic and Cohere behind one text-only interface.

Design rules (apply to every caller, not only Support AI):

* Text in, text out. No tool / function-calling parameters are ever sent, and any non-text
  content a provider returns is ignored, so a model cannot trigger actions through this layer.
* One provider serves each request: the caller's requested provider, else the first configured
  provider in ``AI_PROVIDER_ORDER`` (a provider without an API key is skipped). A *temporary*
  failure (timeout, network, 429, 5xx) is retried a bounded number of times on the same
  provider and, when fallback is enabled, moves to the next configured provider. Permanent
  failures (auth, bad request, unusable response) stop immediately: they would fail the same
  way elsewhere and must be fixed, not masked. ``AllProvidersFailed`` carries one sanitised
  error per provider tried.
* Request limits are enforced before any network call: a hard input-size cap, an output-token
  cap and a per-process concurrency cap.
* API keys are read from server-side settings (``SecretStr``) and are only ever placed in the
  outgoing HTTP auth header. Logging never includes prompts, completions, API keys or raw
  provider error bodies (which can echo request content): only provider, error kind, HTTP
  status, attempt and latency.
* New providers register with ``@register_provider("name")``; settings are read generically as
  ``<name>_api_key`` / ``<name>_model`` / ``<name>_base_url``.

Plain ``httpx`` is used so no vendor SDK is required; tests inject ``httpx.MockTransport``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Optional, Protocol, Sequence

import httpx

logger = logging.getLogger("app.ai.providers")

Role = Literal["user", "assistant"]


@dataclass(frozen=True)
class ChatMessage:
    role: Role
    content: str


@dataclass(frozen=True)
class CompletionRequest:
    system: str
    messages: Sequence[ChatMessage]
    max_output_tokens: int = 600
    temperature: float = 0.1


@dataclass(frozen=True)
class CompletionResult:
    text: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    # Filled by ProviderRouter: total provider calls made, and the primary that failed over.
    attempts: int = 1
    fallback_from: Optional[str] = None

    @property
    def total_tokens(self) -> int:
        return int(self.input_tokens or 0) + int(self.output_tokens or 0)

    def usage(self) -> dict[str, Any]:
        """Normalised, content-free usage record (safe to log or persist)."""
        return {
            "provider": self.provider,
            "model": self.model,
            "input_tokens": int(self.input_tokens or 0),
            "output_tokens": int(self.output_tokens or 0),
            "total_tokens": self.total_tokens,
            "latency_ms": int(self.latency_ms or 0),
            "attempts": int(self.attempts or 1),
            "fallback_from": self.fallback_from,
        }


# Failures worth retrying / failing over: the same request may succeed a moment later or elsewhere.
TEMPORARY_ERROR_KINDS: frozenset[str] = frozenset({"timeout", "network", "rate_limited", "server_error"})


class ProviderError(Exception):
    """Sanitised provider failure. ``str()`` is safe to log and never contains prompt text."""

    def __init__(self, provider: str, kind: str, status_code: Optional[int] = None):
        self.provider = provider
        self.kind = kind
        self.status_code = status_code
        super().__init__(f"{provider}:{kind}" + (f":{status_code}" if status_code else ""))

    @property
    def retryable(self) -> bool:
        return self.kind in TEMPORARY_ERROR_KINDS


class AIRequestRejected(Exception):
    """Request refused by local limits before any provider call (``code`` is safe to show)."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class AllProvidersFailed(Exception):
    def __init__(self, errors: list[ProviderError]):
        self.errors = errors
        super().__init__("; ".join(str(e) for e in errors) or "no AI provider configured")

    @property
    def error_kind(self) -> str:
        """Kind of the last error (``not_configured`` when no provider was available)."""
        return self.errors[-1].kind if self.errors else "not_configured"


class LLMProvider(Protocol):
    name: str
    model: str

    def is_configured(self) -> bool: ...

    async def complete(self, request: CompletionRequest) -> CompletionResult: ...


def _error_kind(status: int) -> str:
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "server_error"
    return "bad_request"


class _HTTPProvider:
    name = "base"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        timeout: float = 30.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.api_key = (api_key or "").strip()
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport

    def is_configured(self) -> bool:
        return bool(self.api_key and self.model)

    # Subclasses implement these three.
    def _endpoint(self) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:  # pragma: no cover - abstract
        raise NotImplementedError

    def _payload(self, request: CompletionRequest) -> dict[str, Any]:  # pragma: no cover - abstract
        raise NotImplementedError

    def _parse(self, data: dict[str, Any]) -> tuple[str, int, int]:  # pragma: no cover - abstract
        raise NotImplementedError

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        if not self.is_configured():
            raise ProviderError(self.name, "not_configured")
        payload = self._payload(request)
        # Defence in depth: this layer must never enable tool use.
        for forbidden in ("tools", "tool_choice", "functions", "function_call"):
            payload.pop(forbidden, None)
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
                response = await client.post(self._endpoint(), headers=self._headers(), json=payload)
        except httpx.TimeoutException:
            raise ProviderError(self.name, "timeout") from None
        except httpx.HTTPError:
            raise ProviderError(self.name, "network") from None
        if response.status_code >= 400:
            raise ProviderError(self.name, _error_kind(response.status_code), response.status_code)
        try:
            text, tokens_in, tokens_out = self._parse(response.json())
        except Exception:
            raise ProviderError(self.name, "bad_response") from None
        if not text.strip():
            raise ProviderError(self.name, "empty_response")
        return CompletionResult(
            text=text.strip(),
            provider=self.name,
            model=self.model,
            input_tokens=int(tokens_in or 0),
            output_tokens=int(tokens_out or 0),
            latency_ms=int((time.monotonic() - started) * 1000),
        )


PROVIDER_REGISTRY: dict[str, type[_HTTPProvider]] = {}


def register_provider(name: str):
    """Class decorator adding an adapter to the registry under ``name``."""

    def decorator(cls: type[_HTTPProvider]) -> type[_HTTPProvider]:
        cls.name = name
        PROVIDER_REGISTRY[name] = cls
        return cls

    return decorator


@register_provider("openai")
class OpenAIProvider(_HTTPProvider):
    name = "openai"

    def _endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def _payload(self, request: CompletionRequest) -> dict[str, Any]:
        messages = [{"role": "system", "content": request.system}]
        messages += [{"role": m.role, "content": m.content} for m in request.messages]
        return {
            "model": self.model,
            "messages": messages,
            "max_tokens": request.max_output_tokens,
            "temperature": request.temperature,
        }

    def _parse(self, data: dict[str, Any]) -> tuple[str, int, int]:
        content = data["choices"][0]["message"].get("content") or ""
        usage = data.get("usage") or {}
        return str(content), usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)


@register_provider("anthropic")
class AnthropicProvider(_HTTPProvider):
    name = "anthropic"
    api_version = "2023-06-01"

    def _endpoint(self) -> str:
        return f"{self.base_url}/messages"

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key, "anthropic-version": self.api_version, "content-type": "application/json"}

    def _payload(self, request: CompletionRequest) -> dict[str, Any]:
        return {
            "model": self.model,
            "system": request.system,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "max_tokens": request.max_output_tokens,
            "temperature": request.temperature,
        }

    def _parse(self, data: dict[str, Any]) -> tuple[str, int, int]:
        text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
        usage = data.get("usage") or {}
        return text, usage.get("input_tokens", 0), usage.get("output_tokens", 0)


@register_provider("cohere")
class CohereProvider(_HTTPProvider):
    name = "cohere"

    def _endpoint(self) -> str:
        return f"{self.base_url}/chat"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def _payload(self, request: CompletionRequest) -> dict[str, Any]:
        messages = [{"role": "system", "content": request.system}]
        messages += [{"role": m.role, "content": m.content} for m in request.messages]
        return {
            "model": self.model,
            "messages": messages,
            "max_tokens": request.max_output_tokens,
            "temperature": request.temperature,
        }

    def _parse(self, data: dict[str, Any]) -> tuple[str, int, int]:
        message = data.get("message") or {}
        text = "".join(part.get("text", "") for part in message.get("content", []) if part.get("type") == "text")
        usage = data.get("usage") or {}
        tokens = usage.get("tokens") or usage.get("billed_units") or {}
        return text, tokens.get("input_tokens", 0), tokens.get("output_tokens", 0)


@dataclass
class ProviderRouter:
    providers: list[LLMProvider] = field(default_factory=list)
    fallback_enabled: bool = True
    max_retries: int = 0
    retry_backoff_seconds: float = 0.0
    max_input_chars: Optional[int] = None
    max_output_tokens: Optional[int] = None
    max_concurrency: Optional[int] = None
    queue_timeout_seconds: float = 10.0
    _semaphore: Optional[asyncio.Semaphore] = field(default=None, init=False, repr=False)

    def configured(self) -> list[LLMProvider]:
        return [p for p in self.providers if p.is_configured()]

    @property
    def available(self) -> bool:
        return bool(self.configured())

    def plan(self, provider: Optional[str] = None) -> list[LLMProvider]:
        """Providers this request may use, primary first. Only the primary unless fallback is on."""
        configured = self.configured()
        wanted = (provider or "").strip().lower()
        primary = next((p for p in configured if p.name == wanted), None) if wanted else None
        if wanted and primary is None:
            logger.warning("ai.requested_provider_unavailable provider=%s", wanted)
        if primary is None:
            primary = configured[0] if configured else None
        if primary is None:
            return []
        if not self.fallback_enabled:
            return [primary]
        return [primary] + [p for p in configured if p is not primary]

    def _limit(self, request: CompletionRequest) -> CompletionRequest:
        size = len(request.system or "") + sum(len(m.content or "") for m in request.messages)
        if self.max_input_chars and size > self.max_input_chars:
            raise AIRequestRejected("AI_INPUT_TOO_LARGE", "The request is too large for the AI assistant.")
        if self.max_output_tokens and request.max_output_tokens > self.max_output_tokens:
            request = replace(request, max_output_tokens=int(self.max_output_tokens))
        return request

    @asynccontextmanager
    async def _slot(self):
        if not self.max_concurrency:
            yield
            return
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(int(self.max_concurrency))
        try:
            await asyncio.wait_for(self._semaphore.acquire(), timeout=self.queue_timeout_seconds)
        except asyncio.TimeoutError:
            raise AIRequestRejected("AI_BUSY", "The AI service is busy. Please try again shortly.") from None
        try:
            yield
        finally:
            self._semaphore.release()

    async def complete(self, request: CompletionRequest, *, provider: Optional[str] = None) -> CompletionResult:
        request = self._limit(request)
        plan = self.plan(provider)
        errors: list[ProviderError] = []
        total_attempts = 0
        for index, adapter in enumerate(plan):
            attempt = 0
            while True:
                attempt += 1
                total_attempts += 1
                try:
                    async with self._slot():
                        result = await adapter.complete(request)
                    return replace(result, attempts=total_attempts, fallback_from=plan[0].name if index else None)
                except AIRequestRejected:
                    raise
                except ProviderError as exc:
                    error = exc
                except Exception as exc:  # never let an adapter bug leak details or stop failover
                    error = ProviderError(adapter.name, f"unexpected:{type(exc).__name__}")
                logger.warning(
                    "ai.provider_error provider=%s kind=%s status=%s attempt=%d",
                    error.provider, error.kind, error.status_code, attempt,
                )
                if error.retryable and attempt <= self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                break
            errors.append(error)
            if not error.retryable:
                break  # permanent failure: falling over would only hide a configuration problem
        raise AllProvidersFailed(errors)


# Back-compat alias for older imports.
_PROVIDER_CLASSES = PROVIDER_REGISTRY


def _secret(value: Any) -> str:
    """Plain key from a ``SecretStr`` or ``str`` setting (never logged)."""
    if value is None:
        return ""
    getter = getattr(value, "get_secret_value", None)
    return str(getter() if callable(getter) else value).strip()


def build_router_from_settings(settings: Any = None, transport: Optional[httpx.AsyncBaseTransport] = None) -> ProviderRouter:
    if settings is None:
        from app.core.config import settings as app_settings

        settings = app_settings
    order = [p.strip().lower() for p in str(getattr(settings, "ai_provider_order", "") or "").split(",") if p.strip()]
    providers: list[LLMProvider] = []
    for name in order:
        cls = PROVIDER_REGISTRY.get(name)
        if cls is None or any(p.name == name for p in providers):
            continue
        providers.append(
            cls(
                api_key=_secret(getattr(settings, f"{name}_api_key", "")),
                model=str(getattr(settings, f"{name}_model", "") or ""),
                base_url=str(getattr(settings, f"{name}_base_url", "") or ""),
                timeout=float(getattr(settings, "ai_provider_timeout_seconds", 30.0) or 30.0),
                transport=transport,
            )
        )
    return ProviderRouter(
        providers,
        fallback_enabled=bool(getattr(settings, "ai_fallback_enabled", True)),
        max_retries=min(max(int(getattr(settings, "ai_provider_max_retries", 0) or 0), 0), 3),
        retry_backoff_seconds=float(getattr(settings, "ai_retry_backoff_seconds", 0.5) or 0.0),
        max_input_chars=int(getattr(settings, "ai_max_input_chars", 0) or 0) or None,
        max_output_tokens=int(getattr(settings, "ai_max_output_tokens", 0) or 0) or None,
        max_concurrency=int(getattr(settings, "ai_max_concurrent_requests", 0) or 0) or None,
    )


_shared_router: Optional[ProviderRouter] = None


def get_provider_router() -> ProviderRouter:
    """Process-wide router (FastAPI dependency; override it in tests)."""
    global _shared_router
    if _shared_router is None:
        _shared_router = build_router_from_settings()
    return _shared_router
