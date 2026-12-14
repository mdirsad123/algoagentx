"""Goat Funded Trader daily drawdown: higher of balance/equity at 5:00 PM New York, fixed for the day."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select, update

from app.services.funded_backtest.rule_engine import calculate_daily_floor
from app.services.live import funded_daily_rule as rule
from app.services.live.funded_account_state_service import rule_date_for
from app.services.live.funded_in_progress_state import rule_window, stage_rules
from tests.test_funded_copy_followers import _drop_schema, w  # noqa: F401  (real schema, fake broker)
from tests.test_funded_reservations_phase1c import now, requires_pg

UTC = timezone.utc
GFT = {"profile": {"provider_name": "gft", "account_size": "5000", "rules_json": {"rule_timezone": "UTC", "daily_reset_time": "03:30"}},
       "phases": [{"phase_number": 1, "daily_drawdown_mode": "STATIC_INITIAL_BALANCE", "max_drawdown_mode": "STATIC_INITIAL_BALANCE"}]}
OTHER = {**GFT, "profile": {**GFT["profile"], "provider_name": "Other Firm"}}


def floor(balance, equity, pct):
    return rule.live_daily_floor(rule.HIGHER_OF_BALANCE_EQUITY, initial_balance=D("5000"), start_balance=D(balance),
                                 start_equity=D(equity), drawdown_pct=D(pct))


# --------------------------------------------------------------------------- formula and clock


@pytest.mark.parametrize("balance,equity,pct,expected", [
    ("5000", "5000", "0.04", "4800"), ("5000", "5000", "0.05", "4750"), ("5000", "5000", "0.03", "4850"),
    ("5000", "5100", "0.04", "4896"), ("5000", "4900", "0.04", "4800"), ("4842.14", "4842.14", "0.04", "4648.4544"),
])
def test_floor_is_the_profile_percentage_of_the_higher_value(balance, equity, pct, expected):
    assert floor(balance, equity, pct) == D(expected)


def test_missing_reset_equity_is_never_guessed():
    with pytest.raises(ValueError):
        rule.daily_reference(D("5000"), None)


def test_reset_is_five_pm_new_york_in_winter_and_summer():
    tz, reset = rule.daily_clock(GFT)
    assert (tz, reset) == ("America/New_York", "17:00")
    for before, at in ((datetime(2026, 12, 14, 21, 59, 59, tzinfo=UTC), datetime(2026, 12, 14, 22, tzinfo=UTC)),     # EST
                       (datetime(2026, 7, 14, 20, 59, 59, tzinfo=UTC), datetime(2026, 7, 14, 21, tzinfo=UTC))):      # EDT
        assert rule_date_for(before, tz, reset) == at.date() - timedelta(days=1)
        assert rule_window(at, tz, reset) == (at.date(), at)
    # The funded days around both clock changes: 23 and 25 hours long, each still starting at 5 PM.
    start = {d: rule_window(datetime(2026, *d, 23, tzinfo=UTC), tz, reset)[1] for d in ((3, 7), (3, 8), (10, 31), (11, 1))}
    assert start[(3, 8)] - start[(3, 7)] == timedelta(hours=23)
    assert start[(11, 1)] - start[(10, 31)] == timedelta(hours=25)


def test_other_providers_and_backtests_keep_their_configured_rule():
    assert rule.daily_clock(OTHER) == ("UTC", "03:30")
    assert rule.daily_mode(OTHER, "STATIC_INITIAL_BALANCE") == "STATIC_INITIAL_BALANCE"
    values = dict(initial_balance=D("5000"), start_balance=D("4900"), start_equity=D("4900"), drawdown_pct=D("0.04"))
    assert rule.live_daily_floor("STATIC_INITIAL_BALANCE", **values) == calculate_daily_floor("STATIC_INITIAL_BALANCE", **values) == D("4700")
    assert (stage_rules(GFT, 1).timezone, stage_rules(GFT, 1).daily_mode) == ("America/New_York", rule.HIGHER_OF_BALANCE_EQUITY)
    assert stage_rules(OTHER, 1).daily_mode == "STATIC_INITIAL_BALANCE"


def test_equity_at_reset_uses_the_closest_reading_or_none():
    at = datetime(2026, 12, 14, 22, tzinfo=UTC)
    seen = [(at - timedelta(seconds=40), "5010"), (at + timedelta(seconds=15), "5020")]
    assert rule.equity_at_reset(at, seen, max_gap_seconds=300) == D("5020")
    assert rule.equity_at_reset(at, [(at - timedelta(hours=1), "5010"), (None, "1")], max_gap_seconds=300) is None


# --------------------------------------------------------------------------- the real account state, guard and API


async def gft(w, *, pct="0.04", balance="5000", equity=None, reference=None, clock=None, day=None):
    """Turn the fixture's verified primary account into a 5k GFT account."""
    from app.db.models import FundedBrokerAccountState as State, StrategyDeployment
    equity, reference = equity or balance, reference or (balance, equity or balance)
    tz, reset = clock or ("America/New_York", "17:00")
    today, reset_at = rule_window(now(), tz, reset)
    async with w.Session() as db:
        dep = await db.get(StrategyDeployment, w.dep)
        snap = {**dep.funded_profile_snapshot}
        snap["profile"] = {**snap["profile"], "provider_name": "GFT", "account_size": "5000"}
        snap["phases"] = [{**p, "daily_drawdown_pct": pct, "daily_drawdown_mode": "STATIC_INITIAL_BALANCE"} for p in snap["phases"]]
        dep.funded_profile_snapshot = snap
        await db.execute(update(State.__table__).where(State.__table__.c.broker_account_id == w.ids["P"]).values(
            profile_snapshot=snap, phase_rules_snapshot=snap["phases"][0], initial_account_size=D("5000"), rule_timezone=tz,
            daily_reset_time=reset, daily_rule_date=day or today, daily_baseline_at=reset_at, daily_baseline_balance=D(reference[0]),
            daily_baseline_equity=D(reference[1]), high_water_balance=D("5000"), high_water_equity=D("5000"),
            max_drawdown_reference=D("5000"), max_loss_floor=D("4500"), last_verified_balance=D(balance), last_verified_equity=D(equity),
            qualification_json={"history_verified": True}))
        await db.commit()
    w.broker["P"].balance, w.broker["P"].equity = D(balance), D(equity)


