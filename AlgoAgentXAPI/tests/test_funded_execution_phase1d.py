"""Funded V1 Phase 1D: broker exposure -> ledger, and signal-time funded risk in the execution path.

Static tests always run. PostgreSQL tests reuse the Phase 1C disposable-schema world
(FUNDED_STATE_TEST_DATABASE_URL); the Redis test also needs FUNDED_STATE_TEST_REDIS_URL.
Engine tests drive the REAL execution_engine funded helpers inside the REAL account_execution_lock.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_funded_reservations_phase1c import (  # noqa: F401  (pg fixture)
    API_ROOT, REDIS_URL, _reconcile, _reserve, _rs, _summary, _world, now, pg, requires_pg, requires_redis,
)

D = Decimal


def _exp():
    _rs()
    from app.services.live import funded_broker_exposure as fx

    return fx


def _ee():
    _rs()
    from app.services.live import execution_engine as ee

    return ee


# TradeLocker raw rows as the adapter returns them (positions already carry symbol + verified protection).
def tl_position(pid="P1", side="buy", qty="1", avg="1.1000", upl="-200", stop="1.0950", sl_id="SL1", tp_id="TP1"):
    return {"id": pid, "broker_position_id": pid, "tradableInstrumentId": 77, "symbol": "EURUSD", "side": side,
            "qty": qty, "avgPrice": avg, "unrealizedPl": upl, "stopLossId": sl_id, "takeProfitId": tp_id,
            "protection": {"status": "VERIFIED", "stop_loss": stop, "target": "1.1200"}}


def tl_order(oid, *, type_="limit", side="buy", qty="1", price="1.0900", stop_price=None, status="New",
             position_id="0", stop_loss=None, stop_loss_type=None, is_open=None, filled="0"):
    row = {"id": oid, "type": type_, "side": side, "qty": qty, "price": price, "stopPrice": stop_price,
           "status": status, "positionId": position_id, "filledQty": filled, "tradableInstrumentId": 77,
           "stopLoss": stop_loss, "stopLossType": stop_loss_type}
    if is_open is not None:
        row["isOpen"] = is_open
    return row


async def _sync(Session, w, provider="TRADELOCKER", *, positions=(), orders=(), orders_ok=True, at=None,
                dep="a1", source="DEPLOYMENT_SYNC"):
    fx = _exp()
    deployment = SimpleNamespace(account_policy_type="FUNDED", broker_account_id=w.a if dep != "b1" else w.b)
    async with Session() as db:
        out = await fx.sync_funded_exposure_safely(db, deployment=deployment, provider_code=provider,
                                                   positions=list(positions), orders=list(orders), orders_ok=orders_ok,
                                                   observed_at=at or now(), source=source)
        await db.commit()
        return out


# --------------------------------------------------------------------------- 1. TradeLocker classification


def test_tradelocker_entry_vs_protection_classification():
    fx = _exp()
    positions = [tl_position()]
    orders = [
        tl_order("SL1", type_="stop", side="sell", stop_price="1.0950", position_id="P1"),     # referenced SL
        tl_order("TP1", type_="limit", side="sell", price="1.1200", position_id="P1"),         # referenced TP
        tl_order("SL2", type_="stop", side="sell", stop_price="1.0900", position_id="P1"),     # attached, not yet referenced
        tl_order("CLOSE", type_="market", side="sell", price="0", is_open="false"),            # closing order
        tl_order("LIM", type_="limit", price="1.0900", stop_loss="1.0880", stop_loss_type="absolute"),
        tl_order("STP", type_="stop", price="0", stop_price="1.1100", stop_loss="1.1050", stop_loss_type="absolute"),
        tl_order("OFF", type_="limit", price="1.0900", stop_loss="20", stop_loss_type="offset"),
        tl_order("PART", type_="limit", qty="2", filled="0.5", stop_loss="1.0880", stop_loss_type="absolute"),
        tl_order("DONE", status="Filled"), tl_order("GONE", status="Cancelled"),
    ]
    snap = fx.normalize_tradelocker(positions, orders, orders_ok=True)
    assert snap["complete"] and snap["reason"] is None
    by_id = {o["broker_order_id"]: o for o in snap["orders"]}
    assert set(by_id) == {"LIM", "STP", "OFF", "PART"}               # protection/closing/final excluded
    assert (by_id["LIM"]["entry_price"], by_id["LIM"]["stop_loss"]) == (D("1.0900"), D("1.0880"))
    assert (by_id["STP"]["entry_price"], by_id["STP"]["stop_loss"]) == (D("1.1100"), D("1.1050"))
    assert by_id["OFF"]["stop_loss"] is None                         # relative stop never guessed -> UNKNOWN
    assert by_id["PART"]["qty"] == D("1.5")                          # only the unfilled remainder is pending
    assert all(o["symbol"] == "EURUSD" and o["quantity_unit"] == "LOTS" for o in snap["orders"])
    # /orders is non-final by API definition: an unlisted status is still counted (conservative);
    # a missing status, or a failed active-orders read => incomplete (blocks new risk).
    weird = fx.normalize_tradelocker(positions, [tl_order("X", status="Weird", stop_loss="1.0880", stop_loss_type="absolute")],
                                     orders_ok=True)
    assert weird["complete"] and [o["broker_order_id"] for o in weird["orders"]] == ["X"]
    assert not fx.normalize_tradelocker(positions, [tl_order("X", status="")], orders_ok=True)["complete"]
    failed = fx.normalize_tradelocker(positions, [], orders_ok=False)
    assert not failed["complete"] and "could not be read" in failed["reason"]


# --------------------------------------------------------------------------- 3/4. cTrader units, MT5 fail-closed


def test_ctrader_volume_conversion_never_guesses_and_mt5_fails_closed():
    fx = _exp()
    verified = {"broker_position_id": "C1", "symbol": "EURUSD", "side": "LONG", "protocol_volume": 1_000_000,
                "volume": "0.1", "_full_symbol": {"lotSize": 10_000_000}, "price_open": 1.1, "sl": 1.095}
    guessed = {**verified, "broker_position_id": "C2", "_full_symbol": None, "volume": "10000"}  # adapter's /100 guess
    snap = fx.normalize_ctrader([verified, guessed], [])
    p1, p2 = snap["positions"]
    assert (p1["qty"], p1["quantity_unit"]) == (D("0.1"), "LOTS")
    assert p2["qty"] is None and p2["quantity_unit"] == "UNVERIFIED"   # never the /100 fallback
    assert p1["mark_price"] is None and p1["unrealized_pnl"] is None    # cTrader rows: no per-position P&L
    gateway = fx.build_snapshot("CTRADER", positions=[], orders=[], orders_ok=True, source="CTRADER_GATEWAY_SYNC")
    assert not gateway["complete"]
    mt5 = fx.build_snapshot("MT5", positions=[], orders=[], orders_ok=True)
    assert not mt5["complete"] and "MT5" in mt5["reason"]
    assert not fx.build_snapshot("UPSTOX", positions=[], orders=[], orders_ok=True)["complete"]


# --------------------------------------------------------------------------- 16. standard paths (static + no-op)


def test_standard_paths_are_gated_and_untouched():
    fx = _exp()
    standard = SimpleNamespace(account_policy_type="STANDARD", broker_account_id=uuid.uuid4())
    # STANDARD: returns before touching the database (db=None would raise otherwise).
    assert asyncio.run(fx.sync_funded_exposure_safely(None, deployment=standard, provider_code="TRADELOCKER",
                                                      positions=[], orders=[], orders_ok=True, observed_at=now())) is None
    engine = (API_ROOT / "app" / "services" / "live" / "execution_engine.py").read_text(encoding="utf-8")
    funded_block = engine.index('if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":\n            # A reverse signal')
    budget_call = engine.index("funded_budget = await _funded_entry_budget(")
    preview_call = engine.index("preview = await build_live_order_preview(", funded_block)
    reserve_call = engine.index("funded_reservation_id = await _reserve_funded_entry(")
    submit_call = engine.index("latest_order = await _execute_demo_entry(", reserve_call)
    outcome_call = engine.index("record_outcome_safely(db, funded_reservation_id", submit_call)
    assert funded_block < budget_call < preview_call < reserve_call < submit_call < outcome_call
    assert "if funded_budget is not None:" in engine[reserve_call - 400:reserve_call]   # FUNDED only
    fes_src = (API_ROOT / "app" / "services" / "live" / "funded_execution_service.py").read_text(encoding="utf-8")
    assert "account_execution_lock(" not in fes_src and "reserve_risk_locked" not in fes_src   # never re-acquired
    sync = (API_ROOT / "app" / "services" / "live" / "broker_sync_service.py").read_text(encoding="utf-8")
    for idx in [i for i in range(len(sync)) if sync.startswith("sync_funded_exposure_safely(", i)]:
        assert '.upper() == "FUNDED":' in sync[idx - 400:idx]
    for name in ("risk_manager.py", "position_service.py", "order_preview_service.py"):
        assert "funded_reservation" not in (API_ROOT / "app" / "services" / "live" / name).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- engine harness


class FakeBroker:
    """Records every broker submission and what PostgreSQL held at that instant."""

    def __init__(self, Session, outcome="PLACED"):
        self.Session, self.outcome, self.calls = Session, outcome, []

    async def submit(self, client_order_id):
        from sqlalchemy import select

        from app.db.models import FundedRiskReservation
        async with self.Session() as other:  # separate connection: sees only COMMITTED rows
            row = (await other.execute(select(FundedRiskReservation).where(
                FundedRiskReservation.idempotency_key == client_order_id))).scalar_one_or_none()
        self.calls.append({"key": client_order_id, "durable_status": getattr(row, "status", None)})
        if self.outcome == "RAISE":
            raise TimeoutError("broker read timeout after POST")
        return self.outcome


async def _engine_entry(Session, w, dep="a1", *, lots="1", key=None, broker=None, logs=None, lock=True,
                        guard_risk="5000", monkeypatch=None, account=None):
    """The FUNDED part of _execute_signal_for_account_inner, with the real helpers and real lock."""
    ee = _ee()
    from app.db.models import LiveOrder, StrategyDeployment
    from app.services.brokers.request_context import OrderRequestContext, order_request_context
    from app.services.live import funded_execution_service as fes
    from app.services.live.deployment_lock import account_execution_lock

    key = key or f"AX-{uuid.uuid4().hex[:20]}"
    account = account or (w.b if dep == "b1" else w.a)
    decision = SimpleNamespace(effective_risk_amount=D(guard_risk), effective_risk_pct=D("5"))
    signal = SimpleNamespace(id=uuid.uuid4(), status="NEW", rejection_reason=None)
    async with Session() as db:
        async with account_execution_lock(db, account, wait_seconds=30) as held:
            ctx = OrderRequestContext(time.time() + 60, str(signal.id), str(account), time.time())
            ctx.metrics["account_lock_held"] = held and lock
            token = order_request_context.set(ctx)
            try:
                from sqlalchemy import select
                from sqlalchemy.orm import noload
                deployment = (await db.execute(select(StrategyDeployment).options(noload("*"))
                                               .where(StrategyDeployment.id == w.deps[dep]))).scalar_one()
                budget = await ee._funded_entry_budget(db, deployment, signal, decision)
                if budget is None:
                    await db.commit()
                    return SimpleNamespace(result="BLOCKED", reason=signal.rejection_reason, cap=None, outcome=None)
                rid = await ee._reserve_funded_entry(db, deployment, signal, budget, client_order_id=key, symbol="EURUSD",
                                                     side="BUY", qty=D(lots), quantity_unit="LOTS",
                                                     entry_price=D("1.1000"), stop_loss=D("1.0950"))
                if rid is None:
                    await db.commit()
                    return SimpleNamespace(result="REFUSED", reason=signal.rejection_reason, cap=budget.risk_cap, outcome=None)
                try:
                    status = await broker.submit(key)
                except Exception as exc:
                    await fes.mark_unknown_safely(db, rid, f"Submission raised {type(exc).__name__}")
                    await db.commit()
                    return SimpleNamespace(result="RAISED", reason=str(exc), cap=budget.risk_cap, outcome="UNKNOWN", rid=rid)
                order = LiveOrder(id=uuid.uuid4(), deployment_id=deployment.id, user_id=deployment.user_id,
                                  broker_account_id=account, client_order_id=key, idempotency_key=key, symbol="EURUSD",
                                  side="BUY", qty=D(lots), status=status, entry_price=D("1.1000"),
                                  broker_order_id=None if status in ("PENDING", "SKIPPED") else f"B-{key[-6:]}",
                                  executed_price=D("1.1000") if status == "FILLED" else None)
                db.add(order)
                await db.flush()
                outcome = await fes.record_outcome_safely(db, rid, order, key)
                await db.commit()
                return SimpleNamespace(result="SENT", reason=None, cap=budget.risk_cap, outcome=outcome, rid=rid, order_id=order.id)
            finally:
                order_request_context.reset(token)


@pytest.fixture(autouse=True)
def _no_shared_redis(monkeypatch):
    """Engine tests never read the developer's Redis; the Redis test injects its own client."""
    from app.services.live import funded_execution_service as fes
    monkeypatch.setattr(fes, "redis_manager", SimpleNamespace(is_available=False, client=None))


