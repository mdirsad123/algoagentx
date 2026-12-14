from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID
from pydantic import BaseModel, Field, field_validator, model_validator, ConfigDict

BROKER_MODES = {"PAPER", "DEMO", "LIVE"}
BROKER_STATUSES = {"CONNECTED", "DISCONNECTED", "ERROR", "PENDING_AUTH", "PENDING_ACCOUNT_SYNC", "AGENT_OFFLINE", "COMING_SOON", "EXPIRED"}
DEPLOYMENT_STATUSES = {"DRAFT", "RUNNING", "PAUSED", "STOPPED", "ERROR"}
SIGNAL_SOURCES = {"TRADINGVIEW", "ENGINE", "MANUAL"}
SIGNAL_TYPES = {"BUY", "SELL", "EXIT", "HOLD"}
POSITION_SIDES = {"LONG", "SHORT"}
ORDER_SIDES = {"BUY", "SELL"}
ORDER_TYPES = {"MARKET", "LIMIT", "SL", "TARGET"}
ORDER_STATUSES = {"PENDING", "PLACED", "FILLED", "REJECTED", "CANCELLED", "ERROR"}
POSITION_STATUSES = {"OPEN", "CLOSED", "ERROR"}
LOG_LEVELS = {"INFO", "WARNING", "ERROR"}
ACCOUNT_POLICY_TYPES = {"STANDARD", "FUNDED"}
FUNDED_RISK_MODES = {"DYNAMIC", "FIXED"}


def _upper(value: Optional[str]) -> Optional[str]:
    return value.upper().strip() if isinstance(value, str) else value

class LiveBaseModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)

class BrokerProviderBase(LiveBaseModel):
    code: str = Field(..., min_length=2, max_length=50)
    name: str = Field(..., min_length=2, max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=255)
    market_type: str = Field(default="MULTI", max_length=50)
    broker_category: str = Field(default="Cloud Broker", max_length=80)
    auth_type: str = Field(default="PASSWORD", max_length=50)
    supports_paper: bool = True
    supports_demo: bool = False
    supports_live: bool = False
    supports_market_data: bool = False
    supports_orders: bool = False
    supports_websocket: bool = False
    is_enabled: bool = True
    is_live_enabled: bool = False
    admin_notes: Optional[str] = None
    description: Optional[str] = None
    setup_mode: str = Field(default="COMING_SOON", max_length=50)
    config_schema: Optional[dict[str, Any]] = None

    @field_validator("code", "market_type", "auth_type", "setup_mode")
    @classmethod
    def normalize_provider_enums(cls, value: str):
        return _upper(value) or value


class BrokerProviderCreate(BrokerProviderBase):
    pass


class BrokerProviderUpdate(LiveBaseModel):
    code: Optional[str] = None
    name: Optional[str] = None
    display_name: Optional[str] = None
    market_type: Optional[str] = None
    broker_category: Optional[str] = None
    auth_type: Optional[str] = None
    supports_paper: Optional[bool] = None
    supports_demo: Optional[bool] = None
    supports_live: Optional[bool] = None
    supports_market_data: Optional[bool] = None
    supports_orders: Optional[bool] = None
    supports_websocket: Optional[bool] = None
    is_enabled: Optional[bool] = None
    is_live_enabled: Optional[bool] = None
    admin_notes: Optional[str] = None
    description: Optional[str] = None
    setup_mode: Optional[str] = None
    config_schema: Optional[dict[str, Any]] = None

    @field_validator("code", "market_type", "auth_type", "setup_mode")
    @classmethod
    def normalize_provider_update_enums(cls, value: Optional[str]):
        return _upper(value) if value is not None else value


class BrokerProviderOut(BrokerProviderBase):
    id: UUID
    created_at: datetime
    updated_at: datetime

class UpstoxBrokerAccountCreate(LiveBaseModel):
    account_label: str = Field(default="Upstox India", min_length=2, max_length=255)
    client_id: str = Field(..., min_length=5, max_length=255)
    client_secret: str = Field(..., min_length=5, max_length=2000)
    redirect_uri: str = Field(default="http://localhost:8000/api/v1/broker-accounts/upstox/callback", min_length=10, max_length=1000)
    redirect_after: str = Field(default="/brokers", max_length=500)


