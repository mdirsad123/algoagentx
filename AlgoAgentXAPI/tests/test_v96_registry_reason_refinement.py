from pathlib import Path
from types import SimpleNamespace
from hashlib import sha256

from app.services.live.incremental_adapter_registry import select_registered_adapter
from app.services.live.universal_incremental import inspect_incremental_source

FIXTURE = Path(__file__).parent / "fixtures" / "XAUUSD_M5_V9_6_MERGED_STANDALONE.py"


def _settings():
    return SimpleNamespace(
        live_incremental_adapter_enabled=True,
        live_v64_hybrid_enabled=False,
        live_incremental_monitor_only=False,
        live_incremental_parity_approved=True,
        live_incremental_enabled=True,
    )


def _select(source):
    return select_registered_adapter(
        settings=_settings(), source_code=source, mode="DEMO",
        instrument="XAUUSD.X", timeframe_seconds=300,
        required_history_bars=80_000,
    )


def test_uploaded_v96_source_reports_actual_lifecycle_blocker_not_research_label():
    source = FIXTURE.read_text(encoding="utf-8")
    static = inspect_incremental_source(source)
    result = _select(source)

    assert static["compatible"] is False
    assert result.strategy_class is None
    assert result.adapter_id is None
    assert result.reason == "xauusd_v96_native_lifecycle_incomplete"


def test_research_metadata_labels_do_not_block_a_valid_native_v1_source():
    # This fixture intentionally retains the user's research naming metadata.
    # Selection logic must inspect the lifecycle, not these descriptive labels.
    source = '''
V96_VERSION = "XAUUSD_M5_V9_6_N8_RM1_RESEARCH_ONLY"
V96_FILTER_NAME = "N8/R-1"
# V9.6 N8/R-1 implementation marker
class Strategy:
    RESEARCH_ONLY = True
    LIVE_APPROVED = False
    VERSION = V96_VERSION
    def __init__(self, df=None, **kwargs):
        self.df = df
        self.last = None
    def generate(self):
        return self.df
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
    static = inspect_incremental_source(source)
    result = _select(source)

    assert static["compatible"] is True, static["errors"]
    assert result.strategy_class is None
    assert result.adapter_id is None
    assert result.reason == "xauusd_v96_native_v1_protocol_present_registry_adapter_not_required"


def test_registry_does_not_send_v96_to_unrelated_v64_fingerprint_gate():
    source = FIXTURE.read_text(encoding="utf-8")
    result = _select(source)
    assert result.reason.startswith("xauusd_v96_native_")
    assert result.adapter_id is None
