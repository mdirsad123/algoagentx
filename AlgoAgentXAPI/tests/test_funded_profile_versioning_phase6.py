"""Focused DB-free checks for Funded V1 Phase 6 profile versioning."""
from __future__ import annotations

import importlib.util
import inspect
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
REVISION = "20270105_funded_profile_versions"
PARENT = "20270104_funded_copy_trading"


def test_phase6_migration_is_single_head_and_follows_phase5():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(API_ROOT / "alembic.ini")))
    heads = script.get_heads()
    assert len(heads) == 1 and REVISION in {r.revision for r in script.iterate_revisions(heads[0], "base")}
    assert script.get_revision(REVISION).down_revision == PARENT


def test_phase6_migration_matches_profile_version_model():
    spec = importlib.util.spec_from_file_location("funded_profile_versions_phase6", API_ROOT / "alembic" / "versions" / f"{REVISION}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = inspect.getsource(module)
    for required in (
        "funded_account_profile_versions",
        "source_template_id",
        "source_template_version",
        "metadata_json",
        "uq_funded_profile_versions_profile_version",
        "ck_funded_profile_versions_version",
        "ck_funded_profile_versions_rule_status",
    ):
        assert required in source

    from app.db.models.funded_backtests import FundedAccountProfile, FundedAccountProfileVersion
    assert {"version", "source_template_id", "source_template_version", "metadata_json"} <= set(FundedAccountProfile.__table__.columns.keys())
    constraints = {c.name for c in FundedAccountProfileVersion.__table__.constraints if c.name}
    assert {
        "uq_funded_profile_versions_profile_version",
        "ck_funded_profile_versions_version",
        "ck_funded_profile_versions_rule_status",
    } <= constraints


def test_phase6_offline_upgrade_and_downgrade_sql():
    import os

    env = {**os.environ, "PYTHONPATH": str(API_ROOT)}
    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", f"{PARENT}:{REVISION}", "--sql"],
        cwd=API_ROOT, capture_output=True, text=True, env=env, timeout=120,
    )
    assert up.returncode == 0, up.stderr[-2500:]
    assert "CREATE TABLE funded_account_profile_versions" in up.stdout
    assert "ADD COLUMN version" in up.stdout
    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", f"{REVISION}:{PARENT}", "--sql"],
        cwd=API_ROOT, capture_output=True, text=True, env=env, timeout=120,
    )
    assert down.returncode == 0, down.stderr[-2500:]
    assert "DROP TABLE funded_account_profile_versions" in down.stdout


def test_profile_update_requires_optimistic_version_token():
    from app.schemas.funded_backtests import FundedProfileUpdate

    base = {
        "name": "Demo Funded",
        "provider_name": "Example",
        "challenge_type": "ONE_STEP",
        "account_size": "10000",
        "account_currency": "USD",
        "is_template": False,
        "is_active": True,
        "description": None,
        "payout_config": None,
        "rules_json": {"rule_timezone": "UTC", "daily_reset_time": "00:00", "profit_target_metric": "BALANCE"},
        "metadata_json": None,
        "phases": [{
            "phase_number": 1, "phase_name": "Phase 1", "profit_target_pct": "0.08",
            "daily_drawdown_pct": "0.04", "daily_drawdown_mode": "STATIC_INITIAL_BALANCE",
            "max_drawdown_pct": "0.10", "max_drawdown_mode": "STATIC_INITIAL_BALANCE",
            "minimum_trading_days": 0, "qualifying_day_mode": "ANY_TRADE_DAY",
            "profit_target_required": True, "reset_balance_after_pass": False, "sequence": 1,
        }],
        "risk_tiers": [],
    }
    with pytest.raises(Exception):
        FundedProfileUpdate.model_validate(base)
    parsed = FundedProfileUpdate.model_validate({**base, "expected_version": 3})
    assert parsed.expected_version == 3
    with pytest.raises(Exception):
        FundedProfileUpdate.model_validate({**base, "expected_version": 0})


def test_profile_version_schema_readiness_is_cached_and_fail_closed():
    import asyncio
    from app.services.funded_backtest.profile_versioning import (
        profile_version_schema_ready,
        reset_profile_version_schema_cache_for_tests,
    )

    class Result:
        def __init__(self, value):
            self.value = value
        def scalar(self):
            return self.value

    class FakeDB:
        def __init__(self, value):
            self.value = value
            self.calls = 0
        async def execute(self, _statement):
            self.calls += 1
            return Result(self.value)

    async def run():
        reset_profile_version_schema_cache_for_tests()
        missing = FakeDB(False)
        assert await profile_version_schema_ready(missing, ttl_seconds=60) is False
        assert await profile_version_schema_ready(missing, ttl_seconds=60) is False
        assert missing.calls == 1
        reset_profile_version_schema_cache_for_tests()
        ready = FakeDB(True)
        assert await profile_version_schema_ready(ready) is True
        assert await profile_version_schema_ready(ready) is True
        assert ready.calls == 1
        reset_profile_version_schema_cache_for_tests()

    asyncio.run(run())


def test_profile_api_uses_row_lock_and_rejects_stale_versions():
    source = (API_ROOT / "app/api/v1/funded_backtests.py").read_text(encoding="utf-8")
    assert "write=True, lock=True" in source
    assert "payload.expected_version" in source
    assert "FUNDED_PROFILE_VERSION_CONFLICT" in source
    assert "with_for_update(of=FundedAccountProfile)" in source


def test_live_profile_version_apply_is_account_locked_and_requires_schema():
    source = (API_ROOT / "app/api/v1/live_deployments.py").read_text(encoding="utf-8")
    start = source.index('@router.post("/{deployment_id}/funded/apply-profile-version")')
    end = source.index('@router.post("/{deployment_id}/funded/confirm-official-pass")', start)
    block = source[start:end]
    assert "profile_version_schema_ready" in block
    assert "account_execution_lock" in block
    assert "wait_seconds=5.0" in block


def test_frontend_has_template_creation_history_and_version_aware_update():
    app_root = API_ROOT.parent / "AlgoAgentXApp"
    api = (app_root / "lib/api/funded-backtests.ts").read_text(encoding="utf-8")
    dialog = (app_root / "components/backtest-workspace/FundedBacktestWorkspace.tsx").read_text(encoding="utf-8")
    live_page = (app_root / "app/(user)/live-trading/new/page.tsx").read_text(encoding="utf-8")
    assert "expected_version: expectedVersion" in api
    assert "allowTemplate={isAdmin}" in dialog
    assert "Publish as shared admin template" in dialog
    assert "ProfileVersionHistory" in live_page


def test_profile_risk_defaults_prefill_backtest_and_live_setup():
    app_root = API_ROOT.parent / "AlgoAgentXApp"
    backtest = (app_root / "components/backtest-workspace/FundedBacktestWorkspace.tsx").read_text(encoding="utf-8")
    live = (app_root / "app/(user)/live-trading/new/page.tsx").read_text(encoding="utf-8")
    assert "selectedProfile?.metadata_json?.risk_defaults" in backtest
    assert "riskDefaults = profile.metadata_json?.risk_defaults" in live
    assert "funded_risk_mode: riskDefaults.risk_mode" in live
    assert "funded_fixed_risk_pct: Number(riskDefaults.fixed_risk_pct)" in live
    assert "funded_safety_buffer_pct: Number(riskDefaults.safety_buffer_pct)" in live
