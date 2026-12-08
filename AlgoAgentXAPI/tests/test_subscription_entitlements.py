"""Subscription plans, entitlements, credits and lifecycle (FREE/BASIC/PRO/PREMIUM/ULTIMATE).

Pure unit tests with fakes: no database, no payment gateway, no broker. Payment flows are never
simulated as successful here; only pricing/quote maths and gating decisions are exercised.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.subscriptions import entitlements as ent
from app.services.subscriptions.entitlements import PlanEntitlements, resolve_plan_features


def run(coro):
    return asyncio.run(coro)


def _ent(code: str, active: bool = True, stored: dict | None = None) -> PlanEntitlements:
    return PlanEntitlements(
        plan_code=code, billing_period="MONTHLY" if code != "FREE" else "NONE", plan_id=None,
        subscription_id="s" if active else None, subscription_active=active,
        subscription_status="ACTIVE" if active else "NONE", end_at=None,
        features=resolve_plan_features(code, stored or {}),
    )


# ----------------------------------------------------------------------------- plan matrix

@pytest.mark.parametrize(
    "code,brokers,alerts,live,requests,strategies,bt_day,range_days,broker_max,alert_max,concurrent,support",
    [
        ("FREE", False, False, False, False, 3, 5, 30, 0, 0, 1, "standard"),
        ("BASIC", True, True, False, True, 10, 10, 90, 1, 5, 1, "standard"),
        ("PRO", True, True, True, True, 50, 50, 180, 3, 15, 2, "standard"),
        ("PREMIUM", True, True, True, True, 100, 200, 365, 5, 50, 3, "priority"),
        ("ULTIMATE", True, True, True, True, 200, 500, 730, 10, 200, 5, "dedicated"),
    ],
)
def test_default_entitlement_matrix(code, brokers, alerts, live, requests, strategies, bt_day, range_days, broker_max, alert_max, concurrent, support):
    f = resolve_plan_features(code, {})
    assert f["brokers_access"] is brokers and f["alerts_access"] is alerts
    assert f["live_trading_access"] is live and f["strategy_requests_access"] is requests
    assert f["max_custom_strategies"] == strategies and f["daily_backtests"] == bt_day
    assert f["max_date_range_days"] == range_days
    assert f["max_broker_connections"] == broker_max and f["max_active_alerts"] == alert_max
    assert f["max_concurrent_backtests"] == concurrent and f["support_level"] == support
    # legacy aliases kept in step for older readers
    assert f["backtests_per_day"] == f["daily_backtests"]


def test_plans_are_strictly_ordered_on_core_limits():
    order = ["FREE", "BASIC", "PRO", "PREMIUM", "ULTIMATE"]
    for key in ("daily_backtests", "max_date_range_days", "max_custom_strategies", "max_active_alerts", "max_broker_connections"):
        values = [resolve_plan_features(c, {})[key] for c in order]
        assert values == sorted(values) and len(set(values)) == len(values), key


def test_stored_admin_values_override_defaults_and_stay_consistent():
    f = resolve_plan_features("BASIC", {"daily_backtests": 25, "max_active_alerts": 8, "alerts_access": False})
    assert f["daily_backtests"] == 25
    assert f["max_active_alerts"] == 0  # no access => no quota
    # Old admin form wrote 0 for untouched numeric fields: treated as "use default".
    assert resolve_plan_features("PRO", {"daily_backtests": 0, "max_date_range_days": 0})["daily_backtests"] == 50
    # A request quota of 0 means the plan does not include strategy requests.
    assert resolve_plan_features("PRO", {"monthly_strategy_requests": 0})["strategy_requests_access"] is False
    # Legacy key still honoured.
    assert resolve_plan_features("PRO", {"backtests_per_day": 77})["daily_backtests"] == 77
    # Unknown admin-created code inherits the most restrictive defaults.
    assert resolve_plan_features("CUSTOMX", {})["live_trading_access"] is False


def test_basic_can_never_unlock_live_trading_by_default():
    assert _ent("BASIC").allows(ent.ENT_LIVE_TRADING) is False


# ----------------------------------------------------------------------------- live gate

def _patch_live_gate(monkeypatch, *, sub_code: str | None, requires: bool = True):
    from app.services.billing import live_subscription_gate as gate

    async def requires_sub(db):
        return requires

    async def coupon(db):
        return None

    async def paid(db, user_id):
        if sub_code is None:
            return None, None
        return SimpleNamespace(id="sub", status="ACTIVE", end_at=datetime.now(timezone.utc) + timedelta(days=5)), SimpleNamespace(code=sub_code, billing_period="MONTHLY")

    async def entitlements(db, user_id):
        return _ent(sub_code or "FREE", active=sub_code is not None)

    async def min_plan(db, key):
        return "PRO"

    monkeypatch.setattr(gate, "live_trading_requires_subscription", requires_sub)
    monkeypatch.setattr(gate, "get_recommended_coupon_code", coupon)
    monkeypatch.setattr(gate, "get_active_paid_subscription", paid)
    monkeypatch.setattr(ent, "get_user_entitlements", entitlements)
    monkeypatch.setattr(ent, "minimum_plan_for", min_plan)
    return gate


@pytest.mark.parametrize("code,allowed,err", [
    (None, False, "SUBSCRIPTION_REQUIRED"),
    ("BASIC", False, "UPGRADE_REQUIRED"),
    ("PRO", True, None),
    ("PREMIUM", True, None),
    ("ULTIMATE", True, None),
])
def test_live_gate_requires_plan_that_includes_live(monkeypatch, code, allowed, err):
    gate = _patch_live_gate(monkeypatch, sub_code=code)
    status = run(gate.build_live_trading_access_status(None, "u"))
    assert status["allowed"] is allowed and status["code"] == err
    assert status["funded_live"]["allowed"] is allowed
    if not allowed:
        with pytest.raises(HTTPException) as exc:
            run(gate.require_active_subscription_for_live_trading(None, "u"))
        assert exc.value.status_code == 402 and exc.value.detail["code"] == err
        assert exc.value.detail["required_plan"] == "PRO"


def test_funded_live_stays_subscriber_only_even_when_admin_relaxes_generic_gate(monkeypatch):
    gate = _patch_live_gate(monkeypatch, sub_code=None, requires=False)
    status = run(gate.build_live_trading_access_status(None, "u"))
    assert status["allowed"] is True and status["funded_live"]["allowed"] is False


# ----------------------------------------------------------------------------- feature states

def _patch_states(monkeypatch, *, mode: str, override, code: str, has_data: bool = False):
    from app.services import feature_access as fa

    async def modes(db):
        return {k: mode for k in fa.FEATURE_KEYS}

    async def overrides(db, uid):
        return {k: override for k in fa.FEATURE_KEYS}

    async def entitlements(db, uid):
        return _ent(code, active=code != "FREE")

    async def min_plan(db, key):
        return "PRO" if key == ent.ENT_LIVE_TRADING else "BASIC"

    async def live_required(db):
        return True

    async def data(db, uid, key):
        return has_data

    monkeypatch.setattr(fa, "get_global_modes", modes)
    monkeypatch.setattr(fa, "get_override_map", overrides)
    monkeypatch.setattr(ent, "get_user_entitlements", entitlements)
    monkeypatch.setattr(ent, "minimum_plan_for", min_plan)
    monkeypatch.setattr(fa, "live_trading_plan_required", live_required)
    monkeypatch.setattr(fa, "user_has_feature_data", data)
    return fa


def test_states_free_user_everyone_mode_gets_upgrade_required(monkeypatch):
    fa = _patch_states(monkeypatch, mode="everyone", override=None, code="FREE")
    out = run(fa.get_feature_states(None, "u"))
    assert {k: out["features"][k] for k in ("brokers", "live_trading", "alerts")} == {"brokers": False, "live_trading": False, "alerts": False}
    assert {out["states"][k]["state"] for k in ("brokers", "live_trading", "alerts")} == {"upgrade_required"}
    assert out["states"]["brokers"]["required_plan"] == "BASIC"
    assert out["states"]["live_trading"]["required_plan"] == "PRO"


def test_states_basic_user(monkeypatch):
    fa = _patch_states(monkeypatch, mode="everyone", override=None, code="BASIC")
    out = run(fa.get_feature_states(None, "u"))
    assert {k: out["features"][k] for k in ("brokers", "live_trading", "alerts")} == {"brokers": True, "live_trading": False, "alerts": True}


def test_paid_plan_never_bypasses_admin_block_or_global_disable(monkeypatch):
    fa = _patch_states(monkeypatch, mode="everyone", override=False, code="ULTIMATE")
    out = run(fa.get_feature_states(None, "u"))
    assert {k: out["features"][k] for k in ("brokers", "live_trading", "alerts")} == {"brokers": False, "live_trading": False, "alerts": False}
    assert out["states"]["brokers"]["state"] == "access_restricted"
    fa = _patch_states(monkeypatch, mode="disabled", override=True, code="ULTIMATE")
    out = run(fa.get_feature_states(None, "u"))
    assert out["states"]["alerts"]["state"] == "unavailable" and not out["features"]["alerts"]


def test_selected_mode_requires_individual_grant_even_for_paid(monkeypatch):
    fa = _patch_states(monkeypatch, mode="selected", override=None, code="PRO")
    assert run(fa.get_feature_states(None, "u"))["states"]["brokers"]["state"] == "access_restricted"
    fa = _patch_states(monkeypatch, mode="selected", override=True, code="PRO")
    assert run(fa.get_feature_states(None, "u"))["features"]["brokers"] is True


def test_downgraded_user_keeps_read_only_access_to_existing_data(monkeypatch):
    fa = _patch_states(monkeypatch, mode="everyone", override=None, code="FREE", has_data=True)
    state = run(fa.get_feature_states(None, "u"))["states"]["brokers"]
    assert state["state"] == "upgrade_required" and state["read_only_access"] is True


# ----------------------------------------------------------------------------- router plan gate

def _request(method: str, path: str):
    return SimpleNamespace(method=method, url=SimpleNamespace(path=path))


@pytest.mark.parametrize("method,path,code,blocked", [
    ("GET", "/api/v1/broker-accounts", "FREE", False),
    ("DELETE", "/api/v1/broker-accounts/x", "FREE", False),
    ("POST", "/api/v1/broker-accounts", "FREE", True),
    ("GET", "/api/v1/broker-accounts/upstox/connect-url", "FREE", True),
    ("POST", "/api/v1/broker-accounts", "BASIC", False),
    ("POST", "/api/v1/alerts", "FREE", True),
    ("POST", "/api/v1/alerts", "BASIC", False),
])
def test_router_plan_gate(monkeypatch, method, path, code, blocked):
    from app.core import dependencies as deps
    from app.services import feature_access as fa

    async def entitlements(db, uid):
        return _ent(code, active=code != "FREE")

    async def min_plan(db, key):
        return "BASIC"

    monkeypatch.setattr(ent, "get_user_entitlements", entitlements)
    monkeypatch.setattr(ent, "minimum_plan_for", min_plan)
    feature = "alerts" if "alerts" in path else "brokers"
    detail = run(deps._plan_gate_detail(None, "u", feature, _request(method, path)))
    assert (detail is not None) is blocked
    if blocked:
        assert detail["code"] == "UPGRADE_REQUIRED" and detail["required_plan"] == "BASIC"


@pytest.mark.parametrize("method,path,code,blocked", [
    # AC-3: export endpoints are GETs but still follow the plan's export_results flag.
    ("GET", "/api/v1/backtests/b1/export/excel", "FREE", True),
    ("GET", "/api/v1/backtests/b1/export/pdf", "BASIC", True),
    ("GET", "/api/v1/funded-backtests/r1/export/trades.csv", "FREE", True),
    ("GET", "/api/v1/backtests/b1/export/excel", "PRO", False),
    ("GET", "/api/v1/funded-backtests/r1/export/pdf", "PREMIUM", False),
])
def test_export_plan_gate_applies_to_get(monkeypatch, method, path, code, blocked):
    from app.core import dependencies as deps

    async def entitlements(db, uid):
        return _ent(code, active=code != "FREE")

    async def min_plan(db, key):
        assert key == "export_results"
        return "PRO"

    monkeypatch.setattr(ent, "get_user_entitlements", entitlements)
    monkeypatch.setattr(ent, "minimum_plan_for", min_plan)
    detail = run(deps._plan_gate_detail(None, "u", "advanced_exports", _request(method, path)))
    assert (detail is not None) is blocked
    if blocked:
        assert detail["code"] == "UPGRADE_REQUIRED" and detail["required_plan"] == "PRO"


def test_advanced_exports_maps_to_export_results():
    from app.core.dependencies import PLAN_GATED_ROUTER_FEATURES

    assert ent.FEATURE_TO_ENTITLEMENT["advanced_exports"] == "export_results"
    assert "advanced_exports" in PLAN_GATED_ROUTER_FEATURES
    assert ent.resolve_plan_features("FREE")["export_results"] is False
    assert ent.resolve_plan_features("BASIC")["export_results"] is False
    assert ent.resolve_plan_features("PRO")["export_results"] is True


def test_funded_limits_default_to_zero_and_read_stored_values():
    for code in ("FREE", "BASIC", "PRO", "PREMIUM", "ULTIMATE"):
        resolved = ent.resolve_plan_features(code)
        assert all(resolved[k] == 0 for k in ent.FUNDED_LIMIT_KEYS)  # 0 = no funded-specific limit
    resolved = ent.resolve_plan_features("PRO", {"daily_funded_backtests": 4, "max_concurrent_funded_backtests": 1, "max_funded_date_range_days": 365})
    assert (resolved["daily_funded_backtests"], resolved["max_concurrent_funded_backtests"], resolved["max_funded_date_range_days"]) == (4, 1, 365)
    assert ent.resolve_plan_features("PRO", {"daily_funded_backtests": -3})["daily_funded_backtests"] == 0
    # Standard backtest limits are untouched by the funded keys.
    assert resolved["daily_backtests"] == ent.resolve_plan_features("PRO")["daily_backtests"]


def test_live_trading_is_not_plan_gated_at_router_level():
    from app.core.dependencies import PLAN_GATED_ROUTER_FEATURES

    # Stop / pause / close must always stay reachable after expiry; the plan check runs on
    # deploy/start/resume through the live subscription gate instead.
    assert "live_trading" not in PLAN_GATED_ROUTER_FEATURES


# ----------------------------------------------------------------------------- backtest limits

def test_backtest_limits_date_range_daily_and_concurrent(monkeypatch):
    from app.core import dependencies as deps

    class DB:
        async def execute(self, *a, **k):
            return None

    counts = {"daily": 0, "active": 0}

    async def daily(db, uid):
        return counts["daily"]

    async def active(db, uid):
        return counts["active"]

    monkeypatch.setattr(deps, "count_backtests_today", daily)
    monkeypatch.setattr(deps, "count_active_backtests", active)
    free = {"plan_code": "FREE", "features": resolve_plan_features("FREE", {})}

    ok = run(deps.enforce_backtest_plan_limits(DB(), user_id="u", entitlements=free, start_date="2026-01-01", end_date="2026-01-31"))
    assert ok["max_date_range_days"] == 30
    with pytest.raises(HTTPException) as exc:
        run(deps.enforce_backtest_plan_limits(DB(), user_id="u", entitlements=free, start_date="2026-01-01", end_date="2026-03-01"))
    assert exc.value.status_code == 402 and exc.value.detail["code"] == "PLAN_DATE_RANGE_LIMIT"
    counts["daily"] = 5
    with pytest.raises(HTTPException) as exc:
        run(deps.enforce_backtest_plan_limits(DB(), user_id="u", entitlements=free, start_date="2026-01-01", end_date="2026-01-02"))
    assert exc.value.detail["code"] == "PLAN_DAILY_BACKTEST_LIMIT"
    counts["daily"], counts["active"] = 0, 1
    with pytest.raises(HTTPException) as exc:
        run(deps.enforce_backtest_plan_limits(DB(), user_id="u", entitlements=free, start_date="2026-01-01", end_date="2026-01-02"))
    assert exc.value.status_code == 429 and exc.value.detail["code"] == "PLAN_CONCURRENT_BACKTEST_LIMIT"
    pro = {"plan_code": "PRO", "features": resolve_plan_features("PRO", {})}
    assert run(deps.enforce_backtest_plan_limits(DB(), user_id="u", entitlements=pro, start_date="2026-01-01", end_date="2026-05-01"))["active_backtests"] == 1


# ----------------------------------------------------------------------------- custom top-up

CFG = {"enabled": True, "credits_per_usd": 10, "min_usd": 5, "max_usd": 1000}


@pytest.mark.parametrize("amount,credits", [("5", 50), ("10", 100), ("12.34", 123), ("1000", 10000)])
def test_custom_topup_quote(amount, credits):
    from app.api.v1.billing import custom_topup_quote

    quote = custom_topup_quote(amount, CFG)
    assert quote["credits"] == credits and quote["amount_usd"] == Decimal(amount).quantize(Decimal("0.01"))


@pytest.mark.parametrize("amount", ["4.99", "0", "-5", "1000.01", "5.001", "abc", "NaN", "Infinity"])
def test_custom_topup_rejects_invalid_amounts(amount):
    from app.api.v1.billing import custom_topup_quote

    with pytest.raises(HTTPException) as exc:
        custom_topup_quote(amount, CFG)
    assert exc.value.status_code == 422


def test_custom_topup_disabled():
    from app.api.v1.billing import custom_topup_quote

    with pytest.raises(HTTPException):
        custom_topup_quote("10", {**CFG, "enabled": False})


# ----------------------------------------------------------------------------- plan changes

def _patch_active_sub(monkeypatch, code: str | None, period: str = "MONTHLY"):
    async def active(db, uid):
        if code is None:
            return None, None
        return SimpleNamespace(plan_code_snapshot=code, billing_period_snapshot=period, end_at=datetime(2027, 1, 31, tzinfo=timezone.utc)), None

    monkeypatch.setattr(ent, "get_active_subscription_with_plan", active)


@pytest.mark.parametrize("current,period,target,tperiod,kind,allowed", [
    (None, "MONTHLY", "BASIC", "MONTHLY", "new", True),
    ("FREE", "NONE", "PRO", "MONTHLY", "new", True),
    ("PRO", "MONTHLY", "PRO", "MONTHLY", "renewal", True),
    ("BASIC", "MONTHLY", "PRO", "MONTHLY", "upgrade", True),
    ("PRO", "MONTHLY", "PRO", "YEARLY", "upgrade", True),
    ("PREMIUM", "MONTHLY", "BASIC", "MONTHLY", "downgrade", False),
    ("PRO", "YEARLY", "PRO", "MONTHLY", "downgrade", False),
])
def test_plan_change_classification(monkeypatch, current, period, target, tperiod, kind, allowed):
    _patch_active_sub(monkeypatch, current, period)
    out = run(ent.classify_plan_change(None, "u", target, tperiod))
    assert out["type"] == kind and out["allowed"] is allowed


# ----------------------------------------------------------------------------- low credits

def test_low_credit_notification_fires_once_on_downward_crossing(monkeypatch):
    from app.services.credits.management import CreditManagementService as svc
    from app.services import notification_service

    sent = []

    async def reference(db, uid):
        return 100

    async def create(db, *a, **k):
        sent.append(a)

    class Nested:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class DB:
        def begin_nested(self):
            return Nested()

    monkeypatch.setattr(svc, "_low_credit_reference", reference)
    monkeypatch.setattr(notification_service.NotificationService, "create_notification", create)
    run(svc._maybe_notify_low_credits(DB(), "u", before=50, after=30))  # above threshold
    run(svc._maybe_notify_low_credits(DB(), "u", before=30, after=20))  # crosses to 20%
    run(svc._maybe_notify_low_credits(DB(), "u", before=20, after=10))  # already below
    assert len(sent) == 1


# ----------------------------------------------------------------------------- expiry safety

def test_expiry_sweep_never_closes_positions_or_cancels_orders():
    src = (Path(__file__).resolve().parents[1] / "app" / "services" / "subscriptions" / "expiry.py").read_text()
    code = src.split('"""', 2)[2]  # skip module docstring
    for forbidden in ("close_position", "cancel_order", "_execute_ctrader_close", "_execute_demo_close", "global_kill_switch =", "delete("):
        assert forbidden not in code, forbidden


