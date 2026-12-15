"""Commission/swap booked on an open position must not block a funded account (GFT, 2026-12-14/15)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.services.live import funded_open_charges as charges
from app.services.live.funded_daily_rule import HIGHER_OF_BALANCE_EQUITY, closest_around_reset, reset_near
from app.services.live.funded_in_progress_state import StageRules, compute_in_progress_state, rule_window
from tests.test_funded_trading_days import PHASE, env, needs_pg, status_view

UTC = timezone.utc
ms = lambda t: int(t.timestamp() * 1000)  # noqa: E731


def position(opened, lots="0.03", pid="pos"):
    return {"id": pid, "openDate": str(ms(opened)), "qty": lots}


def close(trade_id, opened, closed, profit, commission="0", swap="0"):
    return {"closeTradeId": trade_id, "positionId": f"p{trade_id}", "openMilliseconds": ms(opened), "closeMilliseconds": ms(closed),
            "profit": profit, "commission": commission, "swap": swap, "netProfit": str(D(profit) + D(commission) + D(swap))}


# --------------------------------------------------------------------------- pure rules


def test_only_a_charge_sized_amount_on_an_open_position_is_accepted():
    now = datetime(2026, 12, 14, 21, 1, tzinfo=UTC)
    rows = [position(now - timedelta(minutes=1))]
    assert charges.explained(D("-0.21"), rows, now) and charges.explained(D("0.66"), rows, now)
    assert not charges.explained(D("-0.21"), [], now)                      # flat: every cent must be a closed trade
    assert not charges.explained(D("-50"), rows, now)                      # a withdrawal is not a commission
    assert not charges.explained(D("1000"), rows, now)
    assert not charges.explained(D("-0.21"), [{"id": "x"}, "bad", position(now, "junk")], now)


def test_base_stays_fixed_while_charges_are_outstanding():
    at = datetime(2026, 12, 14, 21, tzinfo=UTC)
    state = SimpleNamespace(qualification_json={})
    base = charges.base_of(state, balance=D("4884.14"), at=at)
    charges.store(state.qualification_json, charges.ledger(base, D("-0.21")))
    later = charges.base_of(state, balance=D("4883.93"), at=at + timedelta(hours=2))
    assert (later.balance, later.since_ms, later.has_open_charges) == (D("4884.14"), ms(at), True)
    charges.store(state.qualification_json, charges.ledger(later, D("0")))
    assert state.qualification_json == {}


def test_reset_readings_keep_the_closest_on_each_side():
    reset = datetime(2026, 12, 14, 22, tzinfo=UTC)
    clock = ("America/New_York", "17:00")
    for offset in (-299, 0, 299):
        assert reset_near(reset + timedelta(seconds=offset), *clock, max_gap_seconds=300) == reset
    for offset in (-301, 301):
        assert reset_near(reset + timedelta(seconds=offset), *clock, max_gap_seconds=300) is None
    seen = [[(reset + timedelta(seconds=s)).isoformat(), str(s)] for s in (-60, 90, -5, 133)]
    assert [value for _, value in closest_around_reset(reset, seen)] == ["-5", "90"]


def test_a_new_account_with_an_open_position_can_initialize():
    now = datetime(2026, 12, 15, 1, tzinfo=UTC)
    _, start = rule_window(now, "America/New_York", "17:00")
    rules = StageRules(initial=D("5000"), currency="USD", timezone="America/New_York", reset="17:00", daily_mode=HIGHER_OF_BALANCE_EQUITY,
                       max_mode="STATIC_INITIAL_BALANCE", qualifying_mode="ANY_TRADE_DAY", min_profit_pct=None, phase_number=1, instant=False)
    old = close("1", start - timedelta(hours=3), start - timedelta(hours=2), "10.07", "-0.07")
    kwargs = dict(closed_rows=[old], history_complete=True, equity="5012", currency="USD", rules=rules, now=now, synced_at=now)
    out = compute_in_progress_state(open_rows=[position(start + timedelta(hours=1), "0.01")], balance="5009.93", **kwargs)
    assert out["status"] == "VERIFIED" and out["values"]["today_start_balance"] == "5010.00"
    assert out["values"][charges.LEDGER_KEY] == {"base_balance": "5010.00", "since_ms": old["closeMilliseconds"], "amount": "-0.07"}
    assert compute_in_progress_state(open_rows=[], balance="5009.93", **kwargs)["status"] == "INCOMPLETE"


# --------------------------------------------------------------------------- the incident on PostgreSQL


async def snapshot(e, balance, equity=None):
    e.broker.balance, e.broker.equity = balance, equity or balance
    async with e.sessions() as db:
        out = await e.service.record_broker_snapshot_safely(db, broker_account_id=e.ids.account,
                                                            info=await e.broker.get_account_info(), source="ACCOUNT_SNAPSHOT")
        await db.commit()
        return out


def gft(now, *, reset_ago, seen_ago=timedelta(seconds=20), **extra):
    """A GFT account on a clock whose daily reset was `reset_ago` ago (negative: still to come)."""
    phase = {**PHASE, "daily_drawdown_mode": HIGHER_OF_BALANCE_EQUITY}
    clock = ((now - reset_ago).strftime("%H:%M"))
    profile = {"profile": {"provider_name": "GFT", "account_size": "5000", "rules_json": {}}, "phases": [phase]}
    return dict(rule_timezone="UTC", daily_reset_time=clock, phase_rules_snapshot=phase, profile_snapshot=profile,
                last_verified_balance=D("4884.14"), last_verified_equity=D("4884.14"), broker_snapshot_at=now - seen_ago,
                daily_baseline_balance=D("4842.14"), daily_baseline_equity=D("4842.14"),
                daily_rule_date=rule_window(now, "UTC", clock)[0], **extra)


@needs_pg
@pytest.mark.asyncio
async def test_commission_swap_and_close_of_one_trade_never_block_the_account(monkeypatch):
    now = datetime.now(UTC)
    async with env(monkeypatch, account=gft(now, reset_ago=timedelta(hours=6))) as e:
        opened = now - timedelta(seconds=10)
        e.broker.open = [position(opened)]
        for balance, equity, outstanding in (("4883.93", "4885.34", "-0.21"), ("4884.80", "4874.81", "0.66")):
            out = await snapshot(e, balance, equity)
            assert out.outcome == "UPDATED", out.reason
            s = await e.account()
            assert s.last_verified_balance == D(balance) and "broker_sync_pending" not in s.qualification_json
            assert D(s.qualification_json[charges.LEDGER_KEY]["amount"]) == D(outstanding)
        # The stop is hit: the balance moves by the gross profit only, the report shows everything.
        e.broker.open, e.broker.rows = [], [close("9", opened, datetime.now(UTC), "-21.21", "-0.21", "0.87")]
        out = await snapshot(e, "4863.59")
        assert out.outcome == "UPDATED", out.reason
        assert charges.LEDGER_KEY not in (await e.account()).qualification_json


@needs_pg
@pytest.mark.asyncio
async def test_break_even_close_that_leaves_the_balance_unchanged_is_still_accounted(monkeypatch):
    now = datetime.now(UTC)
    async with env(monkeypatch, account=gft(now, reset_ago=timedelta(hours=6))) as e:
        opened = now - timedelta(seconds=10)
        e.broker.open = [position(opened)]
        assert (await snapshot(e, "4883.93")).outcome == "UPDATED"
        e.broker.open, e.broker.rows = [], [close("1", opened, datetime.now(UTC), "0", "-0.21")]
        assert (await snapshot(e, "4883.93")).outcome == "UPDATED"                # same balance: nothing to reconcile
        e.broker.rows.append(close("2", datetime.now(UTC) - timedelta(milliseconds=2), datetime.now(UTC), "10", "-0.07"))
        out = await snapshot(e, "4893.86")
        assert out.outcome == "UPDATED", out.reason


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("balance, is_open", [("4883.93", False), ("5884.14", True), ("4784.14", True)])
async def test_real_unexplained_money_movement_still_blocks(monkeypatch, balance, is_open):
    now = datetime.now(UTC)
    async with env(monkeypatch, account=gft(now, reset_ago=timedelta(hours=6))) as e:
        e.broker.open = [position(now)] if is_open else []
        assert (await snapshot(e, balance)).outcome == "SYNC_PENDING"
        s = await e.account()
        assert s.last_verified_balance == D("4884.14") and "deposit" in s.qualification_json["broker_sync_pending"]
        assert (await e.guard("ENTRY")).allowed_new_entry is False


@needs_pg
@pytest.mark.asyncio
async def test_position_open_across_the_reset_starts_the_new_day(monkeypatch):
    now = datetime.now(UTC)
    account = gft(now, reset_ago=timedelta(minutes=2), seen_ago=timedelta(minutes=6))
    account["daily_rule_date"] -= timedelta(days=1)
    account["last_verified_balance"], account["last_verified_equity"] = D("4883.93"), D("4870.61")
    since = ms(now - timedelta(hours=1))
    account["qualification_json"] = {charges.LEDGER_KEY: {"base_balance": "4884.14", "since_ms": since, "amount": "-0.21"}}
    async with env(monkeypatch, account=account) as e:
        e.broker.open = [position(now - timedelta(minutes=50))]
        e.broker.balance, e.broker.equity = "4884.80", "4874.81"
        assert await e.worker.reconcile_daily_before_sync(e.ids.account) == "DAILY_RECONCILED"
        s = await e.account()
        assert (s.daily_baseline_balance, s.daily_baseline_equity) == (D("4884.80"), D("4874.81"))
        assert s.qualification_json[charges.LEDGER_KEY]["amount"] == "0.66"
        assert (await e.guard("ENTRY")).allowed_new_entry is True


@needs_pg
@pytest.mark.asyncio
async def test_position_opened_after_the_reset_is_not_part_of_the_start_balance(monkeypatch):
    now = datetime.now(UTC)
    account = gft(now, reset_ago=timedelta(hours=2))
    account["daily_rule_date"] -= timedelta(days=1)
    async with env(monkeypatch, account=account) as e:
        e.broker.open = [position(now - timedelta(seconds=5))]
        e.broker.balance, e.broker.equity = "4883.93", "4880.00"
        assert await e.worker.reconcile_daily_before_sync(e.ids.account) == "DAILY_RECONCILED"
        s = await e.account()
        assert (s.daily_baseline_balance, s.daily_baseline_equity) == (D("4884.14"), D("4884.14"))


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [True, False])
async def test_equity_read_at_the_reset_is_kept_when_the_day_is_reconciled_hours_later(monkeypatch, observed):
    """The stuck accounts: last verified 1h before the reset, the position crossed it and closed since."""
    now = datetime.now(UTC)
    account = gft(now, reset_ago=timedelta(hours=10), seen_ago=timedelta(hours=11))
    account["daily_rule_date"] -= timedelta(days=1)
    reset = rule_window(now, "UTC", account["daily_reset_time"])[1]
    if observed:
        account["qualification_json"] = {"reset_equity": {"reset_at": reset.isoformat(), "seen": [
            [(reset - timedelta(seconds=5)).isoformat(), "4870.61"], [(reset + timedelta(seconds=133)).isoformat(), "4874.81"]]}}
    async with env(monkeypatch, account=account) as e:
        e.broker.rows = [close("9", reset - timedelta(minutes=59), reset + timedelta(hours=2), "-21.21", "-0.21", "0.87")]
        e.broker.balance = e.broker.equity = "4863.59"
        outcome = await e.worker.reconcile_daily_before_sync(e.ids.account)
        s = await e.account()
        if not observed:
            assert outcome == "BLOCKED" and s.daily_baseline_equity == D("4842.14")       # never invented
            return
        assert outcome == "DAILY_RECONCILED"
        assert (s.daily_baseline_balance, s.daily_baseline_equity) == (D("4883.93"), D("4870.61"))
        assert e.service.daily_floor_of(s) == D("4883.93") * D("0.96") and "reset_equity" not in s.qualification_json
        assert (await e.guard("ENTRY")).allowed_new_entry is True


@needs_pg
@pytest.mark.asyncio
async def test_refused_readings_around_the_reset_are_stored(monkeypatch):
    now = datetime.now(UTC)
    account = gft(now, reset_ago=timedelta(minutes=2))
    account["daily_rule_date"] -= timedelta(days=1)
    async with env(monkeypatch, account=account) as e:
        for equity in ("4874.81", "4875.00"):
            assert (await snapshot(e, "4884.14", equity)).outcome == "SYNC_PENDING"        # the new day is not reconciled yet
        stored = (await e.account()).qualification_json["reset_equity"]
        assert [equity for _, equity in stored["seen"]] == ["4874.81"]                     # the closest one after it


@needs_pg
@pytest.mark.asyncio
async def test_counted_trading_days_stay_visible_when_history_cannot_be_read(monkeypatch):
    async with env(monkeypatch) as e:
        e.broker.rows = [close("1", e.now - timedelta(days=2, minutes=5), e.now - timedelta(days=2), "30")]
        assert await e.days.refresh_one() == "VERIFIED"
        e.broker.error = RuntimeError("HTTP 503")
        assert (await snapshot(e, "4600.00")).outcome == "SYNC_PENDING"
        view = await status_view(e)
        assert (view["status"], view["trading_days"], view["required_days"]) == ("VERIFIED", 1, 3)
        calls = len(e.broker.history_calls)
        assert await e.days.refresh_one(now=datetime.now(UTC) + timedelta(hours=1)) == "IDLE" and len(e.broker.history_calls) == calls
