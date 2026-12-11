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
    spec = _spec(funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.0035"))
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


def test_dynamic_payload_uses_followers_own_profile_and_no_fixed_or_source_risk():
    from app.schemas.live_trading import StrategyDeploymentCreate
    src = setup.source_values(_source())
    spec = _spec(funded_risk_mode="DYNAMIC", funded_fixed_risk_pct=None, funded_configured_max_risk_pct=Decimal("0.008"))
    payload = setup.follower_payload(src, spec, "X940")
    assert payload["funded_risk_mode"] == "DYNAMIC"
    assert "funded_fixed_risk_pct" not in payload or payload["funded_fixed_risk_pct"] is None
    assert payload["funded_profile_id"] == str(spec["funded_profile_id"])         # the follower's own profile
    assert payload["funded_configured_max_risk_pct"] == Decimal("0.008")           # max risk kept in DYNAMIC
    assert payload["funded_safety_buffer_pct"] == Decimal("0.05")
    # The source's risk, lot size, quantity and tiers are never part of the follower payload.
    for absent in ("funded_risk_plan_snapshot", "funded_profile_snapshot", "fixed_quantity", "max_quantity"):
        assert payload.get(absent) is None
    assert payload.get("risk_per_trade") != Decimal("0.02")                         # never the source's 2%
    created = StrategyDeploymentCreate(**payload)                                   # accepted by the create schema
    assert created.funded_risk_mode == "DYNAMIC" and created.funded_fixed_risk_pct is None


def test_fixed_payload_is_accepted_by_the_create_schema():
    from app.schemas.live_trading import StrategyDeploymentCreate
    src = setup.source_values(_source())
    created = StrategyDeploymentCreate(**setup.follower_payload(
        src, _spec(funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.004")), "X940"))
    assert created.funded_risk_mode == "FIXED" and created.funded_fixed_risk_pct == Decimal("0.004")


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


def test_account_state_and_currency_preflight_reasons():
    spec = _spec()
    assert setup.account_state_reasons(None, spec, 1) == []
    same = SimpleNamespace(status="ACTIVE", profile_id=spec["funded_profile_id"], phase_number=1)
    assert setup.account_state_reasons(same, spec, 1) == []
    other = SimpleNamespace(status="ACTIVE", profile_id=uuid.uuid4(), phase_number=1)
    assert any("another funded profile" in r for r in setup.account_state_reasons(other, spec, 1))
    assert setup.account_state_reasons(SimpleNamespace(status="PENDING_VERIFICATION", profile_id=uuid.uuid4(),
                                                       phase_number=2), spec, 1) == []
    profile = SimpleNamespace(account_currency="USD")
    assert setup.currency_reasons({"currency": "USD"}, profile) == []
    assert setup.currency_reasons({}, profile) == []                                # verified fresh at apply
    assert any("EUR" in r for r in setup.currency_reasons({"currency": "EUR"}, profile))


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

    async def create(payload, db, current_user, dry_run=False, defer_in_progress_verification=False):
        assert dry_run is False
        assert defer_in_progress_verification is True      # Save never walks broker history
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


def test_apply_creates_dynamic_and_fixed_followers_and_isolates_failures(monkeypatch):
    from app.api.v1 import live_deployments as ld
    from app.schemas.live_trading import FundedFollowersApply

    source_row = _source()
    user = {"id": str(source_row.user_id)}
    dyn, fix, bad1, bad2 = (uuid.uuid4() for _ in range(4))
    created = []

    async def source_for_copy(db, deployment_id, current_user):
        return source_row

    async def static(db, source, spec, current_user):
        return setup.spec_reasons(spec, source), SimpleNamespace(account_label="acc")

    async def create(payload, db, current_user, dry_run=False, defer_in_progress_verification=False):
        assert dry_run is False
        assert defer_in_progress_verification is True      # Save never walks broker history
        if str(payload.broker_account_id) in (str(bad1), str(bad2)):
            raise HTTPException(status_code=400, detail={"message": "In-progress funded state cannot be verified"})
        created.append(payload)
        return {"data": {"id": str(uuid.uuid4())}}

    async def get_dep(db, deployment_id, current_user):
        return source_row

    async def ok(*a, **k):
        return []

    monkeypatch.setattr(ld, "_funded_source_for_copy", source_for_copy)
    monkeypatch.setattr(ld, "_follower_static_reasons", static)
    monkeypatch.setattr(ld, "_create_deployment_impl", create)
    monkeypatch.setattr(ld, "get_deployment_or_404", get_dep)
    monkeypatch.setattr(ld, "_write_log", ok)
    monkeypatch.setattr(fcs, "follower_block_reasons", ok)
    monkeypatch.setattr(fcs, "set_followers", ok)
    monkeypatch.setattr(fcs, "follower_options", ok)

    body = FundedFollowersApply(new_followers=[
        _spec(broker_account_id=bad1, funded_attach_mode="EXISTING_IN_PROGRESS"),
        _spec(broker_account_id=dyn, funded_risk_mode="DYNAMIC", funded_fixed_risk_pct=None),
        _spec(broker_account_id=bad2, funded_attach_mode="EXISTING_IN_PROGRESS"),
        _spec(broker_account_id=fix, funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.004")),
    ])
    out = asyncio.run(ld.apply_funded_followers(source_row.id, body, db=_ApplyDb(), current_user=user))["data"]["results"]
    assert [r["created"] for r in out] == [False, True, False, True]
    assert "cannot be verified" in out[0]["reasons"][0] and "cannot be verified" in out[2]["reasons"][0]
    modes = {str(p.broker_account_id): (p.funded_risk_mode, p.funded_fixed_risk_pct) for p in created}
    assert modes[str(dyn)] == ("DYNAMIC", None)
    assert modes[str(fix)] == ("FIXED", Decimal("0.004"))


# --------------------------------------------------------------------------- lightweight preflight


class _PreflightDb:
    async def execute(self, stmt):
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def rollback(self):
        pass


def _preflight(monkeypatch, spec_kw, *, financial=None):
    from app.api.v1 import live_deployments as ld
    from app.schemas.live_trading import FundedFollowerSpec

    source_row = _source()
    calls = []

    async def source_for_copy(db, deployment_id, current_user):
        return source_row

    async def static(db, source, spec, current_user, *, risk_values=True):
        calls.append(("static", risk_values))
        return [], SimpleNamespace(account_label="acc", metadata_json={})

    async def forbidden(*a, **k):
        calls.append("broker-or-dry-run")
        raise AssertionError("preflight must not read the broker, history or run the create dry run")

    async def profile_for_user(db, profile_id, user_id):
        return SimpleNamespace(challenge_type="TWO_STEP", account_currency="USD"), [SimpleNamespace(phase_number=1)], []

    monkeypatch.setattr(ld, "_funded_source_for_copy", source_for_copy)
    monkeypatch.setattr(ld, "_follower_static_reasons", static)
    monkeypatch.setattr(ld, "_create_deployment_impl", forbidden)
    monkeypatch.setattr(ld, "derive_in_progress_state", forbidden)
    monkeypatch.setattr(ld, "get_broker_adapter", lambda *a, **k: (_ for _ in ()).throw(AssertionError("broker adapter")))
    monkeypatch.setattr(ld, "validate_funded_profile_for_user", profile_for_user)
    monkeypatch.setattr(ld, "build_profile_snapshot", lambda *a: {"risk_tiers": []})
    monkeypatch.setattr(ld, "_account_financial_view", lambda row, meta, last: financial or {})
    monkeypatch.setattr(setup, "profile_reasons", lambda *a: [])
    body = FundedFollowerSpec(**_spec(**spec_kw))
    out = asyncio.run(ld.check_funded_follower(source_row.id, body, db=_PreflightDb(), current_user={"user_id": str(source_row.user_id)}))
    return out["data"], calls


def test_preflight_never_reads_broker_history_or_runs_dry_run(monkeypatch):
    data, calls = _preflight(monkeypatch, {"funded_attach_mode": "EXISTING_IN_PROGRESS"},
                             financial={"balance": "5000", "equity": "5000", "currency": "USD"})
    assert data["ready"] is True and data["eligibility"] == "ELIGIBLE" and data["preflight"] is True
    assert data["verification"] == "HISTORY_AT_START"                  # verified once, when started
    assert data["broker"]["balance"] == "5000"                          # reused saved snapshot
    assert "broker-or-dry-run" not in calls and ("static", False) in calls


def test_preflight_is_blocked_on_currency_and_ignores_risk_values(monkeypatch):
    data, _ = _preflight(monkeypatch, {"funded_risk_mode": "FIXED", "funded_fixed_risk_pct": None},
                         financial={"currency": "EUR"})
    assert data["ready"] is False and data["eligibility"] == "BLOCKED"
    assert any("EUR" in r for r in data["reasons"]) and not any("fixed risk" in r for r in data["reasons"])
    data, _ = _preflight(monkeypatch, {})
    assert data["ready"] is True and data["verification"] == "BROKER_AT_APPLY"


# --------------------------------------------------------------------------- deferred in-progress verification


def _pending_row(**kw):
    row = SimpleNamespace(id=uuid.uuid4(), broker_account_id=uuid.uuid4(), funded_attach_mode="EXISTING_IN_PROGRESS",
                          funded_initialization_json={"verification": "PENDING_AT_START"},
                          funded_profile_snapshot={"profile": {}}, funded_phase_number=1)
    for k, v in kw.items():
        setattr(row, k, v)
    return row


class _StartDb:
    def __init__(self):
        self.commits = self.rollbacks = 0

    async def get(self, model, key):
        return SimpleNamespace(id=key)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _start(monkeypatch, row, derived):
    from app.api.v1 import live_deployments as ld
    calls = []

    async def derive(db, broker, snap, phase, **kw):
        calls.append("derive")
        return derived

    async def event(*a, **k):
        calls.append("event")

    monkeypatch.setattr(ld, "derive_in_progress_state", derive)
    monkeypatch.setattr(ld, "get_broker_code", lambda broker: "TRADELOCKER")
    monkeypatch.setattr(ld, "add_funded_event", event)
    monkeypatch.setattr(ld, "initialization_json", lambda d: {"today_start_balance": "4600", "auto_derivation": {"rule_date": "x"}})
    db = _StartDb()
    return asyncio.run(ld._verify_deferred_in_progress_at_start(db, row)), calls, db


def test_start_verifies_pending_in_progress_history_once(monkeypatch):
    row = _pending_row()
    _, calls, db = _start(monkeypatch, row, {"status": "VERIFIED"})
    assert calls == ["derive", "event"] and db.commits == 1
    assert row.funded_initialization_json["today_start_balance"] == "4600"
    assert "verification" not in row.funded_initialization_json             # no longer pending


def test_start_fails_closed_when_history_cannot_be_verified(monkeypatch):
    row = _pending_row()
    with pytest.raises(HTTPException) as exc:
        _start(monkeypatch, row, {"status": "INCOMPLETE", "missing": [{"field": "today_start_balance", "reason": "HTTP 429"}]})
    assert "nothing was started" in exc.value.detail["message"]
    assert row.funded_initialization_json == {"verification": "PENDING_AT_START"}   # still pending, never guessed


def test_start_is_a_noop_for_already_verified_or_new_accounts(monkeypatch):
    for row in (_pending_row(funded_initialization_json={"today_start_balance": "1"}),
                _pending_row(funded_attach_mode="NEW_OR_RESET_ACCOUNT")):
        _, calls, _db = _start(monkeypatch, row, {"status": "VERIFIED"})
        assert calls == []


def test_guard_never_seeds_a_pending_in_progress_follower():
    import inspect
    from app.services.live import funded_guard_service as guard
    src = inspect.getsource(guard._ensure_state)
    assert src.index('"PENDING_AT_START"') < src.index('init_cfg.get("today_start_balance")')
    assert "has not been verified from broker history yet" in src


def test_create_defers_history_and_account_state_only_for_follower_save():
    import inspect
    from app.api.v1 import live_deployments as ld
    create = inspect.getsource(ld._create_deployment_impl)
    assert "defer_in_progress_verification and not dry_run" in create
    assert "account_state = None if deferred else await ensure_account_state_for_deployment" in create
    apply_src = inspect.getsource(ld.apply_funded_followers)
    assert "defer_in_progress_verification=True" in apply_src
    for other in (ld.create_deployment, ld.validate_deployment):        # normal create/validate unchanged
        assert "defer_in_progress_verification" not in inspect.getsource(other)
    start = inspect.getsource(ld)
    assert start.index("await _verify_deferred_in_progress_at_start(db, row)") < start.index(
        "            await ensure_account_state_for_deployment(db, row)\n")
