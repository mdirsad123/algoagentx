"""Funded V1 Phase 5: independent funded copy trading.

DB-free tests always run (fakes for sessions/adapters; nothing is sent to any broker).
PostgreSQL tests reuse the disposable Phase 1C schema-per-test world and need
FUNDED_STATE_TEST_DATABASE_URL (never a development or production database).
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.services.live import funded_copy_service as fcs

API_ROOT = Path(__file__).resolve().parents[1]
REVISION = "20270104_funded_copy_trading"
PARENT = "20270103_funded_account_protection"
CURRENT_HEAD = "20270105_funded_profile_versions"


def now():
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- migration / models


def test_alembic_parent_and_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(API_ROOT / "alembic.ini")))
    assert script.get_heads() == [CURRENT_HEAD]
    assert script.get_revision(REVISION).down_revision == PARENT
    assert script.get_revision(CURRENT_HEAD).down_revision == REVISION


def test_migration_matches_models():
    spec = importlib.util.spec_from_file_location("p5", API_ROOT / "alembic" / "versions" / f"{REVISION}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = inspect.getsource(module)
    for name in ("funded_copy_followers", "funded_copy_dispatches", "uq_funded_copy_followers_pair",
                 "uq_funded_copy_followers_target", "uq_funded_copy_dispatches_signal_target",
                 "ck_funded_copy_followers_not_self", "idx_funded_copy_dispatches_due"):
        assert name in source, name
    from app.db.models import FundedCopyDispatch, FundedCopyFollower

    follower_names = {c.name for c in FundedCopyFollower.__table__.constraints if c.name}
    assert {"uq_funded_copy_followers_pair", "uq_funded_copy_followers_target", "ck_funded_copy_followers_not_self"} <= follower_names
    dispatch_names = {c.name for c in FundedCopyDispatch.__table__.constraints if c.name}
    assert "uq_funded_copy_dispatches_signal_target" in dispatch_names


def test_offline_sql_upgrade_and_downgrade():
    env = {"PYTHONPATH": str(API_ROOT)}
    import os
    up = subprocess.run([sys.executable, "-m", "alembic", "upgrade", f"{PARENT}:{REVISION}", "--sql"], cwd=API_ROOT,
                        capture_output=True, text=True, env={**os.environ, **env}, timeout=120)
    assert up.returncode == 0, up.stderr[-2000:]
    assert "CREATE TABLE funded_copy_followers" in up.stdout and "CREATE TABLE funded_copy_dispatches" in up.stdout
    down = subprocess.run([sys.executable, "-m", "alembic", "downgrade", f"{REVISION}:{PARENT}", "--sql"], cwd=API_ROOT,
                          capture_output=True, text=True, env={**os.environ, **env}, timeout=120)
    assert down.returncode == 0, down.stderr[-2000:]
    assert "DROP TABLE funded_copy_dispatches" in down.stdout and "DROP TABLE funded_copy_followers" in down.stdout


# --------------------------------------------------------------------------- signal eligibility / guard isolation


def _sig(**kw):
    base = {"id": uuid.uuid4(), "signal_type": "BUY", "source": "ENGINE", "raw_payload": {},
            "candle_time": now() - timedelta(minutes=5)}
    base.update(kw)
    return base


def test_only_fresh_engine_signals_are_copied():
    assert fcs.signal_copy_block_reason(_sig()) is None
    assert fcs.signal_copy_block_reason(_sig(signal_type="EXIT")) is None
    assert fcs.signal_copy_block_reason(_sig(signal_type="HOLD"))
    assert fcs.signal_copy_block_reason(_sig(source="MANUAL"))
    assert fcs.signal_copy_block_reason(_sig(raw_payload={"broker_orders_suppressed": True}))
    assert fcs.signal_copy_block_reason(_sig(raw_payload={"funded_copy": {"dispatch_id": "x"}}))   # no recursion


@pytest.mark.parametrize("action", ["CLOSE_ALL_TARGET", "CLOSE_ALL_BREACH", "CANCEL_PENDING"])
def test_guard_actions_never_generate_copy_orders(action):
    reason = fcs.signal_copy_block_reason(_sig(signal_type="EXIT", source="FUNDED_GUARD",
                                               raw_payload={"origin": "FUNDED_GUARD", "action": action}))
    assert reason is not None
    # Even if a guard action were ever mislabelled as an ENGINE signal, the origin marker blocks it.
    assert fcs.signal_copy_block_reason(_sig(signal_type="EXIT", raw_payload={"origin": "FUNDED_GUARD", "action": action}))


def test_protection_service_has_no_copy_or_signal_path():
    from app.services.live import funded_protection_service as prot

    code = inspect.getsource(prot).split('"""', 2)[2]
    for needle in ("execute_signal", "funded_copy", "prepare_dispatches", "FundedCopyDispatch", "LiveSignal("):
        assert needle not in code, needle


def test_follower_execution_never_fans_out_again():
    code = inspect.getsource(fcs.run_dispatch)
    assert "_execute_signal_for_account" in code
    assert "execute_signal(" not in code.replace("_execute_signal_for_account", "")


# --------------------------------------------------------------------------- outcome mapping


