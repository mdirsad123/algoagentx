"""Runtime ``costs`` section: normalisation, validation and instrument-default resolution.

The arithmetic lives in :mod:`app.services.trading.cost_model`; this module only
turns user/preset/instrument settings into one resolved, persisted cost setting.

Backward compatibility: a runtime config without a ``costs`` section (old
requests, presets and stored results) means "no costs" and the engine keeps
its original zero-cost code path.
"""
from __future__ import annotations

from typing import Any, Mapping

from .cost_model import EXIT_MARKET, EXIT_STOP, EXIT_TARGET, CostConfig, CostModelError, LotSpec

COST_MODEL_VERSION = "FOREX_CFD_BID_V1"
SLIPPAGE_ON_VALUES = {"ENTRY_AND_STOP", "NONE"}
PRICE_BASES = {"BID", "MID", "ASK", "UNKNOWN"}

PREVIEW_FINGERPRINT_KEY = "preview_fingerprint"
PREVIEW_STALE_CODE = "PREVIEW_STALE"

# runtime field -> instrument default column
INSTRUMENT_DEFAULTS = {
    "spread_price": "default_spread_price",
    "commission_per_lot_round_turn": "commission_per_lot_round_turn",
    "slippage_price": "default_slippage_price",
}

TRADE_COST_FIELDS = (
    "gross_pnl", "spread_cost", "commission_cost", "slippage_cost", "total_cost",
    "intended_entry_price", "fill_entry_price", "intended_exit_price", "fill_exit_price",
)

_STOP_REASONS = {"SL", "STOP_LOSS_HIT"}
_TARGET_REASONS = {"TAKE_PROFIT_HIT"}
_MARKET_REASONS = {"OPPOSITE_SIGNAL", "END_OF_BACKTEST"}


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _optional_number(value: Any) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return value  # kept as-is so validation can report it


def normalize_costs_section(raw: Any) -> dict[str, Any]:
    section = raw if isinstance(raw, Mapping) else {}
    normalized = {
        "enabled": _bool(section.get("enabled"), False),
        "spread_price": _optional_number(section.get("spread_price")),
        "commission_per_lot_round_turn": _optional_number(section.get("commission_per_lot_round_turn")),
        "slippage_price": _optional_number(section.get("slippage_price")),
        "slippage_on": str(section.get("slippage_on") or "ENTRY_AND_STOP").strip().upper(),
    }
    # Opaque token returned by Preview; Run/worker compare it with a fresh backend resolution.
    # It never feeds the cost model, so a forged value can only cause a PREVIEW_STALE rejection.
    fingerprint = section.get(PREVIEW_FINGERPRINT_KEY)
    if isinstance(fingerprint, str) and fingerprint.strip():
        normalized[PREVIEW_FINGERPRINT_KEY] = fingerprint.strip()
    return normalized


def validate_costs_section(costs: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for key in INSTRUMENT_DEFAULTS:
        value = costs.get(key)
        if value is None:
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value or value in (float("inf"), float("-inf")):
            errors.append(f"costs.{key} must be a number")
        elif value < 0:
            errors.append(f"costs.{key} must not be negative")
    if costs.get("slippage_on") not in SLIPPAGE_ON_VALUES:
        errors.append(f"costs.slippage_on must be one of {sorted(SLIPPAGE_ON_VALUES)}")
    return errors


def normalize_price_basis(value: Any) -> str:
    text = str(value or "").strip().upper()
    return text if text in PRICE_BASES else "UNKNOWN"


def resolve_cost_settings(costs_section: Any, instrument: Any, *, price_basis: Any) -> dict[str, Any]:
    """Fill omitted values from instrument defaults and attach the dataset price basis.

    Returns the exact settings to execute and persist. A value missing both from
    the request and from the instrument resolves to 0 with a warning.
    """
    costs = normalize_costs_section(costs_section)
    if not costs["enabled"]:
        return {"enabled": False, "model_version": COST_MODEL_VERSION}
    sources: dict[str, str] = {}
    warnings: list[str] = []
    for key, column in INSTRUMENT_DEFAULTS.items():
        if costs.get(key) is not None:
            sources[key] = "USER"
            continue
        default = getattr(instrument, column, None) if not isinstance(instrument, Mapping) else instrument.get(column)
        if default is not None:
            costs[key] = float(default)
            sources[key] = "INSTRUMENT_DEFAULT"
        else:
            costs[key] = 0.0
            sources[key] = "NOT_CONFIGURED"
            warnings.append(f"Trading costs: {key} is not configured for this instrument; 0 was used.")
    return {
        **costs,
        "model_version": COST_MODEL_VERSION,
        "price_basis": normalize_price_basis(price_basis),
        "sources": sources,
        "warnings": warnings,
    }


def costs_enabled(costs: Any) -> bool:
    return isinstance(costs, Mapping) and _bool(costs.get("enabled"), False)


def build_cost_config(costs: Mapping[str, Any]) -> CostConfig:
    """Resolved settings -> validated CostConfig (raises CostModelError)."""
    errors = validate_costs_section(normalize_costs_section(costs))
    if errors:
        raise CostModelError("; ".join(errors))
    slippage = 0 if str(costs.get("slippage_on") or "ENTRY_AND_STOP").upper() == "NONE" else (costs.get("slippage_price") or 0)
    return CostConfig.build(
        price_basis=normalize_price_basis(costs.get("price_basis")),
        spread=costs.get("spread_price") or 0,
        slippage=slippage,
        commission_per_lot_round_turn=costs.get("commission_per_lot_round_turn") or 0,
    )


def validate_costs_for_execution(costs: Mapping[str, Any], instrument_spec: Mapping[str, Any] | None) -> CostConfig:
    """Pre-execution gate: price basis, values and LOTS instrument spec (raises CostModelError)."""
    cfg = build_cost_config(costs)
    LotSpec.from_instrument_spec(dict(instrument_spec or {}))
    return cfg


def exit_kind_for_reason(reason: Any) -> str:
    """Engine exit reason -> fill type. Unknown reasons are rejected, never guessed."""
    text = str(reason or "").strip().upper()
    if text in _STOP_REASONS:
        return EXIT_STOP
    if text in _TARGET_REASONS:
        return EXIT_TARGET
    if text in _MARKET_REASONS:
        return EXIT_MARKET
    raise CostModelError(f"Cannot apply trading costs: unknown exit reason {reason!r}")


def trade_cost_fields(trade: Any) -> dict[str, Any]:
    """Cost fields present on a trade object or row; empty for zero-cost/legacy trades."""
    getter = trade.get if isinstance(trade, Mapping) else (lambda key: getattr(trade, key, None))
    values = {key: getter(key) for key in TRADE_COST_FIELDS}
    if all(value is None for value in values.values()):
        return {}
    return {key: (None if value is None else float(value)) for key, value in values.items()}