class UpstoxConnectUrlOut(LiveBaseModel):
    auth_url: str
    state: str
    broker_account_id: Optional[UUID] = None


class BrokerOAuthStateOut(LiveBaseModel):
    id: UUID
    user_id: UUID
    broker_provider_code: str
    broker_account_id: Optional[UUID] = None
    state: str
    redirect_after: Optional[str] = None
    expires_at: datetime
    consumed_at: Optional[datetime] = None
    created_at: datetime


class BrokerAccountCreate(LiveBaseModel):
    broker_provider_id: Optional[UUID] = None
    broker_name: str = Field(default="MT5", max_length=50)
    broker_code: Optional[str] = None
    auth_type: Optional[str] = None
    account_label: str = Field(..., min_length=2, max_length=255)
    mode: str = Field(default="DEMO")
    status: str = Field(default="DISCONNECTED")
    server_name: Optional[str] = None
    login_id: Optional[str] = None
    oauth_client_id: Optional[str] = None
    encrypted_client_secret: Optional[str] = None
    encrypted_api_key: Optional[str] = None
    encrypted_api_secret: Optional[str] = None
    encrypted_api_passphrase: Optional[str] = None
    oauth_redirect_uri: Optional[str] = None
    encrypted_password: Optional[str] = None
    encrypted_token: Optional[str] = None
    encrypted_refresh_token: Optional[str] = None
    token_expires_at: Optional[datetime] = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)

    @field_validator("mode", "status")
    @classmethod
    def normalize_enums(cls, value: str, info):
        value = _upper(value)
        allowed = BROKER_MODES if info.field_name == "mode" else BROKER_STATUSES
        if value not in allowed:
            raise ValueError(f"Invalid {info.field_name}. Allowed: {sorted(allowed)}")
        return value


class BrokerAccountUpdate(LiveBaseModel):
    broker_provider_id: Optional[UUID] = None
    broker_name: Optional[str] = None
    broker_code: Optional[str] = None
    auth_type: Optional[str] = None
    account_label: Optional[str] = None
    mode: Optional[str] = None
    status: Optional[str] = None
    server_name: Optional[str] = None
    login_id: Optional[str] = None
    oauth_client_id: Optional[str] = None
    encrypted_client_secret: Optional[str] = None
    encrypted_api_key: Optional[str] = None
    encrypted_api_secret: Optional[str] = None
    encrypted_api_passphrase: Optional[str] = None
    oauth_redirect_uri: Optional[str] = None
    encrypted_password: Optional[str] = None
    encrypted_token: Optional[str] = None
    encrypted_refresh_token: Optional[str] = None
    token_expires_at: Optional[datetime] = None
    metadata_json: Optional[dict[str, Any]] = None
    last_connection_result: Optional[dict[str, Any]] = None
    last_connected_at: Optional[datetime] = None

    @field_validator("mode", "status")
    @classmethod
    def normalize_enums(cls, value: Optional[str], info):
        if value is None:
            return value
        value = _upper(value)
        allowed = BROKER_MODES if info.field_name == "mode" else BROKER_STATUSES
        if value not in allowed:
            raise ValueError(f"Invalid {info.field_name}. Allowed: {sorted(allowed)}")
        return value