def test_expiry_pauses_only_flat_deployments_and_respects_live_flag(monkeypatch):
    from app.services.subscriptions import expiry

    dep_flat = SimpleNamespace(id="d1", user_id="u1", status="RUNNING", mode="DEMO", name="flat")
    dep_open = SimpleNamespace(id="d2", user_id="u1", status="RUNNING", mode="DEMO", name="open")
    dep_live = SimpleNamespace(id="d3", user_id="u1", status="RUNNING", mode="LIVE", name="live")
    open_counts = {"d1": 0, "d2": 2, "d3": 0}
    logs = []

    class Result:
        def __init__(self, value):
            self.value = value

        def unique(self):
            return self

        def scalars(self):
            return self

        def all(self):
            return self.value

        def scalar(self):
            return self.value

    class DB:
        async def execute(self, stmt):
            text_stmt = str(stmt)
            if "live_positions" in text_stmt:
                dep_id = stmt.compile().params.get("deployment_id_1")
                return Result(open_counts[dep_id])
            return Result([dep_flat, dep_open, dep_live])

    async def live_required(db):
        return True

    async def entitlements(db, uid):
        return _ent("BASIC")

    async def allows(db, e, key):
        return False

    async def logged(db, dep_id, event, since):
        return False

    async def write_log(db, dep, event, msg, level="INFO", meta=None):
        logs.append((dep.id, event))

    async def notify(*a, **k):
        return True

    from app.services.live import trading_safety

    monkeypatch.setattr(expiry, "live_trading_plan_required", live_required)
    monkeypatch.setattr(expiry, "get_user_entitlements", entitlements)
    monkeypatch.setattr(expiry, "plan_allows_feature", allows)
    monkeypatch.setattr(expiry, "_has_logged", logged)
    monkeypatch.setattr(expiry, "_notify_once", notify)
    monkeypatch.setattr(trading_safety, "write_live_log", write_log)
    monkeypatch.setattr(expiry.settings, "subscription_expiry_pause_live_mode", False, raising=False)

    out = run(expiry.enforce_live_trading_entitlements(DB(), datetime.now(timezone.utc)))
    assert out == {"paused": 1, "pending_flat": 1, "live_review": 1}
    assert dep_flat.status == "PAUSED"
    assert dep_open.status == "RUNNING"  # open positions keep protection/management
    assert dep_live.status == "RUNNING"  # LIVE auto-pause disabled until validated in DEMO
    assert ("d1", expiry.EVENT_PAUSED) in logs and ("d2", expiry.EVENT_PENDING_FLAT) in logs