async def sync(w):
    from app.services.live.broker_sync_service import sync_deployment_broker_state
    async with w.Session() as db:
        await sync_deployment_broker_state(db, w.dep)
        await db.commit()


async def state_of(w):
    async with w.Session() as db:
        return await w.svc._lock_state(db, w.ids["P"])


async def guard_api(w):
    from app.db.models import StrategyDeployment
    from app.services.live.funded_guard_service import evaluate_funded_guard, funded_status_payload
    async with w.Session() as db:
        dep = await db.get(StrategyDeployment, w.dep)
        decision = await evaluate_funded_guard(db, dep, purpose="SYNC", persist_decision=False)
        await db.commit()
        return decision, (await funded_status_payload(db, dep))["guard"]


@requires_pg
@pytest.mark.asyncio
async def test_reported_example_and_fixed_reference_through_guard_api_and_sizing(w):  # noqa: F811
    from app.services.live.funded_reservation_service import _capacity
    await gft(w, balance="4842.14", reference=("5000", "5000"))
    await sync(w)
    decision, api = await guard_api(w)
    assert [D(api[k]) for k in ("daily_reference", "daily_floor", "remaining_daily_capacity")] == [D("5000"), D("4800"), D("42.14")]
    assert (D(api["max_floor"]), D(api["remaining_max_capacity"])) == (D("4500"), D("342.14"))      # max DD unchanged
    assert decision.daily_floor == D("4800") and decision.remaining_daily_capacity == D("42.14")     # what the guard enforces
    state = await state_of(w)
    assert _capacity(state, {"start_balance": D("4900")}) == D("42.14")                              # broker day P&L never moves it
    # Equity moves with floating P&L: the reference and floor stay, only the remaining amount changes.
    w.broker["P"].equity = D("4900")
    await sync(w)
    _, api = await guard_api(w)
    assert [D(api[k]) for k in ("daily_reference", "daily_floor", "remaining_daily_capacity")] == [D("5000"), D("4800"), D("100")]


