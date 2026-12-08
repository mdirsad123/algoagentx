from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_admin_user, get_current_user, get_db
from ...db.models import AssetClass, Instrument, StrategyDeployment, Timeframe
from ...schemas.market_master import InstrumentCreate, InstrumentUpdate, instrument_spec_errors
from ...utils.api_response import success_response

router = APIRouter()
admin_router = APIRouter()


def _num(value: Any):
    if isinstance(value, Decimal):
        return float(value)
    return value


SPEC_FIELDS = (
    "symbol", "name", "exchange", "market", "instrument_type", "asset_class",
    "base_currency", "quote_currency", "account_currency", "currency_symbol",
    "price_unit_name", "quantity_mode", "contract_size", "tick_size",
    "tick_value_per_lot", "pip_size", "min_quantity", "max_quantity",
    "quantity_step", "min_lot", "max_lot", "lot_step", "lot_size",
    "price_precision", "quantity_precision", "broker_symbol", "is_tradeable_backtest",
    "is_tradeable_live", "is_active",
    "default_spread_price", "commission_per_lot_round_turn", "default_slippage_price", "historical_price_basis",
)


async def _known_asset_classes(db: AsyncSession) -> set[str]:
    """Configured asset classes plus codes already used by existing instruments
    (e.g. FUTURES on NAS100), so valid legacy rows are never rejected."""
    codes = (await db.execute(select(AssetClass.code))).scalars().all()
    used = (await db.execute(select(Instrument.asset_class).where(Instrument.asset_class.is_not(None)).distinct())).scalars().all()
    return {str(c).upper() for c in [*codes, *used] if c}


async def _assert_unique(db: AsyncSession, spec: dict[str, Any], exclude_id: int | None = None) -> None:
    """Uniqueness rule = the DB constraint instruments_symbol_exchange_key, made
    case-insensitive. The same symbol MAY exist on different exchanges/sources
    (e.g. a CFD and an exchange-listed contract), but only one of them may be
    live-tradeable because live deployments resolve instruments by symbol."""
    symbol, exchange = str(spec["symbol"]).upper(), str(spec["exchange"]).upper()
    same_symbol = select(Instrument).where(func.upper(Instrument.symbol) == symbol)
    if exclude_id is not None:
        same_symbol = same_symbol.where(Instrument.id != exclude_id)
    others = (await db.execute(same_symbol)).scalars().all()
    if any(str(o.exchange or "").upper() == exchange for o in others):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Instrument {symbol} already exists on exchange {exchange}")
    if spec.get("is_tradeable_live") and any(o.is_tradeable_live for o in others):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"Another {symbol} instrument is already Live Tradeable; live trading resolves instruments by symbol, "
                            "so only one per symbol may be live-enabled")


def _raise_spec_errors(errors: list[str]) -> None:
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(errors))


async def _commit_instrument(db: AsyncSession, row: Instrument) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Instrument symbol already exists on this exchange") from exc
    await db.refresh(row)


def instrument_to_dict(row: Instrument) -> dict[str, Any]:
    fields = [
        "id", "symbol", "name", "exchange", "market", "instrument_type", "asset_class",
        "base_currency", "quote_currency", "account_currency", "currency_symbol",
        "price_unit_name", "quantity_mode", "contract_size", "tick_size",
        "tick_value_per_lot", "pip_size", "min_quantity", "max_quantity",
        "quantity_step", "min_lot", "max_lot", "lot_step", "lot_size",
        "price_precision", "quantity_precision", "broker_symbol", "is_tradeable_backtest",
        "is_tradeable_live", "is_active", "created_at", "updated_at",
        "default_spread_price", "commission_per_lot_round_turn", "default_slippage_price", "historical_price_basis",
    ]
    data = {field: _num(getattr(row, field, None)) for field in fields}
    for dt_field in ("created_at", "updated_at"):
        if data.get(dt_field) is not None and hasattr(data[dt_field], "isoformat"):
            data[dt_field] = data[dt_field].isoformat()
    return data


def asset_class_to_dict(row: AssetClass) -> dict[str, Any]:
    return {
        "id": row.id,
        "code": row.code,
        "label": row.label,
        "description": row.description,
        "is_active": row.is_active,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def timeframe_to_dict(row: Timeframe) -> dict[str, Any]:
    return {
        "id": row.id,
        "code": row.code,
        "label": row.label,
        "minutes": row.minutes,
        "is_intraday": row.is_intraday,
        "is_active": row.is_active,
        "display_order": row.display_order,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@admin_router.get("/asset-classes")
async def admin_asset_classes(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_admin_user),
):
    rows = (await db.execute(select(AssetClass).order_by(AssetClass.code.asc()))).scalars().all()
    return success_response([asset_class_to_dict(row) for row in rows])


@admin_router.get("/timeframes")
async def admin_timeframes(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_admin_user),
):
    rows = (await db.execute(select(Timeframe).order_by(Timeframe.display_order.asc(), Timeframe.id.asc()))).scalars().all()
    return success_response([timeframe_to_dict(row) for row in rows])


