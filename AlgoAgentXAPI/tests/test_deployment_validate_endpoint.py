"""Focused: POST /live/deployments/validate is a rolled-back dry run returning the server verdict."""
import asyncio
from types import SimpleNamespace

from fastapi import HTTPException

from app.api.v1 import live_deployments as ld


class DB:
    def __init__(self):
        self.rolled_back = 0
        self.committed = 0

    async def rollback(self):
        self.rolled_back += 1

    async def commit(self):
        self.committed += 1


def _payload():
    return SimpleNamespace(broker_account_id="acct-1")


def test_blocked_verdict_carries_server_reason_and_rolls_back(monkeypatch):
    async def impl(payload, db, user, *, dry_run=False):
        assert dry_run is True
        raise HTTPException(status_code=400, detail="Broker currency EUR does not match funded profile currency USD.")
    monkeypatch.setattr(ld, "_create_deployment_impl", impl)
    db = DB()
    body = asyncio.run(ld.validate_deployment(_payload(), db, {"id": "u"}))
    data = body["data"] if isinstance(body, dict) else body
    assert data["ready"] is False and "does not match" in data["reason"] and data["status_code"] == 400
    assert db.rolled_back == 1 and db.committed == 0


def test_structured_detail_reason(monkeypatch):
    async def impl(payload, db, user, *, dry_run=False):
        raise HTTPException(status_code=400, detail={"code": "RULES_INCOMPLETE", "message": "rules incomplete", "issues": []})
    monkeypatch.setattr(ld, "_create_deployment_impl", impl)
    data = asyncio.run(ld.validate_deployment(_payload(), DB(), {"id": "u"}))["data"]
    assert data["ready"] is False and data["reason"] == "rules incomplete" and data["detail"]["code"] == "RULES_INCOMPLETE"


def test_ready_verdict_passthrough(monkeypatch):
    async def impl(payload, db, user, *, dry_run=False):
        return {"ready": True, "reason": None, "account_policy_type": "FUNDED", "guard": {"allowed_new_entry": True}}
    monkeypatch.setattr(ld, "_create_deployment_impl", impl)
    data = asyncio.run(ld.validate_deployment(_payload(), DB(), {"id": "u"}))["data"]
    assert data["ready"] is True and data["checked_at"] and data["broker_account_id"] == "acct-1"


def test_create_route_is_not_a_dry_run(monkeypatch):
    seen = {}
    async def impl(payload, db, user, *, dry_run=False):
        seen["dry_run"] = dry_run
        return "created"
    monkeypatch.setattr(ld, "_create_deployment_impl", impl)
    assert asyncio.run(ld.create_deployment(_payload(), DB(), {"id": "u"})) == "created" and seen["dry_run"] is False


def test_dry_run_branch_rolls_back_before_any_commit():
    import inspect
    src = inspect.getsource(ld._create_deployment_impl)
    dry, commit = src.index("if dry_run:"), src.index("await db.commit()\n    await db.refresh(row)")
    assert dry < commit and "await db.rollback()" in src[dry:commit] and "return result" in src[dry:commit]
    assert "enqueue_history_warmup" not in src[:commit]  # warm-up only after a real commit


def test_last_test_equity_is_null_not_string_none():
    src = inspect_src = __import__("inspect").getsource(ld)
    assert '"equity": str(info.get("equity")),' not in src
    assert src.count('"equity": str(info.get("equity")) if info.get("equity") is not None else None') == 2