@pytest.fixture
def logs(monkeypatch):
    ee = _ee()
    out = []

    async def fake_log(db, deployment, event_type, message, level="INFO", metadata=None):
        out.append((event_type, message, metadata))
    monkeypatch.setattr(ee, "_log", fake_log)
    return out


async def _reservations(Session, account=None):
    from sqlalchemy import select

    from app.db.models import FundedRiskReservation
    async with Session() as db:
        q = select(FundedRiskReservation)
        if account is not None:
            q = q.where(FundedRiskReservation.broker_account_id == account)
        return (await db.execute(q)).scalars().all()


# --------------------------------------------------------------------------- 2/5. TL floating-P&L + external positions


@requires_pg
@pytest.mark.asyncio
async def test_tradelocker_floating_pnl_and_external_positions(pg, logs):
    w = await _world(pg)
    out = await _sync(pg, w, positions=[tl_position()],                       # external: no reservation
                      orders=[tl_order("SL1", type_="stop", side="sell", stop_price="1.0950", position_id="P1"),
                              tl_order("TP1", type_="limit", side="sell", price="1.1200", position_id="P1"),
                              tl_order("LIM", price="1.0900", stop_loss="1.0880", stop_loss_type="absolute")])
    assert out["complete"] and out["opened"] == 2
    s = await _summary(pg, w.a)
    # Position: entry->stop $500 + floating -$200 (already in equity) = $300 remaining; pending LIM: 20 pips = $200.
    assert s["open_exposure_risk"] == D("500") and s["available_risk"] == D("4500") and s["blocking_reasons"] == []
    # Signal-time cap includes the external exposure: a 10-lot ($5,000) entry is refused, 9 lots fits.
    assert (await _engine_entry(pg, w, lots="10", broker=FakeBroker(pg))).result == "REFUSED"
    sent = await _engine_entry(pg, w, lots="9", broker=FakeBroker(pg))
    assert sent.result == "SENT" and sent.cap == D("4500")
    # Floating loss grows to -$400 => remaining downside of the position shrinks to $100 (no double count).
    await _sync(pg, w, positions=[tl_position(upl="-400")],
                orders=[tl_order("LIM", price="1.0900", stop_loss="1.0880", stop_loss_type="absolute")])
    s = await _summary(pg, w.a)
    assert s["open_exposure_risk"] == D("300")