class BrokerAccountOut(LiveBaseModel):
    id: UUID
    user_id: UUID
    broker_provider_id: Optional[UUID] = None
    broker_name: str
    broker_code: Optional[str] = None
    auth_type: Optional[str] = None
    account_label: str
    mode: str
    status: str
    server_name: Optional[str] = None
    login_id: Optional[str] = None
    oauth_client_id: Optional[str] = None
    oauth_redirect_uri: Optional[str] = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    last_connection_result: Optional[dict[str, Any]] = None
    token_expires_at: Optional[datetime] = None
    last_connected_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    # Read-only display view: verified broker balance/equity/day P&L with snapshot time and freshness
    # (same view Live Trading uses). Display only; never used for sizing.
    financial: Optional[dict[str, Any]] = None
    funded_daily: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _fill_financial(self):
        if self.financial is None:
            from app.services.live.account_snapshot_service import account_financial_view
            meta = self.metadata_json if isinstance(self.metadata_json, dict) else {}
            last = meta.get("last_test") if isinstance(meta.get("last_test"), dict) else (self.last_connection_result or {})
            try:
                self.financial = account_financial_view(self.broker_code or self.broker_name, meta, last if isinstance(last, dict) else {})
            except Exception:
                self.financial = None
        return self


class StrategyDeploymentCreate(LiveBaseModel):
    strategy_id: str
    broker_account_id: Optional[UUID] = None
    name: str = Field(..., min_length=2, max_length=255)
    instrument: str = Field(..., min_length=1, max_length=100)
    broker_symbol: Optional[str] = None
    instrument_key: Optional[str] = None
    exchange: Optional[str] = None
    segment: Optional[str] = None
    timeframe: str = Field(..., min_length=1, max_length=50)
    mode: str = Field(default="DEMO")
    account_policy_type: str = Field(default="STANDARD")
    funded_profile_id: Optional[UUID] = None
    funded_phase_number: Optional[int] = None
    funded_risk_mode: Optional[str] = None
    funded_fixed_risk_pct: Optional[Decimal] = None
    funded_safety_buffer_pct: Decimal = Decimal("0.05")
    funded_configured_max_risk_pct: Optional[Decimal] = None
    capital: Optional[Decimal] = None
    risk_per_trade: Decimal = Decimal("0.01")
    rr_ratio: Decimal = Decimal("2")
    partial_exit_enabled: bool = False
    partial_exit_at_r: Decimal = Decimal("1.0")
    partial_exit_percent: Decimal = Decimal("0.5")
    price_risk_pct: Decimal = Decimal("0.002")
    max_daily_loss: Optional[Decimal] = None
    max_trades_per_day: Optional[int] = None
    max_open_positions: int = 1
    allow_short: bool = True
    auto_trade_enabled: bool = False
    auto_runner_enabled: bool = False
    copy_trading_enabled: bool = False
    copy_broker_account_ids: list[UUID] = Field(default_factory=list)
    mt5_demo_max_lot: Optional[Decimal] = None
    product_type: str = "MIS"
    order_variety: str = "REGULAR"
    quantity_mode: str = "RISK_BASED"
    fixed_quantity: Optional[Decimal] = None
    max_quantity: Optional[Decimal] = None
    max_order_value: Optional[Decimal] = None
    square_off_time: Optional[str] = None
    upstox_order_confirmed: bool = False
    tradingview_secret: Optional[str] = None

    @field_validator("broker_account_id", "funded_profile_id", mode="before")
    @classmethod
    def empty_uuid_to_none(cls, value):
        if value is None or str(value).strip() == "":
            return None
        return value

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, value: str):
        value = _upper(value)
        if value not in BROKER_MODES:
            raise ValueError(f"Invalid mode. Allowed: {sorted(BROKER_MODES)}")
        return value

    @field_validator("account_policy_type")
    @classmethod
    def validate_policy(cls, value: str):
        value = _upper(value)
        if value not in ACCOUNT_POLICY_TYPES:
            raise ValueError(f"Invalid account_policy_type. Allowed: {sorted(ACCOUNT_POLICY_TYPES)}")
        return value

    @field_validator("funded_risk_mode")
    @classmethod
    def validate_funded_enums(cls, value: Optional[str], info):
        if value is None:
            return value
        value = _upper(value)
        allowed = FUNDED_RISK_MODES
        if value not in allowed:
            raise ValueError(f"Invalid {info.field_name}. Allowed: {sorted(allowed)}")
        return value

    @model_validator(mode="after")
    def validate_funded_configuration(self):
        if self.account_policy_type == "STANDARD":
            return self
        if self.mode not in {"DEMO", "LIVE"}:
            raise ValueError("FUNDED deployments require DEMO or LIVE broker mode")
        if self.funded_profile_id is None:
            raise ValueError("funded_profile_id is required for FUNDED deployments")
        if self.funded_risk_mode not in FUNDED_RISK_MODES:
            raise ValueError("funded_risk_mode must be DYNAMIC or FIXED for FUNDED deployments")
        if self.funded_risk_mode == "FIXED" and (self.funded_fixed_risk_pct is None or self.funded_fixed_risk_pct <= 0):
            raise ValueError("funded_fixed_risk_pct must be greater than 0 for FIXED funded risk")
        if self.funded_safety_buffer_pct < 0 or self.funded_safety_buffer_pct >= 1:
            raise ValueError("funded_safety_buffer_pct must be >= 0 and < 1")
        if self.funded_configured_max_risk_pct is not None and (
            not self.funded_configured_max_risk_pct.is_finite()
            or self.funded_configured_max_risk_pct <= 0
            or self.funded_configured_max_risk_pct > Decimal("0.02")
        ):
            raise ValueError("funded_configured_max_risk_pct must be > 0 and <= 2.00% when provided")
        if self.funded_fixed_risk_pct is not None and (
            not self.funded_fixed_risk_pct.is_finite() or self.funded_fixed_risk_pct > Decimal("0.02")
        ):
            raise ValueError("funded_fixed_risk_pct must be <= 2.00%")
        return self

    @model_validator(mode="after")
    def validate_partial_exit(self):
        if self.partial_exit_enabled:
            if self.partial_exit_at_r is None or self.partial_exit_at_r <= 0:
                raise ValueError("partial_exit_at_r must be greater than 0 when partial exit is enabled")
            if self.partial_exit_percent is None or not (Decimal("0") < self.partial_exit_percent < Decimal("1")):
                raise ValueError("partial_exit_percent must be greater than 0 and less than 1")
        return self


