"""Copy Trading setup from Settings: follower specs, ownership and preflight (saving and execution run against a
real database in test_funded_copy_followers.py)."""
import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.live import funded_follower_setup as setup


def _source(**kw):
    row = SimpleNamespace(id=uuid.uuid4(), name="GOLD funded", user_id=uuid.uuid4(), broker_account_id=uuid.uuid4(),
                          account_policy_type="FUNDED", strategy_id=uuid.uuid4(), instrument="XAUUSD",
                          broker_symbol="XAUUSD", instrument_key=None, exchange=None, segment=None, timeframe="5m",
                          mode="DEMO", rr_ratio=Decimal("2"), partial_exit_enabled=False, partial_exit_at_r=None,
                          partial_exit_percent=None, price_risk_pct=None, max_trades_per_day=3, max_open_positions=1,
                          allow_short=True, product_type=None, order_variety=None, square_off_time=None,
                          risk_per_trade=Decimal("0.02"), funded_fixed_risk_pct=Decimal("0.02"))
    for k, v in kw.items():
        setattr(row, k, v)
    return row


def _spec(**kw):
    spec = dict(broker_account_id=uuid.uuid4(), funded_profile_id=uuid.uuid4(), funded_phase_number=1,
                funded_fixed_risk_pct=Decimal("0.005"),
                funded_safety_buffer_pct=Decimal("0.05"), funded_configured_max_risk_pct=Decimal("0.01"))
    spec.update(kw)
    return spec


def _broker(source, **kw):
    b = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.UUID(source["user_id"]), status="CONNECTED", mode="DEMO",
                        broker_code="TRADELOCKER", broker_name="TRADELOCKER", account_label="X940")
    for k, v in kw.items():
        setattr(b, k, v)
    return b


# --------------------------------------------------------------------------- follower spec


def test_spec_schema_defaults_to_dynamic_and_fixed_is_only_for_fixed():
    from app.schemas.live_trading import FundedFollowerSpec
    base = dict(broker_account_id=uuid.uuid4(), funded_profile_id=uuid.uuid4(), funded_phase_number=1)
    dynamic = FundedFollowerSpec(**base)
    assert dynamic.funded_risk_mode == "DYNAMIC" and dynamic.funded_fixed_risk_pct is None
    # A stray fixed % is dropped for DYNAMIC (never used as the follower's risk).
    assert FundedFollowerSpec(**base, funded_fixed_risk_pct=Decimal("0.02")).funded_fixed_risk_pct is None
    fixed = FundedFollowerSpec(**base, funded_risk_mode="fixed", funded_fixed_risk_pct=Decimal("0.004"))
    assert fixed.funded_risk_mode == "FIXED" and fixed.funded_fixed_risk_pct == Decimal("0.004")
    # Missing FIXED % is reported per follower (spec_reasons), not as a whole-batch schema error.
    missing = FundedFollowerSpec(**base, funded_risk_mode="FIXED")
    src = setup.source_values(_source())
    assert any("fixed risk" in r for r in setup.spec_reasons(missing.model_dump(), src))
    assert setup.spec_reasons(dynamic.model_dump(), src) == []
    with pytest.raises(Exception):
        FundedFollowerSpec(**base, funded_risk_mode="MARTINGALE")


def test_preflight_spec_check_skips_risk_values_only():
    src = setup.source_values(_source())
    bad_risk = _spec(funded_risk_mode="FIXED", funded_fixed_risk_pct=None, funded_safety_buffer_pct=Decimal("2"))
    assert setup.spec_reasons(bad_risk, src, risk_values=False) == []
    assert setup.spec_reasons(bad_risk, src)                                       # apply still validates them
    same = _spec(broker_account_id=uuid.UUID(src["broker_account_id"]))
    assert any("own broker account" in r for r in setup.spec_reasons(same, src, risk_values=False))


