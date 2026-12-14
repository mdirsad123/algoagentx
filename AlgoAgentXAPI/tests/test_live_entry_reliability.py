"""Regression tests for the 14 Dec 2026 incident: a gold signal missed on every account, and the next one
filled on the primary only. Real execution engine, fake broker, disposable PostgreSQL schema."""
from __future__ import annotations

import importlib.util
import time
import uuid
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update

from app.services.brokers.base import BrokerOrderResult
from app.services.brokers.request_context import OrderRequestContext, order_request_context
from tests.test_funded_copy_followers import (FakeTradeLocker, _drop_schema, _fill, dispatches, execute, signal,  # noqa: F401
                                              two_followers, w, worker_session)
from tests.test_funded_reservations_phase1c import now, requires_pg

pytestmark = [requires_pg, pytest.mark.asyncio]
MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/20270108_live_order_status_values.py"
HTTP_429 = "TradeLocker HTTP 429; bounded request budget exhausted"


def _statuses():
    module = importlib.util.module_from_spec(spec := importlib.util.spec_from_file_location("m", MIGRATION))
    spec.loader.exec_module(module)
    return module


async def _orders(w, key):
    from app.db.models import LiveOrder
    async with w.Session() as db:
        return (await db.execute(select(LiveOrder).where(LiveOrder.broker_account_id == w.ids[key])
                                 .order_by(LiveOrder.created_at))).scalars().all()


async def _reservations(w, key):
    from app.db.models import FundedRiskReservation
    async with w.Session() as db:
        return (await db.execute(select(FundedRiskReservation).where(
            FundedRiskReservation.broker_account_id == w.ids[key]))).scalars().all()


async def _retry_now(w):
    from app.db.models import FundedCopyDispatch
    async with w.Session() as db:
        await db.execute(update(FundedCopyDispatch).values(next_attempt_at=now() - timedelta(seconds=1)))
        await db.commit()
    await w.fcs.run_due_dispatches(w.Session, owner="worker")


async def test_old_risk_figures_are_reverified_and_the_follower_still_trades(w, monkeypatch):
    """The incident: A's balance check was too old when its order was due. Nothing was sent, the SKIPPED
    result could not be saved, and the leftover rows blocked A's following signals."""
    async with w.Session() as db:      # production constraint, as widened by the migration
        allowed = ",".join(f"'{s}'" for s in _statuses().NEW)
        await db.execute(text("ALTER TABLE live_orders DROP CONSTRAINT IF EXISTS live_orders_status_check"))
        await db.execute(text(f"ALTER TABLE live_orders ADD CONSTRAINT live_orders_status_check CHECK (status IN ({allowed}))"))
        await db.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_live_orders_client_order_id ON live_orders "
                              "(client_order_id) WHERE client_order_id IS NOT NULL"))      # as in production
        await db.commit()
    await two_followers(w)
    real, aged = w.ee.confirm_account_state, []

    def confirm():
        real()
        context = order_request_context.get()
        if context.account_id == str(w.ids["A"]) and not aged:
            aged.append(1)
            context.metrics["risk_verified_at_epoch"] = time.time() - 120
    monkeypatch.setattr(w.ee, "confirm_account_state", confirm)
    place = FakeTradeLocker.place_market_order

    async def like_the_adapter(self, req):
        try:
            return await place(self, req)
        except TimeoutError as exc:
            return BrokerOrderResult(False, "SKIPPED", f"Signal expired before TradeLocker submission: {exc}")
    monkeypatch.setattr(FakeTradeLocker, "place_market_order", like_the_adapter)

    await execute(w, await signal(w))
    rows = await dispatches(w)
    assert aged and rows["A"].status == "RETRY" and rows["B"].status == "SUBMITTED", rows["A"].reason
    assert [o.status for o in await _orders(w, "A")] == ["SKIPPED"]
    assert [r.status for r in await _reservations(w, "A")] == ["RELEASED"]
    await _retry_now(w)
    again = (await dispatches(w))["A"]
    assert again.status == "SUBMITTED", again.reason
    assert [len(w.broker[k].orders) for k in "PAB"] == [1, 1, 1]
    assert [o.status for o in await _orders(w, "A")] == ["PLACED"]
    assert [r.status for r in await _reservations(w, "A")] == ["SUBMITTED"]


