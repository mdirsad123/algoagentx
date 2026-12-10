"""Copy Trading setup from Settings: follower specs, own-risk payloads, ownership, isolation, keep_mapped."""
import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.live import funded_copy_service as fcs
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
                funded_attach_mode="NEW_OR_RESET_ACCOUNT", funded_fixed_risk_pct=Decimal("0.005"),
                funded_safety_buffer_pct=Decimal("0.05"), funded_configured_max_risk_pct=Decimal("0.01"))
    spec.update(kw)
    return spec


def _broker(source, **kw):
    b = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.UUID(source["user_id"]), status="CONNECTED", mode="DEMO",
                        broker_code="TRADELOCKER", broker_name="TRADELOCKER", account_label="X940")
    for k, v in kw.items():
        setattr(b, k, v)
    return b


# --------------------------------------------------------------------------- payload: follower's own risk


def test_payload_uses_follower_risk_never_source_amount():
    src = setup.source_values(_source())
    spec = _spec(funded_fixed_risk_pct=Decimal("0.0035"))
    payload = setup.follower_payload(src, spec, "X940")
    assert payload["funded_fixed_risk_pct"] == Decimal("0.0035")
    assert payload["risk_per_trade"] == Decimal("0.0035")       # not the source's 2%
    assert payload["funded_risk_mode"] == "FIXED"
    assert payload["funded_safety_buffer_pct"] == Decimal("0.05")
    assert payload["funded_configured_max_risk_pct"] == Decimal("0.01")
    assert payload["broker_account_id"] == str(spec["broker_account_id"])
    assert payload["funded_profile_id"] == str(spec["funded_profile_id"])
    assert payload["funded_phase_number"] == 1
    assert payload["account_policy_type"] == "FUNDED"


def test_payload_copies_routing_and_is_execution_only():
    src = setup.source_values(_source())
    payload = setup.follower_payload(src, _spec(), "X940")
    for field in ("strategy_id", "instrument", "timeframe", "mode", "rr_ratio", "allow_short"):
        assert payload[field] == src[field]
    assert payload["auto_runner_enabled"] is False and payload["auto_trade_enabled"] is False
    assert payload["copy_trading_enabled"] is False and payload["copy_broker_account_ids"] == []
    assert payload["funded_initialization_json"] is None
    assert payload["name"] == "GOLD funded → X940"


def test_payload_is_accepted_by_the_create_schema():
    from app.schemas.live_trading import StrategyDeploymentCreate
    src = setup.source_values(_source())
    created = StrategyDeploymentCreate(**setup.follower_payload(src, _spec(), "X940"))
    assert created.account_policy_type == "FUNDED" and created.auto_runner_enabled is False


# --------------------------------------------------------------------------- spec / broker checks


@pytest.mark.parametrize("change,needle", [
    ({"funded_fixed_risk_pct": Decimal("0")}, "fixed risk"),
    ({"funded_fixed_risk_pct": Decimal("0.2")}, "fixed risk"),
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
    out = setup.duplicate_account_reasons(specs, {str(b): "dep"})
    assert out[0] == []
    assert any("more than one" in r for r in out[1])
    assert any("already a follower" in r for r in out[2])


# --------------------------------------------------------------------------- set_followers keep_mapped


class _MapDb:
    def __init__(self, already, deployments):
        self.already, self.deployments, self.added, self.deleted = already, deployments, [], []

    async def execute(self, stmt):
        text = str(stmt)
        if "funded_copy_followers.target_deployment_id" in text and "source_deployment_id !=" not in text \
                and "SELECT funded_copy_followers.target_deployment_id" in text:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.already)))
        if "source_deployment_id !=" in text:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    async def get(self, model, key):
        return self.deployments.get(str(key))

    def add(self, row):
        self.added.append(row)

    async def delete(self, row):
        self.deleted.append(row)

    async def flush(self):
        pass


def _map(monkeypatch, reasons_by_id, keep, already):
    source = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), account_policy_type="FUNDED")
    deps = {tid: SimpleNamespace(id=tid, broker_account_id=uuid.uuid4()) for tid in reasons_by_id}

    async def block(db, src, target, **kw):
        return list(reasons_by_id[str(target.id)])

    monkeypatch.setattr(fcs, "follower_block_reasons", block)
    db = _MapDb(already, deps)
    return asyncio.run(fcs.set_followers(db, source, list(reasons_by_id), keep_mapped=keep))