@admin_router.get("/instruments")
async def admin_instruments(
    search: str | None = Query(default=None),
    active_only: bool = Query(default=False),
    asset_class: str | None = Query(default=None),
    exchange: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    is_tradeable_backtest: bool | None = Query(default=None),
    is_tradeable_live: bool | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_admin_user),
):
    stmt = select(Instrument)
    if active_only:
        stmt = stmt.where(Instrument.is_active.is_(True))
    if is_active is not None:
        stmt = stmt.where(Instrument.is_active.is_(is_active))
    if is_tradeable_backtest is not None:
        stmt = stmt.where(Instrument.is_tradeable_backtest.is_(is_tradeable_backtest))
    if is_tradeable_live is not None:
        stmt = stmt.where(Instrument.is_tradeable_live.is_(is_tradeable_live))
    if asset_class and asset_class.strip():
        stmt = stmt.where(func.upper(Instrument.asset_class) == asset_class.strip().upper())
    if exchange and exchange.strip():
        stmt = stmt.where(func.upper(Instrument.exchange) == exchange.strip().upper())
    if search and search.strip():
        term = f"%{search.strip()}%"
        stmt = stmt.where((Instrument.symbol.ilike(term)) | (Instrument.name.ilike(term)) | (Instrument.broker_symbol.ilike(term)))
    rows = (await db.execute(stmt.order_by(Instrument.symbol.asc()))).scalars().all()
    return success_response([instrument_to_dict(row) for row in rows])


@admin_router.get("/instruments/{instrument_id}")
async def admin_instrument_detail(
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_admin_user),
):
    row = await db.get(Instrument, instrument_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found")
    return success_response(instrument_to_dict(row))


@admin_router.post("/instruments", status_code=status.HTTP_201_CREATED)
async def admin_create_instrument(
    payload: InstrumentCreate,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_admin_user),
):
    values = payload.model_dump(exclude_unset=True)
    values["symbol"] = payload.symbol.upper()
    values["exchange"] = values.get("exchange") or "GLOBAL"
    values["market"] = values.get("market") or values.get("asset_class") or "GLOBAL"
    values["instrument_type"] = values.get("instrument_type") or values.get("asset_class")
    # Server defaults, so validation sees the same flags the row will get.
    spec = {"is_active": True, "is_tradeable_backtest": True, "is_tradeable_live": False, **values}
    _raise_spec_errors(instrument_spec_errors(spec, known_asset_classes=await _known_asset_classes(db)))
    await _assert_unique(db, spec)
    row = Instrument(**values)
    db.add(row)
    await _commit_instrument(db, row)
    return success_response(instrument_to_dict(row))


@admin_router.patch("/instruments/{instrument_id}")
async def admin_update_instrument(
    instrument_id: int,
    payload: InstrumentUpdate,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_admin_user),
):
    row = await db.get(Instrument, instrument_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found")
    values = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if k in SPEC_FIELDS}
    if "symbol" in values and not values["symbol"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Symbol is required")
    if "exchange" in values and not values["exchange"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Exchange is required")
    # Validate the FINAL state (stored values + this patch) so partial edits cannot
    # produce e.g. min_lot > max_lot. Nothing is written if validation fails.
    spec = {field: getattr(row, field, None) for field in SPEC_FIELDS}
    spec.update(values)
    known = await _known_asset_classes(db)
    _raise_spec_errors(instrument_spec_errors(spec, known_asset_classes=known))
    symbol_changed = str(spec["symbol"]).upper() != str(row.symbol).upper()
    if symbol_changed or "exchange" in values or values.get("is_tradeable_live"):
        await _assert_unique(db, spec, exclude_id=row.id)
    if symbol_changed:
        # Live deployments reference the instrument by symbol text; a rename would orphan them.
        used = (await db.execute(select(func.count()).select_from(StrategyDeployment).where(
            func.upper(StrategyDeployment.instrument) == str(row.symbol).upper()))).scalar_one()
        if used:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"{row.symbol} is referenced by {used} live deployment(s); its symbol cannot be renamed. "
                                "Create a new instrument instead")
    for key, value in values.items():
        setattr(row, key, value)
    if not row.market:
        row.market = row.asset_class or "GLOBAL"
    if not row.instrument_type:
        row.instrument_type = row.asset_class
    await _commit_instrument(db, row)
    return success_response(instrument_to_dict(row))


@router.get("/timeframes")
async def user_timeframes(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_user),
):
    rows = (
        await db.execute(
            select(Timeframe)
            .where(Timeframe.is_active.is_(True))
            .order_by(Timeframe.display_order.asc(), Timeframe.id.asc())
        )
    ).scalars().all()
    return success_response([timeframe_to_dict(row) for row in rows])


@router.get("/instruments")
async def user_instruments(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_user),
):
    rows = (
        await db.execute(
            select(Instrument)
            .where(Instrument.is_active.is_(True))
            .order_by(Instrument.symbol.asc())
        )
    ).scalars().all()
    return success_response([instrument_to_dict(row) for row in rows])