def test_expiry_live_flag_on_pauses_flat_live_but_never_with_open_positions(monkeypatch):
    from app.services.subscriptions import expiry
    from app.services.live import trading_safety

    dep_live_flat = SimpleNamespace(id="l1", user_id="u1", status="RUNNING", mode="LIVE", name="flat")
    dep_live_open = SimpleNamespace(id="l2", user_id="u1", status="RUNNING", mode="LIVE", name="open")
    open_counts = {"l1": 0, "l2": 1}

    class Result:
        def __init__(self, value):
            self.value = value

        def unique(self):
            return self

        def scalars(self):
            return self

        def all(self):
            return self.value

        def scalar(self):
            return self.value

    class DB:
        async def execute(self, stmt):
            if "live_positions" in str(stmt):
                return Result(open_counts[stmt.compile().params.get("deployment_id_1")])
            return Result([dep_live_flat, dep_live_open])

    async def yes(*a, **k):
        return True

    async def no(*a, **k):
        return False

    async def entitlements(db, uid):
        return _ent("PRO", active=False)

    async def write_log(*a, **k):
        return None

    monkeypatch.setattr(expiry, "live_trading_plan_required", yes)
    monkeypatch.setattr(expiry, "get_user_entitlements", entitlements)
    monkeypatch.setattr(expiry, "plan_allows_feature", no)
    monkeypatch.setattr(expiry, "_has_logged", no)
    monkeypatch.setattr(expiry, "_notify_once", yes)
    monkeypatch.setattr(trading_safety, "write_live_log", write_log)
    monkeypatch.setattr(expiry.settings, "subscription_expiry_pause_live_mode", True, raising=False)

    out = run(expiry.enforce_live_trading_entitlements(DB(), datetime.now(timezone.utc)))
    assert out == {"paused": 1, "pending_flat": 1, "live_review": 0}
    assert dep_live_flat.status == "PAUSED"
    assert dep_live_open.status == "RUNNING"  # never paused while positions are open, even with the flag on


