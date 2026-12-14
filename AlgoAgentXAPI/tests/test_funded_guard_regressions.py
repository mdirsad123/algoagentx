from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError


def test_funded_risk_limit_accepts_exactly_two_percent_and_rejects_more():
    from app.schemas.live_trading import FundedRiskPlanUpdate, FundedRiskTierPlanInput
    from app.services.live.funded_guard_service import validate_risk_tiers

    tier = FundedRiskTierPlanInput(name="Normal", sort_order=1, risk_percent=Decimal("0.02"))
    assert tier.risk_percent == Decimal("0.02")
    plan = FundedRiskPlanUpdate(
        risk_mode="FIXED", fixed_risk_pct=Decimal("0.02"),
        configured_max_risk_pct=Decimal("0.02"),
    )
    assert plan.fixed_risk_pct == Decimal("0.02")
    assert validate_risk_tiers([{"name": "Normal", "sort_order": 1, "risk_percent": "0.02", "is_active": True}])

    with pytest.raises(ValidationError):
        FundedRiskTierPlanInput(name="Over", sort_order=1, risk_percent=Decimal("0.020001"))
    with pytest.raises(ValidationError):
        FundedRiskPlanUpdate(risk_mode="FIXED", fixed_risk_pct=Decimal("0.020001"))
    with pytest.raises(ValueError, match="2.00%"):
        validate_risk_tiers([{"name": "Over", "sort_order": 1, "risk_percent": "0.020001", "is_active": True}])


@pytest.mark.asyncio
async def test_delta_reconciliation_preserves_original_runtime_error_and_stage(monkeypatch, caplog):
    import logging
    import sys
    import types
    from app.services.live import funded_account_state_service as service

    class FakeDB:
        async def get(self, _model, _account_id):
            return SimpleNamespace(status="CONNECTED")

    class BrokenAdapter:
        async def get_closed_trades_history(self, *, since_ms=None):
            raise RuntimeError("TradeLocker positions response schema mismatch: 4 columns vs 5 values")

        async def get_open_positions_raw(self):
            return []

    fake_factory = types.ModuleType("app.services.brokers.factory")
    fake_factory.get_broker_code = lambda _broker: "TRADELOCKER"
    fake_factory.get_broker_adapter = lambda _broker, _db: BrokenAdapter()
    monkeypatch.setitem(sys.modules, "app.services.brokers.factory", fake_factory)
    state = SimpleNamespace(
        broker_account_id="00000000-0000-0000-0000-000000001234",
        broker_snapshot_at=datetime.now(timezone.utc),
        last_verified_balance=Decimal("4628.51"),
        qualification_json={},
        rule_timezone="UTC",
        daily_reset_time="00:00",
    )
    with caplog.at_level(logging.ERROR):
        verified, traded_days, reason = await service._verify_tradelocker_balance_delta(
            FakeDB(), state, {"balance": Decimal("4628.50")}, now=datetime.now(timezone.utc)
        )
    assert verified is False and traded_days == []
    assert "delta_closed_trade_history" in reason
    assert "4 columns vs 5 values" in reason
    assert "FUNDED_DELTA_RECONCILIATION_FAILED" in caplog.text
    assert "Traceback" in caplog.text


def test_funded_profile_risk_ladder_ceiling_is_two_percent_without_changing_backtest_run_ceiling():
    from app.schemas.funded_backtests import FundedRiskTierInput, FundedRiskDefaults, SYSTEM_MAX_RISK

    tier = FundedRiskTierInput(name="Aggressive", sort_order=1, risk_percent=Decimal("0.02"))
    assert tier.risk_percent == Decimal("0.02")
    with pytest.raises(ValidationError):
        FundedRiskTierInput(name="Over", sort_order=1, risk_percent=Decimal("0.020001"))
    assert FundedRiskDefaults(risk_mode="FIXED", fixed_risk_pct=Decimal("0.02")).fixed_risk_pct == Decimal("0.02")
    with pytest.raises(ValidationError):
        FundedRiskDefaults(risk_mode="FIXED", fixed_risk_pct=Decimal("0.020001"))
    # The independent backtest request limit remains 10%; the live funded guard caps at 2%.
    assert SYSTEM_MAX_RISK == Decimal("0.10")