def test_kept_follower_with_transient_block_stays_mapped(monkeypatch):
    tid = str(uuid.uuid4())
    rows = _map(monkeypatch, {tid: ["Follower funded account is LOCKED"]}, keep=[tid], already=[tid])
    assert len(rows) == 1


def test_new_follower_with_block_is_rejected(monkeypatch):
    tid = str(uuid.uuid4())
    with pytest.raises(fcs.FundedCopyConfigError):
        _map(monkeypatch, {tid: ["Follower funded account is LOCKED"]}, keep=[tid], already=[])


@pytest.mark.parametrize("hard", ["Follower deployment not found", "A deployment cannot follow itself",
                                  "Funded copy chains are not allowed",
                                  "Follower must use its own broker account"])
def test_kept_follower_with_hard_reason_still_rejected(monkeypatch, hard):
    tid = str(uuid.uuid4())
    with pytest.raises(fcs.FundedCopyConfigError):
        _map(monkeypatch, {tid: [hard]}, keep=[tid], already=[tid])


# --------------------------------------------------------------------------- apply: per-follower isolation


class _ApplyDb:
    def __init__(self):
        self.rollbacks = self.commits = 0

    async def execute(self, stmt):
        return SimpleNamespace(all=lambda: [])

    async def get(self, model, key):
        return SimpleNamespace(id=key)

    async def rollback(self):
        self.rollbacks += 1

    async def commit(self):
        self.commits += 1


def test_apply_one_follower_failure_does_not_block_others(monkeypatch):
    from app.api.v1 import live_deployments as ld

    source_row = _source()
    user = {"id": str(source_row.user_id)}
    ok_account, bad_account, invalid_account = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    created_payloads, mapped = [], {}

    async def source_for_copy(db, deployment_id, current_user):
        return source_row

    async def static(db, source, spec, current_user):
        if spec["broker_account_id"] == invalid_account:
            return ["Broker account not found"], None
        return [], SimpleNamespace(account_label=str(spec["broker_account_id"])[:4])

    async def create(payload, db, current_user, dry_run=False):
        assert dry_run is False
        created_payloads.append(payload)
        if str(payload.broker_account_id) == str(bad_account):
            raise HTTPException(status_code=400, detail="Account is assigned to another funded profile")
        return {"data": {"id": str(uuid.uuid4())}}

    async def get_dep(db, deployment_id, current_user):
        return source_row

    async def block(db, source, target, **kw):
        return []

    async def set_f(db, source, targets, keep_mapped=()):
        mapped["targets"] = list(targets)
        return []

    async def options(db, source):
        return []

    async def write_log(*a, **k):
        pass

    monkeypatch.setattr(ld, "_funded_source_for_copy", source_for_copy)
    monkeypatch.setattr(ld, "_follower_static_reasons", static)
    monkeypatch.setattr(ld, "_create_deployment_impl", create)
    monkeypatch.setattr(ld, "get_deployment_or_404", get_dep)
    monkeypatch.setattr(ld, "_write_log", write_log)
    monkeypatch.setattr(fcs, "follower_block_reasons", block)
    monkeypatch.setattr(fcs, "set_followers", set_f)
    monkeypatch.setattr(fcs, "follower_options", options)

    from app.schemas.live_trading import FundedFollowersApply
    body = FundedFollowersApply(new_followers=[_spec(broker_account_id=bad_account), _spec(broker_account_id=ok_account),
                                               _spec(broker_account_id=invalid_account)])
    db = _ApplyDb()
    out = asyncio.run(ld.apply_funded_followers(source_row.id, body, db=db, current_user=user))["data"]["results"]
    assert [r["created"] for r in out] == [False, True, False]
    assert "another funded profile" in out[0]["reasons"][0]
    assert out[1]["mapped"] is True and len(mapped["targets"]) == 1
    assert out[2]["reasons"] == ["Broker account not found"]
    assert len(created_payloads) == 2                    # the invalid one never reached the create workflow
    assert all(p.auto_runner_enabled is False and p.auto_trade_enabled is False for p in created_payloads)
    assert db.rollbacks >= 1 and db.commits == 1