# --------------------------------------------------------------------------- 3/4. provider fail-closed on PG


@requires_pg
@pytest.mark.asyncio
async def test_ctrader_and_mt5_fail_closed_at_signal_time(pg, logs):
    w = await _world(pg)
    await _sync(pg, w, "CTRADER", positions=[], orders=[])                 # flat cTrader: complete
    assert (await _engine_entry(pg, w, broker=FakeBroker(pg))).result == "SENT"
    pos = {"broker_position_id": "C1", "symbol": "EURUSD", "side": "LONG", "protocol_volume": 1_000_000,
           "_full_symbol": {"lotSize": 10_000_000}, "price_open": 1.1, "sl": 1.095}
    await _sync(pg, w, "CTRADER", positions=[pos], orders=[])
    blocked = await _engine_entry(pg, w, broker=FakeBroker(pg))
    assert blocked.result == "BLOCKED" and "unknown downside" in blocked.reason
    await _sync(pg, w, "MT5", positions=[], orders=[])
    blocked = await _engine_entry(pg, w, broker=FakeBroker(pg))
    assert blocked.result == "BLOCKED" and "MT5 pending orders are not reported" in blocked.reason


# --------------------------------------------------------------------------- 6. incomplete / stale


@requires_pg
@pytest.mark.asyncio
async def test_incomplete_or_stale_exposure_blocks_execution(pg, logs):
    from sqlalchemy import update

    from app.db.models import FundedBrokerAccountState
    w = await _world(pg)
    broker = FakeBroker(pg)
    await _sync(pg, w, positions=[tl_position()], orders=[], orders_ok=False)    # orders read failed
    res = await _engine_entry(pg, w, broker=broker)
    assert res.result == "BLOCKED" and "could not be read" in res.reason
    await _sync(pg, w, positions=[tl_position()], orders=[])
    assert (await _engine_entry(pg, w, broker=broker)).result == "SENT"
    async with pg() as db:
        await db.execute(update(FundedBrokerAccountState).where(FundedBrokerAccountState.broker_account_id == w.a)
                         .values(exposure_synced_at=now() - timedelta(hours=1)))
        await db.commit()
    res = await _engine_entry(pg, w, broker=broker)
    assert res.result == "BLOCKED" and "stale" in res.reason
    async with pg() as db:  # verified equity snapshot stale too
        await db.execute(update(FundedBrokerAccountState).where(FundedBrokerAccountState.broker_account_id == w.a)
                         .values(exposure_synced_at=now(), broker_snapshot_at=now() - timedelta(hours=1)))
        await db.commit()
    res = await _engine_entry(pg, w, broker=broker)
    assert res.result == "BLOCKED" and "balance/equity snapshot is missing or stale" in res.reason
    assert len(broker.calls) == 1
    # Without the account execution lock no new funded risk is authorized (and the lock is never re-taken).
    res = await _engine_entry(pg, w, broker=broker, lock=False)
    assert res.result == "BLOCKED" and "account execution lock" in res.reason