@pytest.mark.parametrize("status,expected", [("PLACED", "SUBMITTED"), ("FILLED", "SUBMITTED"), ("PENDING_DEMO", "SUBMITTED"),
                                             ("REJECTED", "REJECTED"), ("FAILED", "REJECTED"),
                                             ("UNCERTAIN", "UNKNOWN"), ("PENDING", "UNKNOWN")])
def test_order_outcome_mapping(status, expected):
    assert fcs.classify_order_outcome(SimpleNamespace(status=status, error_message=None), {})[0] == expected


def test_no_order_outcomes():
    busy = "Another execution is in progress on this broker account; entry blocked"
    assert fcs.classify_order_outcome(None, {"rejection_reason": busy})[0] == "RETRY"
    assert fcs.classify_order_outcome(None, {"rejection_reason": "Funded risk reservation refused"})[0] == "REJECTED"


# --------------------------------------------------------------------------- execute_signal wiring


class _Db:
    def __init__(self, log):
        self.log = log

    async def commit(self):
        self.log.append("commit")


def test_standard_deployment_never_touches_funded_copy(monkeypatch):
    from app.services.live import execution_engine as ee

    calls = []

    async def core(db, dep, sig):
        calls.append("core")
        return "order"

    async def boom(*a, **k):
        raise AssertionError("STANDARD must not reach funded copy")

    monkeypatch.setattr(ee, "_execute_signal_core", core)
    monkeypatch.setattr(fcs, "prepare_dispatches", boom)
    dep = SimpleNamespace(id=uuid.uuid4(), account_policy_type="STANDARD")
    assert asyncio.run(ee.execute_signal(_Db(calls), dep, SimpleNamespace(**_sig()))) == "order"
    assert calls == ["core"]


def _wire(monkeypatch, *, core_behaviour, follower_ids):
    from app.services.live import execution_engine as ee

    log = []

    async def prepare(db, dep, sig):
        log.append("prepare")
        return list(follower_ids)

    async def run_dispatch(factory, dispatch_id, *, owner, **kw):
        log.append(f"follower:{dispatch_id}")
        await asyncio.sleep(0)
        if dispatch_id == "explodes":
            raise RuntimeError("follower crashed")
        return {"outcome": "SUBMITTED"}

    async def core(db, dep, sig):
        log.append("source")
        return await core_behaviour()

    monkeypatch.setattr(fcs, "prepare_dispatches", prepare)
    monkeypatch.setattr(fcs, "run_dispatch", run_dispatch)
    monkeypatch.setattr(ee, "_execute_signal_core", core)
    return ee, log


def test_dispatch_rows_committed_before_source_executes(monkeypatch):
    async def ok():
        return "source-order"

    ee, log = _wire(monkeypatch, core_behaviour=ok, follower_ids=["f1", "f2"])
    dep = SimpleNamespace(id=uuid.uuid4(), account_policy_type="FUNDED")
    assert asyncio.run(ee.execute_signal(_Db(log), dep, SimpleNamespace(**_sig()))) == "source-order"
    assert log.index("prepare") < log.index("commit") < log.index("source")
    assert {"follower:f1", "follower:f2"} <= set(log)


@pytest.mark.parametrize("failure", ["raise", "rejected", "locked"])
def test_source_failure_does_not_suppress_followers(monkeypatch, failure):
    async def behaviour():
        if failure == "raise":
            raise RuntimeError("source broker down")
        return None  # rejected or account-lock busy: no source order

    ee, log = _wire(monkeypatch, core_behaviour=behaviour, follower_ids=["f1", "f2"])
    dep = SimpleNamespace(id=uuid.uuid4(), account_policy_type="FUNDED")
    if failure == "raise":
        with pytest.raises(RuntimeError):
            asyncio.run(ee.execute_signal(_Db(log), dep, SimpleNamespace(**_sig())))
    else:
        assert asyncio.run(ee.execute_signal(_Db(log), dep, SimpleNamespace(**_sig()))) is None
    assert {"follower:f1", "follower:f2"} <= set(log)


def test_one_follower_crash_does_not_affect_others_or_source(monkeypatch):
    async def ok():
        return "source-order"

    ee, log = _wire(monkeypatch, core_behaviour=ok, follower_ids=["explodes", "f2"])
    dep = SimpleNamespace(id=uuid.uuid4(), account_policy_type="FUNDED")
    assert asyncio.run(ee.execute_signal(_Db(log), dep, SimpleNamespace(**_sig()))) == "source-order"
    assert "follower:f2" in log


def test_prepare_skips_standard_and_ineligible_without_db():
    class NoDb:
        def __getattr__(self, name):
            raise AssertionError("no database access expected")

    std = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), account_policy_type="STANDARD", timeframe="5m")
    funded = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), account_policy_type="FUNDED", timeframe="5m")
    assert asyncio.run(fcs.prepare_dispatches(NoDb(), std, SimpleNamespace(**_sig()))) == []
    assert asyncio.run(fcs.prepare_dispatches(NoDb(), funded, SimpleNamespace(**_sig(raw_payload={"broker_orders_suppressed": True})))) == []
    assert asyncio.run(fcs.prepare_dispatches(NoDb(), funded, SimpleNamespace(**_sig(source="FUNDED_GUARD")))) == []