class StrategyDeploymentUpdate(LiveBaseModel):
    broker_account_id: Optional[UUID] = None
    name: Optional[str] = None
    instrument: Optional[str] = None
    broker_symbol: Optional[str] = None
    instrument_key: Optional[str] = None
    exchange: Optional[str] = None
    segment: Optional[str] = None
    timeframe: Optional[str] = None
    mode: Optional[str] = None
    status: Optional[str] = None
    account_policy_type: Optional[str] = None
    funded_profile_id: Optional[UUID] = None
    funded_phase_number: Optional[int] = None
    funded_risk_mode: Optional[str] = None
    funded_fixed_risk_pct: Optional[Decimal] = None
    funded_safety_buffer_pct: Optional[Decimal] = None
    funded_configured_max_risk_pct: Optional[Decimal] = None
    capital: Optional[Decimal] = None
    risk_per_trade: Optional[Decimal] = None
    rr_ratio: Optional[Decimal] = None
    partial_exit_enabled: Optional[bool] = None
    partial_exit_at_r: Optional[Decimal] = None
    partial_exit_percent: Optional[Decimal] = None
    price_risk_pct: Optional[Decimal] = None
    max_daily_loss: Optional[Decimal] = None
    max_trades_per_day: Optional[int] = None
    max_open_positions: Optional[int] = None
    allow_short: Optional[bool] = None
    auto_trade_enabled: Optional[bool] = None
    auto_runner_enabled: Optional[bool] = None
    copy_trading_enabled: Optional[bool] = None
    copy_broker_account_ids: Optional[list[UUID]] = None
    mt5_demo_max_lot: Optional[Decimal] = None
    product_type: Optional[str] = None
    order_variety: Optional[str] = None
    quantity_mode: Optional[str] = None
    fixed_quantity: Optional[Decimal] = None
    max_quantity: Optional[Decimal] = None
    max_order_value: Optional[Decimal] = None
    square_off_time: Optional[str] = None
    upstox_order_confirmed: Optional[bool] = None
    tradingview_secret: Optional[str] = None

    @field_validator("mode", "status", "account_policy_type", "funded_risk_mode")
    @classmethod
    def normalize_enums(cls, value: Optional[str], info):
        if value is None:
            return value
        value = _upper(value)
        if info.field_name == "mode":
            allowed = BROKER_MODES
        elif info.field_name == "status":
            allowed = DEPLOYMENT_STATUSES
        elif info.field_name == "account_policy_type":
            allowed = ACCOUNT_POLICY_TYPES
        elif info.field_name == "funded_risk_mode":
            allowed = FUNDED_RISK_MODES
        if value not in allowed:
            raise ValueError(f"Invalid {info.field_name}. Allowed: {sorted(allowed)}")
        return value

    @model_validator(mode="after")
    def validate_partial_exit_update(self):
        if self.partial_exit_at_r is not None and self.partial_exit_at_r <= 0:
            raise ValueError("partial_exit_at_r must be greater than 0")
        if self.partial_exit_percent is not None and not (Decimal("0") < self.partial_exit_percent < Decimal("1")):
            raise ValueError("partial_exit_percent must be greater than 0 and less than 1")
        return self


