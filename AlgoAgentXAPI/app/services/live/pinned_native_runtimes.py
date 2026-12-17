"""Exact-source native runtimes for DB strategies whose own lifecycle is a stub.

A DB strategy normally opts into the universal native protocol by implementing
initialize/on_closed_bar/snapshot/restore itself.  Some accepted research
sources must stay byte-identical (their ``generate()`` is the reference and
FULL_HISTORY fallback) yet raise in those methods.  For such sources a
project-owned runtime, pinned to sha256(source.strip()), supplies the lifecycle
around the unchanged class.  Matching a source here only makes the class
*eligible*; native execution still needs the DB-bound parity approval report
(``retained_strategy_state.is_opted_in``).
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Callable


@dataclass(frozen=True)
class PinnedNativeRuntime:
    runtime_id: str
    source_sha256: str
    report_schema: str
    entrypoint: str
    build: Callable[[type, str], type]


# The registry is declarative: a runtime module is imported only when its exact
# pinned source is actually built.  Looking up any other source (for example the
# standalone NAS100 V4.24 file) never imports a strategy-specific runtime.
NAS100_V424_SOURCE_SHA256 = "e90e05b0722d834ba8708af6fdcbea58b806a319f77a37b971d8c2a376e0d5b1"
GBPUSD_V111_SOURCE_SHA256 = "1244e4714ad6971fda98d00e81125d811691afe44deb74fd408524279200d37e"


def _build_nas100_v424(base: type, source: str) -> type:
    from strategies.nas100_v424_native_runtime import build_native_class
    return build_native_class(base, source)


def _build_gbpusd_v111(base: type, source: str) -> type:
    from strategies.gbpusd_v111_native_runtime import build_native_class
    return build_native_class(base, source)


# Report schemas / gates live in the universal approval-policy registry.
from .execution_policy import (  # noqa: E402  (re-exported for existing callers)
    GBPUSD_V111_REPORT_SCHEMA, NAS100_V424_REPORT_SCHEMA, NAS100_V424_REQUIRED_GATES, NATIVE_APPROVAL_POLICIES,
    V96_REPORT_SCHEMA, native_mode_rejection,
)

EXTENDED_REPORT_SCHEMAS = frozenset(NATIVE_APPROVAL_POLICIES)

_RUNTIMES = (
    PinnedNativeRuntime(runtime_id="nas100_v424_native_v1", source_sha256=NAS100_V424_SOURCE_SHA256,
                        report_schema=NAS100_V424_REPORT_SCHEMA, entrypoint="NAS100V424CombinedFilterResearch",
                        build=_build_nas100_v424),
    PinnedNativeRuntime(runtime_id="gbpusd_v111_native_v1", source_sha256=GBPUSD_V111_SOURCE_SHA256,
                        report_schema=GBPUSD_V111_REPORT_SCHEMA, entrypoint="Strategy",
                        build=_build_gbpusd_v111),
)


def native_mode_permitted(strategy_class: type, params: dict, mode: str) -> bool:
    """Mode scope of an approval (NAS100 V4.24 reports approve DEMO/PAPER only).

    Families whose policy is not mode-scoped keep their existing behavior.
    """
    return native_mode_rejection(strategy_class, params, mode) is None


def source_sha256(source: str) -> str:
    return sha256(str(source or "").strip().encode("utf-8")).hexdigest()


def pinned_runtime_for_source(source: str) -> PinnedNativeRuntime | None:
    if not source or not str(source).strip():
        return None
    digest = source_sha256(source)
    for runtime in _RUNTIMES:
        if runtime.source_sha256 == digest:
            return runtime
    return None


def static_contract(source: str) -> dict[str, Any] | None:
    """Protocol inspection result for a pinned source (None if not pinned)."""
    runtime = pinned_runtime_for_source(source)
    if runtime is None:
        return None
    return {"compatible": True, "sha256": runtime.source_sha256, "entrypoint": runtime.entrypoint,
            "interface_version": 1, "errors": [], "native_runtime": runtime.runtime_id,
            "native_report_schema": runtime.report_schema}