@pytest.mark.parametrize("key", ["P", "A"])
async def test_rate_limited_order_is_sent_again_only_when_the_broker_does_not_have_it(w, monkeypatch, key):
    await two_followers(w)
    place, refused = FakeTradeLocker.place_market_order, []

    async def throttled(self, req):
        if self.a is w.broker[key] and len(refused) < 2:
            order_request_context.get().mark_submission()
            refused.append(1)
            return BrokerOrderResult(False, "ERROR", HTTP_429)
        return await place(self, req)
    monkeypatch.setattr(FakeTradeLocker, "place_market_order", throttled)
    await execute(w, await signal(w))
    assert len(refused) == 2 and [len(w.broker[k].orders) for k in "PAB"] == [1, 1, 1]
    assert [o.status for o in await _orders(w, key)] == ["PLACED"]


@pytest.mark.parametrize("case", ["received", "unverifiable", "uncertain"])
async def test_possibly_received_order_is_never_sent_twice(w, monkeypatch, case):
    from app.services.live.funded_broker_exposure import tradelocker_strategy_tag
    await two_followers(w)
    sent, a = [], w.broker["A"]
    place = FakeTradeLocker.place_market_order

    async def answer(self, req):
        if self.a is not a:
            return await place(self, req)
        order_request_context.get().mark_submission()
        sent.append(req)
        if case == "received":
            a.history.append({"id": "9", "strategyId": tradelocker_strategy_tag(req.idempotency_key), "status": "Filled"})
        a.fail_reads = case == "unverifiable"
        return BrokerOrderResult(False, "UNCERTAIN" if case == "uncertain" else "ERROR",
                                 "outcome unknown" if case == "uncertain" else HTTP_429)
    monkeypatch.setattr(FakeTradeLocker, "place_market_order", answer)
    await execute(w, await signal(w))
    a.fail_reads = False
    await _retry_now(w)
    assert len(sent) == 1
    assert [r.status for r in await _reservations(w, "A")] == ["UNKNOWN"]


async def _leave_unconfirmed(w, monkeypatch):
    """A's order intent and risk are saved, then nothing is known about the send."""
    await two_followers(w)
    w.broker["A"].uncertain = True
    await execute(w, await signal(w, minutes_ago=10 / 60 + 5))
    w.broker["A"].uncertain = False
    assert [o.status for o in await _orders(w, "A")] == ["PENDING"]


async def _age(w, minutes=20):
    async with w.Session() as db:
        at = now() - timedelta(minutes=minutes)
        await db.execute(text("UPDATE live_orders SET created_at=:t, updated_at=:t WHERE status='PENDING'"), {"t": at})
        await db.execute(text("UPDATE funded_risk_reservations SET reserved_at=:t WHERE status='UNKNOWN'"), {"t": at})
        await db.commit()


async def test_leftover_entry_the_broker_never_received_is_cleared(worker_session, monkeypatch):
    w = worker_session
    await _leave_unconfirmed(w, monkeypatch)
    await _fill(w)                                      # too recent: its execution could still be running
    assert [o.status for o in await _orders(w, "A")] == ["PENDING"]
    await _age(w)
    read = FakeTradeLocker.get_order_history

    async def broken(self, ids, **kwargs):
        if self.a is w.broker["A"]:
            raise ConnectionError("503")
        return await read(self, ids, **kwargs)
    monkeypatch.setattr(FakeTradeLocker, "get_order_history", broken)
    await _fill(w)                                      # a failed read proves nothing
    assert [o.status for o in await _orders(w, "A")] == ["PENDING"]
    monkeypatch.setattr(FakeTradeLocker, "get_order_history", read)
    await _fill(w)
    assert [o.status for o in await _orders(w, "A")] == ["SKIPPED"]
    assert [r.status for r in await _reservations(w, "A")] == ["RELEASED"]
    await _retry_now(w)
    assert len(w.broker["A"].orders) == 1               # cleared, never sent again


async def test_leftover_entry_the_broker_has_is_never_cleared(worker_session, monkeypatch):
    from app.services.live.funded_broker_exposure import tradelocker_strategy_tag
    w = worker_session
    await _leave_unconfirmed(w, monkeypatch)
    await _age(w)
    order = (await _orders(w, "A"))[0]
    tag = tradelocker_strategy_tag(order.client_order_id)
    w.broker["A"].positions.append({"id": "77", "broker_position_id": "77", "tradableInstrumentId": 77, "side": "buy",
                                    "qty": "2", "avgPrice": "1.1000", "unrealizedPl": "0", "symbol": "EURUSD", "strategyId": tag,
                                    "openDate": str(int(now().timestamp() * 1000)),
                                    "protection": {"status": "VERIFIED", "stop_loss": "1.0950", "target": "1.1100"}})
    await _fill(w)
    assert (await _orders(w, "A"))[0].status != "SKIPPED"
    assert (await _reservations(w, "A"))[0].status != "RELEASED"