# --------------------------------------------------------------------------- 7. Redis unavailable / stale


@requires_redis
@pytest.mark.asyncio
async def test_redis_unavailable_or_stale_never_bypasses_postgres(pg, logs, monkeypatch):
    import redis.asyncio as aioredis

    from app.services.live import funded_account_state_events as ev
    from app.services.live import funded_execution_service as fes

    w = await _world(pg)
    # (a) Redis down: fast path returns nothing, PostgreSQL still enforces the budget and freshness.
    monkeypatch.setattr(fes, "redis_manager", SimpleNamespace(is_available=False, client=None))
    await _reconcile(pg, w.a, complete=False, reason="orders endpoint failed")
    res = await _engine_entry(pg, w, broker=FakeBroker(pg))
    assert res.result == "BLOCKED" and "incomplete" in res.reason
    await _reconcile(pg, w.a)
    assert (await _engine_entry(pg, w, lots="10", broker=FakeBroker(pg))).result == "SENT"
    assert (await _engine_entry(pg, w, lots="1", broker=FakeBroker(pg))).result == "BLOCKED"   # budget exhausted

    # (b) Redis up but holding an OLD healthy snapshot: PostgreSQL decides.
    tag = uuid.uuid4().hex[:8]
    for name, value in (("STREAM", f"t:{tag}:s"), ("GROUP", f"t-{tag}"), ("KEY_PREFIX", f"t:{tag}:k:"),
                        ("META_KEY", f"t:{tag}:k:_meta")):
        monkeypatch.setattr(ev, name, value)
    rds = aioredis.from_url(REDIS_URL)
    try:
        await rds.hset(ev.snapshot_key(w.b), mapping={"v": "1", "data": '{"state_version": 1, "status": "ACTIVE"}'})
        monkeypatch.setattr(fes, "redis_manager", SimpleNamespace(is_available=True, client=rds))
        await _reconcile(pg, w.b, complete=False, reason="positions endpoint failed")
        res = await _engine_entry(pg, w, "b1", broker=FakeBroker(pg))
        assert res.result == "BLOCKED" and "incomplete" in res.reason
        # (c) Redis says LOCKED: refused early without touching the ledger.
        await rds.hset(ev.snapshot_key(w.b), mapping={"v": "2", "data": '{"state_version": 2, "status": "LOCKED"}'})
        await _reconcile(pg, w.b)
        res = await _engine_entry(pg, w, "b1", broker=FakeBroker(pg))
        assert res.result == "BLOCKED" and "LOCKED" in res.reason
        assert await _reservations(pg, w.b) == []
    finally:
        keys = [k async for k in rds.scan_iter(match=f"t:{tag}:*")]
        if keys:
            await rds.delete(*keys)
        await rds.aclose()