def test_entry_deadline_and_exit_has_none():
    candle = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    assert fcs.signal_deadline({"signal_type": "BUY", "candle_time": candle}, "5m") == candle + timedelta(seconds=300 + 60)
    assert fcs.signal_deadline({"signal_type": "EXIT", "candle_time": candle}, "5m") is None


# --------------------------------------------------------------------------- run_dispatch (fake persistence)


class _Store:
    """In-memory stand-in for funded_copy_dispatches + the session used by run_dispatch."""

    def __init__(self, deployments, signal):
        self.rows, self.deployments, self.signal = {}, deployments, signal

    def add(self, target, *, deadline=..., attempts=0):
        row = SimpleNamespace(id=uuid.uuid4(), target_deployment_id=target.id, source_deployment_id=self.source.id,
                              signal_id=self.signal.id, status="PENDING", attempts=attempts,
                              deadline_at=now() + timedelta(minutes=5) if deadline is ... else deadline,
                              client_order_id=None, result=None)
        self.rows[row.id] = row
        return row

    def factory(self):
        store = self

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, model, key):
                if model.__name__ == "LiveSignal":
                    return store.signal if key == store.signal.id else None
                return store.deployments.get(key)

            async def execute(self, stmt):
                params = stmt.compile().params
                row = next(r for r in store.rows.values() if r.id in params.values())
                for k in ("client_order_id", "target_broker_account_id"):
                    if k in params:
                        setattr(row, k, params[k])
                return None

            async def commit(self):
                pass

            async def rollback(self):
                pass

        return Session()


@pytest.fixture
def world(monkeypatch):
    from app.db.models import LiveSignal

    user = uuid.uuid4()

    def dep(name, account, **kw):
        return SimpleNamespace(id=uuid.uuid4(), user_id=user, name=name, broker_account_id=account, instrument="EURUSD",
                               timeframe="5m", mode="DEMO", account_policy_type="FUNDED", strategy_id="s1", **kw)

    source = dep("source", uuid.uuid4())
    followers = [dep(f"f{i}", uuid.uuid4()) for i in range(3)]
    sig_kwargs = {c.key: None for c in LiveSignal.__mapper__.column_attrs}
    sig_kwargs.update(id=uuid.uuid4(), deployment_id=source.id, user_id=user, strategy_id="s1", source="ENGINE",
                      symbol="EURUSD.src", timeframe="5m", signal_type="BUY", price=Decimal("1.1"),
                      candle_time=now() - timedelta(minutes=5), raw_payload={"stop_loss": "1.095"}, status="PLACED")
    signal = LiveSignal(**sig_kwargs)
    store = _Store({d.id: d for d in [source, *followers]}, signal)
    store.source = source

    async def claim(factory, dispatch_id, owner, at):
        row = store.rows[dispatch_id]
        if row.status not in ("PENDING", "RETRY"):
            return None
        row.status, row.attempts = "RUNNING", row.attempts + 1
        return SimpleNamespace(**vars(row))

    async def finish(factory, dispatch_id, status, *, reason=None, order=None, result=None, now=None, retry_at=None):
        row = store.rows[dispatch_id]
        row.status, row.reason, row.result, row.retry_at = status, reason, result, retry_at

    async def reasons(db, src, target, *, at_dispatch=False):
        return list(getattr(target, "_block", []))

    monkeypatch.setattr(fcs, "_claim", claim)
    monkeypatch.setattr(fcs, "_finish", finish)
    monkeypatch.setattr(fcs, "follower_block_reasons", reasons)
    return SimpleNamespace(store=store, source=source, followers=followers, signal=signal)


def _run(world, dispatch_id, executor):
    return asyncio.run(fcs.run_dispatch(world.store.factory, dispatch_id, owner="t", executor=executor))


def test_follower_executes_with_its_own_real_deployment_and_marked_signal(world):
    seen = []

    async def executor(db, deployment, signal):
        from app.services.brokers.request_context import order_request_context
        seen.append((deployment, signal, order_request_context.get()))
        return SimpleNamespace(id=uuid.uuid4(), status="PLACED", broker_order_id="B1")

    target = world.followers[0]
    row = world.store.add(target)
    assert _run(world, row.id, executor)["outcome"] == "SUBMITTED"
    deployment, signal, ctx = seen[0]
    assert deployment is target                                   # the real follower row, never a clone
    assert signal.symbol == target.instrument and signal.raw_payload["funded_copy"]["target_deployment_id"] == str(target.id)
    assert "quantity" not in signal.raw_payload and "lots" not in signal.raw_payload  # no leader lot size
    assert ctx.account_id == str(target.broker_account_id)
    assert abs(ctx.deadline - row.deadline_at.timestamp()) < 1e-6
    assert row.status == "SUBMITTED" and row.client_order_id


def test_target_specific_idempotency_keys(world):
    ids = []

    async def executor(db, deployment, signal):
        return SimpleNamespace(status="PLACED")

    for target in world.followers:
        row = world.store.add(target)
        _run(world, row.id, executor)
        ids.append(row.client_order_id)
    assert len(set(ids)) == len(ids) == 3