def _patch_entry_block(monkeypatch, *, role: str = "user", code: str = "FREE", active: bool = True, required: bool = True):
    from app.services.subscriptions import expiry

    class Result:
        def scalar_one_or_none(self):
            return role

    class DB:
        async def execute(self, stmt):
            return Result()

    async def entitlements(db, uid):
        return _ent(code, active=active)

    async def live_required(db):
        return required

    monkeypatch.setattr(expiry, "get_user_entitlements", entitlements)
    monkeypatch.setattr(expiry, "live_trading_plan_required", live_required)
    return expiry, DB()


@pytest.mark.parametrize(
    "role,code,active,required,policy,blocked",
    [
        ("user", "FREE", True, True, "STANDARD", True),
        ("user", "BASIC", True, True, "STANDARD", True),   # BASIC never includes Live Trading
        ("user", "PRO", False, True, "STANDARD", True),    # expired PRO
        ("user", "PRO", True, True, "STANDARD", False),
        ("user", "ULTIMATE", True, True, "STANDARD", False),
        ("admin", "FREE", True, True, "STANDARD", False),  # admins are exempt
        ("user", "FREE", True, False, "STANDARD", False),  # admin relaxed the generic gate
        ("user", "FREE", True, False, "FUNDED", True),     # funded stays subscriber-only
    ],
)
def test_live_entry_block_reason_matrix(monkeypatch, role, code, active, required, policy, blocked):
    expiry, db = _patch_entry_block(monkeypatch, role=role, code=code, active=active, required=required)
    for mode in ("DEMO", "LIVE"):
        dep = SimpleNamespace(user_id="u1", mode=mode, account_policy_type=policy)
        reason = run(expiry.live_entry_block_reason(db, dep))
        assert bool(reason) is blocked, (mode, reason)
        if blocked:
            assert reason.startswith(expiry.REASON_SUBSCRIPTION_EXPIRED)


