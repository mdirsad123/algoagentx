import pandas as pd

from app.services.live.v96_extended_parity import (
    build_release_gates,
    choose_contiguous_window_starts,
    compare_signal_rows,
)


def test_signal_row_comparison_matches_and_detects_stop_mismatch():
    expected = {"Position": 1, "strategy_stop_loss": 2500.0,
                "strategy_target": 2520.0, "signal_reason": "V96_TEST"}
    assert compare_signal_rows(expected, dict(expected), window=1,
                               candle_time="2026-01-01T00:00:00Z") == []
    actual = {**expected, "strategy_stop_loss": 2499.0}
    mismatches = compare_signal_rows(expected, actual, window=1,
                                     candle_time="2026-01-01T00:00:00Z")
    assert len(mismatches) == 1
    assert mismatches[0].field == "strategy_stop_loss"


def test_window_selector_spreads_contiguous_windows_chronologically():
    frame = pd.DataFrame({"Date": pd.date_range("2026-01-01", periods=80, freq="5min")})
    starts = choose_contiguous_window_starts(
        frame, warmup_bars=20, steps_per_window=8, windows=3,
    )
    assert len(starts) == 3
    assert starts == sorted(starts)
    assert len(set(starts)) == 3


def test_window_selector_rejects_gapped_test_candles():
    dates = list(pd.date_range("2026-01-01", periods=80, freq="5min"))
    dates[54] += pd.Timedelta(minutes=5)
    frame = pd.DataFrame({"Date": dates})
    try:
        choose_contiguous_window_starts(frame, warmup_bars=20, steps_per_window=8, windows=3)
    except ValueError:
        pass
    else:
        raise AssertionError("Expected insufficient contiguous windows")


def test_hybrid_parent_cannot_be_approved_even_when_signal_parity_matches():
    windows = [{
        "tested_bars": 24, "warmup_bars": 80_000, "mismatch_count": 0,
        "snapshot_restore_passed": True, "duplicate_idempotency_passed": True,
        "gap_rejected_without_state_mutation": True,
    } for _ in range(4)]
    report = build_release_gates(
        source_sha256="a" * 64, static_compatible=True, dynamic_native=True,
        windows=windows, required_warmup_bars=80_000,
        parent_engine_mode="V932_RETAINED_PARENT_HYBRID",
        bos_policy="HISTORICAL_ALLOWLIST_ONLY_NO_UNAPPROVED_MODEL",
    )
    assert report["gates"]["signal_parity_zero_mismatches"] is True
    assert report["gates"]["parent_engine_is_fully_retained"] is False
    assert report["passed"] is True
    assert report["approval_eligible"] is False
    assert "parent_engine_is_fully_retained" in report["release_blockers"]
    assert report["gates"]["bos_policy_satisfied"] is False
    assert "parent_engine_is_fully_retained" in report["release_blockers"]
    assert "bos_policy_satisfied" in report["release_blockers"]


def test_small_smoke_run_cannot_satisfy_extended_parity_window_depth():
    windows = [{
        "tested_bars": 8, "warmup_bars": 80_000, "mismatch_count": 0,
        "snapshot_restore_passed": True, "duplicate_idempotency_passed": True,
        "gap_rejected_without_state_mutation": True,
    }]
    report = build_release_gates(
        source_sha256="a" * 64, static_compatible=True, dynamic_native=True,
        windows=windows, required_warmup_bars=80_000,
        parent_engine_mode="V96_PARENT_STREAMING_O1_V1",
        bos_policy="VALIDATED_CAUSAL_BOS_INFERENCE_V1",
    )
    assert report["passed"] is False
    assert report["approval_eligible"] is False
    assert "chronological_extended_windows_passed" in report["failed_gates"]