def test_rejected_and_succeeding_followers_are_independent(world):
    async def executor(db, deployment, signal):
        if deployment is world.followers[0]:
            signal.status, signal.rejection_reason = "REJECTED", "Funded risk reservation refused: exceeds budget"
            return None
        return SimpleNamespace(status="PLACED")

    rows = [world.store.add(t) for t in world.followers]

    async def both():
        return await asyncio.gather(*(fcs.run_dispatch(world.store.factory, r.id, owner="t", executor=executor) for r in rows))

    out = asyncio.run(both())
    assert [o["outcome"] for o in out] == ["REJECTED", "SUBMITTED", "SUBMITTED"]


def test_timeout_after_submission_is_unknown_and_never_resent(world):
    async def executor(db, deployment, signal):
        from app.services.brokers.request_context import order_request_context
        if deployment is world.followers[0]:
            order_request_context.get().metrics["submitted_at"] = now().isoformat()
            raise asyncio.TimeoutError("broker did not answer")
        return SimpleNamespace(status="PLACED")

    slow, fine = world.store.add(world.followers[0]), world.store.add(world.followers[1])
    assert _run(world, slow.id, executor)["outcome"] == "UNKNOWN"
    assert _run(world, fine.id, executor)["outcome"] == "SUBMITTED"
    assert _run(world, slow.id, executor)["outcome"] == "BUSY"      # UNKNOWN is final: no blind resubmission


def test_failure_before_submission_retries_then_stops(world, monkeypatch):
    monkeypatch.setattr(fcs.settings, "funded_copy_max_attempts", 2, raising=False)

    async def executor(db, deployment, signal):
        raise ConnectionError("db blip before any broker request")

    row = world.store.add(world.followers[0], deadline=now() + timedelta(hours=1))
    assert _run(world, row.id, executor)["outcome"] == "RETRY"
    assert row.retry_at is not None
    assert _run(world, row.id, executor)["outcome"] == "FAILED"


def test_account_lock_busy_is_retried(world):
    async def executor(db, deployment, signal):
        signal.status = "REJECTED"
        signal.rejection_reason = "Another execution is in progress on this broker account; entry blocked"
        return None

    row = world.store.add(world.followers[0])
    assert _run(world, row.id, executor)["outcome"] == "RETRY"


def test_locked_or_breached_follower_is_skipped_while_others_continue(world):
    world.followers[0]._block = ["Follower funded account is BREACHED"]
    calls = []

    async def executor(db, deployment, signal):
        calls.append(deployment.name)
        return SimpleNamespace(status="PLACED")

    blocked, ok = world.store.add(world.followers[0]), world.store.add(world.followers[1])
    assert _run(world, blocked.id, executor)["outcome"] == "SKIPPED"
    assert _run(world, ok.id, executor)["outcome"] == "SUBMITTED"
    assert calls == ["f1"]


def test_stale_equity_blocks_only_affected_follower(world):
    async def executor(db, deployment, signal):
        if deployment is world.followers[2]:
            signal.status, signal.rejection_reason = "REJECTED", "Funded risk reservation refused: account equity snapshot is stale"
            return None
        return SimpleNamespace(status="PLACED")

    rows = [world.store.add(t) for t in world.followers]
    assert [_run(world, r.id, executor)["outcome"] for r in rows] == ["SUBMITTED", "SUBMITTED", "REJECTED"]


def test_expired_signal_is_never_executed_late(world):
    async def executor(db, deployment, signal):
        raise AssertionError("must not execute")

    row = world.store.add(world.followers[0], deadline=now() - timedelta(seconds=1))
    assert _run(world, row.id, executor)["outcome"] == "EXPIRED"


def test_duplicate_run_of_same_dispatch_is_a_noop(world):
    calls = []

    async def executor(db, deployment, signal):
        calls.append(1)
        return SimpleNamespace(status="PLACED")

    row = world.store.add(world.followers[0])
    _run(world, row.id, executor)
    assert _run(world, row.id, executor)["outcome"] == "BUSY"
    assert len(calls) == 1


# --------------------------------------------------------------------------- independent sizing (per-account budget)


def test_budget_is_computed_from_each_followers_own_account(monkeypatch):
    from app.services.live import funded_execution_service as fx
    from app.services.live import funded_reservation_service as rs

    accounts = {"A": Decimal("5000"), "B": Decimal("1200")}

    async def summary(db, account):
        return {"blocking_reasons": [], "available_risk": accounts[account]}

    monkeypatch.setattr(rs, "account_risk_summary", summary)
    a = SimpleNamespace(broker_account_id="A", funded_safety_buffer_pct=Decimal("0.1"))
    b = SimpleNamespace(broker_account_id="B", funded_safety_buffer_pct=Decimal("0.5"))
    ra = asyncio.run(fx.budget(None, a, guard_risk=Decimal("1000")))   # e.g. 1% of a $100k follower
    rb = asyncio.run(fx.budget(None, b, guard_risk=Decimal("250")))    # e.g. 0.5% of a $50k follower
    assert ra.allowed and ra.risk_cap == Decimal("1000")
    assert rb.allowed and rb.risk_cap == Decimal("250")
    accounts["B"] = Decimal("300")                                      # B nearly exhausted, A unaffected
    assert asyncio.run(fx.budget(None, b, guard_risk=Decimal("250"))).risk_cap == Decimal("150")
    assert asyncio.run(fx.budget(None, a, guard_risk=Decimal("1000"))).risk_cap == Decimal("1000")