@pytest.mark.parametrize("requested", ["0.01", "0.02"])
def test_funded_risk_resolver_fixed_accepts_fractional_one_and_two_percent(requested):
    from app.services.live.funded_guard_service import resolve_funded_risk_config

    deployment = SimpleNamespace(
        id="deployment-fixed", funded_risk_mode="FIXED",
        funded_fixed_risk_pct=Decimal(requested),
        funded_configured_max_risk_pct=Decimal("0.02"),
        funded_risk_plan_snapshot=[],
    )
    resolved = resolve_funded_risk_config(
        deployment, initial_account_size=Decimal("5000"),
        current_balance=Decimal("4628.51"), current_equity=Decimal("4628.51"),
    )
    assert resolved["requested_risk_pct"] == Decimal(requested)
    assert resolved["diagnostic"]["risk_unit"] == "DECIMAL_FRACTION"
    assert resolved["diagnostic"]["validation_result"] == "PASS"


def test_funded_risk_resolver_fixed_rejects_above_two_percent_with_diagnostic(caplog):
    import logging
    from app.services.live.funded_guard_service import resolve_funded_risk_config

    deployment = SimpleNamespace(
        id="deployment-fixed-over", funded_risk_mode="FIXED",
        funded_fixed_risk_pct=Decimal("0.0201"),
        funded_configured_max_risk_pct=None, funded_risk_plan_snapshot=[],
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(ValueError, match="exceeds the enforced 2.00%"):
            resolve_funded_risk_config(deployment, initial_account_size="5000", current_balance="5000")
    assert "FUNDED_RISK_CONFIG_VALIDATION" in caplog.text
    assert '"normalized_requested_risk": "0.0201"' in caplog.text


def _risk_ladder():
    return [
        {"name": "Deep Defensive", "sort_order": 1, "min_account_return_pct": None, "max_account_return_pct": "-0.04", "risk_percent": "0.0025", "is_active": True},
        {"name": "Defensive", "sort_order": 2, "min_account_return_pct": "-0.04", "max_account_return_pct": "-0.02", "risk_percent": "0.005", "is_active": True},
        {"name": "Normal", "sort_order": 3, "min_account_return_pct": "-0.02", "max_account_return_pct": "0.02", "risk_percent": "0.01", "is_active": True},
        {"name": "Growth", "sort_order": 4, "min_account_return_pct": "0.02", "max_account_return_pct": "0.04", "risk_percent": "0.015", "is_active": True},
        {"name": "Aggressive", "sort_order": 5, "min_account_return_pct": "0.04", "max_account_return_pct": None, "risk_percent": "0.02", "is_active": True},
    ]


def test_funded_risk_resolver_dynamic_uses_current_balance_and_decimal_tier_risk():
    from app.services.live.funded_guard_service import resolve_funded_risk_config, validate_funded_risk_configuration

    deployment = SimpleNamespace(
        id="deployment-dynamic", funded_risk_mode="DYNAMIC", funded_fixed_risk_pct=None,
        funded_configured_max_risk_pct=None, funded_risk_plan_snapshot=_risk_ladder(),
    )
    resolved = resolve_funded_risk_config(
        deployment, initial_account_size="5000", current_balance="4628.51", current_equity="4628.51",
    )
    assert resolved["risk_tier_name"] == "Deep Defensive"
    assert resolved["requested_risk_pct"] == Decimal("0.0025")
    assert resolved["account_return_pct"] == Decimal("-0.074298") or resolved["account_return_pct"].quantize(Decimal("0.000001")) == Decimal("-0.074298")
    # Readiness and runtime must accept the same persisted risk plan.
    ready = validate_funded_risk_configuration(deployment)
    assert ready["diagnostic"]["validation_result"] == resolved["diagnostic"]["validation_result"] == "PASS"


def test_funded_risk_resolver_dynamic_accepts_two_percent_and_rejects_over_two_percent():
    from app.services.live.funded_guard_service import resolve_funded_risk_config

    tiers = _risk_ladder()
    tiers[-1]["risk_percent"] = "0.02"
    deployment = SimpleNamespace(id="dynamic-max", funded_risk_mode="DYNAMIC", funded_fixed_risk_pct=None,
        funded_configured_max_risk_pct=Decimal("0.02"), funded_risk_plan_snapshot=tiers)
    accepted = resolve_funded_risk_config(deployment, initial_account_size="5000", current_balance="5400")
    assert accepted["requested_risk_pct"] == Decimal("0.02")
    tiers[-1]["risk_percent"] = "0.0201"  # 2.01%, one basis point above the hard maximum.
    deployment.funded_risk_plan_snapshot = tiers
    with pytest.raises(ValueError, match="risk_percent must be > 0 and <= 2.00%"):
        resolve_funded_risk_config(deployment, initial_account_size="5000", current_balance="5400")


def test_funded_risk_resolver_null_max_inherits_but_zero_max_has_specific_error():
    from app.services.live.funded_guard_service import resolve_funded_risk_config, validate_funded_risk_configuration

    deployment = SimpleNamespace(id="dynamic-null", funded_risk_mode="DYNAMIC", funded_fixed_risk_pct=None,
        funded_configured_max_risk_pct=None, funded_risk_plan_snapshot=_risk_ladder())
    assert resolve_funded_risk_config(deployment, initial_account_size="5000", current_balance="5000")["configured_max_risk_pct"] == Decimal("0.02")
    assert validate_funded_risk_configuration(deployment)["effective_max_risk_pct"] == Decimal("0.02")
    deployment.funded_configured_max_risk_pct = Decimal("0")
    with pytest.raises(ValueError, match="Configured maximum risk must be greater than 0%") as exc:
        resolve_funded_risk_config(deployment, initial_account_size="5000", current_balance="5000")
    assert "exceeds" not in str(exc.value)
    with pytest.raises(ValueError, match="Configured maximum risk must be greater than 0%"):
        validate_funded_risk_configuration(deployment)


def test_funded_risk_resolver_rejects_percent_units_instead_of_silently_scaling():
    from app.services.live.funded_guard_service import resolve_funded_risk_config

    deployment = SimpleNamespace(id="dynamic-wrong-unit", funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("1"),
        funded_configured_max_risk_pct=Decimal("2"), funded_risk_plan_snapshot=[])
    with pytest.raises(ValueError, match="Configured maximum risk 200.0000% exceeds"):
        resolve_funded_risk_config(deployment, initial_account_size="5000", current_balance="5000")


@pytest.mark.asyncio
async def test_tradelocker_positions_schema_mismatch_refreshes_config_and_retries_once(monkeypatch):
    from unittest.mock import AsyncMock
    import sys
    import types
    fake_redis = types.ModuleType("app.core.redis_manager")
    fake_redis.redis_manager = SimpleNamespace(client=None)
    monkeypatch.setitem(sys.modules, "app.core.redis_manager", fake_redis)
    from app.services.brokers.tradelocker import TradeLockerAdapter

    adapter = object.__new__(TradeLockerAdapter)
    adapter.account_id = "broker-account-1234"
    adapter.acc_num = "5000"
    adapter._session_key = "test-session"
    adapter.account = None
    old_config = {"positionsConfig": {"columns": ["id", "symbol", "qty", "side"]}}
    new_config = {"positionsConfig": {"columns": ["id", "symbol", "qty", "side", "openPrice"]}}
    adapter._config = AsyncMock(return_value=old_config)
    adapter._refresh_config_metadata = AsyncMock(return_value=new_config)
    adapter._request = AsyncMock(return_value={"d": {"positions": [["p1", "NAS100.X", 1, "BUY", 18000]]}})

    rows = await adapter._table("positions", "positionsConfig")
    assert rows == [{"id": "p1", "symbol": "NAS100.X", "qty": 1, "side": "BUY", "openPrice": 18000}]
    adapter._refresh_config_metadata.assert_awaited_once()
    assert adapter._request.await_count == 2


@pytest.mark.asyncio
async def test_tradelocker_positions_schema_mismatch_fails_closed_after_one_refresh(monkeypatch):
    from unittest.mock import AsyncMock
    import sys
    import types
    fake_redis = types.ModuleType("app.core.redis_manager")
    fake_redis.redis_manager = SimpleNamespace(client=None)
    monkeypatch.setitem(sys.modules, "app.core.redis_manager", fake_redis)
    from app.services.brokers.tradelocker import TradeLockerAdapter, TradeLockerSchemaMismatch

    adapter = object.__new__(TradeLockerAdapter)
    adapter.account_id = "broker-account-1234"
    adapter.acc_num = "5000"
    adapter._session_key = "test-session"
    config = {"positionsConfig": {"columns": ["id", "symbol", "qty", "side"]}}
    adapter._config = AsyncMock(return_value=config)
    adapter._refresh_config_metadata = AsyncMock(return_value=config)
    adapter._request = AsyncMock(return_value={"d": {"positions": [["p1", "NAS100.X", 1, "BUY", 18000]]}})

    with pytest.raises(TradeLockerSchemaMismatch, match="5 values"):
        await adapter._table("positions", "positionsConfig")
    adapter._refresh_config_metadata.assert_awaited_once()
    assert adapter._request.await_count == 2


def test_risk_rejection_diagnostic_preserves_dynamic_tier_and_exact_bad_value():
    from app.services.live.funded_guard_service import FundedRiskConfigError, resolve_funded_risk_config

    tiers = _risk_ladder()
    tiers[-1]["risk_percent"] = "0.0201"  # 2.01% as a decimal fraction; never auto-scale it.
    deployment = SimpleNamespace(
        id="persisted-snapshot-diagnostic", funded_risk_mode="DYNAMIC",
        funded_fixed_risk_pct=None, funded_configured_max_risk_pct=Decimal("0.02"),
        funded_risk_plan_snapshot=tiers,
    )
    with pytest.raises(FundedRiskConfigError) as raised:
        resolve_funded_risk_config(
            deployment, initial_account_size="5000", current_balance="5400", current_equity="5400"
        )
    diagnostic = raised.value.diagnostic
    assert diagnostic["risk_unit"] == "DECIMAL_FRACTION"
    assert diagnostic["configured_max_risk"] == "0.02"
    assert diagnostic["hard_max_risk"] == "0.02"
    assert diagnostic["risk_tiers"][-1]["risk_percent_raw"] == "0.0201"
    assert diagnostic["initial_account_size"] == "5000"
    assert diagnostic["current_balance"] == "5400"
    assert diagnostic["dynamic_risk_tier"] == "Aggressive"
    assert diagnostic["raw_requested_risk"] == "0.0201"
    assert "2.00%" in diagnostic["validation_reason"]


def test_risk_rejection_diagnostic_identifies_persisted_percent_unit_error():
    from app.services.live.funded_guard_service import FundedRiskConfigError, resolve_funded_risk_config

    deployment = SimpleNamespace(
        id="stored-max-in-whole-percent", funded_risk_mode="DYNAMIC",
        funded_fixed_risk_pct=None, funded_configured_max_risk_pct=Decimal("2"),
        funded_risk_plan_snapshot=_risk_ladder(),
    )
    with pytest.raises(FundedRiskConfigError) as raised:
        resolve_funded_risk_config(deployment, initial_account_size="5000", current_balance="4628.51")
    diagnostic = raised.value.diagnostic
    assert diagnostic["configured_max_risk"] == "2"
    assert diagnostic["hard_max_risk"] == "0.02"
    assert diagnostic["effective_max_risk"] == "0.02"
    assert diagnostic["risk_unit"] == "DECIMAL_FRACTION"
    assert diagnostic["validation_result"] == "REJECT"


def test_entry_eligibility_cannot_conflict_with_active_account_lifecycle():
    from datetime import timedelta
    from app.services.live.funded_guard_service import build_entry_eligibility
    from app.services.live.funded_account_state_service import rule_date_for

    now = datetime.now(timezone.utc)
    snapshot_at = now - timedelta(seconds=5)
    deployment = SimpleNamespace(
        id="eligibility-conflict", funded_initialization_json={"status": "READY"}
    )
    account_state = SimpleNamespace(
        status="ACTIVE", qualification_json={"history_verified": True},
        broker_snapshot_at=snapshot_at, last_verified_balance=Decimal("4628.51"),
        last_verified_equity=Decimal("4628.51"), rule_timezone="UTC", daily_reset_time="00:00",
        daily_rule_date=rule_date_for(now, "UTC", "00:00"),
    )
    broker_row = SimpleNamespace(status="CONNECTED")
    broker = {"fresh": True, "balance": Decimal("4628.51"), "equity": Decimal("4628.51"), "synced_at": snapshot_at}
    guard_state = SimpleNamespace(guard_status="BLOCKED", guard_reason="Risk configuration exceeds 2.00%")
    risk_decision = SimpleNamespace(allowed=False, reason="Risk configuration exceeds 2.00%", balance=Decimal("4628.51"),
                                    equity=Decimal("4628.51"), evaluated_at=now)

    result = build_entry_eligibility(
        deployment=deployment, account_state=account_state, broker_row=broker_row, broker=broker,
        guard_state=guard_state, history_verified=True, latest_risk_decision=risk_decision, now=now,
    )
    assert result["allowed"] is False
    assert result["status"] == "BLOCKED"
    assert "Risk configuration exceeds 2.00%" in result["reasons"]


def test_entry_eligibility_is_not_blocked_by_a_past_signals_decision():
    """The stored decision is from the last signal. Every entry is evaluated again with fresh figures, so a
    changed balance (any closed trade) is no block, and a refusal counts only until a newer healthy check."""
    from datetime import timedelta
    from app.services.live.funded_guard_service import build_entry_eligibility
    from app.services.live.funded_account_state_service import rule_date_for

    now = datetime.now(timezone.utc)
    snapshot_at = now - timedelta(seconds=5)
    account_state = SimpleNamespace(
        status="ACTIVE", qualification_json={"history_verified": True}, broker_snapshot_at=snapshot_at,
        last_verified_balance=Decimal("4600"), last_verified_equity=Decimal("4590"),
        rule_timezone="UTC", daily_reset_time="00:00", daily_rule_date=rule_date_for(now, "UTC", "00:00"),
    )

    def check(*, allowed, guard_at, guard_status="READY"):
        return build_entry_eligibility(
            deployment=SimpleNamespace(id="d", funded_initialization_json={"status": "READY"}), account_state=account_state,
            broker_row=SimpleNamespace(status="CONNECTED"),
            broker={"fresh": True, "balance": Decimal("4600"), "equity": Decimal("4590"), "synced_at": snapshot_at},
            guard_state=SimpleNamespace(guard_status=guard_status, guard_reason=None, last_evaluated_at=guard_at),
            history_verified=True, now=now,
            latest_risk_decision=SimpleNamespace(allowed=allowed, reason="Refused", balance=Decimal("4628.51"),
                                                 equity=Decimal("4628.51"), evaluated_at=now - timedelta(minutes=5)))
    assert check(allowed=True, guard_at=now)["allowed"] is True
    assert check(allowed=False, guard_at=now)["allowed"] is True
    assert check(allowed=False, guard_at=now - timedelta(minutes=5))["reasons"] == ["Refused"]
    assert check(allowed=False, guard_at=now, guard_status="BLOCKED")["allowed"] is False


def test_broker_snapshot_reconciliation_requires_identical_balance_and_equity():
    from datetime import timedelta
    from app.services.live.funded_guard_service import broker_snapshot_reconciled

    now = datetime.now(timezone.utc)
    account_state = SimpleNamespace(
        broker_snapshot_at=now,
        last_verified_balance=Decimal("4628.51"),
        last_verified_equity=Decimal("4621.25"),
    )
    broker = {
        "synced_at": now,
        "balance": Decimal("4628.51"),
        "equity": Decimal("4621.25"),
    }
    assert broker_snapshot_reconciled(account_state, broker) is True

    changed_balance = {**broker, "balance": Decimal("4628.52")}
    assert broker_snapshot_reconciled(account_state, changed_balance) is False

    changed_equity = {**broker, "equity": Decimal("4621.24")}
    assert broker_snapshot_reconciled(account_state, changed_equity) is False

    # Identical values read 1 ms apart are the same financial state (no false block) ...
    late_snapshot = {**broker, "synced_at": now + timedelta(milliseconds=1)}
    assert broker_snapshot_reconciled(account_state, late_snapshot) is True
    # ... but any value change in a newer observation is never covered by the tolerance.
    assert broker_snapshot_reconciled(account_state, {**late_snapshot, "equity": Decimal("4621.24")}) is False
    # A newer broker observation beyond the tolerance has not been accepted by the funded state.
    assert broker_snapshot_reconciled(account_state, {**broker, "synced_at": now + timedelta(seconds=2)}) is False

    assert broker_snapshot_reconciled(account_state, {**broker, "equity": None}) is False
    assert broker_snapshot_reconciled(None, broker) is False


def test_funded_risk_rejects_negative_max_and_missing_or_malformed_dynamic_tiers():
    from app.services.live.funded_guard_service import validate_funded_risk_configuration, validate_risk_tiers

    deployment = SimpleNamespace(
        id="invalid-risk-plan", funded_risk_mode="DYNAMIC", funded_fixed_risk_pct=None,
        funded_configured_max_risk_pct=Decimal("-0.01"), funded_risk_plan_snapshot=_risk_ladder(),
    )
    with pytest.raises(ValueError, match="Configured maximum risk must be greater than 0%"):
        validate_funded_risk_configuration(deployment)

    with pytest.raises(ValueError, match="At least one active funded risk tier"):
        validate_risk_tiers([])

    duplicate_order = _risk_ladder()
    duplicate_order[1]["sort_order"] = duplicate_order[0]["sort_order"]
    with pytest.raises(ValueError, match="sort_order values must be unique"):
        validate_risk_tiers(duplicate_order)

    negative_tier = _risk_ladder()
    negative_tier[0]["risk_percent"] = "-0.001"
    with pytest.raises(ValueError, match="risk_percent must be > 0 and <= 2.00%"):
        validate_risk_tiers(negative_tier)


def test_database_query_timing_collector_records_duration_without_sql_or_parameters():
    import time
    from app.db.query_metrics import (
        collect_database_query_metrics, finish_database_query_timer, start_database_query_timer,
    )

    class FakeConnection:
        info = {}

    metrics = {"query_count": 0, "query_duration_ms": 0.0, "query_failures": 0}
    connection = FakeConnection()
    with collect_database_query_metrics(metrics):
        start_database_query_timer(connection)
        time.sleep(0.002)
        finish_database_query_timer(connection)

    assert metrics["query_count"] == 1
    assert metrics["query_duration_ms"] > 0
    assert metrics["query_failures"] == 0
    assert "secret_value" not in str(metrics) and "do-not-log" not in str(metrics)


def test_unverified_qualification_history_does_not_block_funded_risk_entries():
    """Trading-day reporting is informational; verified financial risk state authorizes entries."""
    from datetime import timedelta
    from app.services.live.funded_guard_service import build_entry_eligibility
    from app.services.live.funded_account_state_service import rule_date_for

    now = datetime.now(timezone.utc)
    snapshot_at = now - timedelta(seconds=5)
    deployment = SimpleNamespace(
        id="qualification-unverified-is-informational",
        funded_initialization_json={"status": "READY"},
    )
    account_state = SimpleNamespace(
        status="ACTIVE",
        qualification_json={"history_verified": False},
        broker_snapshot_at=snapshot_at,
        last_verified_balance=Decimal("4628.51"),
        last_verified_equity=Decimal("4628.51"),
        rule_timezone="UTC",
        daily_reset_time="00:00",
        daily_rule_date=rule_date_for(now, "UTC", "00:00"),
    )
    broker = {
        "fresh": True, "balance": Decimal("4628.51"), "equity": Decimal("4628.51"),
        "synced_at": snapshot_at,
    }
    risk_decision = SimpleNamespace(
        allowed=True, reason=None, balance=Decimal("4628.51"),
        equity=Decimal("4628.51"), evaluated_at=now,
    )

    result = build_entry_eligibility(
        deployment=deployment, account_state=account_state,
        broker_row=SimpleNamespace(status="CONNECTED"), broker=broker,
        guard_state=SimpleNamespace(guard_status="READY", guard_reason=None),
        history_verified=False, latest_risk_decision=risk_decision, now=now,
    )

    assert result["allowed"] is True
    assert result["status"] == "READY"
    assert result["history_verified"] is False
    assert result["qualification_status"] == "UNVERIFIED"
    assert result["qualification_blocks_entries"] is False
    assert result["reasons"] == []


def test_unverified_qualification_does_not_hide_unreconciled_broker_balance_delta():
    """Optional qualification must not weaken the mandatory balance/equity reconciliation gate."""
    from datetime import timedelta
    from app.services.live.funded_guard_service import build_entry_eligibility
    from app.services.live.funded_account_state_service import rule_date_for

    now = datetime.now(timezone.utc)
    snapshot_at = now - timedelta(seconds=5)
    deployment = SimpleNamespace(
        id="qualification-unverified-financial-delta-pending",
        funded_initialization_json={"status": "READY"},
    )
    account_state = SimpleNamespace(
        status="ACTIVE",
        qualification_json={"history_verified": False, "broker_sync_pending": "broker delta history unavailable"},
        broker_snapshot_at=snapshot_at,
        last_verified_balance=Decimal("4628.51"),
        last_verified_equity=Decimal("4628.51"),
        rule_timezone="UTC",
        daily_reset_time="00:00",
        daily_rule_date=rule_date_for(now, "UTC", "00:00"),
    )
    risk_decision = SimpleNamespace(
        allowed=True, reason=None, balance=Decimal("4628.51"),
        equity=Decimal("4628.51"), evaluated_at=now,
    )
    result = build_entry_eligibility(
        deployment=deployment, account_state=account_state,
        broker_row=SimpleNamespace(status="CONNECTED"),
        broker={"fresh": True, "balance": Decimal("4628.51"), "equity": Decimal("4628.51"), "synced_at": snapshot_at},
        guard_state=SimpleNamespace(guard_status="READY", guard_reason=None),
        history_verified=False, latest_risk_decision=risk_decision, now=now,
    )

    assert result["allowed"] is False
    assert any("Broker balance delta-history reconciliation is pending" in reason for reason in result["reasons"])
    assert not any("Complete verified broker history is unavailable" in reason for reason in result["reasons"])


@pytest.mark.asyncio
async def test_trade_days_come_from_closed_trades_without_reading_open_positions(monkeypatch):
    from datetime import timedelta
    import sys
    import types
    from app.services.live import funded_account_state_service as service

    class FakeDB:
        async def get(self, _model, _account_id):
            return SimpleNamespace(status="CONNECTED")

    now = datetime.now(timezone.utc)
    stamp = int(now.timestamp() * 1000)

    class Adapter:
        async def get_closed_trades_history(self, *, since_ms=None):
            return {"complete": True, "pages": 1, "rows": [{
                "closeTradeId": "close-1", "positionId": "position-1",
                "openMilliseconds": stamp - 60_000, "closeMilliseconds": stamp,
                "netProfit": "10.00", "profit": "10.00", "commission": "0", "swap": "0",
            }]}

        async def get_open_positions_raw(self):
            raise AssertionError("open positions are not trading-day evidence and must not be requested")

    factory = types.ModuleType("app.services.brokers.factory")
    factory.get_broker_code = lambda _broker: "TRADELOCKER"
    factory.get_broker_adapter = lambda _broker, _db: Adapter()
    monkeypatch.setitem(sys.modules, "app.services.brokers.factory", factory)

    state = SimpleNamespace(
        broker_account_id="00000000-0000-0000-0000-000000001234",
        broker_snapshot_at=now - timedelta(minutes=5),
        last_verified_balance=Decimal("100.00"),
        qualification_json={"history_verified": True, "traded_rule_dates": []},
        rule_timezone="UTC", daily_reset_time="00:00",
    )
    verified, traded_days, issue = await service._verify_tradelocker_balance_delta(
        FakeDB(), state, {"balance": Decimal("110.00")}, now=now
    )

    assert verified is True  # closed-trade net reconciles balance exactly
    assert traded_days == [now.date().isoformat()]
    assert issue is None


@pytest.mark.asyncio
async def test_unchanged_periodic_snapshot_keeps_the_cached_trading_day_result(monkeypatch):
    from datetime import timedelta
    from contextlib import asynccontextmanager
    from app.services.live import funded_account_state_service as service
    from app.services.live.funded_account_state_service import SnapshotResult

    now = datetime.now(timezone.utc)
    state = SimpleNamespace(
        id="state-1", state_version=1, status="ACTIVE",
        daily_rule_date=service.rule_date_for(now, "UTC", "00:00"),
        rule_timezone="UTC", daily_reset_time="00:00",
        last_verified_balance=Decimal("4628.51"),
        qualification_json={"history_verified": True},
        broker_snapshot_at=now - timedelta(minutes=1),
    )

    class Result:
        def scalar_one_or_none(self):
            return state

    class FakeDB:
        async def execute(self, _query):
            return Result()

        @asynccontextmanager
        async def begin_nested(self):
            yield

    captured = {}
    async def unexpected_history_scan(*_args, **_kwargs):
        raise AssertionError("unchanged financial snapshots must not poll optional trade-day history")

    async def fake_record_verified(_db, **kwargs):
        captured.update(kwargs)
        captured["qualification_json"] = dict(state.qualification_json)
        return SnapshotResult("UPDATED", state_version=2, status="ACTIVE")

    monkeypatch.setattr(service, "account_state_schema_ready", lambda _db: _async_true())
    monkeypatch.setattr(service, "_verify_tradelocker_balance_delta", unexpected_history_scan)
    monkeypatch.setattr(service, "record_verified_broker_snapshot", fake_record_verified)

    result = await service.record_broker_snapshot_safely(
        FakeDB(), broker_account_id="00000000-0000-0000-0000-000000001234",
        info={"connected": True, "balance": "4628.51", "equity": "4628.51",
              "currency": "USD", "snapshot_at": now.isoformat()},
        observed_at=now, source="ACCOUNT_SNAPSHOT",
    )

    assert result.outcome == "UPDATED"
    assert captured["balance_delta_verified"] is False
    assert captured["qualification_json"]["history_verified"] is True
    assert "history_verification_issue" not in captured["qualification_json"]
    assert "broker_sync_pending" not in captured["qualification_json"]


async def _async_true():
    return True


@pytest.mark.asyncio
async def test_pending_balance_delta_retry_backoff_preserves_original_financial_cursor(monkeypatch):
    from datetime import timedelta
    from contextlib import asynccontextmanager
    from app.services.live import funded_account_state_service as service

    now = datetime.now(timezone.utc)
    original_snapshot_at = now - timedelta(minutes=10)
    state = SimpleNamespace(
        id="state-pending", state_version=7, status="ACTIVE",
        daily_rule_date=service.rule_date_for(now, "UTC", "00:00"),
        rule_timezone="UTC", daily_reset_time="00:00",
        last_verified_balance=Decimal("4628.51"),
        qualification_json={
            "broker_sync_pending": "TradeLocker route allowance unavailable within request budget",
            "broker_sync_pending_at": (now - timedelta(minutes=2)).isoformat(),
            "broker_sync_retry_after": (now + timedelta(seconds=30)).isoformat(),
            "broker_sync_attempts": 2,
        },
        broker_snapshot_at=original_snapshot_at,
    )

    class Result:
        def scalar_one_or_none(self):
            return state

    class FakeDB:
        async def execute(self, _query):
            return Result()

        @asynccontextmanager
        async def begin_nested(self):
            yield

    async def should_not_fetch(*_args, **_kwargs):
        raise AssertionError("retry must wait for the persisted backoff window")

    monkeypatch.setattr(service, "account_state_schema_ready", lambda _db: _async_true())
    monkeypatch.setattr(service, "_verify_tradelocker_balance_delta", should_not_fetch)

    result = await service.record_broker_snapshot_safely(
        FakeDB(), broker_account_id="00000000-0000-0000-0000-000000001234",
        info={"connected": True, "balance": "4628.51", "equity": "4628.51",
              "currency": "USD", "snapshot_at": now.isoformat()},
        observed_at=now, source="ACCOUNT_SNAPSHOT",
    )

    assert result.outcome == "SYNC_PENDING"
    assert "retry is scheduled" in (result.reason or "")
    assert state.broker_snapshot_at == original_snapshot_at


@pytest.mark.asyncio
async def test_verified_balance_delta_persists_unverified_qualification_without_financial_block(monkeypatch):
    from datetime import timedelta
    from contextlib import asynccontextmanager
    from app.services.live import funded_account_state_service as service

    now = datetime.now(timezone.utc)
    state = SimpleNamespace(
        id="state-qualification-gap", state_version=4, status="ACTIVE",
        daily_rule_date=service.rule_date_for(now, "UTC", "00:00"),
        rule_timezone="UTC", daily_reset_time="00:00",
        last_verified_balance=Decimal("100.00"),
        last_verified_equity=Decimal("100.00"),
        qualification_json={
            "history_verified": True,
            "broker_sync_pending": "legacy mixed history/positions lookup failed",
            "broker_sync_pending_at": (now - timedelta(minutes=5)).isoformat(),
        },
        broker_snapshot_at=now - timedelta(minutes=10),
    )

    class Result:
        def scalar_one_or_none(self):
            return state

    class FakeDB:
        async def execute(self, _query):
            return Result()

        @asynccontextmanager
        async def begin_nested(self):
            yield

    captured = {}

    async def verified_delta(*_args, **_kwargs):
        return True, [now.date().isoformat()], "Open positions unavailable; qualification remains UNVERIFIED."

    async def record_verified(_db, **kwargs):
        captured.update(kwargs)
        captured["qualification_json"] = dict(state.qualification_json)
        return service.SnapshotResult("UPDATED", state_version=5, status="ACTIVE")

    monkeypatch.setattr(service, "account_state_schema_ready", lambda _db: _async_true())
    monkeypatch.setattr(service, "_verify_tradelocker_balance_delta", verified_delta)
    monkeypatch.setattr(service, "record_verified_broker_snapshot", record_verified)

    result = await service.record_broker_snapshot_safely(
        FakeDB(), broker_account_id="00000000-0000-0000-0000-000000001234",
        info={"connected": True, "balance": "110.00", "equity": "110.00",
              "currency": "USD", "snapshot_at": now.isoformat()},
        observed_at=now, source="ACCOUNT_SNAPSHOT",
    )

    assert result.outcome == "UPDATED"
    assert captured["balance_delta_verified"] is True
    assert captured["qualification_json"]["history_verified"] is False
    assert "qualification remains UNVERIFIED" in captured["qualification_json"]["history_verification_issue"]