def test_profile_reasons_dynamic_needs_own_tiers(monkeypatch):
    from app.services.funded_backtest import v1_rules
    monkeypatch.setattr(v1_rules, "profile_dict_from_snapshot", lambda snap: ({}, []))
    monkeypatch.setattr(v1_rules, "profile_rule_validation", lambda p, ph, n: {"status": "COMPLETE", "issues": []})
    profile = SimpleNamespace(challenge_type="TWO_STEP", account_currency="USD")
    phases = [SimpleNamespace(phase_number=1), SimpleNamespace(phase_number=2)]
    tiers = [{"name": "Base", "sort_order": 1, "risk_percent": "0.005", "is_active": True,
              "min_account_return_pct": None, "max_account_return_pct": None}]
    assert setup.profile_reasons(profile, phases, {"risk_tiers": tiers}, _spec(funded_risk_mode="DYNAMIC")) == []
    assert any("risk tiers" in r for r in setup.profile_reasons(profile, phases, {"risk_tiers": []},
                                                                 _spec(funded_risk_mode="DYNAMIC")))
    # FIXED does not need the profile's tiers.
    assert setup.profile_reasons(profile, phases, {"risk_tiers": []}, _spec(funded_risk_mode="FIXED")) == []
    assert any("phase does not exist" in r for r in setup.profile_reasons(profile, phases, {"risk_tiers": tiers},
                                                                           _spec(funded_phase_number=3)))


# --------------------------------------------------------------------------- spec / broker checks


@pytest.mark.parametrize("change,needle", [
    ({"funded_risk_mode": "FIXED", "funded_fixed_risk_pct": Decimal("0")}, "fixed risk"),
    ({"funded_risk_mode": "FIXED", "funded_fixed_risk_pct": Decimal("0.2")}, "fixed risk"),
    ({"funded_risk_mode": "FIXED", "funded_fixed_risk_pct": None}, "fixed risk"),
    ({"funded_risk_mode": "MARTINGALE"}, "DYNAMIC or FIXED"),
    ({"funded_safety_buffer_pct": Decimal("1")}, "Safety buffer"),
    ({"funded_configured_max_risk_pct": Decimal("0")}, "Maximum risk"),
])
def test_spec_rejects_bad_risk(change, needle):
    src = setup.source_values(_source())
    assert any(needle in r for r in setup.spec_reasons(_spec(**change), src))


def test_spec_rejects_source_account_and_standard_source():
    row = _source()
    src = setup.source_values(row)
    assert any("own broker account" in r for r in setup.spec_reasons(_spec(broker_account_id=row.broker_account_id), src))
    std = setup.source_values(_source(account_policy_type="STANDARD"))
    assert any("FUNDED source" in r for r in setup.spec_reasons(_spec(), std))
    assert setup.spec_reasons(_spec(), src) == []


def test_broker_ownership_and_fail_closed():
    src = setup.source_values(_source())
    assert setup.broker_reasons(_broker(src), src) == []
    assert setup.broker_reasons(None, src) == ["Broker account not found"]
    assert setup.broker_reasons(_broker(src, user_id=uuid.uuid4()), src) == ["Broker account not found"]
    assert any("CONNECTED" in r for r in setup.broker_reasons(_broker(src, status="DISCONNECTED"), src))
    assert any("environment" in r for r in setup.broker_reasons(_broker(src, mode="LIVE"), src))
    for provider in ("MT5", "CTRADER", "UPSTOX"):
        reasons = setup.broker_reasons(_broker(src, broker_code=provider, broker_name=provider), src)
        assert any("not supported" in r for r in reasons), provider


def test_duplicate_accounts_flagged_per_follower():
    a, b = uuid.uuid4(), uuid.uuid4()
    specs = [_spec(broker_account_id=a), _spec(broker_account_id=a), _spec(broker_account_id=b)]
    out = setup.duplicate_account_reasons(specs)
    assert out[0] == out[2] == []
    assert any("more than one" in r for r in out[1])


# --------------------------------------------------------------------------- lightweight preflight


class _PreflightDb:
    def __init__(self, broker):
        self.broker = broker

    async def execute(self, stmt):
        found = self.broker if "FROM broker_accounts" in str(stmt) else None
        result = SimpleNamespace(scalar_one_or_none=lambda: found)
        result.unique = lambda: result
        return result

    async def rollback(self):
        pass