# --------------------------------------------------------------------------- follower eligibility (fake db)


class _EligDb:
    def __init__(self, brokers, state, chained=False):
        self.brokers, self.state, self.chained = brokers, state, chained
        self.calls = 0

    async def get(self, model, key):
        return self.brokers.get(key)

    async def execute(self, stmt):
        self.calls += 1
        text = str(stmt)
        if "funded_broker_account_states" in text:
            return SimpleNamespace(one_or_none=lambda: self.state)
        return SimpleNamespace(scalar_one_or_none=lambda: uuid.uuid4() if self.chained else None)


def _pair(**target_kw):
    user, profile = uuid.uuid4(), uuid.uuid4()
    source = SimpleNamespace(id=uuid.uuid4(), user_id=user, account_policy_type="FUNDED", broker_account_id=uuid.uuid4(),
                             mode="DEMO", instrument="EURUSD", timeframe="5m")
    target = dict(id=uuid.uuid4(), user_id=user, account_policy_type="FUNDED", broker_account_id=uuid.uuid4(), mode="DEMO",
                  instrument="EURUSD", timeframe="5m", funded_risk_mode="FIXED", funded_fixed_risk_pct=Decimal("0.005"),
                  auto_runner_enabled=False, status="RUNNING", auto_trade_enabled=True, funded_profile_id=profile,
                  funded_phase_number=1)
    target.update(target_kw)
    target = SimpleNamespace(**target)
    broker = SimpleNamespace(id=target.broker_account_id, user_id=user, status="CONNECTED", mode="DEMO",
                             broker_code="TRADELOCKER", broker_name="TRADELOCKER")
    state = SimpleNamespace(status="ACTIVE", profile_id=profile, phase_number=1)
    return source, target, broker, state


def _reasons(source, target, broker, state, **kw):
    db = _EligDb({broker.id: broker}, state, chained=kw.pop("chained", False))
    return asyncio.run(fcs.follower_block_reasons(db, source, target, **kw))


def test_valid_tradelocker_demo_follower_is_eligible():
    assert _reasons(*_pair(), at_dispatch=True) == []


@pytest.mark.parametrize("change,needle", [
    ({"account_policy_type": "STANDARD"}, "FUNDED deployment"),
    ({"mode": "LIVE"}, "DEMO/LIVE mode"),
    ({"instrument": "XAUUSD"}, "instrument"),
    ({"timeframe": "15m"}, "timeframe"),
    ({"funded_risk_mode": "DYNAMIC"}, "DYNAMIC risk needs valid risk tiers"),          # no tiers in its own snapshot
    ({"funded_risk_mode": "FIXED", "funded_fixed_risk_pct": None}, "FIXED risk requires"),
    ({"funded_risk_mode": "FIXED", "funded_fixed_risk_pct": Decimal("0.2")}, "FIXED risk requires"),
    ({"funded_risk_mode": None}, "DYNAMIC or FIXED"),
    ({"auto_runner_enabled": True}, "execution-only"),
])
def test_ineligible_followers(change, needle):
    reasons = _reasons(*_pair(**change))
    assert any(needle in r for r in reasons), reasons


TIERS = [{"name": "Base", "sort_order": 1, "risk_percent": "0.01", "is_active": True,
          "min_account_return_pct": None, "max_account_return_pct": "0.05"},
         {"name": "Ahead", "sort_order": 2, "risk_percent": "0.005", "is_active": True,
          "min_account_return_pct": "0.05", "max_account_return_pct": None}]


def test_dynamic_follower_with_its_own_tiers_is_eligible():
    assert _reasons(*_pair(funded_risk_mode="DYNAMIC", funded_fixed_risk_pct=None, funded_risk_plan_snapshot=TIERS),
                    at_dispatch=True) == []
    # Tiers resolved from its own profile snapshot when the plan snapshot is absent (guard's resolution).
    assert _reasons(*_pair(funded_risk_mode="DYNAMIC", funded_risk_plan_snapshot=None,
                           funded_profile_snapshot={"risk_tiers": TIERS})) == []


