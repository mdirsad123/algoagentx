"""Regression: broker financial observation <-> funded account state reconciliation.

Reproduces the production block "Latest broker balance/equity observation has not been
reconciled into the funded account state" (DEMO 2026-12-11, account ...3661, state versions
2368/2369): one deployment sync recorded observation T1 (DEPLOYMENT_SYNC) into both the
published account_snapshot and the funded state, then the post-exposure equity re-read recorded
T2 (FUNDED_POST_EXPOSURE) into the funded state only. The guard compared T1 with T2 and blocked
with identical balance/equity.

The harness runs the real publish -> persist -> record_broker_snapshot_safely ->
record_verified_broker_snapshot chain. Only row locking/outbox emission, lifecycle math and the
SQL JSONB merge are replaced by in-memory equivalents (the SQL merge itself is covered against
PostgreSQL in test_funded_snapshot_reconciliation_pg.py).
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

ACCOUNT = "10ef9cad-6af2-4bed-b669-2d34e30c3661"
OTHER_ACCOUNT = "1e42c2dc-f660-47f2-a8bd-a6a822a88cdd"


# --------------------------------------------------------------------------- harness


class Broker(SimpleNamespace):
    """BrokerAccount stand-in whose metadata_json is written by the in-memory monotonic persist."""


class FakeDB:
    def __init__(self, state):
        self.state = state
        self.flushes = 0

    async def execute(self, _query):
        state = self.state

        class Result:
            def scalar_one_or_none(self):
                return state

        return Result()

    async def flush(self):
        self.flushes += 1

    async def get(self, _model, _id):
        return SimpleNamespace(status="CONNECTED", broker_account_id=ACCOUNT)

    @asynccontextmanager
    async def begin_nested(self):
        yield


def _now():
    return datetime.now(timezone.utc)


def _state(*, at, balance="4628.51", equity="4628.51", status="ACTIVE", qualification=None, currency="USD"):
    from app.services.live.funded_account_state_service import rule_date_for

    now = _now()
    return SimpleNamespace(
        id="assignment-1", broker_account_id=ACCOUNT, user_id="user-1", profile_id="profile-1", phase_number=1,
        status=status, state_version=100, account_currency=currency, rule_timezone="UTC", daily_reset_time="00:00",
        daily_rule_date=rule_date_for(now, "UTC", "00:00"), broker_snapshot_at=at,
        last_verified_balance=Decimal(balance), last_verified_equity=Decimal(equity),
        qualification_json=dict(qualification or {"history_verified": True, "traded_rule_dates": []}),
        phase_started_at=at, phase_start_balance=Decimal("5000"), phase_start_equity=Decimal("5000"),
        lock_reason=None, phase_rules_snapshot={"daily_drawdown_mode": "STATIC_INITIAL_BALANCE",
                                                "max_drawdown_mode": "STATIC_INITIAL_BALANCE"},
        max_drawdown_mode="STATIC_INITIAL_BALANCE", initial_account_size=Decimal("5000"),
        high_water_balance=Decimal("5000"), high_water_equity=Decimal("5000"),
        daily_baseline_balance=Decimal("4628.51"), daily_baseline_equity=Decimal("4628.51"),
    )


@pytest.fixture
def harness(monkeypatch):
    """Wire the real reconciliation chain to an in-memory account row + funded state."""
    from app.services.live import account_snapshot_service as snapshots
    from app.services.live import funded_account_lifecycle as lifecycle
    from app.services.live import funded_account_state_service as service

    store = {"broker": Broker(id=ACCOUNT, status="CONNECTED", metadata_json={}), "events": [], "persist_calls": 0}

    async def persist(_db, broker_account_id, snapshot):
        # Same contract as the SQL implementation: stamp identity, reject older observations.
        store["persist_calls"] += 1
        at = snapshots.canonical_observation_time(snapshot.get("snapshot_at"))
        if at is None:
            return False
        current = (store["broker"].metadata_json or {}).get("account_snapshot") or {}
        current_at = snapshots.canonical_observation_time(current.get("snapshot_at"))
        if current_at is not None and current_at > at:
            return False
        stamped = {**snapshot, "snapshot_at": at.isoformat(), "broker_account_id": str(broker_account_id),
                   "observation_id": snapshots.observation_fingerprint(
                       broker_account_id, at, snapshot.get("balance"), snapshot.get("account_equity"))}
        store["broker"].metadata_json = {**(store["broker"].metadata_json or {}), "account_snapshot": stamped}
        return True

    async def lock_state(db, _account_id):
        return db.state

    async def emit(_db, state, event_type, detail=None):
        state.state_version += 1
        store["events"].append((state.state_version, event_type, dict(detail or {}),
                                state.broker_snapshot_at))

    async def schema_ready(_db, **_kwargs):
        return True

    monkeypatch.setattr(snapshots, "persist_account_snapshot", persist)
    monkeypatch.setattr(service, "_lock_state", lock_state)
    monkeypatch.setattr(service, "_emit", emit)
    monkeypatch.setattr(service, "account_state_schema_ready", schema_ready)
    monkeypatch.setattr(service, "_apply_drawdown_reference", lambda *a, **k: None)
    monkeypatch.setattr(service, "daily_floor_of", lambda _state: None)
    monkeypatch.setattr(lifecycle, "evaluate_snapshot", lambda *a, **k: lifecycle.Transition())
    return store


def _info(at, balance="4628.51", equity="4628.51", currency="USD"):
    return {"connected": True, "balance": Decimal(balance), "account_equity": Decimal(equity), "equity": None,
            "currency": currency, "snapshot_at": at.isoformat()}


def _broker_view(store):
    from app.services.live.funded_guard_service import broker_funded_state
    return broker_funded_state(store["broker"])


def _eligibility(state, broker, *, history_verified=True, now=None):
    from app.services.live.funded_guard_service import build_entry_eligibility
    now = now or _now()
    return build_entry_eligibility(
        deployment=SimpleNamespace(id="dep-1", funded_initialization_json={"status": "READY"}),
        account_state=state, broker_row=SimpleNamespace(status="CONNECTED"), broker=broker,
        guard_state=SimpleNamespace(guard_status="READY", guard_reason=None), history_verified=history_verified,
        latest_risk_decision=SimpleNamespace(allowed=True, reason=None, balance=state.last_verified_balance,
                                             equity=state.last_verified_equity, evaluated_at=now),
        now=now,
    )


# --------------------------------------------------------------------------- the production reproduction


@pytest.mark.asyncio
async def test_reproduces_production_block_post_exposure_read_updated_funded_state_only(harness):
    """Old behaviour, reproduced exactly: a funded-state-only write leaves the snapshot one read behind."""
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live import funded_account_state_service as service
    from app.services.live.funded_guard_service import snapshot_reconciliation

    t1 = _now() - timedelta(seconds=2)
    t2 = t1 + timedelta(microseconds=1_786_670)  # 20:56:15.159878 -> 20:56:16.946548 on DEMO
    db = FakeDB(_state(at=t1 - timedelta(seconds=15)))
    await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(t1), provider="TRADELOCKER",
                                       source="DEPLOYMENT_SYNC", now=t1)
    # The pre-fix FUNDED_POST_EXPOSURE path: record into funded state only.
    await service.record_broker_snapshot_safely(db, broker_account_id=ACCOUNT, info=_info(t2), observed_at=t2,
                                                source="FUNDED_POST_EXPOSURE")
    diag = snapshot_reconciliation(db.state, _broker_view(harness))
    # Identical money, different observations: this is what the guard used to block on.
    assert diag["balance_delta"] == "0E-8" or Decimal(diag["balance_delta"]) == 0
    assert Decimal(diag["equity_delta"]) == 0
    assert round(diag["timestamp_difference_ms"]) == -1787
    # The state holds the newer verified observation: now accepted (STATE_AHEAD), never BROKER_AHEAD.
    assert diag["status"] == "STATE_AHEAD" and diag["reconciled"] is True


@pytest.mark.asyncio
async def test_post_exposure_refresh_publishes_the_same_observation_to_snapshot_and_state(harness):
    """The permanent fix: the post-exposure read goes through the single authoritative path."""
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_broker_exposure import _refresh_equity_after_positions
    from app.services.live.funded_guard_service import snapshot_reconciliation

    t1 = _now() - timedelta(seconds=2)
    t2 = t1 + timedelta(milliseconds=1787)
    db = FakeDB(_state(at=t1 - timedelta(seconds=15)))
    await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(t1), provider="TRADELOCKER",
                                       source="DEPLOYMENT_SYNC", now=t1)

    class Adapter:
        async def get_account_info(self):
            return _info(t2)

    outcome = await _refresh_equity_after_positions(db, Adapter(), ACCOUNT)
    assert outcome == "UPDATED"
    snap = harness["broker"].metadata_json["account_snapshot"]
    assert snap["snapshot_at"] == t2.isoformat()
    assert db.state.broker_snapshot_at == t2
    diag = snapshot_reconciliation(db.state, _broker_view(harness))
    assert diag["status"] == "RECONCILED"
    assert diag["broker_snapshot_id"] == diag["funded_last_verified_snapshot_id"] == snap["observation_id"]
    assert _eligibility(db.state, _broker_view(harness))["allowed"] is True


# --------------------------------------------------------------------------- 1-4 ordering and precision


def test_identical_timestamp_and_values_reconcile():
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = _now() - timedelta(seconds=3)
    state = _state(at=at)
    diag = snapshot_reconciliation(state, {"balance": Decimal("4628.51"), "equity": Decimal("4628.51"), "synced_at": at,
                                           "currency": "USD", "fresh": True})
    assert diag["status"] == "RECONCILED" and diag["failing_fields"] == []
    assert diag["timestamp_difference_ms"] == 0
    assert _eligibility(state, {"balance": Decimal("4628.51"), "equity": Decimal("4628.51"), "synced_at": at,
                                "fresh": True})["allowed"] is True


@pytest.mark.parametrize("delta", [timedelta(microseconds=1), timedelta(milliseconds=3), timedelta(milliseconds=999),
                                   -timedelta(milliseconds=3)])
def test_equal_values_with_millisecond_timestamp_difference_do_not_false_block(delta):
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = _now() - timedelta(seconds=3)
    diag = snapshot_reconciliation(_state(at=at), {"balance": Decimal("4628.51"), "equity": Decimal("4628.51"),
                                                   "synced_at": at + delta})
    assert diag["reconciled"] is True
    assert diag["status"] in {"RECONCILED_WITHIN_TOLERANCE", "STATE_AHEAD"}


def test_timestamp_format_and_float_artifacts_compare_at_storage_precision():
    """'Z' vs '+00:00', naive-UTC, and TradeLocker float noise beyond Numeric(20, 8) are the same observation."""
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = datetime(2026, 12, 11, 20, 56, 15, 159878, tzinfo=timezone.utc)
    state = _state(at=at.replace(tzinfo=None), balance="4628.51000000", equity="4621.24500000")
    broker = {"balance": "4628.509999999999", "equity": 4621.245000000001, "synced_at": "2026-12-11T20:56:15.159878Z"}
    diag = snapshot_reconciliation(state, broker)
    assert diag["status"] == "RECONCILED", diag


def test_broker_observation_newer_than_funded_state_blocks_with_exact_field():
    from app.services.live.funded_guard_service import snapshot_reconciliation, unreconciled_reason

    at = _now() - timedelta(seconds=10)
    state = _state(at=at)
    broker = {"balance": Decimal("4628.51"), "equity": Decimal("4611.00"), "synced_at": at + timedelta(seconds=5),
              "fresh": True}
    diag = snapshot_reconciliation(state, broker)
    assert diag["status"] == "BROKER_AHEAD" and diag["reconciled"] is False
    assert diag["failing_fields"] == ["broker_snapshot_at", "equity"]
    assert Decimal(diag["equity_delta"]) == Decimal("-17.51")
    reason = unreconciled_reason(diag)
    assert "failing field(s): broker_snapshot_at, equity" in reason and "BROKER_AHEAD" in reason
    assert any("BROKER_AHEAD" in r for r in _eligibility(state, broker)["reasons"])


def test_value_change_is_never_hidden_by_timestamp_tolerance():
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = _now() - timedelta(seconds=3)
    for broker in ({"balance": Decimal("4628.52"), "equity": Decimal("4628.51"), "synced_at": at + timedelta(milliseconds=2)},
                   {"balance": Decimal("4628.51"), "equity": Decimal("4628.50"), "synced_at": at}):
        diag = snapshot_reconciliation(_state(at=at), broker)
        assert diag["reconciled"] is False and diag["status"] in {"BROKER_AHEAD", "VALUE_MISMATCH"}


@pytest.mark.asyncio
async def test_delayed_older_broker_response_never_overwrites_newer_state(harness):
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation

    newer = _now() - timedelta(seconds=1)
    older = newer - timedelta(seconds=4)
    db = FakeDB(_state(at=newer - timedelta(seconds=30)))
    assert (await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(newer, equity="4630.00"),
                                               provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=newer)
            )["funded_outcome"] == "UPDATED"
    late = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(older, equity="4600.00"),
                                              provider="TRADELOCKER", source="FUNDED_POST_EXPOSURE", now=_now())
    assert late["outcome"] == "OUT_OF_ORDER" and late["funded_outcome"] == "STALE"
    assert db.state.broker_snapshot_at == newer and db.state.last_verified_equity == Decimal("4630.00")
    assert harness["broker"].metadata_json["account_snapshot"]["account_equity"] == "4630.00"
    assert snapshot_reconciliation(db.state, _broker_view(harness))["status"] == "RECONCILED"


def test_state_ahead_guard_consumes_the_newer_verified_observation():
    from app.services.live.funded_guard_service import authoritative_observation, snapshot_reconciliation

    at = _now() - timedelta(seconds=2)
    state = _state(at=at, balance="4610.00", equity="4605.00")
    published = {"balance": Decimal("4628.51"), "equity": Decimal("4628.51"), "synced_at": at - timedelta(seconds=3),
                  "fresh": True, "free_margin": Decimal("10"), "currency": "USD"}
    diag = snapshot_reconciliation(state, published)
    view = authoritative_observation(state, published, diag, max_age_seconds=120)
    assert diag["status"] == "STATE_AHEAD"
    assert view["balance"] == Decimal("4610.00") and view["equity"] == Decimal("4605.00")
    assert view["synced_at"] == at and view["fresh"] is True and view["free_margin"] is None
    stale = authoritative_observation(_state(at=at - timedelta(minutes=10)), {**published, "synced_at": at - timedelta(minutes=11)},
                                      snapshot_reconciliation(_state(at=at - timedelta(minutes=10)),
                                                              {**published, "synced_at": at - timedelta(minutes=11)}),
                                      max_age_seconds=120)
    assert stale["fresh"] is False  # an old verified observation never authorizes as fresh


# --------------------------------------------------------------------------- 5-8 balance / equity semantics


@pytest.mark.asyncio
async def test_balance_change_with_reconciled_closed_trade_history_is_accepted(harness, monkeypatch):
    from app.services.live import funded_account_state_service as service
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at0 = _now() - timedelta(minutes=2)
    db = FakeDB(_state(at=at0))

    async def verified(_db, state, info, *, now, **_kwargs):
        assert Decimal(str(info["balance"])) == Decimal("4638.51")
        return True, [], None

    monkeypatch.setattr(service, "_verify_tradelocker_balance_delta", verified)
    at1 = _now() - timedelta(seconds=1)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at1, "4638.51", "4638.51"),
                                             provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=at1)
    assert out["funded_outcome"] == "UPDATED"
    assert db.state.last_verified_balance == Decimal("4638.51")
    assert snapshot_reconciliation(db.state, _broker_view(harness))["status"] == "RECONCILED"


@pytest.mark.asyncio
async def test_floating_pnl_equity_change_is_not_treated_as_unexplained_balance_change(harness, monkeypatch):
    from app.services.live import funded_account_state_service as service
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation

    async def must_not_fetch(*_a, **_k):
        raise AssertionError("unchanged balance must not require closed-trade history")

    monkeypatch.setattr(service, "_verify_tradelocker_balance_delta", must_not_fetch)
    db = FakeDB(_state(at=_now() - timedelta(seconds=30)))
    at = _now() - timedelta(seconds=1)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at, "4628.51", "4597.03"),
                                             provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=at)
    assert out["funded_outcome"] == "UPDATED"
    assert db.state.last_verified_equity == Decimal("4597.03")
    assert "broker_sync_pending" not in db.state.qualification_json
    assert harness["events"][-1][1] == "BROKER_SNAPSHOT_VERIFIED"  # risk recalculated for the equity move
    assert snapshot_reconciliation(db.state, _broker_view(harness))["status"] == "RECONCILED"


def _tl_factory(monkeypatch, rows, *, complete=True):
    import sys
    import types

    class Adapter:
        async def get_closed_trades_history(self, *, since_ms=None):
            return {"complete": complete, "pages": 1, "rows": rows}

        async def get_open_positions_raw(self):
            return []

    factory = types.ModuleType("app.services.brokers.factory")
    factory.get_broker_code = lambda _broker: "TRADELOCKER"
    factory.get_broker_adapter = lambda _broker, _db: Adapter()
    monkeypatch.setitem(sys.modules, "app.services.brokers.factory", factory)


def _close_row(close_ms, net, trade_id="manual-1"):
    return {"closeTradeId": trade_id, "positionId": f"pos-{trade_id}", "openMilliseconds": close_ms - 60_000,
            "closeMilliseconds": close_ms, "netProfit": str(net), "profit": str(net), "commission": "0", "swap": "0"}


@pytest.mark.asyncio
async def test_manual_broker_trade_balance_change_reconciles_from_close_history(monkeypatch):
    from app.services.live import funded_account_state_service as service

    now = _now()
    _tl_factory(monkeypatch, [_close_row(int(now.timestamp() * 1000) - 1000, "-12.40")])
    state = _state(at=now - timedelta(minutes=5))
    ok, days, issue = await service._verify_tradelocker_balance_delta(
        FakeDB(state), state, {"balance": Decimal("4616.11")}, now=now)
    assert ok is True and issue is None and days == [now.date().isoformat()]


@pytest.mark.asyncio
async def test_unexplained_balance_change_deposit_stays_blocked(monkeypatch):
    from app.services.live import funded_account_state_service as service

    now = _now()
    _tl_factory(monkeypatch, [])
    state = _state(at=now - timedelta(minutes=5))
    ok, _days, reason = await service._verify_tradelocker_balance_delta(
        FakeDB(state), state, {"balance": Decimal("5628.51")}, now=now)
    assert ok is False and "does not reconcile" in reason and "deposit" in reason


@pytest.mark.asyncio
async def test_missing_closed_trade_history_blocks_with_specific_pending_reason(harness, monkeypatch):
    from app.services.live import funded_account_state_service as service
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation

    now = _now()
    _tl_factory(monkeypatch, [], complete=False)
    db = FakeDB(_state(at=now - timedelta(minutes=1)))
    original = db.state.broker_snapshot_at

    async def mark_pending(_db, _account, *, expected_snapshot_at, reason, now):
        db.state.qualification_json = {**db.state.qualification_json, "broker_sync_pending": reason}
        return service.SnapshotResult("SYNC_PENDING", db.state.state_version, db.state.status, reason)

    monkeypatch.setattr(service, "_mark_broker_history_sync_pending", mark_pending)
    at = now - timedelta(seconds=1)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at, "4600.00", "4600.00"),
                                             provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=at)
    assert out["funded_outcome"] == "SYNC_PENDING"
    assert db.state.broker_snapshot_at == original  # financial cursor never advanced
    diag = snapshot_reconciliation(db.state, _broker_view(harness))
    assert diag["status"] == "BROKER_AHEAD" and "balance" in diag["failing_fields"]
    result = _eligibility(db.state, _broker_view(harness), history_verified=False)
    assert result["allowed"] is False
    assert "Broker balance delta-history reconciliation is pending." in result["reasons"]


# --------------------------------------------------------------------------- 9-12 invalid observations


@pytest.mark.asyncio
async def test_missing_equity_is_rejected_and_blocks(harness):
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = _now() - timedelta(seconds=1)
    db = FakeDB(_state(at=at - timedelta(seconds=20)))
    info = {**_info(at), "account_equity": None}
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=info, provider="TRADELOCKER",
                                             source="ACCOUNT_SNAPSHOT", now=at)
    assert out["funded_outcome"] == "INVALID"
    assert db.state.broker_snapshot_at == at - timedelta(seconds=20)
    diag = snapshot_reconciliation(db.state, {"balance": Decimal("4628.51"), "equity": None, "synced_at": at})
    assert diag["status"] == "MISSING_BROKER_OBSERVATION" and diag["failing_fields"] == ["broker_equity"]


@pytest.mark.asyncio
@pytest.mark.parametrize("info", [
    None,
    {"connected": False, "balance": "1", "account_equity": "1", "snapshot_at": _now().isoformat()},
    {"connected": True, "balance": "4628.51", "account_equity": "4628.51"},  # no broker observation time
    {"connected": True, "balance": "4628.51", "account_equity": "4628.51",
     "snapshot_at": (_now() + timedelta(minutes=5)).isoformat()},  # future timestamp
])
async def test_invalid_broker_response_is_never_published(harness, info):
    from app.services.live.account_snapshot_service import publish_verified_observation

    db = FakeDB(_state(at=_now() - timedelta(seconds=20)))
    before = (db.state.broker_snapshot_at, db.state.last_verified_balance)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=info, provider="TRADELOCKER",
                                             source="ACCOUNT_SNAPSHOT")
    assert out["outcome"] == "INVALID" and harness["persist_calls"] == 0
    assert (db.state.broker_snapshot_at, db.state.last_verified_balance) == before


@pytest.mark.asyncio
async def test_currency_mismatch_is_rejected_and_blocks(harness):
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = _now() - timedelta(seconds=1)
    db = FakeDB(_state(at=at - timedelta(seconds=20)))
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at, currency="EUR"),
                                             provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=at)
    assert out["funded_outcome"] == "INVALID" and "EUR" in out["funded_reason"]
    assert snapshot_reconciliation(db.state, _broker_view(harness))["reconciled"] is False


def test_wrong_broker_account_mapping_blocks():
    from app.services.live.account_snapshot_service import observation_fingerprint
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = _now() - timedelta(seconds=1)
    broker = {"balance": Decimal("4628.51"), "equity": Decimal("4628.51"), "synced_at": at,
              "broker_account_id": OTHER_ACCOUNT}
    diag = snapshot_reconciliation(_state(at=at), broker)
    assert diag["status"] == "ACCOUNT_MISMATCH" and diag["reconciled"] is False
    assert observation_fingerprint(ACCOUNT, at, "1", "1") != observation_fingerprint(OTHER_ACCOUNT, at, "1", "1")


# --------------------------------------------------------------------------- 13-16 concurrency, idempotency, recovery


@pytest.mark.asyncio
async def test_two_workers_cannot_move_state_backwards(harness):
    """Worker B's read is older than worker A's committed observation: B changes nothing."""
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation
    import asyncio

    t_a = _now() - timedelta(seconds=1)
    t_b = t_a - timedelta(milliseconds=400)
    db = FakeDB(_state(at=t_a - timedelta(seconds=30)))
    results = await asyncio.gather(
        publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(t_a, equity="4620.00"),
                                     provider="TRADELOCKER", source="DEPLOYMENT_SYNC", now=t_a),
        publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(t_b, equity="4625.00"),
                                     provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=t_b),
    )
    assert {r["outcome"] for r in results} <= {"PUBLISHED", "OUT_OF_ORDER"}
    assert db.state.broker_snapshot_at == t_a and db.state.last_verified_equity == Decimal("4620.00")
    assert snapshot_reconciliation(db.state, _broker_view(harness))["status"] == "RECONCILED"


@pytest.mark.asyncio
async def test_repeated_identical_reconciliation_is_idempotent(harness):
    from app.services.live.account_snapshot_service import publish_verified_observation

    at = _now() - timedelta(seconds=1)
    db = FakeDB(_state(at=at - timedelta(seconds=20)))
    first = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at), provider="TRADELOCKER",
                                               source="ACCOUNT_SNAPSHOT", now=at)
    version = db.state.state_version
    second = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at), provider="TRADELOCKER",
                                                source="ACCOUNT_SNAPSHOT", now=at)
    assert first["funded_outcome"] == "UPDATED" and second["funded_outcome"] == "STALE"
    assert first["observation_id"] == second["observation_id"]
    assert db.state.state_version == version  # no duplicate event / version bump


@pytest.mark.asyncio
async def test_worker_restart_mid_sync_recovers_on_next_authoritative_observation(harness, monkeypatch):
    """Snapshot published, worker dies before the funded write: blocked, then healed by the next read."""
    from app.services.live import funded_account_state_service as service
    from app.services.live.account_snapshot_service import publish_verified_observation
    from app.services.live.funded_guard_service import snapshot_reconciliation

    t1 = _now() - timedelta(seconds=5)
    db = FakeDB(_state(at=t1 - timedelta(seconds=20)))
    real = service.record_verified_broker_snapshot

    async def crashed(*_a, **_k):
        raise RuntimeError("worker terminated")

    monkeypatch.setattr(service, "record_verified_broker_snapshot", crashed)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(t1, equity="4610.00"),
                                             provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=t1)
    assert out["funded_outcome"] == "ERROR"
    assert snapshot_reconciliation(db.state, _broker_view(harness))["status"] == "BROKER_AHEAD"

    monkeypatch.setattr(service, "record_verified_broker_snapshot", real)
    t2 = _now() - timedelta(seconds=1)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(t2, equity="4611.00"),
                                             provider="TRADELOCKER", source="ACCOUNT_SNAPSHOT", now=t2)
    assert out["funded_outcome"] == "UPDATED"
    assert snapshot_reconciliation(db.state, _broker_view(harness))["status"] == "RECONCILED"


@pytest.mark.asyncio
async def test_stale_pending_flags_are_cleared_only_by_successful_reconciliation(harness, monkeypatch):
    from app.services.live import funded_account_state_service as service
    from app.services.live.account_snapshot_service import publish_verified_observation

    now = _now()
    pending = {"history_verified": True, "traded_rule_dates": [],
               "broker_sync_pending": "TradeLocker report route allowance exhausted",
               "broker_sync_pending_at": (now - timedelta(minutes=10)).isoformat(),
               "broker_sync_retry_after": (now - timedelta(seconds=5)).isoformat(), "broker_sync_attempts": 3}
    db = FakeDB(_state(at=now - timedelta(minutes=1), qualification=pending))

    async def failing(*_a, **_k):
        return False, [], "TradeLocker delta close-history is incomplete"

    async def mark_pending(_db, _account, *, expected_snapshot_at, reason, now):
        return service.SnapshotResult("SYNC_PENDING", db.state.state_version, db.state.status, reason)

    monkeypatch.setattr(service, "_verify_tradelocker_balance_delta", failing)
    monkeypatch.setattr(service, "_mark_broker_history_sync_pending", mark_pending)
    at = now - timedelta(seconds=2)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at), provider="TRADELOCKER",
                                             source="ACCOUNT_SNAPSHOT", now=at)
    assert out["funded_outcome"] == "SYNC_PENDING"
    assert db.state.qualification_json["broker_sync_pending"]  # unchanged balance alone never clears it

    async def verified(*_a, **_k):
        return True, [], None

    monkeypatch.setattr(service, "_verify_tradelocker_balance_delta", verified)
    at2 = now - timedelta(seconds=1)
    out = await publish_verified_observation(db, broker_account_id=ACCOUNT, info=_info(at2), provider="TRADELOCKER",
                                             source="ACCOUNT_SNAPSHOT", now=at2)
    assert out["funded_outcome"] == "UPDATED"
    assert not any(k.startswith("broker_sync_") for k in db.state.qualification_json)
    assert _eligibility(db.state, _broker_view(harness))["allowed"] is True


# --------------------------------------------------------------------------- 17-18 qualification vs financial gates


def test_unverified_qualification_with_verified_financial_state_allows_entries():
    at = _now() - timedelta(seconds=2)
    state = _state(at=at, qualification={"history_verified": False, "history_verification_issue": "route budget"})
    result = _eligibility(state, {"balance": Decimal("4628.51"), "equity": Decimal("4628.51"), "synced_at": at,
                                  "fresh": True}, history_verified=False)
    assert result["allowed"] is True and result["qualification_status"] == "UNVERIFIED"
    assert result["financial_reconciliation"]["status"] == "RECONCILED"


def test_genuine_financial_reconciliation_failure_remains_blocked_with_unverified_qualification():
    at = _now() - timedelta(seconds=10)
    state = _state(at=at, qualification={"history_verified": False})
    broker = {"balance": Decimal("4528.51"), "equity": Decimal("4528.51"), "synced_at": at + timedelta(seconds=8),
              "fresh": True}
    result = _eligibility(state, broker, history_verified=False)
    assert result["allowed"] is False
    assert result["financial_reconciliation"]["status"] == "BROKER_AHEAD"
    assert result["financial_reconciliation"]["failing_fields"] == ["broker_snapshot_at", "balance", "equity"]


def test_diagnostics_contain_required_fields_and_no_secrets():
    from app.services.live.funded_guard_service import snapshot_reconciliation

    at = _now() - timedelta(seconds=1)
    diag = snapshot_reconciliation(_state(at=at), {"balance": "4628.51", "equity": "4628.51", "synced_at": at,
                                                   "currency": "USD", "token": "secret-token"})
    for key in ("broker_account_id", "broker_snapshot_id", "broker_snapshot_at", "broker_balance", "broker_equity",
                "broker_currency", "funded_last_verified_snapshot_id", "funded_last_verified_at",
                "funded_last_verified_balance", "funded_last_verified_equity", "balance_delta", "equity_delta",
                "snapshot_age_seconds", "timestamp_difference_ms", "status", "failing_fields"):
        assert key in diag
    assert "secret-token" not in str(diag)