def _preflight(monkeypatch, spec_kw, *, financial=None):
    from app.api.v1 import live_deployments as ld
    from app.schemas.live_trading import FundedFollowerSpec

    source_row = _source()
    broker = _broker(setup.source_values(source_row), metadata_json={})
    calls = []

    async def source_for_copy(db, deployment_id, current_user):
        return source_row

    async def forbidden(*a, **k):
        calls.append("broker-or-dry-run")
        raise AssertionError("preflight must not read the broker, history or run the create dry run")

    async def profile_for_user(db, profile_id, user_id):
        return SimpleNamespace(challenge_type="TWO_STEP", account_currency="USD"), [SimpleNamespace(phase_number=1)], []

    monkeypatch.setattr(ld, "_funded_source_for_copy", source_for_copy)
    monkeypatch.setattr(ld, "_create_deployment_impl", forbidden)
    monkeypatch.setattr(ld, "derive_in_progress_state", forbidden)
    monkeypatch.setattr(ld, "get_broker_adapter", lambda *a, **k: (_ for _ in ()).throw(AssertionError("broker adapter")))
    from app.services.funded_backtest import snapshots
    from app.services.live import funded_guard_service as guard
    monkeypatch.setattr(guard, "validate_funded_profile_for_user", profile_for_user)
    monkeypatch.setattr(snapshots, "build_profile_snapshot", lambda *a: {"risk_tiers": []})
    monkeypatch.setattr(ld, "_account_financial_view", lambda row, meta, last: financial or {})
    monkeypatch.setattr(setup, "profile_reasons", lambda *a: [])
    body = FundedFollowerSpec(**_spec(broker_account_id=broker.id, **spec_kw))
    out = asyncio.run(ld.check_funded_follower(source_row.id, body, db=_PreflightDb(broker), current_user={"user_id": str(source_row.user_id)}))
    return out["data"], calls


def test_preflight_never_reads_broker_history_or_runs_dry_run(monkeypatch):
    data, calls = _preflight(monkeypatch, {},
                             financial={"balance": "5000", "equity": "5000", "currency": "USD"})
    assert data["ready"] is True and data["eligibility"] == "ELIGIBLE" and data["preflight"] is True
    assert data["verification"] == "BROKER_HISTORY_AFTER_SAVE"
    assert data["broker"]["balance"] == "5000"                          # reused saved snapshot
    assert calls == []


def test_preflight_leaves_financial_currency_and_history_to_broker_initialization(monkeypatch):
    data, _ = _preflight(monkeypatch, {"funded_risk_mode": "FIXED", "funded_fixed_risk_pct": None},
                         financial={"currency": "EUR"})
    assert data["ready"] is True and data["eligibility"] == "ELIGIBLE"
    assert not any("EUR" in r for r in data["reasons"])
    assert not any("fixed risk" in r for r in data["reasons"])
    assert data["verification"] == "BROKER_HISTORY_AFTER_SAVE"


# --------------------------------------------------------------------------- automatic funded initialization

def test_create_schema_rejects_manual_attach_and_client_financial_initialization():
    from app.schemas.live_trading import StrategyDeploymentCreate, FundedFollowerSpec
    assert "funded_attach_mode" not in StrategyDeploymentCreate.model_fields
    assert "funded_initialization_json" not in StrategyDeploymentCreate.model_fields
    assert "funded_attach_mode" not in FundedFollowerSpec.model_fields


def test_guard_requires_verified_account_state_and_never_reads_client_baselines():
    import inspect
    from app.services.live import funded_guard_service as guard
    source = inspect.getsource(guard._ensure_state)
    assert 'account_state.status not in {"ACTIVE", "TARGET_PENDING_QUALIFICATION"}' in source
    assert "not verified" in source.lower()
    assert "init_cfg" not in source and "funded_attach_mode" not in source


def test_create_queues_initialization_without_walking_full_trade_history():
    import inspect
    pytest.importorskip("redis")
    pytest.importorskip("jose")
    from app.api.v1 import live_deployments as ld
    create = inspect.getsource(ld._create_deployment_impl)
    assert "derive_in_progress_state(" not in create
    assert "get_closed_trades_history(" not in create
    assert '"status": "INITIALIZING"' in create
    assert "funded_initialization_json" in create
    start = inspect.getsource(ld.start_deployment)
    assert "FUNDED_INITIALIZATION_PENDING" in start
    assert "initialization_status" in start


def test_follower_fixed_and_configured_risk_ceiling_is_two_percent():
    src = setup.source_values(_source())
    accepted = _spec(funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.02"),
                     funded_configured_max_risk_pct=Decimal("0.02"))
    assert setup.spec_reasons(accepted, src) == []
    too_high_fixed = _spec(funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.020001"))
    assert any("2.00%" in reason for reason in setup.spec_reasons(too_high_fixed, src))
    too_high_cap = _spec(funded_configured_max_risk_pct=Decimal("0.020001"))
    assert any("2.00%" in reason for reason in setup.spec_reasons(too_high_cap, src))


def test_follower_risk_recheck_enforces_two_percent_fixed_cap():
    from app.services.live.funded_copy_service import follower_risk_reasons

    assert follower_risk_reasons(SimpleNamespace(
        funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.02")
    )) == []
    reasons = follower_risk_reasons(SimpleNamespace(
        funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.020001")
    ))
    assert reasons and "2.00%" in reasons[0]