@requires_pg
@pytest.mark.asyncio
async def test_floating_loss_breaches_the_daily_floor(w):  # noqa: F811
    await gft(w, reference=("5000", "5000"))
    w.broker["P"].equity = D("4799")                # balance still 5,000
    await sync(w)
    state = await state_of(w)
    assert state.status != "ACTIVE" and "DAILY_DRAWDOWN" in str(state.lock_reason or state.breach_reason)


def _history(monkeypatch, adapter_type, *, closed=(), opened=()):
    async def closes(self, since_ms=None):
        return {"complete": True, "rows": [r for r in closed]}

    async def opens(self):
        return list(opened)
    monkeypatch.setattr(adapter_type, "get_closed_trades_history", closes, raising=False)
    monkeypatch.setattr(adapter_type, "get_open_positions_raw", opens, raising=False)


async def _reset(w):
    from app.services.live import funded_initialization_worker as iw
    async with w.Session() as db:
        state, dep, broker = await iw._daily_candidate(db, now())
        if state is None:
            return "IDLE"
        result = await iw._reconcile_daily_one(db, state, dep, broker, now())
        await db.commit()
        return result


@requires_pg
@pytest.mark.asyncio
async def test_next_reset_captures_a_new_reference_once_and_survives_a_restart(w, monkeypatch):  # noqa: F811
    from app.db.models import FundedAccountStateEvent
    from tests.test_funded_copy_followers import FakeTradeLocker
    _history(monkeypatch, FakeTradeLocker)
    yesterday = rule_window(now(), "America/New_York", "17:00")[0] - timedelta(days=1)
    await gft(w, balance="4842.14", reference=("5000", "5000"), day=yesterday)
    result = await _reset(w)
    assert result["outcome"] == "DAILY_RECONCILED", result
    state = await state_of(w)
    _, reset_at = rule_window(now(), "America/New_York", "17:00")
    assert (state.daily_rule_date, state.daily_baseline_at) == (yesterday + timedelta(days=1), reset_at)
    assert (state.daily_baseline_balance, state.daily_baseline_equity) == (D("4842.14"), D("4842.14"))
    _, api = await guard_api(w)
    assert D(api["daily_floor"]) == D("4648.4544") and D(api["remaining_daily_capacity"]) == D("193.6856")
    # Worker restarts / a second worker: nothing is due, and the stored reference does not follow equity.
    assert await _reset(w) == "IDLE"
    w.broker["P"].equity = D("4700")
    await sync(w)
    state = await state_of(w)
    assert state.daily_baseline_equity == D("4842.14") and w.svc.daily_floor_of(state) == D("4648.4544")
    async with w.Session() as db:
        events = (await db.execute(select(FundedAccountStateEvent.event_type))).scalars().all()
    assert events.count("FUNDED_DAILY_RECONCILED") == 1


