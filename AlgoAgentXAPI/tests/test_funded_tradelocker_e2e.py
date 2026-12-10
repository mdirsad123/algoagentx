"""TradeLocker Funded V1 end-to-end verification (fixtures shaped like documented TradeLocker rows).

Row shapes follow the TradeLocker public API column configs:
  positions:  id, tradableInstrumentId, routeId, side, qty, avgPrice, stopLossId, takeProfitId, openDate,
              unrealizedPl, strategyId   (+ adapter-added symbol / broker_position_id / protection)
  orders and ordersHistory: id, tradableInstrumentId, routeId, qty, side, type, status, filledQty, avgPrice,
              price, stopPrice, validity, expireDate, createdDate, lastModified, isOpen, positionId,
              stopLoss, stopLossType, takeProfit, takeProfitType, strategyId
Static tests always run; PostgreSQL tests reuse the disposable Phase 1C world (EURUSD, $5,000 budget).
No real broker is contacted.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from test_funded_execution_phase1d import FakeBroker, _engine_entry, _no_shared_redis, logs  # noqa: F401
from test_funded_reservations_phase1c import _reconcile, _rs, _summary, _world, now, pg, requires_pg  # noqa: F401

D = Decimal
XAUUSD = {"symbol": "XAUUSD", "broker_symbol": "XAUUSD", "quantity_mode": "LOTS", "tick_size": D("0.01"),
          "tick_value_per_lot": D("1"), "contract_size": D("100"), "account_currency": "USD", "quote_currency": "USD"}
NAS100 = {"symbol": "NAS100", "broker_symbol": "NAS100", "quantity_mode": "LOTS", "tick_size": D("0.01"),
          "tick_value_per_lot": D("0.01"), "contract_size": D("1"), "account_currency": "USD", "quote_currency": "USD"}
XAU_DETAILS = {"name": "XAUUSD", "lotSize": 100, "lotStep": 0.01, "minLot": 0.01, "maxLot": 50, "quotingCurrency": "USD",
               "baseCurrency": "XAU", "tickSize": [{"leftRangeLimit": 0, "tickSize": 0.01}],
               "tickCost": [{"leftRangeLimit": 0, "tickCost": 1}]}
NAS_DETAILS = {"name": "NAS100", "lotSize": 1, "lotStep": 0.1, "minLot": 0.1, "maxLot": 100, "quotingCurrency": "USD",
               "tickSize": [{"leftRangeLimit": 0, "tickSize": 0.01}], "tickCost": [{"leftRangeLimit": 0, "tickCost": 0.01}]}


def _fx():
    _rs()
    from app.services.live import funded_broker_exposure as fx

    return fx


def _fes():
    _rs()
    from app.services.live import funded_execution_service as fes

    return fes


def tag(key):
    return _fx().tradelocker_strategy_tag(key)


def pos(pid="P1", *, side="buy", qty="1", avg="1.1000", upl="0", stop="1.0950", strategy=None, sl_id=None, inst=77,
        symbol="EURUSD"):
    return {"id": pid, "broker_position_id": pid, "tradableInstrumentId": inst, "routeId": 1, "side": side, "qty": qty,
            "avgPrice": avg, "stopLossId": sl_id, "takeProfitId": None, "openDate": "1767952099156",
            "unrealizedPl": upl, "strategyId": strategy, "symbol": symbol,
            "protection": {"status": "VERIFIED" if stop else "UNVERIFIED", "stop_loss": stop, "target": None}}


def order(oid, *, type_="market", side="buy", qty="1", status="New", filled="0", avg=None, price="0", stop_price=None,
          position_id=None, stop_loss=None, sl_type=None, strategy=None, is_open="true", inst=77):
    return {"id": oid, "tradableInstrumentId": inst, "routeId": 1, "qty": qty, "side": side, "type": type_,
            "status": status, "filledQty": filled, "avgPrice": avg, "price": price, "stopPrice": stop_price,
            "validity": "IOC" if type_ == "market" else "GTC", "isOpen": is_open, "positionId": position_id,
            "stopLoss": stop_loss, "stopLossType": sl_type, "takeProfit": None, "takeProfitType": None,
            "strategyId": strategy}


class FakeTL:
    """Read-only adapter double: /state, ordersHistory (by id or strategyId), instruments, details."""

    def __init__(self, equity="100000", history=(), fail_state=False, fail_history=False, details=None):
        self.equity, self.history, self.fail_state, self.fail_history = equity, list(history), fail_state, fail_history
        self.details = details or {}
        self.history_calls = []

    async def get_account_info(self):
        if self.fail_state:
            raise TimeoutError("state read timed out")
        return {"connected": True, "balance": "100000", "equity": None, "account_equity": self.equity,
                "currency": "USD", "snapshot_at": now().isoformat()}

    async def get_order_history(self, ids, *, strategy_ids=()):
        self.history_calls.append((list(ids), list(strategy_ids)))
        if self.fail_history:
            raise RuntimeError("429")
        return [o for o in self.history if o["id"] in set(ids) or o.get("strategyId") in set(strategy_ids)]

    async def _instruments(self):
        return [{"tradableInstrumentId": 77, "name": "EURUSD"}]

    async def get_instrument_details(self, symbol):
        return self.details[symbol]


async def tl_sync(Session, w, *, positions=(), orders=(), history=(), adapter=None, orders_ok=True, at=None):
    fx = _fx()
    deployment = SimpleNamespace(account_policy_type="FUNDED", broker_account_id=w.a)
    async with Session() as db:
        out = await fx.sync_funded_exposure_safely(
            db, deployment=deployment, provider_code="TRADELOCKER", positions=list(positions), orders=list(orders),
            orders_ok=orders_ok, observed_at=at or now(), adapter=adapter or FakeTL(), history_rows=list(history))
        await db.commit()
        return out


async def reservation(Session, rid):
    from app.db.models import FundedRiskReservation
    async with Session() as db:
        return await db.get(FundedRiskReservation, rid)


# --------------------------------------------------------------------------- classification (static)


def test_order_classification_matrix():
    fx = _fx()
    positions = [pos("P1", side="buy", sl_id="SL1"), pos("P2", side="sell", avg="1.1100", stop="1.1150")]
    orders = [
        order("SL1", type_="stop", side="sell", stop_price="1.0950", position_id="P1"),       # referenced SL
        order("TP2", type_="limit", side="buy", price="1.1000", position_id="P2"),            # unreferenced TP of short
        order("CLS", type_="market", side="sell", position_id="P1"),                          # closing market order
        order("RED", type_="limit", side="buy", price="1.1050", position_id="P2", qty="0.5"), # reduce-only on short
        order("MKT", type_="market", stop_loss="1.0950", sl_type="absolute"),                 # in-flight market entry
        order("LIM", type_="limit", price="1.0900", stop_loss="1.0880", sl_type="absolute"),
        order("STP", type_="stop", side="sell", stop_price="1.0800", stop_loss="1.0850", sl_type="absolute"),
        order("PFL", type_="limit", qty="2", filled="0.5", status="PartiallyFilled", price="1.0900",
              stop_loss="1.0880", sl_type="absolute"),                                         # non-final, unlisted word
        order("ADD", type_="limit", side="buy", price="1.0900", position_id="P1", stop_loss="1.0880", sl_type="absolute"),
        order("TRL", type_="limit", price="1.0900", stop_loss="15", sl_type="trailingOffset"),
        order("F1", status="Filled", filled="1"), order("F2", status="Refused"), order("F3", status="Cancelled"),
    ]
    snap = fx.normalize_tradelocker(positions, orders, orders_ok=True)
    assert snap["complete"], snap["reason"]
    got = {o["broker_order_id"]: o for o in snap["orders"]}
    assert set(got) == {"MKT", "LIM", "STP", "PFL", "ADD", "TRL"}   # protection / close / reduce / final excluded
    assert got["MKT"]["entry_price"] is None                       # market: valued from its reservation (covered)
    assert (got["LIM"]["entry_price"], got["LIM"]["stop_loss"]) == (D("1.0900"), D("1.0880"))
    assert (got["STP"]["entry_price"], got["STP"]["stop_loss"], got["STP"]["side"]) == (D("1.0800"), D("1.0850"), "sell")
    assert got["PFL"]["qty"] == D("1.5")                           # remaining quantity only
    assert got["ADD"]["qty"] == D("1")                             # same-side add-on to P1 counts as new risk
    assert got["TRL"]["stop_loss"] is None                         # trailing/offset stop never guessed -> UNKNOWN
    missing = fx.normalize_tradelocker(positions, [order("X", status="")], orders_ok=True)
    assert not missing["complete"] and "no status" in missing["reason"]
    assert not fx.normalize_tradelocker(positions, [], orders_ok=False)["complete"]   # API error != empty book


# --------------------------------------------------------------------------- final-status resolution (static)


def test_history_finality_and_refused_resolution():
    fx = _fx()
    r = SimpleNamespace(id=uuid.uuid4(), idempotency_key="AX-k1", broker_order_id="O1", filled_qty=D("0"),
                        requested_qty=D("1"))
    at = now()
    ev = lambda **kw: fx.tradelocker_reservation_events([r], event_at=at, **kw)  # noqa: E731
    # Refused in /ordersHistory (final by API definition), nothing filled => rejection releases it.
    out = ev(active_orders=[], history_rows=[order("O1", status="Refused")], positions=[])
    assert [e["event_type"] for e in out] == ["ORDER_REJECTED"] and out[0]["broker_status"] == "refused"
    # Same word in the NON-final /orders table: no terminal event.
    assert ev(active_orders=[order("O1", status="Refused")], history_rows=[], positions=[]) == []
    # Cancelled / Expired => ORDER_CANCELLED; partial fill then final => fill first, then remainder closed.
    out = ev(active_orders=[], history_rows=[order("O1", status="Cancelled", filled="0.4", avg="1.1002",
                                                   position_id="PX")], positions=[])
    assert [e["event_type"] for e in out] == ["ORDER_FILLED", "ORDER_CANCELLED"]
    assert (out[0]["cumulative_filled_qty"], out[0]["fill_price"], out[0]["broker_position_id"]) == (D("0.4"), D("1.1002"), "PX")
    out = ev(active_orders=[], history_rows=[order("O1", status="Filled", filled="1", avg="1.1001", position_id="PX")],
             positions=[])
    assert [e["event_type"] for e in out] == ["ORDER_FILLED"]       # fully filled: nothing to release
    # Lost order id (timeout): matched by the strategyId tag only, acknowledged first.
    lost = SimpleNamespace(**{**r.__dict__, "broker_order_id": None})
    out = fx.tradelocker_reservation_events([lost], event_at=at, active_orders=[order("O7", strategy=tag("AX-k1"))],
                                            history_rows=[], positions=[])
    assert [(e["event_type"], e.get("broker_order_id")) for e in out] == [("ORDER_ACKNOWLEDGED", "O7")]
    # Two rows sharing a tag: ambiguous, no guess.
    assert fx.tradelocker_reservation_events([lost], event_at=at, active_orders=[
        order("O7", strategy=tag("AX-k1")), order("O8", strategy=tag("AX-k1"))], history_rows=[], positions=[]) == []
    # Position carrying the tag proves the fill even before any order row is seen.
    out = fx.tradelocker_reservation_events([lost], event_at=at, active_orders=[], history_rows=[],
                                            positions=[pos("P9", strategy=tag("AX-k1"))])
    assert [e["event_type"] for e in out] == ["ORDER_FILLED"] and out[0]["broker_position_id"] == "P9"


# --------------------------------------------------------------------------- XAUUSD / NAS100 contracts (static)


def test_xauusd_and_nas100_contract_checks_and_risk():
    fes = _fes()
    m = __import__("app.services.live.funded_exposure_math", fromlist=["x"])
    ok = fes.check_tradelocker_contract
    assert ok(XAU_DETAILS, XAUUSD, account_currency="USD", qty="0.50") is None
    assert ok(NAS_DETAILS, NAS100, account_currency="USD", qty="2.0") is None
    # Independent arithmetic: XAUUSD 0.5 lot, 2000 -> 1990 = 10.00 = 1000 ticks x $1 x 0.5 = $500.
    assert m.entry_risk(XAUUSD, side="BUY", qty="0.5", quantity_unit="LOTS", entry="2000", stop="1990",
                        account_currency="USD").amount == D("500")
    # NAS100 short 2 lots, 18000 -> 18050 = 50 points x $1/point/lot x 2 = $100.
    assert m.entry_risk(NAS100, side="SELL", qty="2", quantity_unit="LOTS", entry="18000", stop="18050",
                        account_currency="USD").amount == D("100")
    bad = [
        ({**XAU_DETAILS, "lotSize": 10}, XAUUSD, "0.5", "contract size"),                       # account differs
        (XAU_DETAILS, {**XAUUSD, "tick_value_per_lot": D("10")}, "0.5", "tick value"),
        (XAU_DETAILS, {**XAUUSD, "contract_size": None, "tick_value_per_lot": D("0.1")}, "0.5", "tick value"),
        ({**XAU_DETAILS, "tickSize": [{"leftRangeLimit": 0, "tickSize": 0.01}, {"leftRangeLimit": 5000, "tickSize": 0.1}]},
         XAUUSD, "0.5", "ambiguous"),
        ({**NAS_DETAILS, "quotingCurrency": "EUR"}, NAS100, "1", "quote currency"),
        (NAS_DETAILS, {**NAS100, "quote_currency": "EUR", "account_currency": "EUR"}, "1", "quote currency"),
        (NAS_DETAILS, NAS100, "0.15", "lotStep"),
        (NAS_DETAILS, NAS100, "0.05", "outside"),
        (NAS_DETAILS, {**NAS100, "quantity_mode": "UNITS"}, "1", "LOTS"),
        (None, NAS100, "1", "unavailable"),
    ]
    for details, spec, qty, word in bad:
        reason = ok(details, spec, account_currency="USD", qty=qty)
        assert reason and word in reason, (word, reason)
    assert "cross-currency" in ok(NAS_DETAILS, {**NAS100, "account_currency": "EUR"}, account_currency="EUR", qty="1")


# --------------------------------------------------------------------------- floating P&L (PostgreSQL)


@requires_pg
@pytest.mark.asyncio
async def test_positions_floating_pnl_long_short_stops_and_partial_close(pg, logs):
    w = await _world(pg)
    cases = [
        # (position, expected remaining downside)  EURUSD: 1 lot = $10 per 0.0001
        (pos("L-", side="buy", qty="1", avg="1.1000", upl="-200", stop="1.0950"), D("300")),    # 500 - 200
        (pos("L+", side="buy", qty="1", avg="1.1000", upl="300", stop="1.0950"), D("800")),     # 500 + 300 at risk
        (pos("S-", side="sell", qty="2", avg="1.1000", upl="-100", stop="1.1030"), D("500")),   # 600 - 100
        (pos("BE", side="buy", qty="1", avg="1.1000", upl="250", stop="1.1000"), D("250")),     # stop at entry
        (pos("LK", side="buy", qty="1", avg="1.1000", upl="400", stop="1.1020"), D("200")),     # locked +200
        (pos("XX", side="sell", qty="1", avg="1.1000", upl="-600", stop="1.1050"), D("0")),     # through the stop
    ]
    await tl_sync(pg, w, positions=[c[0] for c in cases])
    from sqlalchemy import select

    from app.db.models import FundedAccountExposure
    async with pg() as db:
        rows = {r.broker_ref: r for r in (await db.execute(select(FundedAccountExposure))).scalars()}
    for p, expected in cases:
        assert rows[p["id"]].counted_risk == expected, (p["id"], rows[p["id"]].counted_risk)
    assert (await _summary(pg, w.a))["open_exposure_risk"] == sum(c[1] for c in cases)
    # Stop removed at the broker => UNKNOWN => new risk blocked; partial close halves qty and P&L.
    await tl_sync(pg, w, positions=[pos("L-", qty="1", upl="-200", stop=None), pos("S-", side="sell", qty="1",
                                                                                  avg="1.1000", upl="-50", stop="1.1030")])
    s = await _summary(pg, w.a)
    assert s["unknown_exposure_count"] == 1 and any("unknown downside" in r for r in s["blocking_reasons"])
    assert s["open_exposure_risk"] == D("250")                      # S- after partial close: 300 - 50


# --------------------------------------------------------------------------- full lifecycle (PostgreSQL)


@requires_pg
@pytest.mark.asyncio
async def test_full_lifecycle_ack_fill_modify_partial_close_close(pg, logs):
    w = await _world(pg)
    key = "AX-life"
    sent = await _engine_entry(pg, w, lots="2", key=key, broker=FakeBroker(pg))      # PLACED with broker id
    assert sent.outcome == "SUBMITTED"
    oid = f"B-{key[-6:]}"
    # Broker sync 1: market order still working (in /orders), covered by the reservation, no double count.
    await tl_sync(pg, w, orders=[order(oid, qty="2", strategy=tag(key), stop_loss="1.0950", sl_type="absolute")])
    s = await _summary(pg, w.a)
    assert (s["reserved_risk"], s["open_exposure_risk"], s["blocking_reasons"]) == (D("1000"), 0, [])
    # Sync 2: filled -> position appears carrying the tag (fill row not consumed yet).
    await tl_sync(pg, w, positions=[pos("PL", qty="2", upl="-40", strategy=tag(key))])
    r = await reservation(pg, sent.rid)
    assert (r.status, r.filled_qty, r.broker_position_id) == ("FILLED", D("2"), "PL")
    s = await _summary(pg, w.a)
    assert (s["reserved_risk"], s["open_exposure_risk"]) == (0, D("960"))             # 1000 - 40, once
    # Final history row arrives later (same fill): idempotent.
    await tl_sync(pg, w, positions=[pos("PL", qty="2", upl="-40", strategy=tag(key))],
                  history=[order(oid, qty="2", status="Filled", filled="2", avg="1.1000", position_id="PL", strategy=tag(key))])
    assert (await _summary(pg, w.a))["open_exposure_risk"] == D("960")
    # Stop moved to break-even, then partial close to 1 lot, then closed.
    await tl_sync(pg, w, positions=[pos("PL", qty="2", upl="100", stop="1.1000", strategy=tag(key))])
    assert (await _summary(pg, w.a))["open_exposure_risk"] == D("100")
    await tl_sync(pg, w, positions=[pos("PL", qty="1", upl="50", stop="1.1000", strategy=tag(key))])
    assert (await _summary(pg, w.a))["open_exposure_risk"] == D("50")
    await tl_sync(pg, w, positions=[])
    s = await _summary(pg, w.a)
    assert (s["open_exposure_risk"], s["available_risk"]) == (0, D("5000"))
    assert (await reservation(pg, sent.rid)).status == "CLOSED"


@requires_pg
@pytest.mark.asyncio
async def test_refused_cancelled_and_partial_then_cancelled(pg, logs):
    w = await _world(pg)
    a = await _engine_entry(pg, w, lots="2", key="AX-ref", broker=FakeBroker(pg))
    b = await _engine_entry(pg, w, lots="2", key="AX-can", broker=FakeBroker(pg))
    c = await _engine_entry(pg, w, lots="2", key="AX-par", broker=FakeBroker(pg))
    assert (await _summary(pg, w.a))["reserved_risk"] == D("3000")
    history = [order("B-AX-ref", qty="2", status="Refused", strategy=tag("AX-ref")),
               order("B-AX-can", qty="2", status="Cancelled", strategy=tag("AX-can")),
               order("B-AX-par", qty="2", status="Cancelled", filled="0.5", avg="1.1000", position_id="PP",
                     strategy=tag("AX-par"))]
    await tl_sync(pg, w, positions=[pos("PP", qty="0.5", upl="0", strategy=tag("AX-par"))], history=history)
    ra, rb, rc = [await reservation(pg, x.rid) for x in (a, b, c)]
    assert (ra.status, rb.status) == ("RELEASED", "RELEASED")
    assert (rc.status, rc.filled_qty) == ("FILLED", D("0.5"))                 # remainder released
    s = await _summary(pg, w.a)
    assert (s["reserved_risk"], s["open_exposure_risk"], s["available_risk"]) == (0, D("250"), D("4750"))
    # A "Refused" order still in /orders (non-final) never releases anything.
    d = await _engine_entry(pg, w, lots="1", key="AX-nf", broker=FakeBroker(pg))
    await tl_sync(pg, w, positions=[pos("PP", qty="0.5", upl="0", strategy=tag("AX-par"))],
                  orders=[order("B-AX-nf", status="Refused", strategy=tag("AX-nf"))])
    assert (await reservation(pg, d.rid)).status == "SUBMITTED"


@requires_pg
@pytest.mark.asyncio
async def test_unknown_reservation_recovery_and_never_released_by_absence(pg, logs):
    w = await _world(pg)
    lost = await _engine_entry(pg, w, lots="2", key="AX-lost", broker=FakeBroker(pg, outcome="PENDING"))
    gone = await _engine_entry(pg, w, lots="2", key="AX-gone", broker=FakeBroker(pg, outcome="RAISE"))
    never = await _engine_entry(pg, w, lots="2", key="AX-none", broker=FakeBroker(pg, outcome="PENDING"))
    assert {lost.outcome, gone.outcome, never.outcome} == {"UNKNOWN"}
    # Broker history API down: nothing changes.
    adapter = FakeTL(fail_history=True)
    await tl_sync(pg, w, adapter=adapter)
    assert adapter.history_calls and (await _summary(pg, w.a))["reserved_risk"] == D("3000")
    # Recovery by strategyId: "lost" is working at the broker (delayed ack); "gone" was refused.
    adapter = FakeTL(history=[order("H-gone", qty="2", status="Refused", strategy=tag("AX-gone"))])
    await tl_sync(pg, w, orders=[order("O-lost", qty="2", strategy=tag("AX-lost"), stop_loss="1.0950", sl_type="absolute")],
                  adapter=adapter)
    rl, rg, rn = [await reservation(pg, x.rid) for x in (lost, gone, never)]
    assert (rl.status, rl.broker_order_id) == ("SUBMITTED", "O-lost")
    assert (rg.status, rg.broker_order_id) == ("RELEASED", "H-gone")
    assert rn.status == "UNKNOWN"                     # absent everywhere: held, never released by time/absence
    # Restart: a new process sees the same durable state; the order later fills.
    await tl_sync(pg, w, positions=[pos("PLOST", qty="2", upl="0", strategy=tag("AX-lost"))])
    rl = await reservation(pg, lost.rid)
    assert (rl.status, rl.broker_position_id) == ("FILLED", "PLOST")
    s = await _summary(pg, w.a)
    assert (s["reserved_risk"], s["open_exposure_risk"]) == (D("1000"), D("1000"))   # "never" still held


# --------------------------------------------------------------------------- concurrency (PostgreSQL)


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_background_sync_and_signals(pg, logs):
    w = await _world(pg)
    t0 = now()
    # Background sync took its broker snapshot at t0 (empty book) but is slow to commit.
    newer = await tl_sync(pg, w, positions=[pos("EXT", qty="1", upl="0")], at=t0 + timedelta(seconds=1))
    assert newer["opened"] == 1
    stale = await tl_sync(pg, w, positions=[], at=t0)                     # older snapshot processed later
    assert stale["outcome"] == "STALE"
    assert (await _summary(pg, w.a))["open_exposure_risk"] == D("500")   # exposure did not disappear
    # Signals and background syncs interleaving on one account (two deployments): never overspend.
    book = [pos("EXT", qty="1", upl="0")]
    jobs = [_engine_entry(pg, w, "a1" if i % 2 else "a2", lots="2", broker=FakeBroker(pg)) for i in range(6)]
    jobs += [tl_sync(pg, w, positions=book) for _ in range(4)]
    results = await asyncio.gather(*jobs)
    sent = [r for r in results[:6] if r.result == "SENT"]
    assert len(sent) == 4                                               # 500 + 4 x 1000 <= 5000
    s = await _summary(pg, w.a)
    assert s["reserved_risk"] + s["open_exposure_risk"] == D("4500") and s["available_risk"] == D("500")


@requires_pg
@pytest.mark.asyncio
async def test_equity_is_reverified_after_exposure_read(pg, logs):
    w = await _world(pg)
    await tl_sync(pg, w, positions=[pos("P1", upl="-1000")], adapter=FakeTL(equity="99000"))
    s = await _summary(pg, w.a)
    # Capacity now from the LATER equity read (99,000 -> 4,000 to the daily floor), exposure 500 - 1000 => 0.
    assert s["available_risk"] == D("4000") and s["blocking_reasons"] == []
    await tl_sync(pg, w, positions=[pos("P1", upl="-1000")], adapter=FakeTL(fail_state=True))
    s = await _summary(pg, w.a)
    assert any("Equity not re-verified" in r for r in s["blocking_reasons"])
    res = await _engine_entry(pg, w, broker=FakeBroker(pg))
    assert res.result == "BLOCKED"


@requires_pg
@pytest.mark.asyncio
async def test_contract_spec_check_blocks_entry_on_mismatch(pg, logs, monkeypatch):
    from app.services.brokers import factory
    w = await _world(pg)
    details = {"EURUSD": {"name": "EURUSD", "lotSize": 100000, "lotStep": 0.01, "minLot": 0.01, "maxLot": 50,
                          "quotingCurrency": "USD", "tickSize": [{"leftRangeLimit": 0, "tickSize": 0.0001}]}}
    adapter = FakeTL(details=details)
    monkeypatch.setattr(factory, "get_broker_code", lambda broker: "TRADELOCKER")
    monkeypatch.setattr(factory, "get_broker_adapter", lambda broker, db=None: adapter)
    assert (await _engine_entry(pg, w, lots="1", broker=FakeBroker(pg))).result == "SENT"   # 0.0001 x 100000 = $10
    details["EURUSD"] = {**details["EURUSD"], "lotSize": 10000}                             # account mini-lots
    res = await _engine_entry(pg, w, lots="1", broker=(broker := FakeBroker(pg)))
    # master has no contract_size: caught by the independent tickSize x lotSize = $1 != $10 check
    assert res.result == "REFUSED" and "tick value" in res.reason and broker.calls == []
    details["EURUSD"] = {**details["EURUSD"], "lotSize": 100000}
    res = await _engine_entry(pg, w, lots="1.005", broker=FakeBroker(pg))
    assert res.result == "REFUSED" and "lotStep" in res.reason
