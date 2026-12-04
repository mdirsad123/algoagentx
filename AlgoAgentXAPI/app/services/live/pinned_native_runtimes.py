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


def _nas100_v424() -> PinnedNativeRuntime:
    from strategies import nas100_v424_native_runtime as runtime
    return PinnedNativeRuntime(
        runtime_id="nas100_v424_native_v1",
        source_sha256=runtime.SOURCE_SHA256,
        report_schema=runtime.REPORT_SCHEMA,
        entrypoint="NAS100V424CombinedFilterResearch",
        build=runtime.build_native_class,
    )


_FACTORIES = (_nas100_v424,)

# Report schemas / gates live in the universal approval-policy registry.
from .execution_policy import (  # noqa: E402  (re-exported for existing callers)
    NAS100_V424_REPORT_SCHEMA, NAS100_V424_REQUIRED_GATES, NATIVE_APPROVAL_POLICIES,
    V96_REPORT_SCHEMA, native_mode_rejection,
)

EXTENDED_REPORT_SCHEMAS = frozenset(NATIVE_APPROVAL_POLICIES)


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
    for factory in _FACTORIES:
        runtime = factory()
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
