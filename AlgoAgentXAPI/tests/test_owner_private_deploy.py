"""Owner-private live deployment: opt-in, allowlisted, own + verified private strategy only."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.services.live import owner_private_strategy as op
from app.services.live.strategy_runner import _validate_strategy_gate
from app.services.strategy_registry import resolve_strategy
from app.services.strategy_sandbox.contract import content_sha256_for_row

OWNER = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
SRC = '''import numpy as np
import pandas as pd


class Strategy:
    def __init__(self, df, **kwargs):
        self.df = df.copy()

    def generate(self):
        out = self.df.copy()
        out["Position"] = 0
        return out
'''


def make_row(**over):
    params = {"source_code": SRC, "engine_mode": "USER_SANDBOX", "strategy_params": {},
              "authoring": {"schema_version": 1, "method": "PYTHON_UPLOAD"}}
    row = SimpleNamespace(id=uuid.uuid4(), name="mine", visibility="PRIVATE", created_by=OWNER,
                          creation_method="PYTHON_UPLOAD", lifecycle_status="BACKTEST_READY",
                          parameters=params, default_runtime_config=None,
                          is_deployable_demo=False, is_live_approved=False, is_deployable_paper=False)
    row.content_sha256 = content_sha256_for_row(params, None)
    for k, v in over.items():
        setattr(row, k, v)
    return row


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "live_owner_private_deploy_enabled", True, raising=False)
    monkeypatch.setattr(settings, "live_owner_private_deploy_user_ids", f" {OWNER.upper()} ,", raising=False)
    monkeypatch.setattr(settings, "live_owner_private_deploy_modes", "DEMO,LIVE", raising=False)


def test_default_off_blocks_everything(monkeypatch):
    monkeypatch.setattr(settings, "live_owner_private_deploy_enabled", False, raising=False)
    monkeypatch.setattr(settings, "live_owner_private_deploy_user_ids", OWNER, raising=False)
    row = make_row()
    assert not op.is_eligible(row, OWNER, "LIVE")
    assert op.live_parameters(row, OWNER)["engine_mode"] == "USER_SANDBOX"
    with pytest.raises(HTTPException, match="Only published"):
        _validate_strategy_gate(row, "LIVE", OWNER)


def test_allowlisted_owner_verified_private_is_eligible(enabled):
    row = make_row()
    assert op.ineligibility_reason(row, OWNER, "LIVE") is None
    assert op.eligible_modes(row, OWNER) == ["DEMO", "LIVE"]
    _validate_strategy_gate(row, "LIVE", OWNER)          # does not raise
    params = op.live_parameters(row, OWNER)
    assert params["engine_mode"] == "DYNAMIC_DB" and row.parameters["engine_mode"] == "USER_SANDBOX"
    klass, _, _ = resolve_strategy(str(row.id), row.name, params)
    assert klass.__name__ == "Strategy"


def test_other_user_cannot_deploy_owners_private_strategy(enabled):
    row = make_row()
    assert not op.is_eligible(row, OTHER, "DEMO")
    with pytest.raises(HTTPException, match="Only published"):
        _validate_strategy_gate(row, "DEMO", OTHER)
    assert op.live_parameters(row, OTHER)["engine_mode"] == "USER_SANDBOX"


def test_allowlisted_user_cannot_deploy_someone_elses_private_strategy(enabled):
    row = make_row(created_by=OTHER)
    assert "creator" in op.ineligibility_reason(row, OWNER, "LIVE")


def test_edit_after_verification_blocks(enabled):
    row = make_row()
    row.parameters = dict(row.parameters, source_code=SRC + "\n# edited\n")   # hash no longer matches
    assert "Verify" in op.ineligibility_reason(row, OWNER, "LIVE")
    with pytest.raises(HTTPException, match="Verify"):
        _validate_strategy_gate(row, "LIVE", OWNER)
    assert op.live_parameters(row, OWNER)["engine_mode"] == "USER_SANDBOX"


@pytest.mark.parametrize("lifecycle", ["DRAFT", "VERIFICATION_FAILED", "ARCHIVED", "VERIFICATION_PENDING"])
def test_not_verified_lifecycle_blocks(enabled, lifecycle):
    assert not op.is_eligible(make_row(lifecycle_status=lifecycle), OWNER, "DEMO")


def test_mode_restriction(enabled, monkeypatch):
    monkeypatch.setattr(settings, "live_owner_private_deploy_modes", "DEMO", raising=False)
    row = make_row()
    assert op.is_eligible(row, OWNER, "DEMO") and not op.is_eligible(row, OWNER, "LIVE")
    assert op.eligible_modes(row, OWNER) == ["DEMO"]


def test_public_strategy_keeps_gate_rule(enabled):
    row = make_row(visibility="PUBLIC")
    assert not op.is_eligible(row, OWNER, "LIVE")
    with pytest.raises(HTTPException, match="not enabled for LIVE"):
        _validate_strategy_gate(row, "LIVE", OWNER)


def test_resolve_strategy_still_refuses_user_sandbox():
    with pytest.raises(ValueError, match="user-authored"):
        resolve_strategy("x", "x", {"source_code": SRC, "engine_mode": "USER_SANDBOX"})