# --------------------------------------------------------------------------- 8/9. shared budget, independent accounts


@requires_pg
@pytest.mark.asyncio
async def test_two_deployments_cannot_overspend_and_accounts_are_independent(pg, logs):
    w = await _world(pg)
    broker = FakeBroker(pg)
    # 8 concurrent 3-lot ($1,500) entries from two deployments on account A ($5,000) + 3 on account B.
    tasks = [_engine_entry(pg, w, "a1" if i % 2 else "a2", lots="3", broker=broker) for i in range(8)]
    tasks += [_engine_entry(pg, w, "b1", lots="3", broker=broker) for _ in range(3)]
    results = await asyncio.gather(*tasks)
    a_sent = [r for r in results[:8] if r.result == "SENT"]
    b_sent = [r for r in results[8:] if r.result == "SENT"]
    assert len(a_sent) == 3 and len(b_sent) == 3                  # 3 x $1,500 = $4,500 <= $5,000 each
    sa, sb = await _summary(pg, w.a), await _summary(pg, w.b)
    assert sa["reserved_risk"] == D("4500") and sb["reserved_risk"] == D("4500")
    assert len(broker.calls) == 6


# --------------------------------------------------------------------------- 10/11. duplicates, durability


@requires_pg
@pytest.mark.asyncio
async def test_duplicate_signal_never_resends_and_reservation_is_durable_first(pg, logs):
    w = await _world(pg)
    broker = FakeBroker(pg)
    first, second = await asyncio.gather(_engine_entry(pg, w, key="AX-dup", broker=broker),
                                         _engine_entry(pg, w, key="AX-dup", broker=broker))
    assert sorted([first.result, second.result]) == ["REFUSED", "SENT"]
    assert len(broker.calls) == 1
    assert broker.calls[0]["durable_status"] == "RESERVED"        # committed BEFORE the broker call
    assert any(e[0] == "FUNDED_RISK_RESERVATION_DUPLICATE" for e in logs)
    assert len(await _reservations(pg, w.a)) == 1


