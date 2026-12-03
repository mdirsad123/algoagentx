from pathlib import Path

from app.services.live.universal_incremental import inspect_incremental_source


def test_v96_uploaded_source_is_not_native_incremental_compatible():
    source_path = Path(__file__).parent / "fixtures" / "XAUUSD_M5_V9_6_MERGED_STANDALONE.py"
    source = source_path.read_text(encoding="utf-8")

    result = inspect_incremental_source(source)

    assert result["compatible"] is False
    errors = "\n".join(result["errors"])
    for method in ("initialize", "on_closed_bar", "snapshot", "restore"):
        assert method in errors
        assert "placeholder" in errors


def test_placeholder_with_docstring_and_unconditional_raise_is_rejected():
    source = '''
class Strategy:
    def generate(self):
        return None
    def initialize(self, history, context=None):
        """Not implemented yet."""
        raise RuntimeError("not ready")
    def on_closed_bar(self, bar):
        raise RuntimeError("not ready")
    def snapshot(self):
        raise RuntimeError("not ready")
    def restore(self, snapshot, context=None):
        raise RuntimeError("not ready")
'''
    result = inspect_incremental_source(source)
    assert result["compatible"] is False
    assert sum("placeholder" in error for error in result["errors"]) == 4


def test_real_lifecycle_method_bodies_pass_static_placeholder_gate():
    source = '''
class Strategy:
    def generate(self):
        return None
    def initialize(self, history, context=None):
        self.last = history[-1]["Date"]
        return True
    def on_closed_bar(self, bar):
        self.last = bar["Date"]
        return {"Date": self.last, "Position": 0}
    def snapshot(self):
        return {"last": self.last}
    def restore(self, snapshot, context=None):
        self.last = snapshot["last"]
        return True
'''
    result = inspect_incremental_source(source)
    assert result["compatible"] is True, result["errors"]


def test_dynamic_loader_does_not_wrap_v96_placeholder_as_native():
    from app.services.dynamic_strategy_loader import load_dynamic_strategy_class

    source_path = Path(__file__).parent / "fixtures" / "XAUUSD_M5_V9_6_MERGED_STANDALONE.py"
    source = source_path.read_text(encoding="utf-8")
    loaded = load_dynamic_strategy_class(source)

    assert getattr(loaded, "LIVE_INCREMENTAL_NATIVE", False) is False
    assert not hasattr(loaded, "start_live_incremental")


def test_v96_research_source_fails_closed_in_adapter_registry():
    from types import SimpleNamespace
    from app.services.live.incremental_adapter_registry import select_registered_adapter

    source_path = Path(__file__).parent / "fixtures" / "XAUUSD_M5_V9_6_MERGED_STANDALONE.py"
    source = source_path.read_text(encoding="utf-8")
    settings = SimpleNamespace(
        live_incremental_adapter_enabled=True,
        live_v64_hybrid_enabled=False,
        live_incremental_monitor_only=False,
        live_incremental_parity_approved=True,
        live_incremental_enabled=True,
    )

    result = select_registered_adapter(
        settings=settings,
        source_code=source,
        mode="DEMO",
        instrument="XAUUSD.X",
        timeframe_seconds=300,
        required_history_bars=80_000,
    )

    assert result.strategy_class is None
    assert result.adapter_id is None
    assert result.reason == "xauusd_v96_native_lifecycle_incomplete"