@requires_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("seen_before_reset", [True, False])
async def test_position_open_across_the_reset_uses_observed_equity_or_stays_blocked(w, monkeypatch, seen_before_reset):  # noqa: F811
    from app.db.models import FundedBrokerAccountState as State
    from tests.test_funded_copy_followers import FakeTradeLocker
    opened_ms = int((now() - timedelta(hours=5)).timestamp() * 1000)
    _history(monkeypatch, FakeTradeLocker, opened=[{"id": "900", "openDate": str(opened_ms), "tradableInstrumentId": 77,
                                                    "side": "buy", "qty": "0.1", "avgPrice": "1.1", "unrealizedPl": "60"}])
    ago = timedelta(minutes=2) if seen_before_reset else timedelta(hours=2)     # this clock's reset: just now, or long ago
    clock = ("UTC", (now() - ago).strftime("%H:%M"))
    await gft(w, balance="5000", equity="5060", reference=("4900", "4900"), clock=clock,
              day=rule_window(now(), *clock)[0] - timedelta(days=1))
    async with w.Session() as db:
        await db.execute(update(State.__table__).where(State.__table__.c.broker_account_id == w.ids["P"]).values(
            broker_snapshot_at=now() - timedelta(seconds=90) if seen_before_reset else now() - timedelta(hours=3)))
        await db.commit()
    result = await _reset(w)
    state = await state_of(w)
    if seen_before_reset:
        assert result["outcome"] == "DAILY_RECONCILED", result
        assert (state.daily_baseline_balance, state.daily_baseline_equity) == (D("5000"), D("5060"))
        assert w.svc.daily_floor_of(state) == D("5060") * D("0.96")
    else:
        assert result["outcome"] == "BLOCKED" and state.daily_baseline_equity == D("4900")      # unknown equity is never invented


# --------------------------------------------------------------------------- one-time correction of existing accounts


@requires_pg
@pytest.mark.asyncio
async def test_existing_account_is_moved_to_the_new_clock_once(w):  # noqa: F811
    from app.db.models import FundedAccountStateEvent, FundedLiveDailySnapshot, FundedLiveState
    from scripts.correct_gft_daily_clock import correct
    await gft(w, balance="4842.14", clock=("UTC", "03:30"))
    version = (await state_of(w)).state_version
    async with w.Session() as db:
        done = await correct(db)
        await db.commit()
        assert [r["new_floor"] for r in done] == [D("4648.4544")] and await correct(db) == []
    state = await state_of(w)
    day, reset_at = rule_window(now(), "America/New_York", "17:00")
    assert (state.rule_timezone, state.daily_reset_time, state.daily_rule_date, state.daily_baseline_at) == (
        "America/New_York", "17:00", day, reset_at)
    assert (state.state_version, state.status, state.max_loss_floor, state.daily_baseline_balance) == (
        version + 1, "ACTIVE", D("4500"), D("4842.14"))
    async with w.Session() as db:
        assert (await db.execute(select(FundedAccountStateEvent.event_type).where(
            FundedAccountStateEvent.state_version == version + 1))).scalars().all() == ["DAILY_RULE_CLOCK_CORRECTED"]
    await sync(w)
    _, api = await guard_api(w)
    assert D(api["daily_floor"]) == D("4648.4544")
    async with w.Session() as db:
        guard = (await db.execute(select(FundedLiveState).where(FundedLiveState.deployment_id == w.dep))).scalar_one()
        # The old clock may already have written the report row of the date on which the next new day starts.
        guard.rule_date = day - timedelta(days=1)
        (await db.execute(select(FundedLiveDailySnapshot).where(FundedLiveDailySnapshot.rule_date == day))).scalar_one().start_balance = D("1")
        await db.commit()
    await guard_api(w)
    async with w.Session() as db:
        row = (await db.execute(select(FundedLiveDailySnapshot).where(FundedLiveDailySnapshot.rule_date == day))).scalar_one()
        assert row.start_balance == D("4842.14")


@requires_pg
@pytest.mark.asyncio
async def test_correction_refuses_an_account_whose_reset_values_are_unknown(w):  # noqa: F811
    from scripts.correct_gft_daily_clock import correct
    await gft(w, balance="5000", equity="5020", reference=("5000", "5000"), clock=("UTC", "03:30"))
    async with w.Session() as db:
        with pytest.raises(ValueError, match="cannot be proven"):
            await correct(db)
        await db.rollback()
    assert (await state_of(w)).daily_reset_time == "03:30"
