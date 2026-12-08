"""Shared AI building blocks (provider router) and AI features built on them."""
from .providers import (
    AllProvidersFailed,
    ChatMessage,
    CompletionRequest,
    CompletionResult,
    ProviderError,
    ProviderRouter,
    build_router_from_settings,
    get_provider_router,
)

__all__ = [
    "AllProvidersFailed",
    "ChatMessage",
    "CompletionRequest",
    "CompletionResult",
    "ProviderError",
    "ProviderRouter",
    "build_router_from_settings",
    "get_provider_router",
]