def test_each_follower_sizes_from_its_own_tiers_balance_and_max_cap():
    """The guard path a follower runs: its OWN tiers on its OWN balance, then its OWN max cap/buffer."""
    from app.services.funded_backtest.risk_policy import apply_effective_risk_guard, resolve_dynamic_risk
    import inspect
    from app.services.live import funded_guard_service as guard

    # Follower A: $100k profile, +6% -> "Ahead" tier 0.5%. Follower B: $5k profile, flat -> "Base" 1%.
    a = resolve_dynamic_risk(Decimal("100000"), Decimal("106000"), TIERS)
    b = resolve_dynamic_risk(Decimal("5000"), Decimal("5000"), TIERS)
    assert (a.selected_tier_name, a.requested_risk_percentage) == ("Ahead", Decimal("0.005"))
    assert (b.selected_tier_name, b.requested_risk_percentage) == ("Base", Decimal("0.01"))
    ea = apply_effective_risk_guard(current_balance=Decimal("106000"), requested_risk_percentage=a.requested_risk_percentage)
    eb = apply_effective_risk_guard(current_balance=Decimal("5000"), requested_risk_percentage=b.requested_risk_percentage)
    assert ea.effective_risk_amount == Decimal("530") and eb.effective_risk_amount == Decimal("50")
    # Configured max risk caps both DYNAMIC and FIXED requests; the safety buffer shrinks DD capacity.
    for requested in (b.requested_risk_percentage, Decimal("0.02")):         # DYNAMIC tier, FIXED 2%
        capped = apply_effective_risk_guard(current_balance=Decimal("5000"), requested_risk_percentage=requested,
                                            configured_max_risk=Decimal("0.004"))
        assert capped.effective_risk_amount == Decimal("20") and capped.limiting_rule == "CONFIGURED_MAX_RISK"
    buffered = apply_effective_risk_guard(current_balance=Decimal("5000"), requested_risk_percentage=Decimal("0.01"),
                                          remaining_daily_capacity=Decimal("40"), safety_buffer_percentage=Decimal("0.5"))
    assert buffered.effective_risk_amount == Decimal("20") and buffered.limiting_rule == "DAILY_DD"
    # The live guard feeds exactly the deployment's own mode, tiers, max cap and buffer into these.
    src = inspect.getsource(guard)
    for needle in ("deployment.funded_risk_mode", "_snapshot_tiers(deployment)",
                   "configured_max_risk=deployment.funded_configured_max_risk_pct",
                   "safety_buffer_percentage=_d(deployment.funded_safety_buffer_pct)"):
        assert needle in src, needle


def test_pending_in_progress_follower_can_be_mapped_but_never_dispatched():
    pending = {"funded_attach_mode": "EXISTING_IN_PROGRESS", "funded_initialization_json": {"verification": "PENDING_AT_START"}}
    source, target, broker, _state = _pair(**pending)
    reasons = _reasons(source, target, broker, None)
    assert reasons == [fcs.PENDING_START_REASON]
    assert fcs.mapping_block_reasons(reasons) == []                       # Save may map it (it is stopped)
    stopped = _reasons(*_pair(status="DRAFT", auto_trade_enabled=False, **pending)[:3], None, at_dispatch=True)
    assert fcs.PENDING_START_REASON in stopped and len(fcs.mapping_block_reasons(stopped)) >= 1   # never dispatched
    # A non-pending follower without account state is still blocked for mapping.
    assert fcs.mapping_block_reasons(_reasons(*_pair()[:3], None)) == ["Follower broker account has no funded account state"]


def test_other_users_and_self_and_same_account_rejected():
    source, target, broker, state = _pair()
    assert _reasons(source, SimpleNamespace(**{**vars(target), "user_id": uuid.uuid4()}), broker, state) == ["Follower deployment not found"]
    assert _reasons(source, source, broker, state) == ["A deployment cannot follow itself"]
    same = SimpleNamespace(**{**vars(target), "broker_account_id": source.broker_account_id})
    assert any("own broker account" in r for r in _reasons(source, same, broker, state))


@pytest.mark.parametrize("provider", ["CTRADER", "MT5", "UPSTOX"])
def test_unverified_providers_fail_closed(provider):
    source, target, broker, state = _pair()
    broker.broker_code = broker.broker_name = provider
    assert any("not supported for provider" in r for r in _reasons(source, target, broker, state))


def test_disconnected_mismatched_profile_and_locked_state_rejected():
    source, target, broker, state = _pair()
    broker.status = "DISCONNECTED"
    state.profile_id, state.status = uuid.uuid4(), "LOCKED"
    reasons = _reasons(source, target, broker, state)
    assert any("CONNECTED" in r for r in reasons)
    assert any("profile/phase" in r for r in reasons)
    assert any("LOCKED" in r for r in reasons)


def test_chains_rejected_and_dispatch_time_gates():
    source, target, broker, state = _pair(status="PAUSED", auto_trade_enabled=False)
    reasons = _reasons(source, target, broker, state, chained=True, at_dispatch=True)
    assert any("chains" in r for r in reasons)
    assert any("PAUSED" in r for r in reasons) and any("Auto Trade" in r for r in reasons)


# --------------------------------------------------------------------------- cross-policy (engine boundary)


def test_standard_entry_on_funded_account_blocked_before_any_broker_work(monkeypatch):
    from app.services.live import execution_engine as ee
    from app.services.live import funded_account_state_service as svc

    async def blocks(db, account):
        return "Broker account is assigned to a funded account policy (status ACTIVE)"

    class Trace:
        async def mark(self, *a, **k):
            pass

    class Db:
        added = []

        def add(self, obj):
            self.added.append(obj)

        async def execute(self, *a, **k):
            raise AssertionError("no broker sync / queries after the cross-policy block")

    monkeypatch.setattr(svc, "funded_policy_blocks_account", blocks)
    monkeypatch.setattr(ee, "_trace_service", lambda: Trace())
    dep = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), mode="DEMO", account_policy_type="STANDARD",
                          broker_account_id=uuid.uuid4())
    for kind in ("BUY", "SELL"):
        sig = SimpleNamespace(id=uuid.uuid4(), signal_type=kind, trace_id=None, status="RECEIVED", rejection_reason=None)
        assert asyncio.run(ee._execute_signal_for_account_inner(Db(), dep, sig)) is None
        assert sig.status == "REJECTED" and "funded account policy" in sig.rejection_reason


