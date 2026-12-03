from pathlib import Path

import pytest

from app.services.dynamic_strategy_loader import (
    DynamicStrategySecurityError,
    load_dynamic_strategy_class,
    validate_dynamic_strategy_source,
)
from app.services.live.universal_incremental import inspect_incremental_source

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py").read_text(encoding="utf-8")


def test_v96_db_entrypoint_passes_real_dynamic_loader_and_protocol():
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


def test_v96_loader_whitelist_does_not_open_all_strategies_imports():
    bad = "from strategies.v932_original_db_source import Strategy\nclass StrategyX:\n    def generate(self): return None\n"
    with pytest.raises(DynamicStrategySecurityError):
        validate_dynamic_strategy_source(bad)