def test_live_entry_block_fails_closed_without_owner(monkeypatch):
    expiry, db = _patch_entry_block(monkeypatch, code="ULTIMATE")
    assert run(expiry.live_entry_block_reason(db, SimpleNamespace(user_id=None, mode="DEMO")))


def _engine_harness(monkeypatch, *, risk_action: str, block_reason: str | None):
    """Drive the real execution-engine path with brokers stubbed; record what would hit a broker."""
    from app.services.live import execution_engine as eng
    from app.services.subscriptions import expiry

    calls: list[str] = []
    position = SimpleNamespace(side="SHORT", qty=Decimal("1"))

    class Sentinel(Exception):
        pass

    async def noop(*a, **k):
        return None

    class Trace:
        async def mark(self, *a, **k):
            return None

    async def safety(db, dep, sig, **_kw):
        return SimpleNamespace(allowed=True, reason=None)

    async def gate_open(db):  # global kill switch OFF: these tests isolate the subscription gate
        return SimpleNamespace(allowed=True, reason=None)

    async def risk(db, dep, sig):
        return eng.RiskResult(True, action=risk_action)

    open_calls = {"n": 0}

    async def open_positions(*a, **k):
        open_calls["n"] += 1
        if open_calls["n"] == 1 and risk_action == "CLOSE_AND_OPEN":
            return [position]
        raise Sentinel("entry path reached")

    async def demo_close(db, dep, sig, pos, price):
        calls.append("close")
        return SimpleNamespace(id="o1", status="FILLED")

    async def entry(*a, **k):
        calls.append("entry")
        return SimpleNamespace(id="o2", status="FILLED")

    async def block(db, dep):
        return block_reason

    monkeypatch.setattr(eng, "_trace_service", lambda: Trace())
    monkeypatch.setattr(eng, "_log", noop)
    monkeypatch.setattr(eng, "mark_heartbeat", noop)
    monkeypatch.setattr(eng, "create_equity_point", noop)
    monkeypatch.setattr(eng, "check_execution_safety", safety)
    monkeypatch.setattr(eng, "check_new_order_gate", gate_open)
    monkeypatch.setattr(eng, "validate_signal_for_execution", risk)
    monkeypatch.setattr(eng, "get_open_positions", open_positions)
    monkeypatch.setattr(eng, "_execute_demo_close", demo_close)
    for name in ("_execute_demo_entry", "_execute_ctrader_entry", "_execute_upstox_entry"):
        monkeypatch.setattr(eng, name, entry)
    monkeypatch.setattr(expiry, "live_entry_block_reason", block)

    dep = SimpleNamespace(id="d1", user_id="u1", mode="DEMO", broker_account_id=None, account_policy_type="STANDARD")
    sig = SimpleNamespace(id="s1", trace_id=None, signal_type="BUY", price="100", raw_payload={}, status="NEW", rejection_reason=None)
    return eng, dep, sig, calls, Sentinel