async def test_funded_entry_reads_each_broker_endpoint_once(w, monkeypatch):
    await two_followers(w)
    calls = {}
    for name in ("get_account_info", "get_positions", "get_orders", "get_order_history"):
        real = getattr(FakeTradeLocker, name)

        def counted(real=real, name=name):
            async def call(self, *args, **kwargs):
                calls[(self.label, name)] = calls.get((self.label, name), 0) + 1
                return await real(self, *args, **kwargs)
            return call
        monkeypatch.setattr(FakeTradeLocker, name, counted())
    await execute(w, await signal(w))
    assert [len(w.broker[k].orders) for k in "PAB"] == [1, 1, 1]
    assert calls == {(label, name): 1 for label in "123" for name in ("get_account_info", "get_positions", "get_orders")}


async def test_sizing_uses_the_balance_read_for_this_entry(w):
    """The balance cached on the account row can be hours old; the order must use the one just verified."""
    from app.db.models import BrokerAccount
    await two_followers(w)
    async with w.Session() as db:
        row = await db.get(BrokerAccount, w.ids["A"])
        row.metadata_json = {**(row.metadata_json or {}), "last_test": {
            "connected": True, "balance": "50000", "synced_at": (now() - timedelta(hours=3)).isoformat()}}
        await db.commit()
    await execute(w, await signal(w))
    assert [D(str(o.qty)) for o in w.broker["A"].orders] == [D("2")]


async def test_order_request_waits_out_a_cooldown_and_background_work_gives_way(monkeypatch):
    from app.services.brokers import tradelocker as tl
    adapter = object.__new__(tl.TradeLockerAdapter)
    adapter.acc_num, adapter.account_id, adapter.base, adapter.broker_account_db_id = None, "1", "http://x", None
    cooldown, sent, slept = [0, 8], [], []

    async def nothing(*_a, **_k):
        return None

    async def wait(_set=None):
        return cooldown.pop(0) if cooldown else 0

    async def sleep(seconds):
        slept.append(seconds)

    class Http:
        async def request(self, method, url, **_k):
            sent.append(url)
            return SimpleNamespace(status_code=200, headers={}, content=b"{}", json=lambda: {"s": "ok", "d": {}})
    for name in ("_yield_background", "_pace_request", "_pace_route"):
        monkeypatch.setattr(adapter, name, nothing, raising=False)
    monkeypatch.setattr(adapter, "_cooldown", wait, raising=False)
    monkeypatch.setattr(adapter, "_http_client", Http, raising=False)
    monkeypatch.setattr(tl.asyncio, "sleep", sleep)
    token = order_request_context.set(OrderRequestContext(time.time() + 60, "s", "a", time.time()))
    try:
        assert await adapter._request("GET", "/trade/accounts/1/state", auth=False)
    finally:
        order_request_context.reset(token)
    assert slept == [8] and len(sent) == 1
    cooldown[:] = [0, 8]
    with pytest.raises(RuntimeError, match="cooldown"):
        await adapter._request("GET", "/trade/accounts/1/state", auth=False)
    assert len(sent) == 1


async def test_recently_synced_account_is_not_read_again_for_the_periodic_snapshot(w):
    from app.db.models import BrokerAccount
    from app.services.live.account_snapshot_service import _recently_observed
    async with w.Session() as db:
        account = await db.get(BrokerAccount, w.ids["P"])
        for seconds, reused in ((10, True), (70, False)):
            account.metadata_json = {"account_snapshot": {"snapshot_at": (now() - timedelta(seconds=seconds)).isoformat()}}
            assert _recently_observed(account, 60) is reused
        account.metadata_json = {}
        assert _recently_observed(account, 60) is False


