"""Adapter routing and required-adapter safety rules for the live runner.

Every current strategy runs through the universal native protocol (its own DB
source, or an exact-source pinned runtime) and is selected by execution_policy,
so no legacy source-pinned adapter is registered any more. Unknown sources are
never matched here: they use native execution when separately approved, otherwise
the full-history path.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any


@dataclass(frozen=True)
class AdapterSelection:
    strategy_class: type | None
    adapter_id: str | None
    reason: str
    monitor_only: bool
    source_sha256: str


def source_sha256(source: str) -> str:
    return sha256(source.encode("utf-8")).hexdigest() if source else ""


def select_registered_adapter(*, settings: Any, source_code: str, mode: str,
                              instrument: str, timeframe_seconds: int,
                              required_history_bars: int) -> AdapterSelection:
    source_hash = source_sha256(source_code)
    if not bool(getattr(settings, "live_incremental_adapter_enabled", False)):
        return AdapterSelection(None, None, "disabled", False, source_hash)
    # Exact-source pinned native runtimes use the universal native protocol path.
    # Native selection is decided by execution_policy (DB-bound approval report).
    from .pinned_native_runtimes import pinned_runtime_for_source
    pinned_native = pinned_runtime_for_source(source_code)
    reason = (f"{pinned_native.runtime_id}_protocol_registry_adapter_not_required"
              if pinned_native is not None else "no_registered_adapter")
    return AdapterSelection(None, None, reason, False, source_hash)


def configured_max_advances(settings: Any) -> int:
    return max(1, min(288, int(getattr(settings, "live_incremental_max_advances", 48))))

def adapter_required_for_instrument(settings: Any, *, mode: str, instrument: str) -> bool:
    """Fail-closed opt-in for selected broker instruments, not a global kill switch."""
    # This guard is deliberately independent of adapter-enabled/approved flags:
    # turning the adapter off must NOT silently enable old full-history orders.
    if str(mode).upper() not in {'DEMO', 'LIVE'}:
        return False
    wanted = {x.strip().upper() for x in str(getattr(
        settings, "live_incremental_require_adapter_instruments", "") or "").split(",") if x.strip()}
    current = str(instrument).upper().strip()
    # TradeLocker may append .X to NAS100/USTECH and XAUUSD instruments.
    # An explicit base-symbol opt-in must still fail closed for the same
    # broker-suffixed instrument; this never grants adapter compatibility.
    if current in wanted:
        return True
    if current.endswith(".X") and current[:-2] in wanted:
        return True
    if current + ".X" in wanted:
        return True
    return False


def adapter_required_hold(settings: Any, *, mode: str, instrument: str, execute: bool,
                          incremental_selected: bool) -> bool:
    """Whether a required-adapter instrument must HOLD instead of running FULL_HISTORY.

    LIVE stays fail-closed. DEMO falls back to the original full-history
    generate() path unless the operator enabled the explicit strict mode
    LIVE_INCREMENTAL_NO_LIVE_FULL_HISTORY. Instruments not listed are never held.
    """
    if not execute or incremental_selected:
        return False
    if not adapter_required_for_instrument(settings, mode=mode, instrument=instrument):
        return False
    return (str(mode).upper() == "LIVE"
            or bool(getattr(settings, "live_incremental_no_live_full_history", False)))
