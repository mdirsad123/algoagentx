from pathlib import Path

import pytest

from app.services.dynamic_strategy_loader import (
    DynamicStrategySecurityError,
    load_dynamic_strategy_class,
    validate_dynamic_strategy_source,
)
from app.services.live.universal_incremental import inspect_incremental_source
from app.services.backtest_service import BacktestService

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py").read_text(encoding="utf-8")


def test_v96_trusted_runtime_entrypoint_passes_dynamic_sandbox_loader():
    assert validate_dynamic_strategy_source(SOURCE)["ok"] is True
    contract = inspect_incremental_source(SOURCE)
    assert contract["compatible"] is True, contract
    cls = load_dynamic_strategy_class(SOURCE)
    assert cls.LIVE_INCREMENTAL_VERSION == 1
    # Windowed-exact runtime: wrapped by the real loader as the native bridge,
    # never broker-approved by code (runner opt-in still needs the DB report).
    assert cls.__name__.endswith("_NativeIncremental")
    assert cls.LIVE_INCREMENTAL_NATIVE is True
    assert cls.NATIVE_INCREMENTAL_RELEASE_ELIGIBLE is True
    assert cls.RESEARCH_ONLY is False
    assert cls.LIVE_APPROVED is False
    assert cls.PARENT_ENGINE_MODE == "V932_RETAINED_V35_BOUNDED_WINDOW_EXACT"
    for method in ("generate", "initialize", "on_closed_bar", "snapshot", "restore",
                   "start_live_incremental", "on_closed_candle"):
        assert callable(getattr(cls, method, None)), method


def test_trusted_import_does_not_open_the_strategies_package():
    untrusted = (
        "from strategies.v932_original_db_source import Strategy\n"
        "class StrategyX:\n"
        "    def generate(self): return None\n"
    )
    with pytest.raises(DynamicStrategySecurityError):
        validate_dynamic_strategy_source(untrusted)


def test_trusted_module_cannot_import_unlisted_symbols():
    untrusted = (
        "from strategies.v96_native_runtime import V96NativeIncrementalStrategy, os\n"
        "class Strategy:\n"
        "    def generate(self): return None\n"
    )
    with pytest.raises(DynamicStrategySecurityError):
        validate_dynamic_strategy_source(untrusted)


def test_only_v96_m5_sandbox_requests_the_80k_history_warmup():
    assert BacktestService.resolve_required_warmup_candles(SOURCE, "5m") == 80_000
    assert BacktestService.resolve_required_warmup_candles(SOURCE, "M5") == 80_000
    assert BacktestService.resolve_required_warmup_candles(SOURCE, "H1") == 0
    assert BacktestService.resolve_required_warmup_candles("class Strategy: pass", "M5") == 0


def test_relative_trusted_module_import_is_not_accepted():
    relative = (
        "from .strategies.v96_native_runtime import V96NativeIncrementalStrategy\n"
        "class Strategy:\n"
        "    def generate(self): return None\n"
    )
    with pytest.raises(DynamicStrategySecurityError):
        validate_dynamic_strategy_source(relative)
