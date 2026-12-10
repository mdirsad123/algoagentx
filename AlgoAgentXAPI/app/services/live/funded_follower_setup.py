"""Copy Trading setup from Settings: build FUNDED follower deployments from a FUNDED source.

A follower is an ordinary FUNDED deployment created through the normal create-deployment workflow
(_create_deployment_impl: ownership, broker mapping, profile rules, account assignment, funded guard).
It copies only the strategy routing (strategy, instrument, timeframe, mode, trade-management
settings) from the source. Everything that decides risk comes from the follower itself: its own
broker account, funded profile/phase (frozen version), FIXED risk %, safety buffer and max risk.
The source's risk amount/percent is never copied. Followers are execution-only (Auto Runner off),
created stopped with Auto Trade off; nothing is activated automatically.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

# Strategy routing / trade-management fields copied from the source deployment.
SOURCE_ROUTING_FIELDS = (
    "strategy_id", "instrument", "broker_symbol", "instrument_key", "exchange", "segment", "timeframe", "mode",
    "rr_ratio", "partial_exit_enabled", "partial_exit_at_r", "partial_exit_percent", "price_risk_pct",
    "max_trades_per_day", "max_open_positions", "allow_short", "product_type", "order_variety", "square_off_time",
)
MAX_FIXED_RISK = Decimal("0.10")


def source_values(row) -> dict[str, Any]:
    """Plain values of the source row (read once; safe after later commits expire the ORM row)."""
    values = {name: getattr(row, name, None) for name in SOURCE_ROUTING_FIELDS}
    if values.get("strategy_id") is not None:
        values["strategy_id"] = str(values["strategy_id"])
    values.update(id=str(row.id), name=row.name, user_id=str(row.user_id),
                  broker_account_id=str(row.broker_account_id) if row.broker_account_id else None,
                  account_policy_type=str(getattr(row, "account_policy_type", "") or "STANDARD").upper())
    return values


def spec_reasons(spec: dict, source: dict) -> list[str]:
    """Static checks on one follower spec (no I/O)."""
    reasons = []
    if source.get("account_policy_type") != "FUNDED":
        reasons.append("Funded copy trading requires a FUNDED source deployment")
    if str(spec.get("broker_account_id")) == str(source.get("broker_account_id")):
        reasons.append("Follower must use its own broker account, not the source account")
    fixed = spec.get("funded_fixed_risk_pct")
    if fixed is None or Decimal(str(fixed)) <= 0 or Decimal(str(fixed)) > MAX_FIXED_RISK:
        reasons.append("Follower fixed risk % must be greater than 0 and at most 10%")
    buffer = spec.get("funded_safety_buffer_pct")
    if buffer is not None and not (Decimal("0") <= Decimal(str(buffer)) < Decimal("1")):
        reasons.append("Safety buffer must be between 0% and 99%")
    cap = spec.get("funded_configured_max_risk_pct")
    if cap is not None and (Decimal(str(cap)) <= 0 or Decimal(str(cap)) > MAX_FIXED_RISK):
        reasons.append("Maximum risk % must be greater than 0 and at most 10%")
    return reasons


def broker_reasons(broker, source: dict) -> list[str]:
    """Provider/environment support for the follower broker account (fail closed)."""
    from ..brokers.factory import get_broker_code
    from .funded_copy_service import SUPPORTED_FOLLOWER_MODES, SUPPORTED_FOLLOWER_PROVIDERS
    if broker is None or str(broker.user_id) != str(source.get("user_id")):
        return ["Broker account not found"]
    reasons = []
    if str(broker.status or "").upper() != "CONNECTED":
        reasons.append("Broker account is not CONNECTED")
    mode = str(broker.mode or "").upper()
    if mode != str(source.get("mode") or "").upper():
        reasons.append("Broker account DEMO/LIVE environment differs from the source")
    if mode not in SUPPORTED_FOLLOWER_MODES:
        reasons.append(f"Funded followers are supported in {', '.join(sorted(SUPPORTED_FOLLOWER_MODES))} only")
    provider = get_broker_code(broker)
    if provider not in SUPPORTED_FOLLOWER_PROVIDERS:
        reasons.append(f"Funded follower execution is not supported for {provider}")
    return reasons


def duplicate_account_reasons(specs: list[dict], mapped_accounts: dict[str, str]) -> list[list[str]]:
    """Per spec: the account is already a mapped follower, or repeated in this request."""
    seen: set[str] = set()
    out = []
    for spec in specs:
        account = str(spec.get("broker_account_id"))
        reasons = []
        if account in mapped_accounts:
            reasons.append("This broker account is already a follower of this deployment")
        if account in seen:
            reasons.append("This broker account is selected for more than one follower")
        seen.add(account)
        out.append(reasons)
    return out


def follower_payload(source: dict, spec: dict, broker_label: str | None) -> dict[str, Any]:
    """StrategyDeploymentCreate values for a follower: source routing + the follower's own risk."""
    payload = {name: source.get(name) for name in SOURCE_ROUTING_FIELDS}
    fixed = Decimal(str(spec["funded_fixed_risk_pct"]))
    name = f"{source.get('name') or 'Deployment'} → {broker_label or 'follower'}"
    payload.update(
        name=name[:255],
        broker_account_id=str(spec["broker_account_id"]),
        account_policy_type="FUNDED",
        funded_profile_id=str(spec["funded_profile_id"]),
        funded_phase_number=spec.get("funded_phase_number"),
        funded_attach_mode=str(spec.get("funded_attach_mode") or "NEW_OR_RESET_ACCOUNT").upper(),
        funded_initialization_json=None,          # TradeLocker in-progress state is derived server-side
        funded_risk_mode="FIXED",                 # the follower's own fixed risk, never the source amount
        funded_fixed_risk_pct=fixed,
        funded_safety_buffer_pct=Decimal(str(spec.get("funded_safety_buffer_pct") if spec.get("funded_safety_buffer_pct") is not None else "0.05")),
        funded_configured_max_risk_pct=None if spec.get("funded_configured_max_risk_pct") is None else Decimal(str(spec["funded_configured_max_risk_pct"])),
        risk_per_trade=fixed,
        quantity_mode="RISK_BASED", fixed_quantity=None, max_quantity=None, max_order_value=None,
        max_daily_loss=None, mt5_demo_max_lot=None,
        auto_trade_enabled=False, auto_runner_enabled=False,   # execution-only; nothing auto-activated
        copy_trading_enabled=False, copy_broker_account_ids=[],
    )
    return {k: v for k, v in payload.items() if v is not None or k in (
        "funded_initialization_json", "funded_configured_max_risk_pct", "fixed_quantity", "max_quantity",
        "max_order_value", "max_daily_loss", "mt5_demo_max_lot", "max_trades_per_day", "funded_phase_number")}
