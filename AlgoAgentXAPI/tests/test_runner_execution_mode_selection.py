"""Runner execution-mode policy: INCREMENTAL when approved, else FULL_HISTORY.

Required-adapter instruments (LIVE_INCREMENTAL_REQUIRE_ADAPTER_INSTRUMENTS)
stay fail-closed in LIVE; DEMO falls back to the original generate() path
unless the explicit strict mode LIVE_INCREMENTAL_NO_LIVE_FULL_HISTORY is set.
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.dynamic_strategy_loader import load_dynamic_strategy_class
from app.services.live.incremental_adapter_registry import adapter_required_hold
from app.services.live.retained_strategy_state import is_opted_in

ROOT = Path(__file__).resolve().parents[1]
LISTED = "XAUUSD,XAUUSD.X,NAS100,USTECH"


def _settings(strict=False, listed=LISTED):
    return SimpleNamespace(live_incremental_require_adapter_instruments=listed,
                           live_incremental_no_live_full_history=strict)


@pytest.mark.parametrize("instrument", ["XAUUSD.X", "XAUUSD", "NAS100.X"])
def test_demo_required_adapter_instrument_falls_back_to_full_history(instrument):
    assert adapter_required_hold(_settings(), mode="DEMO", instrument=instrument,
                                 execute=True, incremental_selected=False) is False


@pytest.mark.parametrize("instrument", ["XAUUSD.X", "NAS100"])
def test_live_required_adapter_instrument_stays_fail_closed(instrument):
    assert adapter_required_hold(_settings(), mode="LIVE", instrument=instrument,
                                 execute=True, incremental_selected=False) is True


def test_strict_mode_holds_demo_required_adapter_instrument():
    assert adapter_required_hold(_settings(strict=True), mode="DEMO", instrument="XAUUSD.X",
                                 execute=True, incremental_selected=False) is True


def test_selected_incremental_unlisted_instruments_and_monitor_runs_never_hold():
    s = _settings(strict=True)
    assert adapter_required_hold(s, mode="LIVE", instrument="XAUUSD.X", execute=True, incremental_selected=True) is False
    assert adapter_required_hold(s, mode="LIVE", instrument="EURUSD", execute=True, incremental_selected=False) is False
    assert adapter_required_hold(s, mode="LIVE", instrument="XAUUSD.X", execute=False, incremental_selected=False) is False
    assert adapter_required_hold(s, mode="PAPER", instrument="XAUUSD.X", execute=True, incremental_selected=False) is False


def test_runner_hold_is_gated_by_the_policy_helper():
    src = (ROOT / "app" / "services" / "live" / "strategy_runner.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    holds = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "HOLD_INCREMENTAL_ADAPTER_REQUIRED"]
    assert len(holds) == 1
    # The universal execution policy (which calls adapter_required_hold) decides.
    assert "decision = select_execution_mode(" in src
    assert 'hold_required = decision.hold_code == "INCREMENTAL_ADAPTER_REQUIRED"' in src
    assert "        if hold_required:\n" in src
    # The former unconditional DEMO guard is gone.
    assert "if execute and adapter_required_for_instrument(" not in src


def _v96_class():
    return load_dynamic_strategy_class((ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py").read_text(encoding="utf-8"))


def test_unapproved_v96_is_not_selected_for_native_and_uses_full_history():
    cls = _v96_class()
    source = (ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py").read_text(encoding="utf-8")
    params = {"source_code": source}  # no approval flags / report
    native = is_opted_in(cls, params, global_enabled=True)
    assert native is False
    assert adapter_required_hold(_settings(), mode="DEMO", instrument="XAUUSD.X",
                                 execute=True, incremental_selected=native) is False


def test_unsupported_strategy_without_incremental_protocol_uses_full_history():
    class PlainStrategy:
        def __init__(self, df, **kwargs):
            self.df = df

        def generate(self):
            return self.df

    assert is_opted_in(PlainStrategy, {"live_incremental_enabled": True}, global_enabled=True) is False
    for instrument in ("XAUUSD.X", "EURUSD"):
        assert adapter_required_hold(_settings(), mode="DEMO", instrument=instrument,
                                     execute=True, incremental_selected=False) is False
