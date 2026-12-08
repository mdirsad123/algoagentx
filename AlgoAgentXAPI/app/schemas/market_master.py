from datetime import datetime
from typing import Any, Mapping, Optional

from pydantic import BaseModel, Field, field_validator


# Mirrors the DB CHECK constraint ck_instruments_quantity_mode.
ALLOWED_QUANTITY_MODES = {"SHARES", "LOTS", "UNITS", "CONTRACTS"}
ALLOWED_PRICE_BASES = {"BID", "MID", "ASK", "UNKNOWN"}

# Quantity modes that make sense per asset class. Asset classes not listed here
# (e.g. a newly added code) accept any supported mode.
ASSET_CLASS_QUANTITY_MODES = {
    "FOREX": {"LOTS"},
    "METAL": {"LOTS"},
    "CRYPTO": {"LOTS", "UNITS"},
    "INDIAN_EQUITY": {"SHARES"},
    "US_STOCK": {"SHARES"},
    "INDIAN_INDEX": {"CONTRACTS", "LOTS"},
    "FUTURES": {"CONTRACTS", "LOTS"},
    "COMMODITY": {"CONTRACTS", "LOTS"},
}
MAX_PRECISION = 10


class AssetClassOut(BaseModel):
    id: int
    code: str
    label: str
    description: Optional[str] = None
    is_active: bool = True
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class TimeframeOut(BaseModel):
    id: int
    code: str
    label: str
    minutes: Optional[int] = None
    is_intraday: bool = False
    is_active: bool = True
    display_order: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class InstrumentBase(BaseModel):
    symbol: Optional[str] = None
    name: Optional[str] = None
    exchange: Optional[str] = "GLOBAL"
    market: Optional[str] = None
    instrument_type: Optional[str] = None
    asset_class: Optional[str] = None
    base_currency: Optional[str] = None
    quote_currency: Optional[str] = None
    account_currency: Optional[str] = None
    currency_symbol: Optional[str] = None
    price_unit_name: Optional[str] = None
    quantity_mode: Optional[str] = None
    contract_size: Optional[float] = Field(default=None, gt=0)
    tick_size: Optional[float] = Field(default=None, gt=0)
    tick_value_per_lot: Optional[float] = Field(default=None, gt=0)
    pip_size: Optional[float] = Field(default=None, gt=0)
    min_quantity: Optional[float] = Field(default=None, gt=0)
    max_quantity: Optional[float] = Field(default=None, gt=0)
    quantity_step: Optional[float] = Field(default=None, gt=0)
    min_lot: Optional[float] = Field(default=None, gt=0)
    max_lot: Optional[float] = Field(default=None, gt=0)
    lot_step: Optional[float] = Field(default=None, gt=0)
    lot_size: Optional[int] = Field(default=None, ge=1)
    price_precision: Optional[int] = Field(default=None, ge=0, le=MAX_PRECISION, strict=True)
    quantity_precision: Optional[int] = Field(default=None, ge=0, le=MAX_PRECISION, strict=True)
    broker_symbol: Optional[str] = None
    # Forex/CFD trading-cost defaults: spread/slippage in price units, commission in
    # account currency per 1 lot round turn. historical_price_basis declares the basis
    # of candles imported without feed provenance.
    default_spread_price: Optional[float] = Field(default=None, ge=0)
    commission_per_lot_round_turn: Optional[float] = Field(default=None, ge=0)
    default_slippage_price: Optional[float] = Field(default=None, ge=0)
    historical_price_basis: Optional[str] = None
    is_tradeable_backtest: Optional[bool] = True
    is_tradeable_live: Optional[bool] = False
    is_active: Optional[bool] = True

    @field_validator("symbol", "exchange", "asset_class", "quantity_mode", "account_currency", "base_currency", "quote_currency", mode="before")
    @classmethod
    def upper_clean(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value.upper() if value else None
        return value

    @field_validator("historical_price_basis", mode="before")
    @classmethod
    def validate_price_basis(cls, value):
        if value is None:
            return None
        text = str(value).strip().upper()
        if not text:
            return None
        if text not in ALLOWED_PRICE_BASES:
            raise ValueError(f"historical_price_basis must be one of {sorted(ALLOWED_PRICE_BASES)}")
        return text

    @field_validator("quantity_mode")
    @classmethod
    def validate_quantity_mode(cls, value):
        if value and value not in ALLOWED_QUANTITY_MODES:
            raise ValueError(f"quantity_mode must be one of {sorted(ALLOWED_QUANTITY_MODES)}")
        return value

    @field_validator("price_precision", "quantity_precision", mode="before")
    @classmethod
    def whole_number_precision(cls, value):
        # Accept 2 or 2.0 from JSON number inputs, reject 2.5 / "2" / True.
        if isinstance(value, bool):
            raise ValueError("must be a whole number")
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError("must be a whole number")
            return int(value)
        return value

    @field_validator("name", "broker_symbol", "market", "instrument_type", "currency_symbol", "price_unit_name", mode="before")
    @classmethod
    def strip_text(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value


def _num(value: Any) -> Optional[float]:
    return None if value is None else float(value)


def instrument_spec_errors(spec: Mapping[str, Any], *, known_asset_classes: set[str] | None = None) -> list[str]:
    """Cross-field rules on the FINAL (merged) instrument state. Returns readable messages."""
    errors: list[str] = []
    if not str(spec.get("symbol") or "").strip():
        errors.append("Symbol is required")
    for low, high, label in (("min_quantity", "max_quantity", "Minimum quantity"), ("min_lot", "max_lot", "Minimum lot")):
        lo, hi = _num(spec.get(low)), _num(spec.get(high))
        if lo is not None and hi is not None and lo > hi:
            errors.append(f"{label} ({lo:g}) cannot exceed maximum ({hi:g})")
    tick, pip = _num(spec.get("tick_size")), _num(spec.get("pip_size"))
    if tick is not None and pip is not None and pip < tick:
        errors.append(f"Pip size ({pip:g}) cannot be smaller than tick size ({tick:g})")
    if tick is None and (spec.get("is_tradeable_backtest") or spec.get("is_tradeable_live")):
        errors.append("Tick size is required for a backtest- or live-tradeable instrument")
    for key, label in (("default_spread_price", "Default spread"), ("default_slippage_price", "Default slippage")):
        value = _num(spec.get(key))
        # Price units, not broker "points": 0.25 for XAUUSD, never 25.
        if value and tick is not None and value < tick:
            errors.append(f"{label} ({value:g}) is smaller than tick size ({tick:g}); enter it in price units")
    mode = spec.get("quantity_mode")
    if mode and mode not in ALLOWED_QUANTITY_MODES:
        errors.append(f"Quantity mode must be one of {sorted(ALLOWED_QUANTITY_MODES)}")
    if mode == "LOTS":
        missing = [label for key, label in (("contract_size", "contract size"), ("min_lot", "minimum lot"), ("lot_step", "lot step"))
                   if spec.get(key) is None]
        if missing:
            errors.append(f"LOTS instruments require {', '.join(missing)}")
    if mode == "CONTRACTS" and spec.get("lot_size") is None and spec.get("contract_size") is None:
        errors.append("CONTRACTS instruments require a lot size or contract size")
    asset = spec.get("asset_class")
    if asset:
        if known_asset_classes is not None and asset not in known_asset_classes:
            errors.append(f"Unknown asset class '{asset}'. Choose one from Market Master asset classes")
        allowed = ASSET_CLASS_QUANTITY_MODES.get(asset)
        if allowed and mode and mode not in allowed:
            errors.append(f"{asset} instruments must use quantity mode {' or '.join(sorted(allowed))}")
    return errors


class InstrumentCreate(InstrumentBase):
    symbol: str = Field(..., min_length=1)
    name: Optional[str] = None


class InstrumentUpdate(InstrumentBase):
    pass


class InstrumentOut(InstrumentBase):
    id: int
    symbol: str
    exchange: Optional[str] = None
    market: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}