class FundedRiskTierPlanInput(LiveBaseModel):
    id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=120)
    sort_order: int = Field(..., ge=1)
    min_account_return_pct: Optional[Decimal] = None
    max_account_return_pct: Optional[Decimal] = None
    risk_percent: Decimal = Field(..., gt=0, le=Decimal("0.02"))
    is_active: bool = True

    @model_validator(mode="after")
    def validate_range(self):
        if self.min_account_return_pct is not None and self.max_account_return_pct is not None and self.min_account_return_pct >= self.max_account_return_pct:
            raise ValueError("min_account_return_pct must be less than max_account_return_pct")
        return self


class FundedRiskPlanUpdate(LiveBaseModel):
    risk_mode: str
    fixed_risk_pct: Optional[Decimal] = None
    safety_buffer_pct: Decimal = Decimal("0.05")
    configured_max_risk_pct: Optional[Decimal] = None
    risk_tiers: list[FundedRiskTierPlanInput] = Field(default_factory=list)

    @field_validator("risk_mode")
    @classmethod
    def normalize_risk_mode(cls, value: str):
        value = _upper(value)
        if value not in FUNDED_RISK_MODES:
            raise ValueError(f"Invalid risk_mode. Allowed: {sorted(FUNDED_RISK_MODES)}")
        return value

    @model_validator(mode="after")
    def validate_plan(self):
        if self.safety_buffer_pct < 0 or self.safety_buffer_pct >= 1:
            raise ValueError("safety_buffer_pct must be >= 0 and < 1")
        if self.risk_mode == "FIXED" and (self.fixed_risk_pct is None or self.fixed_risk_pct <= 0):
            raise ValueError("fixed_risk_pct must be greater than 0 for FIXED mode")
        if self.risk_mode == "DYNAMIC" and not [x for x in self.risk_tiers if x.is_active]:
            raise ValueError("At least one active risk tier is required for DYNAMIC mode")
        if self.fixed_risk_pct is not None and (
            not self.fixed_risk_pct.is_finite() or self.fixed_risk_pct > Decimal("0.02")
        ):
            raise ValueError("fixed_risk_pct must be <= 2.00%")
        if self.configured_max_risk_pct is not None and (
            not self.configured_max_risk_pct.is_finite()
            or self.configured_max_risk_pct <= 0
            or self.configured_max_risk_pct > Decimal("0.02")
        ):
            raise ValueError("configured_max_risk_pct must be > 0 and <= 2.00% when provided")
        return self


class FundedPhaseAdvanceRequest(LiveBaseModel):
    broker_account_id: Optional[UUID] = None
    confirm: bool = False


class FundedOfficialPassConfirmRequest(LiveBaseModel):
    confirm: bool = False
    note: Optional[str] = None


class FundedPhaseTransitionRequest(LiveBaseModel):
    confirm: bool = False


