"""Universal, registry-driven deployment execution-mode selection.

One decision per runner invocation, the same for every strategy and deployment:

  RETAINED_INCREMENTAL  the strategy class exposes the native lifecycle, its
                        DB strategy carries an approval bound to the exact
                        current source SHA, and the approval policy registered
                        for its report schema accepts the report (and mode).
                        Approval lives on the *strategy*, so any new deployment
                        of an approved source selects native automatically and
                        primes its own state (cold prime or DB checkpoint).
  FULL_HISTORY          anything else, where the original generate() path is
                        permitted (DEMO/PAPER, or LIVE instruments that do not
                        require an adapter).
  HOLD                  only the explicit LIVE safety restrictions: a
                        required-adapter instrument in LIVE, or the operator's
                        strict LIVE_INCREMENTAL_NO_LIVE_FULL_HISTORY mode.

Nothing here approves a source, edits approval records, or relaxes LIVE rules.
Strategy families are DATA in ``NATIVE_APPROVAL_POLICIES``; adding GBPUSD or a
future version means registering its report schema, not adding a branch.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any

RETAINED_INCREMENTAL = "RETAINED_INCREMENTAL"
FULL_HISTORY = "FULL_HISTORY"
HOLD = "HOLD"


@dataclass(frozen=True)
class NativeApprovalPolicy:
    """What a DB-bound extended-parity report must prove for one runtime family."""

    schema: str
    required_gates: tuple[str, ...]
    # How a strategy class is recognised as this family: its declared
    # NATIVE_REPORT_SCHEMA, or (for runtimes that predate that attribute) a
    # VERSION prefix.
    version_prefix: str | None = None
    min_windows: int = 4
    min_tested_bars: int = 96
    # True: a report without mismatch_count fails. False: missing counts as 0
    # (V9.6 reports, preserved exactly).
    mismatch_count_required: bool = True
    # True: report.approved_modes must list the deployment mode.
    mode_scoped: bool = False


V96_REPORT_SCHEMA = "V96_EXTENDED_INCREMENTAL_PARITY_V1"
NAS100_V424_REPORT_SCHEMA = "NAS100_V424_EXTENDED_INCREMENTAL_PARITY_V1"

NAS100_V424_REQUIRED_GATES = (
    "source_sha_present", "original_generate_unchanged", "pinned_native_runtime_selected",
    "dynamic_native_loader_passed", "warmup_80000_passed", "parent_v422_parity_passed",
    "chronological_extended_windows_passed", "signal_parity_zero_mismatches",
    "trade_ledger_parity_passed", "as_of_prefix_no_lookahead_passed",
    "snapshot_restore_passed", "duplicate_idempotency_passed", "gap_handling_passed",
    "per_candle_performance_passed",
)

# NAS100 V4.24 as one self-contained strategy file (own lifecycle, no pinned
# runtime). Same gates; only the "pinned runtime was selected" check is replaced by
# its counterpart: loaded through the generic native lifecycle from its own source.
NAS100_V424_STANDALONE_REPORT_SCHEMA = "NAS100_V424_STANDALONE_EXTENDED_INCREMENTAL_PARITY_V1"
NAS100_V424_STANDALONE_REQUIRED_GATES = tuple(
    "standalone_native_lifecycle_selected" if gate == "pinned_native_runtime_selected" else gate
    for gate in NAS100_V424_REQUIRED_GATES
)

GBPUSD_V111_REPORT_SCHEMA = "GBPUSD_V111_EXTENDED_INCREMENTAL_PARITY_V1"

GBPUSD_V111_REQUIRED_GATES = (
    "source_sha_present", "original_generate_unchanged", "pinned_native_runtime_selected",
    "dynamic_native_loader_passed", "warmup_160000_passed",
    "chronological_extended_windows_passed", "signal_parity_zero_mismatches",
    "trade_ledger_parity_passed", "as_of_prefix_no_lookahead_passed",
    "snapshot_restore_passed", "duplicate_idempotency_passed", "gap_handling_passed",
    "per_candle_performance_passed",
)

V96_REQUIRED_GATES = (
    "source_sha_present", "static_native_protocol_compatible",
    "dynamic_native_loader_passed", "warmup_80000_passed",
    "chronological_extended_windows_passed", "signal_parity_zero_mismatches",
    "snapshot_restore_passed", "duplicate_idempotency_passed",
    "gap_fail_closed_passed", "parent_engine_is_fully_retained",
    "bos_policy_satisfied",
)

NATIVE_APPROVAL_POLICIES: dict[str, NativeApprovalPolicy] = {
    V96_REPORT_SCHEMA: NativeApprovalPolicy(
        schema=V96_REPORT_SCHEMA, required_gates=V96_REQUIRED_GATES,
        version_prefix="XAUUSD_M5_V9_6", mismatch_count_required=False,
    ),
    NAS100_V424_REPORT_SCHEMA: NativeApprovalPolicy(
        schema=NAS100_V424_REPORT_SCHEMA, required_gates=NAS100_V424_REQUIRED_GATES,
        mode_scoped=True,
    ),
    NAS100_V424_STANDALONE_REPORT_SCHEMA: NativeApprovalPolicy(
        schema=NAS100_V424_STANDALONE_REPORT_SCHEMA, required_gates=NAS100_V424_STANDALONE_REQUIRED_GATES,
        mode_scoped=True,
    ),
    GBPUSD_V111_REPORT_SCHEMA: NativeApprovalPolicy(
        schema=GBPUSD_V111_REPORT_SCHEMA, required_gates=GBPUSD_V111_REQUIRED_GATES,
        mode_scoped=True,
    ),
}


def register_native_approval_policy(policy: NativeApprovalPolicy) -> None:
    """Register a runtime family (e.g. a future GBPUSD native runtime)."""
    NATIVE_APPROVAL_POLICIES[policy.schema] = policy


class _UnregisteredSchema:
    """Sentinel: the class declares a report schema nobody registered (fail closed)."""


UNREGISTERED = _UnregisteredSchema()


def approval_policy_for_class(strategy_class: type) -> NativeApprovalPolicy | _UnregisteredSchema | None:
    declared = getattr(strategy_class, "NATIVE_REPORT_SCHEMA", None)
    if declared:
        return NATIVE_APPROVAL_POLICIES.get(str(declared), UNREGISTERED)
    version = str(getattr(strategy_class, "VERSION", "") or "").upper()
    for policy in NATIVE_APPROVAL_POLICIES.values():
        if policy.version_prefix and version.startswith(policy.version_prefix):
            return policy
    return None


def source_sha256(source: Any) -> str:
    return sha256(str(source).strip().encode("utf8")).hexdigest() if source else ""


def report_rejection(policy: NativeApprovalPolicy, report: Any, actual_sha: str) -> str | None:
    """None if the report satisfies the policy, else the first failing reason."""
    if not actual_sha:
        return "source_missing"
    if not isinstance(report, dict):
        return "approval_report_missing"
    if report.get("schema") != policy.schema:
        return "approval_report_schema_mismatch"
    if report.get("approval_eligible") is not True or report.get("passed") is not True:
        return "approval_report_not_passed"
    if report.get("approval_status") != "APPROVED" or not report.get("approved_at"):
        return "approval_report_not_committed"
    if str(report.get("source_sha256") or "").lower() != actual_sha:
        return "approval_report_source_sha_mismatch"
    market_data = report.get("market_data_source")
    if not isinstance(market_data, dict) or len(str(market_data.get("data_sha256") or "")) != 64:
        return "approval_report_market_data_unbound"
    gates = report.get("gates")
    if not isinstance(gates, dict) or any(gates.get(key) is not True for key in policy.required_gates):
        return "approval_report_gate_failed"
    try:
        windows = int(report.get("windows") or 0)
        tested = int(report.get("tested_bars") or 0)
        mismatches = int(report.get("mismatch_count", -1) if policy.mismatch_count_required
                         else (report.get("mismatch_count") or 0))
    except (TypeError, ValueError, OverflowError):
        return "approval_report_counts_invalid"
    if windows < policy.min_windows or tested < policy.min_tested_bars or mismatches != 0:
        return "approval_report_insufficient_evidence"
    return None


def native_rejection(strategy_class: type, params: dict, *, global_enabled: bool) -> str | None:
    """None when native retained execution is approved, else the exact reason."""
    params = params if isinstance(params, dict) else {}
    source = params.get("source_code")
    actual = source_sha256(source)
    if source:
        # Approval is bound to the *current* source; an edited/republished
        # source never inherits the previous version's approval.
        approved = str(params.get("live_incremental_approved_source_sha256") or "").lower()
        if not approved:
            return "source_not_approved"
        if approved != actual:
            return "source_sha_differs_from_approved"
    policy = approval_policy_for_class(strategy_class)
    if policy is UNREGISTERED:
        return "native_report_schema_not_registered"
    if policy is not None:
        reason = report_rejection(policy, params.get("live_incremental_extended_parity_report"), actual)
        if reason:
            return reason
    if not global_enabled:
        return "live_incremental_globally_disabled"
    if params.get("live_incremental_enabled") is not True:
        return "strategy_incremental_disabled"
    if params.get("live_incremental_parity_verified") is not True:
        return "parity_not_verified"
    # Admin Verify Code checks only recent right-edge candles; the extended
    # multi-session parity flag is an independent approval gate.
    if params.get("live_incremental_extended_parity_verified") is not True:
        return "extended_parity_not_verified"
    if (getattr(strategy_class, "LIVE_INCREMENTAL_VERSION", None) != 1
            or not callable(getattr(strategy_class, "start_live_incremental", None))
            or not callable(getattr(strategy_class, "on_closed_candle", None))):
        return "native_lifecycle_unsupported"
    return None


def native_mode_rejection(strategy_class: type, params: dict, mode: str) -> str | None:
    """Mode scope of an approval (mode-scoped families list approved_modes)."""
    policy = approval_policy_for_class(strategy_class)
    if not isinstance(policy, NativeApprovalPolicy) or not policy.mode_scoped:
        return None
    report = params.get("live_incremental_extended_parity_report") if isinstance(params, dict) else None
    modes = report.get("approved_modes") if isinstance(report, dict) else None
    if isinstance(modes, list) and str(mode).upper() in {str(m).upper() for m in modes}:
        return None
    return "native_mode_not_approved"


@dataclass(frozen=True)
class ExecutionDecision:
    mode: str                 # RETAINED_INCREMENTAL | FULL_HISTORY | HOLD
    reason: str
    native_selected: bool
    adapter_selected: bool
    hold_code: str | None = None

    @property
    def incremental(self) -> bool:
        return self.mode == RETAINED_INCREMENTAL


def select_execution_mode(*, settings: Any, strategy_class: type, params: dict, mode: str,
                          instrument: str, execute: bool, adapter_selected: bool = False,
                          adapter_reason: str = "disabled", refresh_broker_candles: bool = False,
                          ) -> ExecutionDecision:
    """The single execution-mode decision for one deployment run."""
    from .incremental_adapter_registry import adapter_required_hold

    mode_u = str(mode).upper()
    reason = native_rejection(strategy_class, params,
                              global_enabled=bool(getattr(settings, "live_incremental_enabled", False)))
    if reason is None:
        reason = native_mode_rejection(strategy_class, params, mode_u)
    native = reason is None
    incremental = native or adapter_selected
    runnable = mode_u in {"DEMO", "LIVE", "PAPER"} and execute and not refresh_broker_candles
    if incremental and runnable:
        return ExecutionDecision(RETAINED_INCREMENTAL,
                                 "native_approved" if native else f"adapter:{adapter_reason}",
                                 native, adapter_selected)
    if not incremental and adapter_reason not in ("disabled", "") and reason in (None, "source_not_approved"):
        reason = adapter_reason
    reason = reason or "manual_or_non_execution_run"
    if adapter_required_hold(settings, mode=mode_u, instrument=str(instrument), execute=execute,
                             incremental_selected=incremental):
        return ExecutionDecision(HOLD, reason, native, adapter_selected, "INCREMENTAL_ADAPTER_REQUIRED")
    if (execute and mode_u in {"DEMO", "LIVE"} and not refresh_broker_candles
            and bool(getattr(settings, "live_incremental_no_live_full_history", False))):
        return ExecutionDecision(HOLD, reason, native, adapter_selected, "NATIVE_INCREMENTAL_REQUIRED")
    return ExecutionDecision(FULL_HISTORY, reason, native, adapter_selected)


def strategy_error_retry_seconds(error_count: int, timeframe_seconds: int, base_seconds: int = 1) -> int:
    """Retry delay after a runner exception.

    Transient failures keep the fast retry for the first attempts; a repeating
    (deterministic) failure backs off exponentially up to one candle interval,
    so a broken strategy cannot monopolise its runner shard every second.
    """
    count = max(1, int(error_count or 1))
    cap = max(int(base_seconds), int(timeframe_seconds or 300))
    if count <= 3:
        return int(base_seconds)
    return int(min(cap, 5 * 2 ** (count - 4)))
