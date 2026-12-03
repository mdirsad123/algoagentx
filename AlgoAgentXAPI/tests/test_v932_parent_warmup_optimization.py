import numpy as np
import pandas as pd

from strategies import v932_incremental as incremental


def test_v932_warmup_uses_one_stateful_v35_pass_and_injects_cached_ledger(monkeypatch):
    calls = {"stateful_generate": 0, "parent_generate": 0}
    dates = pd.date_range("2025-01-06", periods=20, freq="5min")
    candles = pd.DataFrame({
        "Date": dates,
        "Open": np.full(20, 100.0),
        "High": np.full(20, 101.0),
        "Low": np.full(20, 99.0),
        "Close": np.full(20, 100.0),
        "Volume": np.full(20, 10.0),
    })

    class FakeStatefulV35:
        def __init__(self, df):
            self.df = df.copy().reset_index(drop=True)
            self._live_v35_state = {"primed": True}

        def generate(self):
            calls["stateful_generate"] += 1
            out = self.df.copy()
            out["Position"] = 0
            out["strategy_stop_loss"] = np.nan
            out["strategy_target"] = np.nan
            out["signal_reason"] = ""
            return out

    def fake_parent_generate(self):
        calls["parent_generate"] += 1
        cached = self._v932_cached_hor_history
        assert isinstance(cached, pd.DataFrame)
        assert len(cached) == len(self.df)
        assert pd.DatetimeIndex(cached["Date"]).equals(pd.DatetimeIndex(self.df["Date"]))
        self._parent_used_cached_ledger = True
        return cached.copy()

    monkeypatch.setattr(incremental, "StatefulV35", FakeStatefulV35)
    monkeypatch.setattr(incremental.V932_FilterOnly_Research, "generate", fake_parent_generate)

    strategy = incremental.Strategy(candles)
    result = strategy.generate()

    assert calls == {"stateful_generate": 1, "parent_generate": 1}
    assert strategy._parent_used_cached_ledger is True
    assert strategy._v932_cached_hor_history is None
    assert strategy._v932_engine is not None
    assert len(strategy._v932_hor_history) == len(candles)
    pd.testing.assert_frame_equal(result.reset_index(drop=True), strategy._v932_hor_history.reset_index(drop=True))