# --------------------------------------------------------------------------- 12. timeout


@requires_pg
@pytest.mark.asyncio
async def test_timeout_or_uncertain_submission_retains_reservation(pg, logs):
    w = await _world(pg)
    uncertain = await _engine_entry(pg, w, lots="2", broker=FakeBroker(pg, outcome="PENDING"))
    raised = await _engine_entry(pg, w, lots="2", broker=FakeBroker(pg, outcome="RAISE"))
    skipped = await _engine_entry(pg, w, lots="2", broker=FakeBroker(pg, outcome="SKIPPED"))
    assert uncertain.outcome == "UNKNOWN" and raised.outcome == "UNKNOWN" and skipped.outcome == "RELEASED"
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == D("2000") and s["available_risk"] == D("3000")
    # A complete broker book without those orders does not release them either.
    await _sync(pg, w, positions=[], orders=[])
    assert (await _summary(pg, w.a))["reserved_risk"] == D("2000")


# --------------------------------------------------------------------------- 13/14. bridge: rejection, partial fill, no double count


@requires_pg
@pytest.mark.asyncio
async def test_rejection_partial_fill_and_no_double_counting(pg, logs):
    from sqlalchemy import update

    from app.db.models import FundedRiskReservation, LiveOrder
    w = await _world(pg)
    a = await _engine_entry(pg, w, lots="2", key="AX-a", broker=FakeBroker(pg))      # $1,000 SUBMITTED
    b = await _engine_entry(pg, w, lots="2", key="AX-b", broker=FakeBroker(pg))      # $1,000 SUBMITTED
    assert (a.outcome, b.outcome) == ("SUBMITTED", "SUBMITTED")
    # In flight: the market entry rows are in the broker book (price 0) => covered by the reservation.
    in_flight = [tl_order("B-AX-a", type_="market", price="0", qty="2"),
                 tl_order("B-AX-b", type_="market", price="0", qty="2")]
    await _sync(pg, w, positions=[], orders=in_flight)
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == D("2000") and s["open_exposure_risk"] == 0 and s["blocking_reasons"] == []

    # Broker sync (reconcile_orders) recorded: A partially filled 1 of 2 into position PA; B rejected.
    async with pg() as db:
        await db.execute(update(LiveOrder).where(LiveOrder.id == a.order_id).values(
            status="FILLED", executed_price=D("1.1000"),
            raw_response={"broker_sync": {"filledQty": "1", "positionId": "PA"}}))
        await db.execute(update(LiveOrder).where(LiveOrder.id == b.order_id).values(status="REJECTED"))
        await db.commit()
    pa = tl_position("PA", qty="1", upl="0", sl_id="SLA", tp_id="TPA")
    await _sync(pg, w, positions=[pa], orders=[])
    async with pg() as db:
        ra, rb = await db.get(FundedRiskReservation, a.rid), await db.get(FundedRiskReservation, b.rid)
        assert (ra.status, ra.filled_qty, ra.broker_position_id) == ("PARTIALLY_FILLED", D("1"), "PA")
        assert rb.status == "RELEASED"
    s = await _summary(pg, w.a)
    # A: $500 still reserved for the unfilled lot + PA $500 open, counted ONCE (bridge row == broker row).
    assert s["reserved_risk"] == D("500") and s["open_exposure_risk"] == D("500") and s["available_risk"] == D("4000")
    await _sync(pg, w, positions=[pa], orders=[])                      # repeated sync: idempotent
    assert (await _summary(pg, w.a))["available_risk"] == D("4000")
    # Remainder filled: PA grows to 2 lots.
    async with pg() as db:
        await db.execute(update(LiveOrder).where(LiveOrder.id == a.order_id).values(
            raw_response={"broker_sync": {"filledQty": "2", "positionId": "PA"}}))
        await db.commit()
    await _sync(pg, w, positions=[{**pa, "qty": "2"}], orders=[])
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] == 0 and s["open_exposure_risk"] == D("1000") and s["available_risk"] == D("4000")