def test_cross_policy_check_is_narrow():
    from app.services.live import execution_engine as ee

    code = inspect.getsource(ee._execute_signal_for_account_inner)
    block = code[code.index("Phase 5 cross-policy"):code.index("Broker state is execution truth")]
    assert '!= "FUNDED"' in block and '{"BUY", "SELL"}' in block   # FUNDED and risk-reducing EXIT unaffected
    # Standard copy algorithm itself is unchanged: still entered only for STANDARD with explicit targets.
    core = inspect.getsource(ee._execute_signal_core)
    assert '== "STANDARD"' in core and "copy_broker_account_ids" in core


# --------------------------------------------------------------------------- PostgreSQL (disposable schema only)

from tests.test_funded_reservations_phase1c import DB_URL, TABLES as P1C_TABLES, _world, requires_pg  # noqa: E402

P5_TABLES = P1C_TABLES + ("live_signals", "funded_copy_followers", "funded_copy_dispatches", "live_trade_logs")


@pytest_asyncio.fixture
async def pg(monkeypatch):
    """Schema-per-test on the disposable FUNDED_STATE_TEST_DATABASE_URL (Phase 1C world + Phase 5 tables)."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import tests.test_funded_reservations_phase1c as p1c
    from app.services.live import funded_account_state_service as svc

    monkeypatch.setattr(p1c, "TABLES", P5_TABLES)
    schema = f"funded5_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, pool_size=20, max_overflow=10,
                                 connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(p1c._subset_metadata().create_all)
    svc._SCHEMA_CACHE.update(ready=False, checked=0.0)
    fcs._SCHEMA.update(ready=False, checked=0.0)
    from app.services.funded_backtest.profile_versioning import reset_profile_version_schema_cache_for_tests
    reset_profile_version_schema_cache_for_tests()
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def _followers_world(Session):
    """Phase 1C world (accounts A,B ACTIVE) + a third ACTIVE account C; source a1 on A, followers b1 (B) and c1 (C)."""
    from app.db.models import BrokerAccount, StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    w = await _world(Session)
    async with Session() as db:
        src = await db.get(StrategyDeployment, w.deps["a1"])
        profile_id = src.funded_profile_id
        c = BrokerAccount(id=uuid.uuid4(), user_id=w.owner, account_label="accC", broker_code="TRADELOCKER",
                          status="CONNECTED", mode="DEMO")
        db.add(c)
        await db.flush()
        c1 = StrategyDeployment(id=uuid.uuid4(), user_id=w.owner, strategy_id="s1", name="c1", instrument="EURUSD",
                                timeframe="5m", broker_account_id=c.id, account_policy_type="FUNDED",
                                funded_profile_id=profile_id, funded_phase_number=1)
        db.add(c1)
        for acc in (w.a, w.b):
            row = await db.get(BrokerAccount, acc)
            row.broker_code, row.status, row.mode = "TRADELOCKER", "CONNECTED", "DEMO"
        for key in ("a1", "b1"):
            dep = await db.get(StrategyDeployment, w.deps[key])
            dep.mode = "DEMO"
        for dep in (await db.get(StrategyDeployment, w.deps["b1"]), c1):
            dep.mode, dep.status, dep.auto_trade_enabled = "DEMO", "RUNNING", True
            dep.funded_risk_mode, dep.funded_fixed_risk_pct, dep.auto_runner_enabled = "FIXED", Decimal("0.005"), False
        await db.commit()
    async with Session() as db:
        await svc.assign_funded_profile(db, broker_account_id=c.id, user_id=w.owner, profile_id=profile_id)
        await db.commit()
    async with Session() as db:
        res = await svc.record_verified_broker_snapshot(db, broker_account_id=c.id, balance="100000", equity="100000",
                                                        snapshot_at=now(), currency="USD")
        await db.commit()
        assert res.outcome == "ACTIVATED"
    w.c, w.deps["c1"] = c.id, c1.id
    return w


@requires_pg
@pytest.mark.asyncio
async def test_pg_followers_mapping_and_dispatch_idempotency(pg):
    from sqlalchemy import func, select

    from app.db.models import FundedCopyDispatch, LiveSignal, StrategyDeployment

    Session = pg
    w = await _followers_world(Session)
    async with Session() as db:
        src = await db.get(StrategyDeployment, w.deps["a1"])
        with pytest.raises(fcs.FundedCopyConfigError):
            await fcs.set_followers(db, src, [w.deps["b1"], w.deps["b1"]])        # duplicate
        with pytest.raises(fcs.FundedCopyConfigError):
            await fcs.set_followers(db, src, [w.deps["a2"]])                       # source's own account
        await db.rollback()
    async with Session() as db:
        src = await db.get(StrategyDeployment, w.deps["a1"])
        await fcs.set_followers(db, src, [w.deps["b1"], w.deps["c1"]])
        await db.commit()
    async with Session() as db:
        other = await db.get(StrategyDeployment, w.deps["a2"])
        with pytest.raises(fcs.FundedCopyConfigError):                            # ambiguous: b1 already follows a1
            await fcs.set_followers(db, other, [w.deps["b1"]])
        await db.rollback()
    async with Session() as db:
        src = await db.get(StrategyDeployment, w.deps["a1"])
        signal = LiveSignal(id=uuid.uuid4(), deployment_id=src.id, user_id=w.owner, strategy_id="s1", source="ENGINE",
                            symbol="EURUSD", timeframe="5m", signal_type="BUY", candle_time=now(), raw_payload={})
        db.add(signal)
        await db.flush()
        first = await fcs.prepare_dispatches(db, src, signal)
        second = await fcs.prepare_dispatches(db, src, signal)                     # duplicate signal delivery
        await db.commit()
        assert len(first) == 2 and sorted(map(str, first)) == sorted(map(str, second))
        count = (await db.execute(select(func.count()).select_from(FundedCopyDispatch))).scalar()
        assert count == 2


@requires_pg
@pytest.mark.asyncio
async def test_pg_restart_recovery_reconciles_before_retry(pg):
    from sqlalchemy import select

    from app.db.models import FundedCopyDispatch, LiveOrder, LiveSignal, StrategyDeployment

    Session = pg
    w = await _followers_world(Session)
    async with Session() as db:
        src = await db.get(StrategyDeployment, w.deps["a1"])
        await fcs.set_followers(db, src, [w.deps["b1"], w.deps["c1"]])
        signal = LiveSignal(id=uuid.uuid4(), deployment_id=src.id, user_id=w.owner, strategy_id="s1", source="ENGINE",
                            symbol="EURUSD", timeframe="5m", signal_type="BUY", candle_time=now(), raw_payload={})
        db.add(signal)
        await db.flush()
        await fcs.prepare_dispatches(db, src, signal)
        rows = (await db.execute(select(FundedCopyDispatch).order_by(FundedCopyDispatch.target_deployment_id))).scalars().all()
        past = now() - timedelta(minutes=10)
        for i, row in enumerate(rows):   # both crashed mid-run; only the first had persisted its order
            row.status, row.lease_until, row.client_order_id = "RUNNING", past, f"coid-{i}"
        db.add(LiveOrder(id=uuid.uuid4(), deployment_id=rows[0].target_deployment_id, user_id=w.owner, symbol="EURUSD",
                         side="BUY", qty=Decimal("1"), status="UNCERTAIN", client_order_id="coid-0"))
        await db.commit()
    assert await fcs.recover_stale_running(Session) == 2
    async with Session() as db:
        rows = (await db.execute(select(FundedCopyDispatch).order_by(FundedCopyDispatch.target_deployment_id))).scalars().all()
        statuses = {r.client_order_id: r.status for r in rows}
        assert statuses == {"coid-0": "UNKNOWN", "coid-1": "RETRY"}               # never a blind resend


@requires_pg
@pytest.mark.asyncio
async def test_pg_account_assignment_and_conflicts(pg):
    from app.db.models import StrategyDeployment
    from app.services.live import funded_account_state_service as svc

    Session = pg
    w = await _world(Session)
    async with Session() as db:
        dep = await db.get(StrategyDeployment, w.deps["a1"])
        # account A has a STANDARD deployment in the Phase 1C world: funded exclusivity is enforced
        assert await svc.standard_users_of_account(db, w.a) == [str(w.deps["std"])]
        assert await svc.funded_policy_blocks_account(db, w.a)
        with pytest.raises(svc.FundedAccountStateError, match="STANDARD"):
            await svc.ensure_account_state_for_deployment(db, dep)
        await db.rollback()
    async with Session() as db:   # retire the STANDARD deployment: account A is now dedicated to funded
        (await db.get(StrategyDeployment, w.deps["std"])).status = "ARCHIVED"
        await db.commit()
    async with Session() as db:
        dep = await db.get(StrategyDeployment, w.deps["a2"])
        state = await svc.ensure_account_state_for_deployment(db, dep)   # same profile/phase: reused untouched
        assert state is not None and state.status == "ACTIVE"
        version = state.state_version
        dep.funded_phase_number = 2
        with pytest.raises(svc.FundedAccountStateError, match="Conflicting funded assignment"):   # ACTIVE account
            await svc.ensure_account_state_for_deployment(db, dep)
        await db.rollback()
    async with Session() as db:
        state = await svc._lock_state(db, w.a)
        assert state.state_version == version                              # frozen rules never rewritten
        await db.rollback()


@requires_pg
@pytest.mark.asyncio
async def test_pg_reservation_rejects_profile_phase_mismatch(pg):
    from app.db.models import StrategyDeployment
    from app.services.live import funded_reservation_service as rs

    Session = pg
    w = await _world(Session)
    async with Session() as db:
        dep = await db.get(StrategyDeployment, w.deps["b1"])
        dep.funded_phase_number = 2
        await db.commit()
    async with Session() as db:
        with pytest.raises(rs.FundedReservationError):
            await rs.reserve_risk(db, broker_account_id=w.b, deployment_id=w.deps["b1"], order_intent_key="i-x",
                                  idempotency_key="k-x", symbol="EURUSD", side="LONG", quantity="1",
                                  quantity_unit="LOTS", entry_price="1.1000", stop_loss="1.0950", currency="USD")
        await db.rollback()