def test_fully_retained_parent_and_all_checks_pass_is_eligible():
    windows = [{
        "tested_bars": 24, "warmup_bars": 80_000, "mismatch_count": 0,
        "snapshot_restore_passed": True, "duplicate_idempotency_passed": True,
        "gap_rejected_without_state_mutation": True,
    } for _ in range(4)]
    report = build_release_gates(
        source_sha256="b" * 64, static_compatible=True, dynamic_native=True,
        windows=windows, required_warmup_bars=80_000,
        parent_engine_mode="V96_PARENT_STREAMING_O1_V1",
        parent_replay_detected=False,
        bos_policy="VALIDATED_CAUSAL_BOS_INFERENCE_V1",
        bos_inference_manifest={
            "model_sha256": "a" * 64,
            "feature_schema_sha256": "b" * 64,
            "training_data_sha256": "c" * 64,
            "causal": True, "future_event_inference": True,
            "chronological_holdout_passed": True,
            "independent_holdout_passed": True, "user_accepted": True,
        },
    )
    assert report["passed"] is True
    assert report["approval_eligible"] is True


def test_one_window_exercises_batch_incremental_duplicate_gap_and_restore():
    import json
    from io import StringIO
    from app.tools.run_xauusd_v96_extended_parity import _one_window

    class FakeStream:
        VERSION = "FAKE_V96"
        PARENT_ENGINE_MODE = "V96_PARENT_STREAMING_O1_V1"
        BOS_POLICY = "VALIDATED_CAUSAL_BOS_INFERENCE_V1"

        def __init__(self, df, **kwargs):
            self.df = df.copy().reset_index(drop=True)

        @staticmethod
        def _row(candle):
            position = 1 if float(candle["Close"]) >= float(candle["Open"]) else 0
            low = float(candle["Low"])
            close = float(candle["Close"])
            return {
                **candle,
                "Position": position,
                "strategy_stop_loss": low - 1.0 if position else float("nan"),
                "strategy_target": close + 2.0 if position else float("nan"),
                "signal_reason": "FAKE_LONG" if position else "",
            }

        def generate(self):
            rows = [self._row(row.to_dict()) for _, row in self.df.iterrows()]
            return pd.DataFrame(rows)

        def initialize(self, history, context=None):
            self.last = pd.Timestamp(history.iloc[-1]["Date"])
            return True

        def on_closed_bar(self, candle):
            ts = pd.Timestamp(candle["Date"])
            last = pd.Timestamp(self.df.iloc[-1]["Date"])
            if ts == last:
                row = self._row(candle)
                row["status"] = "DUPLICATE_IGNORED"
                return row
            if ts != last + pd.Timedelta(minutes=5):
                raise RuntimeError("GAP_REQUIRES_RUNNER_COLD_REBASE")
            row = self._row(candle)
            self.df = pd.concat([self.df, pd.DataFrame([candle])], ignore_index=True)
            self.last = ts
            return row

        def snapshot(self):
            return {
                "rows": self.df.to_json(orient="records", date_format="iso"),
                "last": pd.Timestamp(self.df.iloc[-1]["Date"]).isoformat(),
            }

        def restore(self, snapshot, context=None):
            self.df = pd.read_json(StringIO(snapshot["rows"]), orient="records")
            self.df["Date"] = pd.to_datetime(self.df["Date"])
            return True

        def diagnostics(self):
            return {"last_timestamp": str(pd.Timestamp(self.df.iloc[-1]["Date"]))}

    dates = pd.date_range("2026-01-01", periods=70, freq="5min")
    data = pd.DataFrame({
        "Date": dates,
        "Open": [100.0 + i for i in range(70)],
        "High": [102.0 + i for i in range(70)],
        "Low": [99.0 + i for i in range(70)],
        "Close": [101.0 + i for i in range(70)],
        "Volume": [1.0] * 70,
    })
    result = _one_window(FakeStream, {}, data, start=40, warmup_bars=40,
                         steps=8, window_number=1)
    assert result["mismatch_count"] == 0
    assert result["duplicate_idempotency_passed"] is True
    assert result["gap_rejected_without_state_mutation"] is True
    assert result["snapshot_restore_passed"] is True
    assert result["tested_bars"] == 8
