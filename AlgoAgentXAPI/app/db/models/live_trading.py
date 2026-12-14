from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func, text

from ..base import Base


class BrokerProvider(Base):
    __tablename__ = "broker_providers"
    __table_args__ = (
        UniqueConstraint("code", name="uq_broker_providers_code"),
        Index("idx_broker_providers_enabled", "is_enabled"),
        Index("idx_broker_providers_market", "market_type"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    code = Column(String(50), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    display_name = Column(String(255), nullable=True)
    market_type = Column(String(50), nullable=False, server_default="MULTI")
    broker_category = Column(String(80), nullable=False, server_default="Cloud Broker")
    auth_type = Column(String(50), nullable=False, server_default="PASSWORD")
    supports_paper = Column(Boolean, nullable=False, server_default="true")
    supports_demo = Column(Boolean, nullable=False, server_default="false")
    supports_live = Column(Boolean, nullable=False, server_default="false")
    supports_market_data = Column(Boolean, nullable=False, server_default="false")
    supports_orders = Column(Boolean, nullable=False, server_default="false")
    supports_websocket = Column(Boolean, nullable=False, server_default="false")
    is_enabled = Column(Boolean, nullable=False, server_default="true", index=True)
    is_live_enabled = Column(Boolean, nullable=False, server_default="false")
    admin_notes = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    setup_mode = Column(String(50), nullable=False, server_default="COMING_SOON")
    config_schema = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class BrokerOAuthState(Base):
    __tablename__ = "broker_oauth_states"
    __table_args__ = (
        UniqueConstraint("state", name="uq_broker_oauth_states_state"),
        Index("idx_broker_oauth_states_user_provider", "user_id", "broker_provider_code"),
        Index("idx_broker_oauth_states_account", "broker_account_id"),
        Index("idx_broker_oauth_states_expires", "expires_at"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_provider_code = Column(String(50), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=True, index=True)
    state = Column(String(255), nullable=False, unique=True, index=True)
    redirect_after = Column(String(500), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user = relationship("User", lazy="joined")
    broker_account = relationship("BrokerAccount", lazy="joined")


class BrokerAccount(Base):
    __tablename__ = "broker_accounts"
    __table_args__ = (
        Index("idx_broker_accounts_user_status", "user_id", "status"),
        Index("idx_broker_accounts_user_mode", "user_id", "mode"),
        # Target of funded_broker_account_states' composite (account, owner) foreign key.
        UniqueConstraint("id", "user_id", name="uq_broker_accounts_id_user"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_provider_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_providers.id", ondelete="SET NULL"), nullable=True, index=True)
    broker_name = Column(String(50), nullable=False, server_default="MT5")
    broker_code = Column(String(50), nullable=True, index=True)
    auth_type = Column(String(50), nullable=True)
    account_label = Column(String(255), nullable=False)
    mode = Column(String(20), nullable=False, server_default="DEMO", index=True)
    status = Column(String(30), nullable=False, server_default="DISCONNECTED", index=True)
    server_name = Column(String(255), nullable=True)
    login_id = Column(String(255), nullable=True)
    oauth_client_id = Column(String(255), nullable=True)
    encrypted_client_secret = Column(Text, nullable=True)
    encrypted_api_key = Column(Text, nullable=True)
    encrypted_api_secret = Column(Text, nullable=True)
    encrypted_api_passphrase = Column(Text, nullable=True)
    oauth_redirect_uri = Column(String(1000), nullable=True)
    encrypted_password = Column(Text, nullable=True)
    encrypted_token = Column(Text, nullable=True)
    encrypted_refresh_token = Column(Text, nullable=True)
    token_expires_at = Column(DateTime(timezone=True), nullable=True)
    metadata_json = Column(JSONB, nullable=False, server_default="{}")
    last_connection_result = Column(JSONB, nullable=True)
    last_connected_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    user = relationship("User", lazy="joined")
    broker_provider = relationship("BrokerProvider", lazy="joined")


class MT5Agent(Base):
    __tablename__ = "mt5_agents"
    __table_args__ = (
        Index("idx_mt5_agents_user_account", "user_id", "broker_account_id"),
        Index("idx_mt5_agents_status_heartbeat", "status", "last_heartbeat_at"),
        UniqueConstraint("agent_token_hash", name="uq_mt5_agents_token_hash"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_token_hash = Column(String(128), nullable=False, unique=True, index=True)
    status = Column(String(30), nullable=False, server_default="DISCONNECTED", index=True)
    last_heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    terminal_status = Column(String(50), nullable=True)
    mt5_account_login = Column(String(255), nullable=True)
    server_name = Column(String(255), nullable=True)
    trading_mode = Column(String(20), nullable=False, server_default="DEMO")
    balance = Column(Numeric(18, 4), nullable=True)
    equity = Column(Numeric(18, 4), nullable=True)
    currency = Column(String(20), nullable=True)
    algo_trading_enabled = Column(Boolean, nullable=True)
    agent_version = Column(String(80), nullable=True)
    metadata_json = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    user = relationship("User", lazy="joined")
    broker_account = relationship("BrokerAccount", lazy="joined")


class MT5AgentCommand(Base):
    __tablename__ = "mt5_agent_commands"
    __table_args__ = (
        Index("idx_mt5_agent_commands_agent_status", "agent_id", "status"),
        Index("idx_mt5_agent_commands_account_status", "broker_account_id", "status"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id = Column(PG_UUID(as_uuid=True), ForeignKey("mt5_agents.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    command_type = Column(String(50), nullable=False, server_default="PLACE_ORDER")
    status = Column(String(30), nullable=False, server_default="PENDING", index=True)
    request_payload = Column(JSONB, nullable=False, server_default="{}")
    result_payload = Column(JSONB, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    picked_up_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    agent = relationship("MT5Agent", lazy="joined")
    user = relationship("User", lazy="joined")
    broker_account = relationship("BrokerAccount", lazy="joined")


class BrokerOrderExecutionLog(Base):
    __tablename__ = "broker_order_execution_logs"
    __table_args__ = (
        Index("idx_broker_order_execution_logs_account_created", "broker_account_id", "created_at"),
        Index("idx_broker_order_execution_logs_user_created", "user_id", "created_at"),
        Index("idx_broker_order_execution_logs_provider_status", "broker_provider_code", "status"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_provider_code = Column(String(50), nullable=False, index=True)
    execution_mode = Column(String(20), nullable=False, server_default="DEMO")
    symbol = Column(String(100), nullable=False, index=True)
    side = Column(String(20), nullable=False)
    volume = Column(Numeric(18, 8), nullable=False)
    request_payload = Column(JSONB, nullable=True)
    response_payload = Column(JSONB, nullable=True)
    status = Column(String(30), nullable=False, server_default="PENDING", index=True)
    error_message = Column(Text, nullable=True)
    broker_order_id = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    user = relationship("User", lazy="joined")
    broker_account = relationship("BrokerAccount", lazy="joined")


class BrokerInstrument(Base):
    __tablename__ = "broker_instruments"
    __table_args__ = (
        UniqueConstraint("broker_provider_code", "instrument_key", name="uq_broker_instruments_provider_key"),
        Index("idx_broker_instruments_provider_symbol", "broker_provider_code", "trading_symbol"),
        Index("idx_broker_instruments_search", "broker_provider_code", "exchange", "segment"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    broker_provider_code = Column(String(50), nullable=False, index=True)
    exchange = Column(String(50), nullable=True, index=True)
    trading_symbol = Column(String(100), nullable=False, index=True)
    instrument_key = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=True)
    segment = Column(String(80), nullable=True, index=True)
    lot_size = Column(Integer, nullable=True)
    tick_size = Column(Numeric(18, 8), nullable=True)
    is_active = Column(Boolean, nullable=False, server_default="true", index=True)
    metadata_json = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class StrategyDeployment(Base):
    __tablename__ = "strategy_deployments"
    __table_args__ = (
        Index("idx_strategy_deployments_user_status", "user_id", "status"),
        Index("idx_strategy_deployments_strategy", "strategy_id"),
        Index("idx_strategy_deployments_broker", "broker_account_id"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    strategy_id = Column(String(64), ForeignKey("strategies.id", ondelete="RESTRICT"), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String(255), nullable=False)
    instrument = Column(String(100), nullable=False, index=True)
    broker_symbol = Column(String(255), nullable=True, index=True)
    instrument_key = Column(String(255), nullable=True, index=True)
    exchange = Column(String(50), nullable=True)
    segment = Column(String(80), nullable=True)
    timeframe = Column(String(50), nullable=False)
    mode = Column(String(20), nullable=False, server_default="PAPER", index=True)
    # Broker execution environment stays DEMO/LIVE. Funded behavior is an
    # independent account policy layered on top of broker execution.
    account_policy_type = Column(String(20), nullable=False, server_default="STANDARD", index=True)
    funded_profile_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_account_profiles.id", ondelete="RESTRICT"), nullable=True, index=True)
    funded_profile_snapshot = Column(JSONB, nullable=True)
    funded_risk_plan_snapshot = Column(JSONB, nullable=True)
    funded_risk_mode = Column(String(20), nullable=True)
    funded_fixed_risk_pct = Column(Numeric(18, 10), nullable=True)
    funded_safety_buffer_pct = Column(Numeric(18, 10), nullable=True, server_default="0")
    funded_configured_max_risk_pct = Column(Numeric(18, 10), nullable=True)
    funded_phase_number = Column(Integer, nullable=True)
    funded_attach_mode = Column(String(30), nullable=True)
    funded_initialization_json = Column(JSONB, nullable=True)
    status = Column(String(30), nullable=False, server_default="DRAFT", index=True)
    capital = Column(Numeric(18, 4), nullable=False, server_default="100000")
    risk_per_trade = Column(Numeric(10, 6), nullable=False, server_default="0.01")
    rr_ratio = Column(Numeric(10, 4), nullable=False, server_default="2")
    partial_exit_enabled = Column(Boolean, nullable=False, server_default="false")
    partial_exit_at_r = Column(Numeric(10, 4), nullable=False, server_default="1.0")
    partial_exit_percent = Column(Numeric(10, 6), nullable=False, server_default="0.5")
    price_risk_pct = Column(Numeric(10, 6), nullable=False, server_default="0.002")
    max_daily_loss = Column(Numeric(18, 4), nullable=True)
    max_trades_per_day = Column(Integer, nullable=True)
    max_open_positions = Column(Integer, nullable=False, server_default="1")
    allow_short = Column(Boolean, nullable=False, server_default="true")
    auto_trade_enabled = Column(Boolean, nullable=False, server_default="false")
    auto_runner_enabled = Column(Boolean, nullable=False, server_default="false", index=True)
    # Copy trading is an execution fan-out layer. The primary broker account remains
    # the deployment market-data/strategy source; these targets receive the same trade intent.
    copy_trading_enabled = Column(Boolean, nullable=False, server_default="false", index=True)
    copy_broker_account_ids = Column(JSONB, nullable=False, server_default="[]")
    last_runner_at = Column(DateTime(timezone=True), nullable=True)
    next_run_at = Column(DateTime(timezone=True), nullable=True)
    last_runner_wakeup_at = Column(DateTime(timezone=True), nullable=True)
    last_processed_candle_time = Column(DateTime(timezone=True), nullable=True)
    runner_interval_mode = Column(String(32), nullable=False, server_default="CANDLE_CLOSE")
    broker_delay_seconds = Column(Integer, nullable=False, server_default="1")
    missed_candle_retry_seconds = Column(Integer, nullable=False, server_default="1")
    last_broker_sync_at = Column(DateTime(timezone=True), nullable=True)
    live_sync_enabled = Column(Boolean, nullable=False, server_default="false", index=True)
    live_sync_interval_seconds = Column(Integer, nullable=False, server_default="10")
    last_live_sync_at = Column(DateTime(timezone=True), nullable=True)
    live_sync_error_count = Column(Integer, nullable=False, server_default="0")
    live_sync_last_error = Column(Text, nullable=True)
    live_approved = Column(Boolean, nullable=False, server_default="false", index=True)
    live_approved_at = Column(DateTime(timezone=True), nullable=True)
    runner_error_count = Column(Integer, nullable=False, server_default="0")
    runner_last_error = Column(Text, nullable=True)
    mt5_demo_max_lot = Column(Numeric(18, 8), nullable=True)
    product_type = Column(String(30), nullable=False, server_default="MIS")
    order_variety = Column(String(30), nullable=False, server_default="REGULAR")
    quantity_mode = Column(String(30), nullable=False, server_default="RISK_BASED")
    fixed_quantity = Column(Numeric(18, 8), nullable=True)
    max_quantity = Column(Numeric(18, 8), nullable=True)
    max_order_value = Column(Numeric(18, 4), nullable=True)
    square_off_time = Column(String(20), nullable=True)
    upstox_order_confirmed = Column(Boolean, nullable=False, server_default="false")
    tradingview_secret = Column(String(255), nullable=True)
    last_signal_at = Column(DateTime(timezone=True), nullable=True)
    last_heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    stopped_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    user = relationship("User", lazy="joined")
    strategy = relationship("Strategy", lazy="joined")
    broker_account = relationship("BrokerAccount", lazy="joined")

    @property
    def webhook_url(self) -> str:
        return "/api/v1/webhooks/tradingview"

    @property
    def example_payload(self) -> dict:
        return {
            "secret": self.tradingview_secret or "USER_DEPLOYMENT_SECRET",
            "deployment_id": str(self.id) if self.id else "DEPLOYMENT_ID",
            "symbol": "{{ticker}}",
            "timeframe": "{{interval}}",
            "signal": "BUY",
            "price": "{{close}}",
            "time": "{{time}}",
            "reason": "TradingView alert",
        }


class LiveSignal(Base):
    __tablename__ = "live_signals"
    __table_args__ = (
        Index("idx_live_signals_deployment_created", "deployment_id", "created_at"),
        Index("idx_live_signals_user_created", "user_id", "created_at"),
        Index("idx_live_signals_status", "status"),
        # DB-level idempotency is also created by migration as a partial unique index.
        # Keep this model index for fast duplicate checks in all environments.
        Index("idx_live_engine_signal_idempotency_lookup", "deployment_id", "source", "symbol", "timeframe", "signal_type", "candle_time"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    trace_id = Column(String(160), nullable=True, index=True)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    strategy_id = Column(String(64), ForeignKey("strategies.id", ondelete="RESTRICT"), nullable=False, index=True)
    source = Column(String(30), nullable=False, server_default="MANUAL")
    symbol = Column(String(100), nullable=False, index=True)
    timeframe = Column(String(50), nullable=False)
    signal_type = Column(String(20), nullable=False)
    side = Column(String(20), nullable=True)
    price = Column(Numeric(18, 8), nullable=True)
    candle_time = Column(DateTime(timezone=True), nullable=True)
    confidence = Column(Numeric(10, 6), nullable=True)
    reason = Column(Text, nullable=True)
    raw_payload = Column(JSONB, nullable=False, server_default="{}")
    status = Column(String(30), nullable=False, server_default="RECEIVED", index=True)
    rejection_reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    deployment = relationship("StrategyDeployment", lazy="joined")


class BrokerOrderEvent(Base):
    __tablename__ = "broker_order_events"
    __table_args__ = (
        Index("idx_broker_order_events_provider_created", "broker_provider_code", "created_at"),
        Index("idx_broker_order_events_deployment_created", "deployment_id", "created_at"),
        Index("idx_broker_order_events_order", "broker_order_id"),
        Index("idx_broker_order_events_processed", "processed"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    broker_provider_code = Column(String(50), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="SET NULL"), nullable=True, index=True)
    broker_order_id = Column(String(255), nullable=True, index=True)
    event_type = Column(String(80), nullable=False, index=True)
    raw_payload = Column(JSONB, nullable=False, server_default="{}")
    processed = Column(Boolean, nullable=False, server_default="false", index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    broker_account = relationship("BrokerAccount", lazy="joined")
    deployment = relationship("StrategyDeployment", lazy="joined")


class LiveOrder(Base):
    __tablename__ = "live_orders"
    __table_args__ = (
        Index("idx_live_orders_deployment_created", "deployment_id", "created_at"),
        Index("idx_live_orders_user_status", "user_id", "status"),
        Index("idx_live_orders_signal", "signal_id"),
        Index("idx_live_orders_signal_status", "signal_id", "status"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    trace_id = Column(String(160), nullable=True, index=True)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    broker_order_id = Column(String(255), nullable=True)
    client_order_id = Column(String(255), nullable=True, index=True)
    idempotency_key = Column(String(128), nullable=True, index=True)
    symbol = Column(String(100), nullable=False, index=True)
    side = Column(String(20), nullable=False)
    order_type = Column(String(30), nullable=False, server_default="MARKET")
    action = Column(String(30), nullable=False, server_default="ENTRY", index=True)
    qty = Column(Numeric(18, 8), nullable=False)
    entry_price = Column(Numeric(18, 8), nullable=True)
    executed_price = Column(Numeric(18, 8), nullable=True)
    stop_loss = Column(Numeric(18, 8), nullable=True)
    target = Column(Numeric(18, 8), nullable=True)
    status = Column(String(30), nullable=False, server_default="PENDING", index=True)
    error_message = Column(Text, nullable=True)
    raw_response = Column(JSONB, nullable=True)
    quantity_mode = Column(String(30), nullable=True)
    requested_lot = Column(Numeric(18, 8), nullable=True)
    final_lot = Column(Numeric(18, 8), nullable=True)
    requested_quantity = Column(Numeric(18, 8), nullable=True)
    final_quantity = Column(Numeric(18, 8), nullable=True)
    risk_amount = Column(Numeric(18, 4), nullable=True)
    actual_risk = Column(Numeric(18, 4), nullable=True)
    instrument_spec_snapshot = Column(JSONB, nullable=True)
    runtime_config_snapshot = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LivePosition(Base):
    __tablename__ = "live_positions"
    __table_args__ = (
        Index("idx_live_positions_deployment_status", "deployment_id", "status"),
        Index("idx_live_positions_user_status", "user_id", "status"),
        Index("idx_live_positions_symbol", "symbol"),
        Index("idx_live_positions_broker_position", "deployment_id", "broker_account_id", "broker_position_id"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    broker_position_id = Column(String(255), nullable=True, index=True)
    broker_opened_at = Column(DateTime(timezone=True), nullable=True)
    broker_opened_at_raw = Column(String(100), nullable=True)
    symbol = Column(String(100), nullable=False, index=True)
    side = Column(String(20), nullable=False)
    qty = Column(Numeric(18, 8), nullable=False)
    avg_entry_price = Column(Numeric(18, 8), nullable=False)
    current_price = Column(Numeric(18, 8), nullable=True)
    stop_loss = Column(Numeric(18, 8), nullable=True)
    target = Column(Numeric(18, 8), nullable=True)
    unrealized_pnl = Column(Numeric(18, 4), nullable=False, server_default="0")
    realized_pnl = Column(Numeric(18, 4), nullable=False, server_default="0")
    status = Column(String(30), nullable=False, server_default="OPEN", index=True)
    opened_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LivePositionManagementState(Base):
    __tablename__ = "live_position_management_states"
    __table_args__ = (
        UniqueConstraint("live_position_id", name="uq_live_position_management_position"),
        Index("idx_live_position_mgmt_status", "partial_status"),
        Index("idx_live_position_mgmt_deployment", "deployment_id"),
        Index("idx_live_position_mgmt_account", "broker_account_id"),
        Index("idx_live_position_mgmt_broker_position", "broker_position_id"),
        UniqueConstraint("idempotency_key", name="uq_live_position_management_idempotency"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    live_position_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_positions.id", ondelete="CASCADE"), nullable=False, unique=True)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    entry_order_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_orders.id", ondelete="SET NULL"), nullable=True)
    entry_signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="SET NULL"), nullable=True)
    broker_position_id = Column(String(255), nullable=True, index=True)
    symbol = Column(String(100), nullable=False)
    side = Column(String(20), nullable=False)
    initial_size = Column(Numeric(18, 8), nullable=False)
    initial_entry_price = Column(Numeric(18, 8), nullable=False)
    initial_stop_loss = Column(Numeric(18, 8), nullable=False)
    initial_target = Column(Numeric(18, 8), nullable=True)
    initial_risk_points = Column(Numeric(18, 8), nullable=False)
    quantity_mode = Column(String(30), nullable=False, server_default="LOTS")
    instrument_spec_snapshot = Column(JSONB, nullable=False, server_default="{}")
    runtime_config_snapshot = Column(JSONB, nullable=False, server_default="{}")
    partial_exit_enabled = Column(Boolean, nullable=False, server_default="false")
    partial_exit_at_r = Column(Numeric(10, 4), nullable=False)
    partial_exit_percent = Column(Numeric(10, 6), nullable=False)
    partial_trigger_price = Column(Numeric(18, 8), nullable=True)
    partial_status = Column(String(40), nullable=False, server_default="PENDING", index=True)
    planned_close_size = Column(Numeric(18, 8), nullable=True)
    planned_runner_size = Column(Numeric(18, 8), nullable=True)
    effective_partial_percent = Column(Numeric(18, 8), nullable=True)
    partial_close_order_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_orders.id", ondelete="SET NULL"), nullable=True)
    partial_close_broker_order_id = Column(String(255), nullable=True)
    idempotency_key = Column(String(128), nullable=False)
    trigger_quote_price = Column(Numeric(18, 8), nullable=True)
    trigger_quote_side = Column(String(30), nullable=True)
    triggered_at = Column(DateTime(timezone=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    filled_at = Column(DateTime(timezone=True), nullable=True)
    attempt_count = Column(Integer, nullable=False, server_default="0")
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LiveTradeLog(Base):
    __tablename__ = "live_trade_logs"
    __table_args__ = (
        Index("idx_live_trade_logs_deployment_created", "deployment_id", "created_at"),
        Index("idx_live_trade_logs_user_created", "user_id", "created_at"),
        Index("idx_live_trade_logs_level", "level"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type = Column(String(80), nullable=False, index=True)
    level = Column(String(20), nullable=False, server_default="INFO", index=True)
    message = Column(Text, nullable=False)
    metadata_json = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class LiveEquityPoint(Base):
    __tablename__ = "live_equity_points"
    __table_args__ = (
        Index("idx_live_equity_points_deployment_timestamp", "deployment_id", "timestamp"),
        Index("idx_live_equity_points_user_timestamp", "user_id", "timestamp"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    timestamp = Column(DateTime(timezone=True), nullable=False, index=True)
    equity = Column(Numeric(18, 4), nullable=False)
    balance = Column(Numeric(18, 4), nullable=True)
    unrealized_pnl = Column(Numeric(18, 4), nullable=True)
    realized_pnl = Column(Numeric(18, 4), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class LiveMarketCandle(Base):
    __tablename__ = "live_market_candles"
    __table_args__ = (
        UniqueConstraint("deployment_id", "symbol", "timeframe", "candle_time", name="uq_live_market_candles_dep_symbol_tf_time"),
        Index("idx_live_market_candles_deployment_time", "deployment_id", "candle_time"),
        Index("idx_live_market_candles_symbol_tf_time", "symbol", "timeframe", "candle_time"),
        Index("idx_live_market_candles_broker_time", "broker_account_id", "candle_time"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=True, index=True)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    symbol = Column(String(100), nullable=False, index=True)
    timeframe = Column(String(50), nullable=False, index=True)
    candle_time = Column(DateTime(timezone=True), nullable=False, index=True)
    open = Column(Numeric(18, 8), nullable=False)
    high = Column(Numeric(18, 8), nullable=False)
    low = Column(Numeric(18, 8), nullable=False)
    close = Column(Numeric(18, 8), nullable=False)
    volume = Column(Numeric(18, 8), nullable=True)
    source = Column(String(30), nullable=False, server_default="MT5")
    is_closed = Column(Boolean, nullable=False, server_default="true")
    raw_payload = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    deployment = relationship("StrategyDeployment", lazy="joined")
    broker_account = relationship("BrokerAccount", lazy="joined")


class LiveExecutionTrace(Base):
    """End-to-end T0-T17 timing for one deployment/candle cycle."""

    __tablename__ = "live_execution_traces"
    __table_args__ = (
        UniqueConstraint("deployment_id", "candle_open_time", name="uq_live_execution_trace_deployment_candle"),
        UniqueConstraint("trace_id", name="uq_live_execution_traces_trace_id"),
        Index("idx_live_execution_traces_deployment_created", "deployment_id", "created_at"),
        Index("idx_live_execution_traces_deployment_close", "deployment_id", "expected_close_at"),
        Index("idx_live_execution_traces_status", "status"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    trace_id = Column(String(160), nullable=False)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="SET NULL"), nullable=True)
    signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="SET NULL"), nullable=True)
    order_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_orders.id", ondelete="SET NULL"), nullable=True)
    candle_open_time = Column(DateTime(timezone=True), nullable=False)
    expected_close_at = Column(DateTime(timezone=True), nullable=False)
    provider = Column(String(50), nullable=False, server_default="CTRADER")
    environment = Column(String(20), nullable=True)
    symbol = Column(String(100), nullable=False)
    timeframe = Column(String(50), nullable=False)
    source = Column(String(80), nullable=True)
    status = Column(String(40), nullable=False, server_default="STARTED")
    signal_type = Column(String(20), nullable=True)
    error_message = Column(Text, nullable=True)

    t0_expected_close_at = Column(DateTime(timezone=True), nullable=False)
    t1_broker_event_received_at = Column(DateTime(timezone=True), nullable=True)
    t2_candle_normalized_at = Column(DateTime(timezone=True), nullable=True)
    t3_candle_db_commit_at = Column(DateTime(timezone=True), nullable=True)
    t4_redis_event_published_at = Column(DateTime(timezone=True), nullable=True)
    t5_strategy_event_received_at = Column(DateTime(timezone=True), nullable=True)
    t6_strategy_started_at = Column(DateTime(timezone=True), nullable=True)
    t7_strategy_finished_at = Column(DateTime(timezone=True), nullable=True)
    t8_signal_persisted_at = Column(DateTime(timezone=True), nullable=True)
    t9_execution_started_at = Column(DateTime(timezone=True), nullable=True)
    t10_risk_checks_finished_at = Column(DateTime(timezone=True), nullable=True)
    t11_order_request_queued_at = Column(DateTime(timezone=True), nullable=True)
    t12_order_request_sent_at = Column(DateTime(timezone=True), nullable=True)
    t13_broker_order_accepted_at = Column(DateTime(timezone=True), nullable=True)
    t14_broker_fill_received_at = Column(DateTime(timezone=True), nullable=True)
    t15_local_order_updated_at = Column(DateTime(timezone=True), nullable=True)
    t16_local_position_updated_at = Column(DateTime(timezone=True), nullable=True)
    t17_ui_event_published_at = Column(DateTime(timezone=True), nullable=True)

    metrics_json = Column(JSONB, nullable=False, server_default="{}")
    perf_json = Column(JSONB, nullable=False, server_default="{}")
    metadata_json = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    deployment = relationship("StrategyDeployment", lazy="joined")
    broker_account = relationship("BrokerAccount", lazy="joined")


class LiveBrokerOrderIntent(Base):
    """Committed cTrader send reservation; protects ambiguous crash/retry cases."""

    __tablename__ = "live_broker_order_intents"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_live_broker_order_intents_key"),
        Index("idx_live_broker_order_intents_deployment_created", "deployment_id", "created_at"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    idempotency_key = Column(String(128), nullable=False)
    client_order_id = Column(String(50), nullable=False)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="SET NULL"), nullable=True)
    action = Column(String(30), nullable=False)
    status = Column(String(30), nullable=False, server_default="RESERVED")
    result_json = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class AdminLiveAction(Base):
    __tablename__ = "admin_live_actions"
    __table_args__ = (
        Index("idx_admin_live_actions_deployment_created", "deployment_id", "created_at"),
        Index("idx_admin_live_actions_admin_created", "admin_user_id", "created_at"),
        Index("idx_admin_live_actions_action", "action"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    admin_user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    action = Column(String(80), nullable=False, index=True)
    reason = Column(Text, nullable=True)
    metadata_json = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    admin_user = relationship("User", lazy="joined")
    deployment = relationship("StrategyDeployment", lazy="joined")



class PlatformTradingSettings(Base):
    __tablename__ = "platform_trading_settings"
    # Singleton: a unique index on a constant expression allows at most ONE row, so concurrent API
    # and worker processes can never create a second settings row (and a second kill switch).
    __table_args__ = (
        Index("uq_platform_trading_settings_singleton", text("(true)"), unique=True),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    paper_trading_enabled = Column(Boolean, nullable=False, server_default="true")
    demo_trading_enabled = Column(Boolean, nullable=False, server_default="true")
    live_trading_enabled = Column(Boolean, nullable=False, server_default="false")
    global_kill_switch = Column(Boolean, nullable=False, server_default="false")
    max_global_demo_orders_per_day = Column(Integer, nullable=True)
    max_user_demo_orders_per_day = Column(Integer, nullable=True)
    upstox_order_execution_enabled = Column(Boolean, nullable=False, server_default="false")
    broker_auto_sync_enabled = Column(Boolean, nullable=False, server_default="true")
    min_broker_sync_interval_seconds = Column(Integer, nullable=False, server_default="1")
    default_broker_sync_interval_seconds = Column(Integer, nullable=False, server_default="10")
    max_broker_sync_interval_seconds = Column(Integer, nullable=False, server_default="300")
    updated_by = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    updated_by_user = relationship("User", lazy="joined")


# --------------------------------------------------------------------------- Funded copy trading (Phase 5)

FUNDED_COPY_DISPATCH_STATUSES = (
    "PENDING",    # durable intent created with the source signal; not started
    "RUNNING",    # claimed by one worker (lease); follower execution in progress
    "RETRY",      # failed before any possible broker submission; retried until the signal deadline
    "SUBMITTED",  # follower order sent/acknowledged/filled (its own LiveOrder/reservation is the truth)
    "UNKNOWN",    # submission outcome ambiguous: reservation stays held, never resent blindly
    "REJECTED",   # follower's own risk/guard/broker rejected it (final for this signal)
    "SKIPPED",    # follower not eligible at dispatch time (lock, readiness, mapping) - final
    "EXPIRED",    # signal deadline passed before it could run - never executed late
    "FAILED",     # unexpected error before submission and no time left
)
FUNDED_COPY_OPEN_DISPATCH = ("PENDING", "RUNNING", "RETRY")


class FundedCopyFollower(Base):
    """One follower broker account of a FUNDED primary deployment, with its own funded risk setup.

    A follower is configuration only: it never has a StrategyDeployment, runner or signal engine of
    its own. Column names match StrategyDeployment's funded_* columns on purpose, so the same funded
    guard/account-state code reads either. Account money state lives only in FundedBrokerAccountState.
    Separate from StrategyDeployment.copy_broker_account_ids (Standard copy trading, unchanged).
    """
    __tablename__ = "funded_copy_followers"
    __table_args__ = (
        UniqueConstraint("source_deployment_id", "broker_account_id", name="uq_funded_copy_followers_source_account"),
        UniqueConstraint("source_deployment_id", "target_deployment_id", name="uq_funded_copy_followers_pair"),
        UniqueConstraint("target_deployment_id", name="uq_funded_copy_followers_target"),
        Index("idx_funded_copy_followers_source", "source_deployment_id", "enabled"),
        Index("idx_funded_copy_followers_account", "broker_account_id", "enabled"),
        CheckConstraint("funded_risk_mode IN ('DYNAMIC', 'FIXED')", name="ck_funded_copy_followers_risk_mode"),
        CheckConstraint("source_deployment_id <> target_deployment_id", name="ck_funded_copy_followers_not_self"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    source_deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False)
    funded_profile_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_account_profiles.id", ondelete="RESTRICT"), nullable=False)
    funded_phase_number = Column(Integer, nullable=True)
    funded_profile_snapshot = Column(JSONB, nullable=True)
    funded_risk_plan_snapshot = Column(JSONB, nullable=True)
    funded_risk_mode = Column(String(20), nullable=False, server_default="DYNAMIC")
    funded_fixed_risk_pct = Column(Numeric(18, 10), nullable=True)
    funded_safety_buffer_pct = Column(Numeric(18, 10), nullable=False, server_default="0.05")
    funded_configured_max_risk_pct = Column(Numeric(18, 10), nullable=True)
    funded_initialization_json = Column(JSONB, nullable=True)
    # Follower deployment created by the retired cloning workflow (reference only, never executed).
    target_deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="SET NULL"), nullable=True)
    enabled = Column(Boolean, nullable=False, server_default="true")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class FundedCopyDispatch(Base):
    """Durable per-signal / per-follower-account dispatch record (survives worker restarts)."""
    __tablename__ = "funded_copy_dispatches"
    __table_args__ = (
        UniqueConstraint("source_deployment_id", "signal_id", "target_broker_account_id",
                         name="uq_funded_copy_dispatches_source_signal_account"),
        UniqueConstraint("signal_id", "target_deployment_id", name="uq_funded_copy_dispatches_signal_target"),
        Index("idx_funded_copy_dispatches_due", "status", "next_attempt_at"),
        Index("idx_funded_copy_dispatches_target", "target_deployment_id", "created_at"),
        Index("idx_funded_copy_dispatches_source", "source_deployment_id", "created_at"),
        CheckConstraint("status IN ('PENDING', 'RUNNING', 'RETRY', 'SUBMITTED', 'UNKNOWN', 'REJECTED', 'SKIPPED', "
                        "'EXPIRED', 'FAILED')", name="ck_funded_copy_dispatches_status"),
        CheckConstraint("signal_type IN ('BUY', 'SELL', 'EXIT')", name="ck_funded_copy_dispatches_signal_type"),
        CheckConstraint("attempts >= 0", name="ck_funded_copy_dispatches_attempts"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="CASCADE"), nullable=False)
    source_deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    target_deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="SET NULL"), nullable=True)  # legacy rows only
    target_broker_account_id = Column(PG_UUID(as_uuid=True), nullable=True)
    signal_type = Column(String(10), nullable=False)
    status = Column(String(20), nullable=False, server_default="PENDING")
    attempts = Column(Integer, nullable=False, server_default="0")
    deadline_at = Column(DateTime(timezone=True), nullable=True)   # NULL only for EXIT (risk-reducing, no expiry)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    lease_owner = Column(String(120), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)
    client_order_id = Column(String(128), nullable=True)
    live_order_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_orders.id", ondelete="SET NULL"), nullable=True)
    broker_order_id = Column(String(255), nullable=True)
    reason = Column(Text, nullable=True)
    result_json = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
