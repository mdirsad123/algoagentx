"""Phase 2: user dashboard summary accuracy (pure aggregation + feature restriction).

These tests need no database: SQL access is replaced by monkeypatched helpers.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone

import pytest

from app.api.v1 import dashboard as d

UID = uuid.uuid4()


def _std(i, ret, win_rate=0.5, pf=1.5, dd=-0.1, trades=10, strategy="s1", created="2026-12-01T10:00:00+00:00"):
    return d.normalize_standard_run({
        "id": f"std-{i}", "strategy_id": strategy, "strategy_name": strategy.upper(), "symbol": "XAUUSD", "timeframe": "15m",
        "return_pct": ret, "win_rate": win_rate, "profit_factor": pf, "max_drawdown": dd,
        "total_trades": trades, "winning_trades": round(trades * win_rate), "created_at": created,
    })


def _funded(i, ret, status="PASSED", dd=0.04, trades=20, wins=12, strategy="s2", created="2026-12-02T10:00:00+00:00"):
    return d.normalize_funded_run({
        "id": f"fund-{i}", "strategy_id": strategy, "strategy_name": strategy.upper(), "symbol": "EURUSD", "timeframe": "1h",
        "status": status, "created_at": created,
        "summary_json": {"return_pct": str(ret), "win_rate": str(wins / trades), "profit_factor": "1.8",
                          "max_drawdown_pct": str(dd), "total_trades": trades, "wins": wins},
    })


# ---------------------------------------------------------------- unit normalisation

def test_standard_units_are_normalised_to_percent():
    run = _std(1, ret=12.5, win_rate=0.6, dd=-0.083)
    assert run["return_pct"] == 12.5  # already a percent
    assert run["win_rate_pct"] == pytest.approx(60.0)
    assert run["max_drawdown_pct"] == pytest.approx(8.3)  # positive magnitude


def test_funded_fractions_are_normalised_to_percent():
    run = _funded(1, ret=0.0825, dd=0.041)
    assert run["return_pct"] == pytest.approx(8.25)
    assert run["max_drawdown_pct"] == pytest.approx(4.1)
    assert run["win_rate_pct"] == pytest.approx(60.0)
    assert run["passed"] is True


def test_funded_rule_failure_flags():
    assert _funded(1, -0.05, status="FAILED_MAX_DD")["rule_failed"] is True
    assert _funded(2, 0.01, status="INCOMPLETE")["rule_failed"] is False
    assert _funded(3, 0.01, status="PAYOUT_READY")["passed"] is True


def test_bad_funded_json_values_become_unavailable():
    run = d.normalize_funded_run({"id": "x", "status": "INCOMPLETE", "summary_json": {"return_pct": "NaN", "profit_factor": "oops"}})
    assert run["return_pct"] is None and run["profit_factor"] is None


# ---------------------------------------------------------------- aggregation

def test_empty_user_has_no_fake_metrics():
    agg = d.aggregate_runs([])
    assert agg["completed"] == 0
    assert agg["average_return_pct"] is None
    assert agg["win_rate_pct"] is None
    assert agg["profit_factor"] is None
    assert agg["max_drawdown_pct"] is None
    assert agg["best"] is None


def test_aggregate_best_average_and_weighted_win_rate():
    runs = [_std(1, 10.0, win_rate=0.5, trades=10, dd=-0.05), _std(2, -4.0, win_rate=0.25, trades=40, dd=-0.2), _std(3, 22.0, trades=0, pf=None)]
    agg = d.aggregate_runs(runs)
    assert agg["completed"] == 3
    assert agg["average_return_pct"] == pytest.approx((10 - 4 + 22) / 3)
    # (5 + 10 wins) / 50 trades
    assert agg["win_rate_pct"] == pytest.approx(30.0)
    assert agg["max_drawdown_pct"] == pytest.approx(20.0)
    assert agg["total_trades"] == 50
    assert agg["best"]["id"] == "std-3" and agg["best"]["kind"] == "STANDARD"


def test_profit_factor_median_ignores_runs_without_trades():
    runs = [_std(1, 1, pf=1.0), _std(2, 1, pf=3.0), _std(3, 1, pf=2.0), _std(4, 1, pf=99.0, trades=0)]
    assert d.aggregate_runs(runs)["profit_factor"] == 2.0


def test_trend_buckets_standard_and_funded_separately():
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)  # Friday
    trend = d.build_weekly_trend(
        ["2026-12-01T09:00:00+00:00", "2026-11-30T00:00:00+00:00", "2025-01-01T00:00:00+00:00"],
        ["2026-11-25T09:00:00Z"],
        weeks=4,
        now=now,
    )
    assert len(trend) == 4
    assert trend[-1] == {"week_start": "2026-11-30", "standard": 2, "funded": 0}
    assert trend[-2] == {"week_start": "2026-11-23", "standard": 0, "funded": 1}
    assert sum(w["standard"] for w in trend) == 2  # out-of-range run ignored


# ---------------------------------------------------------------- activity feed

def test_activity_feed_is_user_facing_only():
    feed = d.build_activity_feed(
        standard_runs=[_std(1, 5.0, created="2026-12-03T00:00:00+00:00")],
        funded_runs=[_funded(1, 0.02, created="2026-12-02T00:00:00+00:00")],
        failed_jobs=[{"id": "j1", "status": "failed", "at": "2026-12-04T00:00:00+00:00", "message": "Traceback: psycopg error"}],
        credit_rows=[{"id": "c1", "transaction_type": "debit", "amount": "-25", "created_at": "2026-12-01T00:00:00+00:00", "description": "engine"},
                     {"id": "c2", "transaction_type": "refund", "amount": "25", "created_at": "2026-11-30T00:00:00+00:00"}],
        subscription_rows=[{"id": "s1", "plan": "PRO", "period": "MONTHLY", "created_at": "2026-11-29T00:00:00+00:00"}],
        request_rows=[{"id": "r1", "title": "My EMA", "status": "REJECTED", "updated_at": "2026-11-28T00:00:00+00:00"}],
    )
    types = [e["type"] for e in feed]
    assert types == [
        "BACKTEST_FAILED", "BACKTEST_COMPLETED", "FUNDED_BACKTEST_COMPLETED",
        "CREDITS_DEDUCTED", "CREDITS_REFUNDED", "SUBSCRIPTION_ACTIVATED", "STRATEGY_REQUEST_REJECTED",
    ]
    blob = json.dumps(feed).lower()
    assert "traceback" not in blob and "psycopg" not in blob and "engine" not in blob
    assert feed[3]["title"] == "25 credits used"


def test_activity_feed_tolerates_unavailable_sources():
    assert d.build_activity_feed(standard_runs=[], funded_runs=[], failed_jobs=None, credit_rows=None, subscription_rows=None, request_rows=None) == []


# ---------------------------------------------------------------- endpoint behaviour

class _FakeDB:
    async def rollback(self):
        return None


def _run_endpoint(monkeypatch, features, *, backtests_fail=False):
    calls = {"broker": 0, "live": 0}

    async def fake_features(db, uid):
        # Plan-aware feature states (admin layer AND plan layer), as get_feature_states returns.
        if features is None:
            raise RuntimeError("db down")
        states = {k: {"available": bool(v), "read_only_access": False} for k, v in features.items()}
        return {"features": features, "states": states}

    async def fake_broker(db, user_id):
        calls["broker"] += 1
        return {"total_broker_accounts": 1, "connected_brokers": 1, "active_broker_accounts": 1, "accounts": []}, []

    async def fake_live(db, user_id):
        calls["live"] += 1
        return {"running_deployments": 1}, [], []

    async def fake_strategies(db, uid, live_enabled):
        return {"total_strategies": 4, "live_enabled_seen": live_enabled}

    async def fake_backtests(db, uid):
        if backtests_fail:
            return {"standard": None, "funded": None, "completed_backtests": None}, [], [], None
        return {"standard": d.aggregate_runs([_std(1, 3.0)]), "funded": d.aggregate_runs([]), "completed_backtests": 1}, [_std(1, 3.0)], [], []

    async def fake_billing(db, uid):
        return {"credit_balance": 120, "wallet_credits": 20, "subscription_credits": 100, "subscription_plan": "FREE"}

    async def fake_sources(db, uid):
        return {"credit_rows": [], "subscription_rows": [], "request_rows": []}

    monkeypatch.setattr(d, "get_feature_states", fake_features)
    monkeypatch.setattr(d, "_broker_summary", fake_broker)
    monkeypatch.setattr(d, "_live_summary", fake_live)
    monkeypatch.setattr(d, "_strategy_summary", fake_strategies)
    monkeypatch.setattr(d, "_backtest_summary", fake_backtests)
    monkeypatch.setattr(d, "_billing_summary", fake_billing)
    monkeypatch.setattr(d, "_activity_sources", fake_sources)

    response = asyncio.run(d.get_user_dashboard_summary(current_user={"user_id": str(UID)}, db=_FakeDB()))
    body = json.loads(response.body) if hasattr(response, "body") else response
    return body["data"], calls


def test_restricted_features_are_not_loaded(monkeypatch):
    data, calls = _run_endpoint(monkeypatch, {"brokers": False, "live_trading": False, "alerts": False})
    assert calls == {"broker": 0, "live": 0}
    assert data["portfolio"] is None and data["live_trading"] is None
    assert data["strategies"]["live_enabled_seen"] is False
    assert data["recent"]["recent_broker_logs"] == []


def test_enabled_features_load_real_data(monkeypatch):
    data, calls = _run_endpoint(monkeypatch, {"brokers": True, "live_trading": True, "alerts": False})
    assert calls == {"broker": 1, "live": 1}
    assert data["portfolio"]["connected_brokers"] == 1
    assert data["live_trading"]["running_deployments"] == 1


def test_feature_lookup_failure_fails_closed(monkeypatch):
    data, calls = _run_endpoint(monkeypatch, None)
    assert data["features"] is None
    assert calls == {"broker": 0, "live": 0}


def test_downgraded_user_keeps_read_only_view_of_existing_data(monkeypatch):
    """Plan no longer includes a feature, but the user's own existing records stay viewable."""
    calls = {"broker": 0, "live": 0}

    async def fake_states(db, uid):
        return {
            "features": {"brokers": False, "live_trading": False, "alerts": False},
            "states": {
                "brokers": {"available": False, "read_only_access": True, "state": "upgrade_required"},
                "live_trading": {"available": False, "read_only_access": False, "state": "upgrade_required"},
                "alerts": {"available": False, "read_only_access": False, "state": "upgrade_required"},
            },
        }

    data, calls = _run_endpoint(monkeypatch, {"brokers": False, "live_trading": False, "alerts": False})
    monkeypatch.setattr(d, "get_feature_states", fake_states)
    response = asyncio.run(d.get_user_dashboard_summary(current_user={"user_id": str(UID)}, db=_FakeDB()))
    body = json.loads(response.body) if hasattr(response, "body") else response
    assert body["data"]["portfolio"] is not None  # existing broker records shown read-only
    assert body["data"]["live_trading"] is None
    assert body["data"]["feature_states"]["brokers"]["state"] == "upgrade_required"