@pytest.mark.parametrize("applied", [False, True])
async def test_rate_limited_close_is_repeated_only_while_the_position_is_open(worker_session, monkeypatch, applied):
    """Seen live on 14 Dec 2026: HTTP 429 on a follower's close left its position open."""
    w = worker_session
    await two_followers(w)
    await execute(w, await signal(w))
    await _fill(w)
    close, refused = FakeTradeLocker.close_position, []

    async def throttled(self, ref, side, qty):
        if not refused:
            refused.append(self.label)
            if applied:
                await close(self, ref, side, qty)
            return BrokerOrderResult(False, "UNCERTAIN", f"TradeLocker close outcome unknown: {HTTP_429}")
        return await close(self, ref, side, qty)
    monkeypatch.setattr(FakeTradeLocker, "close_position", throttled)
    await execute(w, await signal(w, "EXIT", minutes_ago=4))
    assert refused and [w.broker[k].positions for k in "PAB"] == [[], [], []]
    assert [len(w.broker[k].closed) for k in "PAB"] == [1, 1, 1]


async def test_follower_sync_has_its_own_slot_on_an_account_that_is_also_a_primary(monkeypatch):
    from app.services.live import live_reconcile_worker as lrw
    monkeypatch.setattr(lrw, "redis_manager", SimpleNamespace(client=None))
    worker = object.__new__(lrw.LiveReconcileWorker)
    worker._tl_next_poll = {}
    assert await worker._tradelocker_poll_due("X479")
    assert await worker._tradelocker_poll_due("X479", urgent=True, role="follower")
    assert not await worker._tradelocker_poll_due("X479", urgent=True, role="follower")


async def test_canonical_symbol_finds_the_one_suffixed_broker_instrument(monkeypatch):
    """Seen live on 14 Dec 2026: NAS100 followers failed because only six-letter names accepted a suffix."""
    from app.services.brokers import tradelocker as tl
    adapter = object.__new__(tl.TradeLockerAdapter)
    names = ["XAUUSD.X", "NAS100.X", "US30.X", "US300.X", "GER40.X", "GER40.C"]

    async def instruments():
        return [{"name": n} for n in names]
    monkeypatch.setattr(adapter, "_instruments", instruments, raising=False)
    for symbol, expected in {"NAS100": "NAS100.X", "NAS100.X": "NAS100.X", "XAUUSD": "XAUUSD.X", "US30": "US30.X"}.items():
        assert (await adapter._instrument(symbol))["name"] == expected
    for symbol in ("GER40", "NAS", "US3"):
        with pytest.raises(ValueError):
            await adapter._instrument(symbol)


async def test_confirmed_close_is_recorded_and_no_longer_polled(worker_session, monkeypatch):
    """TradeLocker confirms a close under the position id. Exits used to stay PLACED and be polled forever."""
    from app.services.live import broker_sync_service as bss
    w = worker_session
    await two_followers(w)
    await execute(w, await signal(w))
    await _fill(w)
    await execute(w, await signal(w, "EXIT", minutes_ago=4))
    bss._tl_full_exit_last_check.clear()
    await _fill(w)
    for key in "PAB":
        close = next(o for o in await _orders(w, key) if o.action == "FULL_EXIT")
        assert close.status == "FILLED" and D(str(close.executed_price)) == D("1.1010")
        assert close.raw_response["closing_order_id"] == f"{close.broker_order_id}9"
    from app.services.live import live_reconcile_worker as lrw
    reads = []
    monkeypatch.setattr(FakeTradeLocker, "get_positions", lambda self, symbol=None: reads.append(self.label))
    worker = object.__new__(lrw.LiveReconcileWorker)
    worker._tl_next_poll, worker._tl_error_count = {}, {}
    assert await worker._sync_funded_followers() == 0 and not reads


async def test_one_sync_reads_each_broker_table_once(monkeypatch):
    from app.services.brokers import tradelocker as tl
    from app.services.brokers.request_context import sync_read_memo
    adapter = object.__new__(tl.TradeLockerAdapter)
    adapter.account_id, reads = "1", []

    async def read(key, config_key, *, params=None):
        reads.append(key)
        return [{"id": "5", "positionId": "77", "strategyId": "AX-1"}]
    monkeypatch.setattr(adapter, "_require_selected", lambda: None, raising=False)
    monkeypatch.setattr(adapter, "_read_table", read, raising=False)
    token = sync_read_memo.set({})
    try:
        assert await adapter.get_order_history(["5"]) and await adapter.get_order_history([], position_ids=["77"])
        assert await adapter.get_order_history(["6"]) == [] and reads == ["ordersHistory"]
        order = order_request_context.set(OrderRequestContext(time.time() + 60, "s", "a", time.time()))
        try:
            await adapter.get_order_history(["5"])
        finally:
            order_request_context.reset(order)
        assert reads == ["ordersHistory"] * 2       # an executing order always reads the broker
    finally:
        sync_read_memo.reset(token)
