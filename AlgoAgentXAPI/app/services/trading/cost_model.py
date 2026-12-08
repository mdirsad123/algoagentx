"""Pure trading-cost model for Forex/CFD backtests (LOTS mode only).

Price basis
-----------
Candles must be declared explicitly. Only ``BID`` candles are supported when
any cost is non-zero; ``MID``, ``ASK`` and ``UNKNOWN`` are rejected instead of
being silently treated as BID. With every cost at zero the basis is irrelevant
(fills equal the candle prices), so any basis is accepted.

Fill model (all prices in candle/price units, BID candles)
----------------------------------------------------------
LONG  entry  : bid + spread + slippage           (buys at the ask)
LONG  stop   : triggers when bid low  <= stop;   fills at stop - slippage
LONG  target : triggers when bid high >= target; fills at target (limit)
LONG  market : fills at bid - slippage
SHORT entry  : bid - slippage                    (sells at the bid)
SHORT stop   : triggers when ask high (high + spread) >= stop; fills at stop + slippage
SHORT target : triggers when ask low  (low + spread)  <= target; fills at target (limit)
SHORT market : fills at bid + spread + slippage  (buys back at the ask)

The spread is therefore paid once per round turn: at entry for LONG, at a
market exit for SHORT (for SHORT stop/target exits it is paid through the
ASK-based trigger, not through the fill price).

Money
-----
Price distance -> account currency: (distance / tick_size) * tick_value_per_lot * lots.
Commission: ``commission_per_lot_round_turn`` * lots closed, charged per exit
leg, so partial exits pay pro rata.

Identity: net_pnl == gross_pnl - spread_cost - slippage_cost - commission_cost.
Gross P&L is measured from the intended (signal) entry to the intended exit
level (stop/target level, or the BID price for a market exit).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

ZERO = Decimal("0")

LONG = "LONG"
SHORT = "SHORT"

EXIT_STOP = "STOP"
EXIT_TARGET = "TARGET"
EXIT_MARKET = "MARKET"
EXIT_KINDS = {EXIT_STOP, EXIT_TARGET, EXIT_MARKET}

PRICE_BASIS_BID = "BID"
KNOWN_PRICE_BASES = {"BID", "MID", "ASK", "UNKNOWN"}


class CostModelError(ValueError):
    """Raised for invalid configuration, specification or trade input."""


def _dec(value: Any, name: str) -> Decimal:
    if value is None or value == "" or isinstance(value, bool):
        raise CostModelError(f"{name} is required")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise CostModelError(f"{name} is not a number: {value!r}") from exc
    if not result.is_finite():
        raise CostModelError(f"{name} must be finite")
    return result


def _side(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text in {"LONG", "BUY"}:
        return LONG
    if text in {"SHORT", "SELL"}:
        return SHORT
    raise CostModelError(f"side must be LONG/BUY or SHORT/SELL, got {value!r}")


@dataclass(frozen=True)
class CostConfig:
    price_basis: str
    spread: Decimal = ZERO
    slippage: Decimal = ZERO
    commission_per_lot_round_turn: Decimal = ZERO

    @classmethod
    def build(cls, *, price_basis: Any, spread: Any = 0, slippage: Any = 0, commission_per_lot_round_turn: Any = 0) -> "CostConfig":
        cfg = cls(
            price_basis=str(price_basis or "").strip().upper(),
            spread=_dec(spread, "spread"),
            slippage=_dec(slippage, "slippage"),
            commission_per_lot_round_turn=_dec(commission_per_lot_round_turn, "commission_per_lot_round_turn"),
        )
        cfg.validate()
        return cfg

    @property
    def is_zero(self) -> bool:
        return self.spread == ZERO and self.slippage == ZERO and self.commission_per_lot_round_turn == ZERO

    def validate(self) -> None:
        if self.price_basis not in KNOWN_PRICE_BASES:
            raise CostModelError(f"price_basis must be one of {sorted(KNOWN_PRICE_BASES)}, got {self.price_basis!r}")
        for name in ("spread", "slippage", "commission_per_lot_round_turn"):
            value = getattr(self, name)
            if not isinstance(value, Decimal) or not value.is_finite():
                raise CostModelError(f"{name} must be a finite Decimal")
            if value < ZERO:
                raise CostModelError(f"{name} must not be negative")
        if not self.is_zero and self.price_basis != PRICE_BASIS_BID:
            raise CostModelError(f"Costs require BID candles; price_basis {self.price_basis} is not supported")


@dataclass(frozen=True)
class LotSpec:
    tick_size: Decimal
    tick_value_per_lot: Decimal

    @classmethod
    def from_instrument_spec(cls, spec: dict[str, Any] | None) -> "LotSpec":
        if not isinstance(spec, dict):
            raise CostModelError("instrument_spec is required")
        mode = str(spec.get("quantity_mode") or "").strip().upper()
        if mode != "LOTS":
            raise CostModelError(f"Forex/CFD cost model requires quantity_mode LOTS, got {mode or 'missing'}")
        tick_size = _dec(spec.get("tick_size"), "tick_size")
        tick_value = _dec(spec.get("tick_value_per_lot"), "tick_value_per_lot")
        if tick_size <= ZERO:
            raise CostModelError("tick_size must be greater than 0")
        if tick_value <= ZERO:
            raise CostModelError("tick_value_per_lot must be greater than 0")
        return cls(tick_size=tick_size, tick_value_per_lot=tick_value)

    def money(self, price_distance: Decimal, lots: Decimal) -> Decimal:
        return (price_distance / self.tick_size) * self.tick_value_per_lot * lots


# --------------------------------------------------------------------------- #
# Price-level helpers (no money involved)
# --------------------------------------------------------------------------- #

def entry_fill_price(side: Any, bid_price: Any, cfg: CostConfig) -> Decimal:
    s, bid = _side(side), _dec(bid_price, "bid_price")
    return bid + cfg.spread + cfg.slippage if s == LONG else bid - cfg.slippage


def stop_triggered(side: Any, stop: Any, bid_high: Any, bid_low: Any, cfg: CostConfig) -> bool:
    s, level = _side(side), _dec(stop, "stop")
    if s == LONG:
        return _dec(bid_low, "bid_low") <= level
    return _dec(bid_high, "bid_high") + cfg.spread >= level


def target_triggered(side: Any, target: Any, bid_high: Any, bid_low: Any, cfg: CostConfig) -> bool:
    s, level = _side(side), _dec(target, "target")
    if s == LONG:
        return _dec(bid_high, "bid_high") >= level
    return _dec(bid_low, "bid_low") + cfg.spread <= level


def exit_fill_price(side: Any, kind: str, price: Any, cfg: CostConfig) -> Decimal:
    """``price`` is the stop/target level, or the BID price for a MARKET exit."""
    s, p = _side(side), _dec(price, "exit price")
    k = str(kind or "").upper()
    if k == EXIT_TARGET:
        return p
    if k == EXIT_STOP:
        return p - cfg.slippage if s == LONG else p + cfg.slippage
    if k == EXIT_MARKET:
        return p - cfg.slippage if s == LONG else p + cfg.spread + cfg.slippage
    raise CostModelError(f"exit kind must be one of {sorted(EXIT_KINDS)}, got {kind!r}")


# --------------------------------------------------------------------------- #
# Trade cost breakdown
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class ExitLeg:
    lots: Any
    kind: str
    price: Any  # stop/target level, or BID price for MARKET


@dataclass(frozen=True)
class LegResult:
    lots: Decimal
    kind: str
    intended_exit_price: Decimal
    fill_exit_price: Decimal
    gross_pnl: Decimal
    spread_cost: Decimal
    slippage_cost: Decimal
    commission_cost: Decimal
    net_pnl: Decimal


@dataclass(frozen=True)
class TradeCostResult:
    side: str
    lots: Decimal
    intended_entry_price: Decimal
    fill_entry_price: Decimal
    gross_pnl: Decimal
    spread_cost: Decimal
    slippage_cost: Decimal
    commission_cost: Decimal
    total_cost: Decimal
    net_pnl: Decimal
    legs: tuple[LegResult, ...] = field(default_factory=tuple)


def calculate_trade_costs(
    *,
    side: Any,
    intended_entry_price: Any,
    lots: Any,
    exits: Iterable[ExitLeg],
    instrument_spec: dict[str, Any] | None,
    cost_config: CostConfig,
) -> TradeCostResult:
    """Gross -> costs -> net for one fully closed Forex/CFD trade (BID candles).

    ``exits`` are the closing legs (partials first, final last); their lots
    must sum exactly to ``lots``.
    """
    cost_config.validate()
    s = _side(side)
    sign = Decimal(1) if s == LONG else Decimal(-1)
    entry = _dec(intended_entry_price, "intended_entry_price")
    total_lots = _dec(lots, "lots")
    if entry <= ZERO:
        raise CostModelError("intended_entry_price must be greater than 0")
    if total_lots <= ZERO:
        raise CostModelError("lots must be greater than 0")
    spec = LotSpec.from_instrument_spec(instrument_spec)
    legs_in = list(exits)
    if not legs_in:
        raise CostModelError("at least one exit leg is required")

    fill_entry = entry_fill_price(s, entry, cost_config)
    entry_spread = cost_config.spread if s == LONG else ZERO
    entry_slip = cost_config.slippage

    legs: list[LegResult] = []
    closed = ZERO
    for leg in legs_in:
        leg_lots = _dec(leg.lots, "exit lots")
        if leg_lots <= ZERO:
            raise CostModelError("exit lots must be greater than 0")
        kind = str(leg.kind or "").upper()
        intended_exit = _dec(leg.price, "exit price")
        if intended_exit <= ZERO:
            raise CostModelError("exit price must be greater than 0")
        fill_exit = exit_fill_price(s, kind, intended_exit, cost_config)
        exit_spread = cost_config.spread if (s == SHORT and kind == EXIT_MARKET) else ZERO
        exit_slip = ZERO if kind == EXIT_TARGET else cost_config.slippage

        gross = spec.money(sign * (intended_exit - entry), leg_lots)
        spread_cost = spec.money(entry_spread + exit_spread, leg_lots)
        slip_cost = spec.money(entry_slip + exit_slip, leg_lots)
        commission = cost_config.commission_per_lot_round_turn * leg_lots
        net = spec.money(sign * (fill_exit - fill_entry), leg_lots) - commission
        legs.append(LegResult(leg_lots, kind, intended_exit, fill_exit, gross, spread_cost, slip_cost, commission, net))
        closed += leg_lots

    if closed != total_lots:
        raise CostModelError(f"exit lots ({closed}) must equal position lots ({total_lots})")

    gross = sum((leg.gross_pnl for leg in legs), ZERO)
    spread_cost = sum((leg.spread_cost for leg in legs), ZERO)
    slip_cost = sum((leg.slippage_cost for leg in legs), ZERO)
    commission = sum((leg.commission_cost for leg in legs), ZERO)
    total_cost = spread_cost + slip_cost + commission
    return TradeCostResult(
        side=s,
        lots=total_lots,
        intended_entry_price=entry,
        fill_entry_price=fill_entry,
        gross_pnl=gross,
        spread_cost=spread_cost,
        slippage_cost=slip_cost,
        commission_cost=commission,
        total_cost=total_cost,
        net_pnl=sum((leg.net_pnl for leg in legs), ZERO),
        legs=tuple(legs),
    )