# --------------------------------------------------------------------------- 15. DD boundaries


@requires_pg
@pytest.mark.asyncio
async def test_daily_and_max_drawdown_boundaries_block_new_entries(pg, logs):
    from app.db.models import FundedBrokerAccountState
    from app.services.live import funded_account_state_service as svc
    w = await _world(pg)

    async def equity(account, value):
        async with pg() as db:
            res = await svc.record_verified_broker_snapshot(db, broker_account_id=account, balance="100000",
                                                            equity=value, snapshot_at=now(), currency="USD")
            await db.commit()
            return res

    # Daily floor = $95,000. One cent above: still ACTIVE, budget is one cent.
    assert (await equity(w.a, "95000.01")).outcome == "UPDATED"
    await _reconcile(pg, w.a)
    res = await _engine_entry(pg, w, lots="1", broker=FakeBroker(pg))
    assert res.result == "REFUSED" and res.cap == D("0.01")
    at_floor = await equity(w.a, "95000")
    # Phase 4: a genuine floor breach is BREACHED (terminal, exact rule/threshold/value), never a pause.
    assert at_floor.outcome == "BREACHED" and at_floor.status == "BREACHED"
    async with pg() as db:
        state = (await db.execute(__import__("sqlalchemy").select(FundedBrokerAccountState)
                                  .where(FundedBrokerAccountState.broker_account_id == w.a))).scalar_one()
        assert state.breach_rule == "DAILY_DRAWDOWN" and "daily-loss floor" in state.lock_reason
        assert state.breach_threshold == D("95000") and state.breach_measured_value == D("95000")
    await _reconcile(pg, w.a)
    res = await _engine_entry(pg, w, broker=FakeBroker(pg))
    assert res.result == "BLOCKED" and "BREACHED" in res.reason
    assert (await equity(w.a, "99000")).status == "BREACHED"        # recovery never auto-unlocks

    # Max-loss floor (static $90,000) on account B, with daily room: baseline already rolled at $100k,
    # so $90,000 breaches both; the stricter max-loss reason is reported.
    at_max = await equity(w.b, "90000")
    assert at_max.outcome == "BREACHED"
    async with pg() as db:
        state = (await db.execute(__import__("sqlalchemy").select(FundedBrokerAccountState)
                                  .where(FundedBrokerAccountState.broker_account_id == w.b))).scalar_one()
        assert "max-loss floor" in state.lock_reason and state.breach_rule == "MAX_DRAWDOWN"
    res = await _engine_entry(pg, w, "b1", broker=FakeBroker(pg))
    assert res.result == "BLOCKED"