def test_backtest_failure_is_reported_as_unavailable(monkeypatch):
    data, _ = _run_endpoint(monkeypatch, {"brokers": False, "live_trading": False, "alerts": False}, backtests_fail=True)
    assert data["backtests"]["completed_backtests"] is None
    assert data["backtests"]["standard"] is None


# ---------------------------------------------------------------- partial availability

def test_combined_count_is_unavailable_when_one_source_fails(monkeypatch):
    """A failed funded query must not turn the combined count into a standard-only total."""
    results = iter([
        [{"id": "a", "strategy_id": "s1", "return_pct": 5, "win_rate": 0.5, "total_trades": 4, "winning_trades": 2, "created_at": "2026-12-01T00:00:00+00:00"}],
        None,  # funded rows query failed
        [],    # failed jobs
    ])

    async def fake_rows(db, sql, params):
        return next(results)

    async def fake_scalar(db, sql, params):
        return 0

    async def fake_exists(db, name):
        return True

    monkeypatch.setattr(d, "_safe_rows_opt", fake_rows)
    monkeypatch.setattr(d, "_safe_scalar_opt", fake_scalar)
    monkeypatch.setattr(d, "_table_exists", fake_exists)
    summary, *_ = asyncio.run(d._backtest_summary(_FakeDB(), UID))
    assert summary["standard"]["completed"] == 1
    assert summary["funded"] is None
    assert summary["combined_completed_runs"] is None
    assert summary["completed_backtests"] is None


def test_missing_funded_table_means_zero_funded_runs(monkeypatch):
    results = iter([[], []])

    async def fake_rows(db, sql, params):
        return next(results)

    async def fake_scalar(db, sql, params):
        return 0

    async def fake_exists(db, name):
        return name != "funded_backtest_runs"

    monkeypatch.setattr(d, "_safe_rows_opt", fake_rows)
    monkeypatch.setattr(d, "_safe_scalar_opt", fake_scalar)
    monkeypatch.setattr(d, "_table_exists", fake_exists)
    summary, *_ = asyncio.run(d._backtest_summary(_FakeDB(), UID))
    assert summary["funded"]["completed"] == 0
    assert summary["funded"]["failed"] == 0
    assert summary["combined_completed_runs"] == 0