class StrategyDeploymentOut(LiveBaseModel):
    id: UUID
    user_id: UUID
    strategy_id: str
    broker_account_id: Optional[UUID] = None
    name: str
    instrument: str
    broker_symbol: Optional[str] = None
    instrument_key: Optional[str] = None
    exchange: Optional[str] = None
    segment: Optional[str] = None
    timeframe: str
    mode: str
    account_policy_type: str = "STANDARD"
    funded_profile_id: Optional[UUID] = None
    funded_profile_snapshot: Optional[dict[str, Any]] = None
    funded_risk_plan_snapshot: Optional[dict[str, Any] | list[Any]] = None
    funded_risk_mode: Optional[str] = None
    funded_fixed_risk_pct: Optional[Decimal] = None
    funded_safety_buffer_pct: Optional[Decimal] = None
    funded_configured_max_risk_pct: Optional[Decimal] = None
    funded_phase_number: Optional[int] = None
    # Server-owned async broker reconciliation lifecycle; never accepted on create/update.
    funded_initialization_json: Optional[dict[str, Any]] = None
    status: str
    capital: Decimal
    risk_per_trade: Decimal
    rr_ratio: Decimal
    partial_exit_enabled: bool = False
    partial_exit_at_r: Decimal = Decimal("1.0")
    partial_exit_percent: Decimal = Decimal("0.5")
    price_risk_pct: Decimal
    max_daily_loss: Optional[Decimal] = None
    max_trades_per_day: Optional[int] = None
    max_open_positions: int
    allow_short: bool
    auto_trade_enabled: bool
    auto_runner_enabled: bool = False
    copy_trading_enabled: bool = False
    copy_broker_account_ids: list[UUID] = Field(default_factory=list)
    last_runner_at: Optional[datetime] = None
    next_run_at: Optional[datetime] = None
    last_runner_wakeup_at: Optional[datetime] = None
    last_processed_candle_time: Optional[datetime] = None
    runner_interval_mode: Optional[str] = "CANDLE_CLOSE"
    broker_delay_seconds: Optional[int] = 1
    missed_candle_retry_seconds: Optional[int] = 1
    last_broker_sync_at: Optional[datetime] = None
    live_sync_enabled: bool = False
    live_sync_interval_seconds: int = 10
    last_live_sync_at: Optional[datetime] = None
    live_sync_error_count: int = 0
    live_sync_last_error: Optional[str] = None
    live_approved: bool = False
    live_approved_at: Optional[datetime] = None
    runner_error_count: int = 0
    runner_last_error: Optional[str] = None
    mt5_demo_max_lot: Optional[Decimal] = None
    product_type: Optional[str] = "MIS"
    order_variety: Optional[str] = "REGULAR"
    quantity_mode: Optional[str] = "RISK_BASED"
    fixed_quantity: Optional[Decimal] = None
    max_quantity: Optional[Decimal] = None
    max_order_value: Optional[Decimal] = None
    square_off_time: Optional[str] = None
    upstox_order_confirmed: Optional[bool] = False
    tradingview_secret: Optional[str] = None
    webhook_url: str = "/api/v1/webhooks/tradingview"
    example_payload: dict[str, Any] = Field(default_factory=dict)
    last_signal_at: Optional[datetime] = None
    last_heartbeat_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    stopped_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class LiveSignalCreate(LiveBaseModel):
    deployment_id: UUID
    source: str = "MANUAL"
    symbol: Optional[str] = None
    timeframe: Optional[str] = None
    signal_type: str
    side: Optional[str] = None
    price: Optional[Decimal] = None
    candle_time: Optional[datetime] = None
    confidence: Optional[Decimal] = None
    reason: Optional[str] = None
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("source", "signal_type", "side")
    @classmethod
    def normalize_enums(cls, value: Optional[str], info):
        if value is None:
            return value
        value = _upper(value)
        allowed_map = {"source": SIGNAL_SOURCES, "signal_type": SIGNAL_TYPES, "side": POSITION_SIDES}
        allowed = allowed_map[info.field_name]
        if value not in allowed:
            raise ValueError(f"Invalid {info.field_name}. Allowed: {sorted(allowed)}")
        return value


