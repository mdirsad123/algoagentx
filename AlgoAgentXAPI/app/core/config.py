from pydantic_settings import BaseSettings
from pydantic import Field, ConfigDict, validator
from typing import Optional, List
import os
import sys
import logging

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    # Database
    database_url: str = "postgresql+asyncpg://algo_user:algo_password@localhost:5432/algo_db"
    db_pool_size: int = Field(default=3, description="Per-process SQLAlchemy pool size")
    db_max_overflow: int = Field(default=2, description="Per-process SQLAlchemy max overflow connections")
    db_pool_timeout_seconds: int = Field(default=10, description="Seconds to wait for a pooled DB connection")
    db_connect_timeout_seconds: int = Field(default=10, description="Seconds to wait for a new PostgreSQL connection")
    
    # Environment detection - supports both 'env' and 'ENVIRONMENT' variables
    env: str = Field(default="development", description="Environment: development, staging, production")

    # Redis (for Celery) - Support multiple configuration methods
    redis_url: str = "redis://localhost:6379/0"
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0

    # JWT
    jwt_secret_key: str = "T2kiob1GPcJwNYBhAwvNE8kr1tJaQgH4"
    jwt_refresh_token_key: str = "lM0Y9gpK1TSzpreSDJgrjqnXY9qOvog5"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440
    remember_me_expire_days: int = 30

    # Google OAuth / auth hardening
    google_auth_enabled: bool = False
    google_client_id: str = ""
    google_allowed_email_domain: str = ""
    google_admin_login_enabled: bool = False
    frontend_url: str = "http://localhost:3000"
    password_reset_token_minutes: int = 30

    # Admin email OTP login security
    admin_otp_enabled: bool = True
    admin_otp_expire_minutes: int = 10
    admin_otp_max_attempts: int = 5
    admin_otp_resend_cooldown_seconds: int = 60

    # SMTP / Email notifications (do not hardcode credentials; use .env)
    smtp_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""
    smtp_from_name: str = "AlgoAgentX"
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_seconds: int = 10
    # Backward compatibility for older modules/env names
    smtp_email: str = ""
    admin_notify_emails: str = ""  # Comma-separated list of admin emails

    # Base URL
    base_url: str = "http://localhost:4000"
    api_base_url: str = "http://localhost:8000"
    public_api_base_url: str = "http://localhost:8000"
    broker_redirect_base_url: str = "http://localhost:8000"

    # Auth
    auth_service_url: Optional[str] = None  # For centralized auth if needed

    # Upstox OAuth Configuration
    upstox_client_id: Optional[str] = None
    upstox_client_secret: Optional[str] = None
    upstox_redirect_uri: Optional[str] = None

    # cTrader Open API OAuth Configuration
    ctrader_client_id: Optional[str] = None
    ctrader_client_secret: Optional[str] = None
    ctrader_redirect_uri: Optional[str] = None
    ctrader_env: str = "demo"
    ctrader_oauth_authorize_url: str = "https://openapi.ctrader.com/apps/auth"
    ctrader_oauth_token_url: str = "https://openapi.ctrader.com/apps/token"
    # Optional REST-compatible endpoints for account/symbol sync. cTrader Open API trading data is primarily protobuf/TCP; set these if using a REST bridge/proxy.
    ctrader_accounts_url: Optional[str] = None
    ctrader_account_info_url: Optional[str] = None
    ctrader_symbols_url: Optional[str] = None
    # Optional REST-compatible endpoint/bridge for safe cTrader DEMO order execution.
    # cTrader Open API order routing is protobuf/TCP; keep this unset until a verified bridge/transport is configured.
    ctrader_demo_order_url: Optional[str] = None
    ctrader_demo_trading_enabled: bool = True
    ctrader_live_trading_enabled: bool = False
    live_approval_strict_market_scope: bool = Field(default=False, description="When true, live approval approved_markets restrict deployment instruments/markets")

    # MT5 execution architecture
    # AGENT is the production-safe default. LOCAL is only for Windows development where MetaTrader5 is installed beside the API.
    mt5_execution_mode: str = Field(default="AGENT", description="MT5 execution mode: AGENT or LOCAL")
    mt5_agent_heartbeat_stale_seconds: int = Field(default=90, description="Seconds after which an MT5 agent heartbeat is considered stale")

    # Live auto strategy runner
    live_runner_enabled: bool = Field(default=True, description="Enable background live strategy auto runner")
    live_runner_interval_seconds: int = Field(default=1, description="Auto runner scheduler scan interval in seconds; 1s keeps candle-close execution latency low")
    live_broker_sync_enabled: bool = Field(default=True, description="Enable background broker auto sync loop")
    live_broker_sync_loop_seconds: int = Field(default=5, description="Broker auto sync scheduler loop interval in seconds")

    # Event-driven live trading pipeline. These flags default to the legacy
    # scheduler so a deployment can be rolled forward (or back) without a code
    # change. Dedicated Docker workers refuse to do work unless their matching
    # flag is enabled.
    live_event_pipeline_enabled: bool = Field(default=False, description="Enable the Redis-stream live trading pipeline")
    live_market_worker_enabled: bool = Field(default=False, description="Enable persistent cTrader market-data worker")
    live_strategy_stream_enabled: bool = Field(default=False, description="Enable Redis Stream strategy worker")
    live_reconcile_worker_enabled: bool = Field(default=False, description="Enable dedicated slow broker reconciliation worker")
    ctrader_persistent_connection_enabled: bool = Field(default=False, description="Route cTrader market/order traffic through persistent sessions")
    live_legacy_runner_enabled: bool = Field(default=True, description="Keep the legacy scheduler available for rollback")
    live_tradelocker_candle_worker_enabled: bool = Field(default=False, description="Independent TradeLocker broker candle polling")
    live_copy_trading_enabled: bool = Field(default=True, description="Master kill switch for deployment copy-trading fan-out")
    live_copy_max_concurrency: int = Field(default=1, ge=1, le=16, description="Concurrent account-isolated copy execution tasks")
    live_copy_max_age_after_primary_seconds: int = Field(default=180, ge=10, le=1800, description="Per-copy account deadline measured from confirmed primary order; independent of candle calculation latency")
    live_copy_fill_followup_seconds: int = Field(default=600, ge=30, le=1800, description="Maximum time since primary broker submission in which reconciliation may fan out a newly filled entry")
    live_copy_max_age_after_close_seconds: int = Field(default=60, ge=1, le=300, description="Copy entries expire relative to original candle close; never replay")

    live_candle_stream: str = Field(default="live:candle_closed", description="Redis Stream for closed-candle events")
    live_order_request_stream: str = Field(default="live:ctrader_order_requests", description="Redis Stream for persistent cTrader order requests")
    live_strategy_consumer_group: str = Field(default="live-strategy-runners", description="Closed-candle strategy consumer group")
    live_order_consumer_group: str = Field(default="live-ctrader-order-gateway", description="cTrader order gateway consumer group")
    live_stream_maxlen: int = Field(default=100000, description="Approximate max Redis Stream length")
    live_worker_concurrency: int = Field(default=2, description="Maximum concurrently processed deployment events; keep low for live stability")
    live_pending_reclaim_idle_ms: int = Field(default=30000, description="Minimum idle time before reclaiming pending stream entries")
    live_worker_health_ttl_seconds: int = Field(default=90, description="Worker health heartbeat TTL; tolerates short Redis/network stalls")
    live_order_dedupe_ttl_seconds: int = Field(default=86400, description="TTL for atomic external-order claims/results")

    live_candle_fallback_first_seconds: int = Field(default=3, description="First missing-candle recovery delay")
    live_candle_fallback_second_seconds: int = Field(default=8, description="Second missing-candle recovery delay")
    live_market_deployment_scan_seconds: int = Field(default=15, description="Seconds between active deployment registry refreshes")
    live_market_bootstrap_candles: int = Field(default=1000, description="Initial cTrader closed-candle bootstrap count")
    live_market_backfill_candles: int = Field(default=5, description="Small reconnect/watchdog backfill count")
    live_strategy_cprofile_enabled: bool = Field(default=False, description="Opt-in strategy generate cProfile logging; adds CPU overhead")
    live_legacy_runner_processes: int = Field(default=1, ge=1, le=32, description="Independent strategy runner processes in one Docker service; no per-strategy worker")
    live_incremental_no_live_full_history: bool = Field(default=False, description="Optional strict mode: hold nonincremental DEMO/LIVE deployments instead of replaying 80K every candle")
    live_incremental_enabled: bool = Field(default=False, description="Allow only parity-verified strategies implementing incremental v1; default off")
    # Requires independent 80K real-broker parity approval, a pinned active DB
    # source SHA and global incremental flag. No database source mutation.
    # Generic adapter runtime controls. These enable a registry, NOT automatic
    # conversion of an arbitrary full-history strategy into an incremental one.
    live_incremental_adapter_enabled: bool = Field(default=False, description="Enable registered source-pinned incremental adapters")
    live_incremental_monitor_only: bool = Field(default=True, description="Registered adapters only calculate signals, never submit orders")
    live_incremental_parity_approved: bool = Field(default=False, description="Operator declaration AFTER exact broker parity evidence")
    live_incremental_authorized_source_sha256: str = Field(default="", description="DEPRECATED/ignored: source matching is automatic against bundled immutable adapter fingerprints")
    live_incremental_max_advances: int = Field(default=48, description="Bounded cold rebase interval for any registered adapter")
    live_incremental_require_adapter_instruments: str = Field(default="", description="Comma-separated DEMO instruments held (no orders) if an approved incremental adapter is not selected")
    live_v932_hybrid_monitor_enabled: bool = Field(default=False, description="DEPRECATED/ignored: use LIVE_INCREMENTAL_MONITOR_ONLY; unverified Gold adapters independently remain monitor-only")
    live_v64_hybrid_enabled: bool = Field(default=False, description="Opt-in hybrid DEMO runner, disabled by default")
    live_v64_hybrid_monitor_only: bool = Field(default=False, description="Research mode: hybrid evaluation and signals only; NEVER broker order submission")
    live_v64_hybrid_max_advances: int = Field(default=48, description="Cold rebase interval for experimental hybrid; bounded 1..288")
    live_v64_hybrid_parity_approved: bool = Field(default=False, description="Human reviewed source/parameters/broker rolling-parity report")
    live_v64_hybrid_authorized_source_sha256: str = Field(default="", description="DEPRECATED/ignored: V6.4 frozen source fingerprint is enforced automatically")
    live_runner_sequential_catchup_enabled: bool = Field(default=False, description="Process queued DEMO monitor-only candles oldest first; block when a broker candle is absent")
    live_tradelocker_gap_backfill_enabled: bool = Field(default=True, description="Read-only gap detection plus bounded TradeLocker history refetch; does not place orders")
    live_tradelocker_session_gap_resume_enabled: bool = Field(default=False, description="TradeLocker DEMO/LIVE: resume after two matching broker-history snapshots confirm long no-bar interval")
    live_runner_demo_observed_gap_resume_enabled: bool = Field(default=False, description="TradeLocker DEMO/LIVE M5: enable broker-calendar-verified cold gap recovery; ordinary observed history alone is NOT proof of closure")
    live_runner_demo_observed_gap_min_missing_bars: int = Field(default=6, description="Minimum absent M5 candle slots for DEMO broker-observed continuation; short holes remain blocked")
    live_tradelocker_session_gap_min_missing_bars: int = Field(default=6, description="Never classify a 1-5 missing M5 bar run as a session closure")
    # Per-timeframe candle-boundary polling, not per-second REST requests.
    live_tradelocker_boundary_poll_enabled: bool = Field(default=True, description="Poll TradeLocker at candle boundaries; reduce empty-history calls on session breaks and weekends")
    live_tradelocker_fast_empty_retries: int = Field(default=2, description="Short retry attempts at +8 seconds when a just-closed candle is late; then defer to next timeframe boundary")
    live_tradelocker_empty_retry_seconds: int = Field(default=8, description="Seconds between limited fast retries just after candle close")
    live_tradelocker_idle_boundary_grace_seconds: int = Field(default=10, description="After sustained market pause poll at M5 close +10s rather than +2s to catch broker candle publication")
    live_tradelocker_registry_refresh_seconds: int = Field(default=15, description="Seconds between DB discovery scans for TradeLocker deployments")
    live_tradelocker_poll_concurrency: int = Field(default=4, ge=1, le=32, description="Bounded concurrent TradeLocker candle polls; each deployment is isolated in its own task")
    live_tradelocker_fetch_max_attempts: int = Field(default=3, ge=1, le=10, description="Bounded fetch-error retries per candle bucket before deferring to the next boundary")
    live_tradelocker_gap_backfill_max_attempts: int = Field(default=3, ge=1, le=10, description="Bounded broker history refetches per missing candle")
    live_tradelocker_session_aware_polling_enabled: bool = Field(default=True, description="Sleep through broker-calendar-VERIFIED closed sessions; unknown/open sessions keep boundary polling")
    live_tradelocker_rates_reuse_seconds: float = Field(default=2.0, ge=0, le=10, description="Reuse an identical just-completed TradeLocker history response (same account/symbol/timeframe)")
    live_tradelocker_gap_backfill_max_bars: int = Field(default=6000, ge=120, le=30000, description="Upper bound of broker bars paginated per missing-candle refetch; larger gaps stay fail-closed")
    live_tradelocker_session_calendar_ttl_seconds: int = Field(default=3600, ge=300, le=21600, description="Broker session calendar cache lifetime")
    live_tradelocker_session_revalidate_seconds: int = Field(default=900, ge=60, le=3600, description="Maximum sleep inside a verified closed session before re-probing the broker")
    live_account_execution_lock_enabled: bool = Field(default=True, description="Serialize primary/copy executions per broker account (risk checks, reservation, submission)")
    live_account_execution_lock_wait_seconds: float = Field(default=20.0, ge=0, le=120, description="Bounded wait for another execution on the same account; capped by the order deadline")
    live_runner_dispatch_concurrency: int = Field(default=4, ge=1, le=32, description="Isolated per-deployment runner tasks per process; 1 restores the sequential scan")
    live_strategy_generate_offload_enabled: bool = Field(default=True, description="Run strategy generate() on a dedicated executor so the scheduler loop stays responsive")
    live_strategy_generate_threads: int = Field(default=1, ge=1, le=8, description="Executor threads for generate(); 1 keeps strategy CPU work serialized")
    live_account_snapshot_enabled: bool = Field(default=True, description="Background timestamped broker balance/equity snapshot in the reconcile worker")
    live_account_snapshot_interval_seconds: int = Field(default=60, ge=15, le=900, description="Per-account broker account snapshot cadence")
    live_account_snapshot_stale_seconds: int = Field(default=300, ge=30, le=3600, description="Account snapshot age after which the UI labels values stale")
    live_trading_day_timezone: str = Field(default="UTC", description="Default IANA timezone for local Today PnL day boundary when the broker does not report its own trading day")
    live_runner_dedicated_candle_idle_enabled: bool = Field(default=True, description="Avoid strategy-runner DB/log retry storms when dedicated TradeLocker ingestion has no new closed candle")
    live_runner_dedicated_candle_probe_seconds: int = Field(default=5, description="DB-only runner recheck interval immediately after a new candle boundary")
    live_runner_dedicated_candle_fast_probes: int = Field(default=3, description="Number of DB-only checks before slow DB-only probing")
    live_runner_dedicated_candle_max_idle_probe_seconds: int = Field(default=30, description="Maximum DB-only runner sleep to notice late candle ingestion without an M5-wide delay")

    live_runner_stale_order_guard_enabled: bool = Field(default=False, description="Opt-in fail-closed broker-order guard for late candle evaluations")
    live_runner_max_order_age_after_close_seconds: int = Field(default=60, description="When stale guard enabled, max seconds from candle close to order decision")
    live_strategy_history_default_bars: int = Field(default=80000, description="Default closed-candle history passed to live dynamic strategies")
    live_strategy_history_override_bars: int = Field(
        default=0,
        description=(
            "Optional temporary live-history override. 0 keeps the strategy-specific "
            "requirement; a positive value forces that many bars for stability testing."
        ),
    )
    live_strategy_history_max_bars: int = Field(default=200000, description="Hard cap for per-strategy live history loading/backfill")
    live_strategy_history_page_size: int = Field(default=1000, description="Per-request cTrader trendbar page size")
    live_strategy_history_chunk_bars: int = Field(default=5000, description="Bars fetched per history-worker broker session before DB commit/progress")

    ctrader_heartbeat_seconds: int = Field(default=8, description="Persistent cTrader application heartbeat interval")
    ctrader_request_timeout_seconds: int = Field(default=15, description="Persistent cTrader request timeout")
    ctrader_order_timeout_seconds: int = Field(default=15, description="Persistent cTrader order acknowledgement/fill timeout")
    ctrader_metadata_cache_seconds: int = Field(default=3600, description="cTrader full-symbol metadata cache TTL")

    broker_state_max_age_seconds: int = Field(default=3, description="Maximum cached broker-state age on the cTrader hot path")
    live_reconcile_interval_seconds: int = Field(default=30, description="Dedicated broker reconciliation interval")
    live_position_manager_worker_enabled: bool = Field(default=False, description="Enable durable post-entry partial-exit manager")
    live_position_manager_broker_send_enabled: bool = Field(default=False, description="Allow position manager to send real broker partial-close commands")
    live_position_manager_demo_only: bool = Field(default=True, description="Restrict partial-close sending to DEMO broker accounts")
    live_position_manager_quote_max_age_seconds: int = Field(default=2, description="Maximum executable quote age for partial-exit trigger")
    live_position_manager_recovery_scan_seconds: int = Field(default=5, description="Seconds between durable management recovery scans")
    live_latency_trace_enabled: bool = Field(default=True, description="Collect and persist T0-T17 live execution traces")
    live_latency_trace_retention_days: int = Field(default=30, description="Detailed live trace retention window")

    # Real-time alerting / Telegram (Phase 1)
    telegram_bot_token: str = ""
    telegram_default_chat_id: str = ""
    telegram_timeout_seconds: int = 10

    # Twilio WhatsApp alert delivery (small post-Phase-2A enhancement).
    # Values are loaded from environment variables; never hard-code production credentials.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_whatsapp_number: str = ""
    twilio_to_whatsapp_number: str = ""
    # Legacy single template SID (kept for backwards compatibility).
    twilio_content_sid: str = ""
    # Recommended Phase 2B templates: one for approach alerts and one for reached/triggered alerts.
    twilio_content_sid_approaching: str = ""
    twilio_content_sid_triggered: str = ""
    twilio_timeout_seconds: int = 10

    alert_worker_heartbeat_ttl_seconds: int = 30
    alert_feed_stale_seconds: int = 15
    alert_quote_poll_interval_ms: int = 250

    # Razorpay Payment Configuration
    razorpay_key_id: Optional[str] = None
    razorpay_key_secret: Optional[str] = None
    razorpay_webhook_secret: Optional[str] = None

    # Credit top-up configuration
    credits_allow_custom_topup: bool = True
    credits_min_custom_topup: int = 1
    credits_max_custom_topup: int = 100000
    credits_topup_packs_json: Optional[str] = None

    # CORS Configuration
    web_origin: str = Field(default="http://localhost:3000", description="Allowed web origin for CORS")

    # Security Headers
    hsts_max_age: int = Field(default=31536000, description="HSTS max age in seconds")
    hsts_include_subdomains: bool = Field(default=True, description="Include subdomains in HSTS")
    hsts_preload: bool = Field(default=True, description="Preload HSTS")

    # AI Screener Configuration
    ai_screener_enabled: bool = Field(default=False, description="Enable AI Screener functionality")
    ai_screener_sources: str = Field(default="moneycontrol,economic_times,livemint", description="Comma-separated list of news sources")
    ai_screener_top_n: int = Field(default=10, description="Number of top news/announcements to fetch per symbol")

    @property
    def ai_screener_sources_list(self) -> List[str]:
        """Get AI screener sources as a list"""
        return [source.strip() for source in self.ai_screener_sources.split(',') if source.strip()]

    def validate_ai_screener_requirements(self):
        """Validate AI Screener configuration"""
        if not self.ai_screener_enabled:
            return

        # Validate sources
        valid_sources = {'moneycontrol', 'economic_times', 'livemint', 'business_standard'}
        sources = set(self.ai_screener_sources_list)
        invalid_sources = sources - valid_sources
        
        if invalid_sources:
            logger.warning(f"Invalid AI screener sources detected: {invalid_sources}. Valid sources: {valid_sources}")
        
        # Validate top_n
        if self.ai_screener_top_n <= 0:
            logger.warning(f"AI screener top_n should be positive, got: {self.ai_screener_top_n}")

    @validator('env')
    def validate_environment(cls, v):
        """Validate environment value"""
        valid_envs = ['development', 'dev', 'staging', 'production', 'prod']
        if v.lower() not in valid_envs:
            raise ValueError(f"Environment must be one of: {', '.join(valid_envs)}")
        return v

    @property
    def is_development(self) -> bool:
        """Check if running in development environment"""
        # Check both 'env' and 'ENVIRONMENT' for compatibility with Docker
        env_value = self.env.lower()
        return env_value == "development" or env_value == "dev"
    
    @property
    def is_production(self) -> bool:
        """Check if running in production environment"""
        # Check both 'env' and 'ENVIRONMENT' for compatibility with Docker
        env_value = self.env.lower()
        return env_value == "production" or env_value == "prod"

    @property
    def is_staging(self) -> bool:
        """Check if running in staging environment"""
        env_value = self.env.lower()
        return env_value == "staging"

    def validate_production_requirements(self):
        """Validate critical environment variables for production"""
        if not self.is_production:
            return

        missing_vars = []
        insecure_vars = []
        required_vars = [
            ('database_url', self.database_url),
            ('jwt_secret_key', self.jwt_secret_key),
            ('razorpay_key_id', self.razorpay_key_id),
            ('razorpay_key_secret', self.razorpay_key_secret),
            ('razorpay_webhook_secret', self.razorpay_webhook_secret),
        ]

        default_jwt_secret = "T2kiob1GPcJwNYBhAwvNE8kr1tJaQgH4"
        default_refresh_secret = "lM0Y9gpK1TSzpreSDJgrjqnXY9qOvog5"

        for var_name, var_value in required_vars:
            if not var_value or var_value == "":
                missing_vars.append(var_name)

        if self.jwt_secret_key == default_jwt_secret:
            insecure_vars.append('jwt_secret_key')
        if self.jwt_refresh_token_key == default_refresh_secret:
            insecure_vars.append('jwt_refresh_token_key')
        if 'localhost' in str(self.web_origin).lower() or '127.0.0.1' in str(self.web_origin).lower():
            insecure_vars.append('web_origin')
        if 'localhost' in str(self.frontend_url).lower() or '127.0.0.1' in str(self.frontend_url).lower():
            insecure_vars.append('frontend_url')

        if missing_vars or insecure_vars:
            parts = []
            if missing_vars:
                parts.append(f"missing: {', '.join(missing_vars)}")
            if insecure_vars:
                parts.append(f"must be changed from development defaults: {', '.join(insecure_vars)}")
            error_msg = "Production environment configuration is not safe (" + "; ".join(parts) + ")"
            print(f"ERROR: {error_msg}", file=sys.stderr)
            print("Application startup failed due to missing or unsafe production configuration.", file=sys.stderr)
            sys.exit(1)

    @property
    def database_name(self) -> str:
        """Extract database name from URL"""
        if "postgresql" in self.database_url:
            # Format: postgresql+asyncpg://user:pass@host:port/dbname
            parts = self.database_url.split("/")
            if len(parts) >= 4:
                db_part = parts[-1].split("@")[0] if "@" in parts[-1] else parts[-1]
                return db_part
        return "unknown"
    
    @property
    def database_host(self) -> str:
        """Extract database host from URL"""
        if "postgresql" in self.database_url:
            parts = self.database_url.split("@")
            if len(parts) >= 2:
                host_part = parts[1].split(":")[0] if ":" in parts[1] else parts[1].split("/")[0]
                return host_part
        return "unknown"
    
    @property
    def database_port(self) -> int:
        """Extract database port from URL"""
        if "postgresql" in self.database_url:
            parts = self.database_url.split("@")
            if len(parts) >= 2 and ":" in parts[1]:
                port_part = parts[1].split(":")[1].split("/")[0]
                try:
                    return int(port_part)
                except ValueError:
                    return 5432
        return 5432

    @property
    def masked_database_url(self) -> str:
        """Return database URL with masked password"""
        if "postgresql" in self.database_url:
            # Replace password with asterisks
            masked = self.database_url
            if "@" in masked:
                protocol, rest = masked.split("://", 1)
                if ":" in rest and "@" in rest:
                    user_pass, host_port = rest.split("@", 1)
                    if ":" in user_pass:
                        user, _ = user_pass.split(":", 1)
                        masked = f"{protocol}://{user}:****@{host_port}"
            return masked
        return self.database_url

    @property
    def allowed_origins(self) -> List[str]:
        """Get allowed CORS origins based on environment"""
        configured = [origin.strip() for origin in str(self.web_origin or "").split(",") if origin.strip()]
        if self.is_development:
            dev_origins = ["http://localhost:3000", "http://127.0.0.1:3000", "http://localhost:3001", "http://127.0.0.1:3001"]
            return list(dict.fromkeys(dev_origins + configured))
        return configured or [self.web_origin]

    model_config = ConfigDict(
        env_file=(".env", ".env.local"),
        case_sensitive=False,
        extra='allow'  # Allow extra fields from env
    )


settings = Settings()

# Check for .env file in development
if settings.is_development:
    env_file_path = ".env"
    if not os.path.exists(env_file_path):
        logger.warning(".env missing, using default DATABASE_URL and configuration values")
        logger.info(f"Current DATABASE_URL: {settings.masked_database_url}")
        logger.info("To customize configuration, copy .env.example to .env and modify as needed")

# Validate production requirements on import
settings.validate_production_requirements()