@pytest.mark.parametrize("risk_action", ["OPEN", "CLOSE_AND_OPEN"])
def test_engine_blocks_entries_but_still_runs_reversal_close(monkeypatch, risk_action):
    eng, dep, sig, calls, _ = _engine_harness(monkeypatch, risk_action=risk_action, block_reason="SUBSCRIPTION_EXPIRED: test")
    order = run(eng._execute_signal_for_account_inner(None, dep, sig))
    assert "entry" not in calls
    if risk_action == "CLOSE_AND_OPEN":
        assert calls == ["close"]          # existing position still closed by the strategy exit
        assert order is not None and sig.status == "EXECUTED"
    else:
        assert calls == [] and order is None
        assert sig.status == "REJECTED" and sig.rejection_reason.startswith("SUBSCRIPTION_EXPIRED")


def test_engine_entry_proceeds_past_gate_when_plan_allows(monkeypatch):
    eng, dep, sig, calls, Sentinel = _engine_harness(monkeypatch, risk_action="OPEN", block_reason=None)
    with pytest.raises(Sentinel):  # reached the normal entry path (max-open-positions check)
        run(eng._execute_signal_for_account_inner(None, dep, sig))
    assert sig.status == "NEW"


def test_engine_close_only_never_consults_subscription(monkeypatch):
    eng, dep, sig, calls, _ = _engine_harness(monkeypatch, risk_action="CLOSE_ONLY", block_reason="SUBSCRIPTION_EXPIRED: test")
    sig.signal_type = "EXIT"

    async def one_position(*a, **k):
        return [SimpleNamespace(side="LONG", qty=Decimal("1"))]

    monkeypatch.setattr(eng, "get_open_positions", one_position)
    run(eng._execute_signal_for_account_inner(None, dep, sig))
    assert calls == ["close"] and sig.status == "EXECUTED"


# ----------------------------------------------------------------------------- migration

def test_basic_plan_migration_is_additive_chained_and_reversible():
    src = (Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261212_basic_plan_tier.py").read_text()
    assert 'down_revision = "20261210_auth_session_hardening"' in src
    upgrade = src.split("def upgrade")[1].split("def downgrade")[0]
    assert "INSERT INTO plans" in upgrade and "UPDATE" not in upgrade and "DELETE" not in upgrade
    assert '"live_trading_access": False' in src
    assert '("YEARLY", "79.90"' in src and '("MONTHLY", "7.99"' in src
    downgrade = src.split("def downgrade")[1]
    assert "user_subscriptions" in downgrade and "payments" in downgrade  # referenced rows kept