class LiveSignalOut(LiveBaseModel):
    id: UUID
    deployment_id: UUID
    user_id: UUID
    strategy_id: str
    source: str
    symbol: str
    timeframe: str
    signal_type: str
    side: Optional[str] = None
    price: Optional[Decimal] = None
    candle_time: Optional[datetime] = None
    confidence: Optional[Decimal] = None
    reason: Optional[str] = None
    raw_payload: dict[str, Any] = Field(default_factory=dict)
    status: str
    rejection_reason: Optional[str] = None
    created_at: datetime


class BrokerOrderEventOut(LiveBaseModel):
    id: UUID
    broker_provider_code: str
    broker_account_id: Optional[UUID] = None
    deployment_id: Optional[UUID] = None
    broker_order_id: Optional[str] = None
    event_type: str
    raw_payload: dict[str, Any] = Field(default_factory=dict)
    processed: bool = False
    created_at: datetime


class LiveOrderOut(LiveBaseModel):
    id: UUID
    deployment_id: UUID
    signal_id: Optional[UUID] = None
    user_id: UUID
    broker_account_id: Optional[UUID] = None
    broker_order_id: Optional[str] = None
    symbol: str
    side: str
    order_type: str
    action: str = "ENTRY"
    qty: Decimal
    entry_price: Optional[Decimal] = None
    executed_price: Optional[Decimal] = None
    stop_loss: Optional[Decimal] = None
    target: Optional[Decimal] = None
    status: str
    error_message: Optional[str] = None
    raw_response: Optional[dict[str, Any]] = None
    quantity_mode: Optional[str] = None
    requested_lot: Optional[Decimal] = None
    final_lot: Optional[Decimal] = None
    requested_quantity: Optional[Decimal] = None
    final_quantity: Optional[Decimal] = None
    risk_amount: Optional[Decimal] = None
    actual_risk: Optional[Decimal] = None
    instrument_spec_snapshot: Optional[dict[str, Any]] = None
    runtime_config_snapshot: Optional[dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime


class LivePositionOut(LiveBaseModel):
    id: UUID
    deployment_id: UUID
    user_id: UUID
    broker_account_id: Optional[UUID] = None
    broker_position_id: Optional[str] = None
    broker_opened_at: Optional[datetime] = None
    broker_opened_at_raw: Optional[str] = None
    symbol: str
    side: str
    qty: Decimal
    avg_entry_price: Decimal
    current_price: Optional[Decimal] = None
    stop_loss: Optional[Decimal] = None
    target: Optional[Decimal] = None
    unrealized_pnl: Decimal
    realized_pnl: Decimal
    status: str
    opened_at: datetime
    closed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    partial_exit_enabled: Optional[bool] = None
    partial_exit_at_r: Optional[Decimal] = None
    partial_exit_percent: Optional[Decimal] = None
    partial_status: Optional[str] = None
    partial_trigger_price: Optional[Decimal] = None
    planned_runner_size: Optional[Decimal] = None
    planned_close_size: Optional[Decimal] = None
    managed_by: Optional[str] = None


class LiveTradeLogOut(LiveBaseModel):
    id: UUID
    deployment_id: UUID
    user_id: UUID
    event_type: str
    level: str
    message: str
    metadata_json: Optional[dict[str, Any]] = None
    created_at: datetime


class LiveEquityPointOut(LiveBaseModel):
    id: UUID
    deployment_id: UUID
    user_id: UUID
    timestamp: datetime
    equity: Decimal
    balance: Optional[Decimal] = None
    unrealized_pnl: Optional[Decimal] = None
    realized_pnl: Optional[Decimal] = None
    created_at: datetime


class ManualDeploymentSignalIn(LiveBaseModel):
    # Manual order verification submits real broker orders through execute_signal.
    # No HOLD/EXIT, no implicit SL/TP, no silent test-mode fallback.
    signal_type: Optional[str] = None
    signal: Optional[str] = None
    price: Decimal = Field(gt=0)
    stop_loss: Decimal = Field(gt=0)
    target: Decimal = Field(gt=0)
    request_id: UUID
    confirmation: str
    reason: Optional[str] = "Manual broker execution verification"

    @model_validator(mode="after")
    def normalize_signal_field(self):
        value = _upper(self.signal_type or self.signal)
        if value not in {"BUY", "SELL"}:
            raise ValueError("Manual entry must be BUY or SELL")
        if value == "BUY" and not (self.stop_loss < self.price < self.target):
            raise ValueError("BUY requires stop_loss < entry < target")
        if value == "SELL" and not (self.target < self.price < self.stop_loss):
            raise ValueError("SELL requires target < entry < stop_loss")
        self.signal_type = value
        self.signal = value
        return self


class LiveDeploymentSummaryOut(LiveBaseModel):
    status: str
    mode: str
    today_pnl: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    open_positions_count: int
    orders_count_today: int
    signals_count_today: int
    equity: Decimal


class LiveMarketCandleOut(LiveBaseModel):
    id: UUID
    deployment_id: Optional[UUID] = None
    broker_account_id: Optional[UUID] = None
    broker_position_id: Optional[str] = None
    broker_opened_at: Optional[datetime] = None
    broker_opened_at_raw: Optional[str] = None
    symbol: str
    timeframe: str
    candle_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Optional[Decimal] = None
    source: str = "MT5"
    is_closed: bool = True
    created_at: datetime
    updated_at: datetime


class LiveCandleSnapshotOut(LiveBaseModel):
    source: str = "MT5"
    symbol: str
    timeframe: str
    stored_count: int = 0
    latest_candle_time: Optional[datetime] = None
    latest_close: Optional[Decimal] = None
    candles: list[dict[str, Any]] = Field(default_factory=list)

class RunStrategyOnceIn(LiveBaseModel):
    execute: bool = True


class RunStrategyOnceOut(LiveBaseModel):
    success: bool
    deployment_id: str
    strategy_name: Optional[str] = None
    latest_candle_time: Optional[datetime] = None
    signal: Optional[str] = None
    executed: bool = False
    order_id: Optional[str] = None
    broker_order_id: Optional[str] = None
    signal_id: Optional[str] = None
    duplicate: bool = False
    message: str
    latest_runner_log: Optional[str] = None
    order_status: Optional[str] = None
    error_message: Optional[str] = None
    symbol: Optional[str] = None


class FundedFollowerSpec(LiveBaseModel):
    """One follower account of a FUNDED primary deployment (its own account, profile, phase and risk).

    DYNAMIC (default) uses the follower's own selected profile risk tiers on its own balance; FIXED
    uses funded_fixed_risk_pct, which is required only for FIXED (ignored for DYNAMIC).
    """
    broker_account_id: UUID
    funded_profile_id: UUID
    funded_phase_number: Optional[int] = None
    funded_risk_mode: str = "DYNAMIC"
    funded_fixed_risk_pct: Optional[Decimal] = None
    funded_safety_buffer_pct: Decimal = Decimal("0.05")
    funded_configured_max_risk_pct: Optional[Decimal] = None

    @field_validator("funded_risk_mode", mode="before")
    @classmethod
    def validate_follower_risk_mode(cls, value):
        value = _upper(value or "DYNAMIC")
        if value not in FUNDED_RISK_MODES:
            raise ValueError(f"Invalid funded_risk_mode. Allowed: {sorted(FUNDED_RISK_MODES)}")
        return value

    @model_validator(mode="after")
    def drop_fixed_for_dynamic(self):
        # FIXED range is reported per follower by spec_reasons (one bad draft never fails the batch).
        if self.funded_risk_mode != "FIXED":
            self.funded_fixed_risk_pct = None  # DYNAMIC: risk comes from the follower's own profile tiers
        return self


class FundedFollowersUpdate(LiveBaseModel):
    """The complete follower list of a FUNDED primary deployment, saved as one unit ([] removes all)."""
    followers: list[FundedFollowerSpec] = Field(default_factory=list, max_length=20)
