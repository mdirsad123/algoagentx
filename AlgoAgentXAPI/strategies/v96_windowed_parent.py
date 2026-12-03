"""Bounded-state exact incremental engine for the frozen V9.32 parent (V9.6 Mode B).

Design (all strategy rules are the unmodified frozen V9.32 source):

* V3.5 supply/demand is the only parent component with unbounded *decision*
  memory (its zone archive participates in merges forever).  It is advanced
  one closed candle at a time by the retained V3.5 state machine, with a
  bit-exact pandas rolling-mean replica for its ATR and periodic compaction of
  its working candle frame (row indices are rebased; only zone objects are
  retained long-term).  Its completed signal ledger is injected into the
  parent through the frozen source's existing ``_v932_cached_hor_history`` seam.

* Every other V9.32 component (V4.x trendlines, V58-V63 families, V8/V9 HTF
  features, V9.13-V9.32 filters, one-position arbitration) has bounded decision
  memory.  For each new candle the frozen parent is evaluated on the last
  ``window_bars`` candles.  Equivalence with the full-history batch was
  verified row-by-row over the entire XAUUSD M5 dataset
  (scripts/v96_research/v96_window_tile_validation.py); the only differences
  are numerical ties where full-history runs started a few candles apart
  already disagree (fitted thresholds equal to in-sample feature values and
  pandas online-accumulator rounding).

* The batch evaluates several families (V61 FVG, V62 compression/failed-break,
  V63 resist-96) only on rows ``< N-1`` and V9.12 reads whether the *next*
  candle is contiguous.  A live prefix replay therefore never fires those
  families.  This engine appends one synthetic pad candle at ``t + 5 min``
  (flat OHLC at the close, zero volume) and reads row ``t``.  The pad's prices
  never reach row ``t`` (validated); only its timestamp encodes the normal
  "next bar is contiguous" expectation.  The single residual difference is a
  V9.12 candidate on the last candle before an unscheduled session gap.

* Positional IDs embedded in V4.x reasons (``TL-LONG-0012271-0012283|...``)
  are relabelled from window-relative to frame-absolute row numbers so the
  emitted ``signal_reason`` equals the batch text exactly.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import zlib
from collections import deque
from typing import Any, Mapping

import numpy as np
import pandas as pd

from contextvars import ContextVar

from . import v932_pinned_strategy as _frozen
from . import v932_trendline_stream as _tl_stream  # noqa: F401  (installs its dispatcher first)
from .v932_pinned_strategy import V932_FilterOnly_Research
from .v96_exact_rolling import PandasRollingMean, _dec, _enc
from .v96_v35_parent_stream import ActiveSetup, SRZone, _V35StreamingEngine

# ---------------------------------------------------------------------------
# Per-evaluation memo for pure frozen helpers.  One V9.32 evaluation calls
# detect_trendline_events() and htf_bias() four times each on identical
# frames (V4.24/V4.27/V4.30/V4.31 layers).  Within an engine evaluation the
# first result is reused (content-keyed, defensive copies).  Outside the
# engine's ContextVar scope every caller gets the untouched original path.
# ---------------------------------------------------------------------------
_MEMO: ContextVar[dict | None] = ContextVar("v96_parent_eval_memo", default=None)
_ORIGINAL_DETECT = _tl_stream._ORIGINAL_DETECTOR
_PREVIOUS_DETECT = _frozen.detect_trendline_events
_ORIGINAL_HTF_BIAS = _frozen.htf_bias


def _frame_key(df: pd.DataFrame) -> tuple:
    h = hashlib.blake2b(digest_size=16)
    h.update(pd.to_datetime(df["Date"]).to_numpy(dtype="datetime64[ns]").view("i8").tobytes())
    for col in ("Open", "High", "Low", "Close"):
        h.update(np.ascontiguousarray(df[col].to_numpy(dtype=float)).tobytes())
    return (len(df), h.hexdigest())


def _memo_detect(df, params=None):
    memo = _MEMO.get()
    if memo is None:
        return _PREVIOUS_DETECT(df, params)
    key = ("detect", _frame_key(df), json.dumps(params or {}, sort_keys=True, default=str))
    if key not in memo:
        memo[key] = _ORIGINAL_DETECT(df, params)
    events, anchors = memo[key]
    return events.copy(), anchors.copy()


def _memo_htf_bias(raw):
    memo = _MEMO.get()
    if memo is None:
        return _ORIGINAL_HTF_BIAS(raw)
    key = ("htf_bias", _frame_key(raw))
    if key not in memo:
        memo[key] = _ORIGINAL_HTF_BIAS(raw)
    return memo[key].copy()


if getattr(_frozen.detect_trendline_events, "__name__", "") != "_memo_detect":
    _frozen.detect_trendline_events = _memo_detect
if getattr(_frozen.htf_bias, "__name__", "") != "_memo_htf_bias":
    _frozen.htf_bias = _memo_htf_bias

_TL_ID = re.compile(r"(TL-(?:LONG|SHORT)-)(\d{7})-(\d{7})((?:[|:]\d+)*)")
_NUM = re.compile(r"\d+")
M5 = pd.Timedelta(minutes=5)
LEDGER_COLUMNS = ("Position", "strategy_stop_loss", "strategy_target", "signal_reason")
CANDLE_COLUMNS = ("Open", "High", "Low", "Close", "Volume")


def source_m5_trim(dates) -> int:
    """Rows the frozen V4.x callers drop before running the trendline detector.

    Mirrors the source exactly (v932_pinned_strategy: ``first index whose diff
    is 5 minutes, minus 1``, floored at 0).  Positional trendline IDs are row
    numbers in the *trimmed* frame, so a window that starts on the last candle
    before a session gap is trimmed by one row while full history is not.
    """
    d = pd.Series(pd.to_datetime(list(dates))).diff().dt.total_seconds().div(60)
    hits = np.flatnonzero(d.eq(5).to_numpy())
    return max(0, int(hits[0]) - 1) if len(hits) else 0


def relabel_positional_ids(text: str, offset: int) -> str:
    """Shift the frame-row numbers embedded in V4.x trendline reasons by ``offset``."""
    if not offset or not text or "TL-" not in text:
        return text

    def _sub(m: re.Match) -> str:
        tail = _NUM.sub(lambda x: str(int(x.group(0)) + offset), m.group(4) or "")
        return f"{m.group(1)}{int(m.group(2)) + offset:07d}-{int(m.group(3)) + offset:07d}{tail}"

    return _TL_ID.sub(_sub, text)


# ---------------------------------------------------------------------------
# V3.5 bounded exact stream
# ---------------------------------------------------------------------------
class _BoundedExactV35Engine(_V35StreamingEngine):
    """V3.5 stream with a bit-exact rolling ATR and bounded working frame."""

    KEEP_ROWS = 2048          # rows retained after compaction (V3.5 reads <= ~60 back)
    COMPACT_EVERY = 2048      # compaction cadence
    DIAGNOSTIC_ROWS_CAP = 512

    def _atr(self, df: pd.DataFrame) -> pd.Series:
        if not self._v96_stream_ready:
            return super(_V35StreamingEngine, self)._atr(df)
        if len(df) != self._v96_stream_len + 1 or "_rr_atr" not in df.columns:
            raise RuntimeError("V35_STREAM_ATR_PREFIX_MISMATCH")
        high = float(df["High"].iat[-1]); low = float(df["Low"].iat[-1])
        prev_close = float(df["Close"].iat[-2])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        value = self._v96_exact_atr.update(tr)
        values = pd.to_numeric(df["_rr_atr"], errors="coerce").to_numpy(dtype=float, copy=True)
        values[-1] = value
        return pd.Series(values, index=df.index, dtype=float)

    # -- compaction -------------------------------------------------------
    def _rebase(self, shift: int) -> None:
        st = self._live_v35_state
        seen: set[int] = set()

        def zone_fix(z: SRZone | None) -> None:
            if z is None or id(z) in seen:
                return
            seen.add(id(z))
            z.pivot_index = int(z.pivot_index) - shift
            z.available_index = int(z.available_index) - shift
            if z.last_interaction_index is not None:
                z.last_interaction_index = int(z.last_interaction_index) - shift

        for z in st["zones"]:
            zone_fix(z)
        for z in st.get("active_zones") or []:
            zone_fix(z)
        for key in ("active_short", "active_long"):
            s = st.get(key)
            if s is None:
                continue
            zone_fix(s.zone)
            if s.rejection_index is not None:
                if int(s.rejection_index) - shift < 0:
                    raise RuntimeError("V35_COMPACTION_WOULD_DROP_ACTIVE_REJECTION_ROW")
                s.rejection_index = int(s.rejection_index) - shift
            if s.expires_at is not None:
                s.expires_at = int(s.expires_at) - shift
        if self._last_entry_index is not None:
            self._last_entry_index = int(self._last_entry_index) - shift
        if self._open_trade is not None:
            self._open_trade = dict(self._open_trade, entry_index=int(self._open_trade["entry_index"]) - shift)
        df = st["df"].iloc[shift:].reset_index(drop=True)
        st["df"] = df
        self.df = df
        self._v96_stream_len = len(df)
        self._v96_rebased_rows += shift

    def maybe_compact(self) -> None:
        df = self._live_v35_state["df"]
        if len(df) <= self.KEEP_ROWS + self.COMPACT_EVERY:
            pass
        else:
            # Multiples of 64 keep the source's ``(i & 63)`` archive-prune phase.
            shift = ((len(df) - self.KEEP_ROWS) // 64) * 64
            if shift > 0:
                self._rebase(shift)
        if len(self._diagnostic_rows) > self.DIAGNOSTIC_ROWS_CAP:
            del self._diagnostic_rows[:-self.DIAGNOSTIC_ROWS_CAP]


def _encode_frame(df: pd.DataFrame) -> dict[str, Any]:
    """Lossless column codec (pandas to_json is limited to 15 significant digits)."""
    cols = []
    for name in df.columns:
        s = df[name]
        kind = s.dtype.kind
        if kind == "M":
            cols.append([name, "M", base64.b64encode(s.astype("int64").to_numpy().astype("<i8").tobytes()).decode()])
        elif kind == "f":
            cols.append([name, "f", base64.b64encode(s.to_numpy(dtype="<f8").tobytes()).decode()])
        elif kind in "iu":
            cols.append([name, "i", base64.b64encode(s.to_numpy(dtype="<i8").tobytes()).decode()])
        elif kind == "b":
            cols.append([name, "b", [bool(x) for x in s]])
        else:
            cols.append([name, "o", [BoundedV35Stream._json(x) for x in s.tolist()]])
    return {"n": int(len(df)), "cols": cols}


def _decode_frame(payload: Mapping[str, Any]) -> pd.DataFrame:
    data = {}
    for name, kind, value in payload["cols"]:
        if kind == "M":
            data[name] = pd.to_datetime(np.frombuffer(base64.b64decode(value), dtype="<i8"))
        elif kind == "f":
            data[name] = np.frombuffer(base64.b64decode(value), dtype="<f8").copy()
        elif kind == "i":
            data[name] = np.frombuffer(base64.b64decode(value), dtype="<i8").copy()
        elif kind == "b":
            data[name] = np.asarray(value, dtype=bool)
        else:
            data[name] = pd.Series([BoundedV35Stream._unjson(x) for x in value], dtype=object)
    df = pd.DataFrame(data)
    if len(df) != int(payload["n"]):
        raise ValueError("FRAME_CODEC_ROWCOUNT_MISMATCH")
    return df


class BoundedV35Stream:
    """Warm, advance, snapshot and restore the exact V3.5 component."""

    VERSION = "V96_V35_BOUNDED_EXACT_STREAM_V1"

    def __init__(self) -> None:
        self.engine: _BoundedExactV35Engine | None = None

    # warmup ---------------------------------------------------------------
    def warmup(self, history: pd.DataFrame) -> pd.DataFrame:
        frame = history[["Date", "Open", "High", "Low", "Close", "Volume"]].copy().reset_index(drop=True)
        engine = _BoundedExactV35Engine(frame)
        ledger = engine.generate()
        st = engine._live_v35_state
        if not isinstance(st, dict) or not isinstance(st.get("df"), pd.DataFrame) or len(ledger) != len(frame):
            raise RuntimeError("V35_WARMUP_STATE_NOT_CREATED")
        source_minutes = int(engine._detected_source_timeframe_minutes)
        if engine.htf_context_enabled and source_minutes != 5:
            raise ValueError("V35_REQUIRES_M5")
        df = st["df"]
        # Prime the exact ATR replica over the same TR sequence pandas used.
        prev = df["Close"].shift(1)
        tr = pd.concat([df["High"] - df["Low"], (df["High"] - prev).abs(), (df["Low"] - prev).abs()], axis=1).max(axis=1)
        rep = PandasRollingMean(engine.atr_period, 1)
        primed = np.fromiter((rep.update(v) for v in tr.to_numpy(dtype=float)), dtype=float, count=len(tr))
        ref = pd.to_numeric(df["_rr_atr"], errors="coerce").to_numpy(dtype=float)
        if not np.array_equal(primed, ref, equal_nan=True):
            raise RuntimeError("V35_EXACT_ATR_REPLICA_DIVERGES_FROM_INSTALLED_PANDAS")
        engine._v96_exact_atr = rep
        engine._v96_stream_len = len(df)
        engine._v96_htf = engine._bootstrap_htf_stream(df, source_minutes)
        engine._v96_stream_ready = True
        engine._v96_rebased_rows = 0
        engine.df = df
        self.engine = engine
        engine.maybe_compact()
        return ledger

    def advance(self, candle: Mapping[str, Any]) -> dict[str, Any]:
        engine = self.engine
        if engine is None:
            raise RuntimeError("V35_NOT_INITIALIZED")
        row = {"Date": pd.Timestamp(candle["Date"])}
        for key in CANDLE_COLUMNS:
            row[key] = float(candle.get(key, 0.0) if key == "Volume" else candle[key])
        out = engine.advance_live_v35(row)
        engine._v96_stream_len += 1
        engine.df = engine._live_v35_state["df"]
        engine.maybe_compact()
        last = out.iloc[-1]
        return {
            "Date": pd.Timestamp(last["Date"]),
            "Position": int(last["Position"]) if pd.notna(last["Position"]) else 0,
            "strategy_stop_loss": float(last["strategy_stop_loss"]) if pd.notna(last["strategy_stop_loss"]) else float("nan"),
            "strategy_target": float(last["strategy_target"]) if pd.notna(last["strategy_target"]) else float("nan"),
            "signal_reason": last["signal_reason"] if isinstance(last["signal_reason"], str) else None,
        }

    # snapshot -------------------------------------------------------------
    @staticmethod
    def _json(value: Any) -> Any:
        if value is None:
            return None
        if value is pd.NA:
            return {"__na__": 1}       # distinct from None: restore must be exact
        if isinstance(value, pd.Timestamp):
            return {"__ts__": value.isoformat()}
        if isinstance(value, np.generic):
            value = value.item()
        if isinstance(value, float):
            return {"__f__": _enc(value)}
        if isinstance(value, dict):
            return {str(k): BoundedV35Stream._json(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, deque)):
            return [BoundedV35Stream._json(v) for v in value]
        if isinstance(value, (str, int, bool)):
            return value
        raise TypeError("V35_SNAPSHOT_UNSUPPORTED_TYPE:" + type(value).__name__)

    @staticmethod
    def _unjson(value: Any) -> Any:
        if isinstance(value, dict):
            if set(value) == {"__f__"}:
                return _dec(value["__f__"])
            if set(value) == {"__ts__"}:
                return pd.Timestamp(value["__ts__"])
            if set(value) == {"__na__"}:
                return pd.NA
            return {k: BoundedV35Stream._unjson(v) for k, v in value.items()}
        if isinstance(value, list):
            return [BoundedV35Stream._unjson(v) for v in value]
        return value

    def snapshot(self) -> dict[str, Any]:
        e = self.engine
        if e is None:
            raise RuntimeError("V35_NOT_INITIALIZED")
        st = e._live_v35_state
        df = st["df"]
        zones = list(st["zones"])
        zone_ids = {id(z): k for k, z in enumerate(zones)}
        extra: list[SRZone] = []

        def ref(z: SRZone | None):
            if z is None:
                return None
            if id(z) not in zone_ids:
                zone_ids[id(z)] = len(zones) + len(extra)
                extra.append(z)
            return zone_ids[id(z)]

        active_refs = [ref(z) for z in st.get("active_zones") or []]

        def setup(s: ActiveSetup | None):
            if s is None:
                return None
            data = {k: v for k, v in s.__dict__.items() if k != "zone"}
            data["zone_ref"] = ref(s.zone)
            return data

        short, long_ = setup(st["active_short"]), setup(st["active_long"])
        payload = {
            "df": _encode_frame(df),
            "zones": [z.__dict__ for z in zones + extra],
            "zone_count_archive": len(zones),
            "active_zone_refs": active_refs,
            "active_short": short, "active_long": long_,
            "sequences": [int(st["resistance_sequence"]), int(st["support_sequence"]), int(st["setup_sequence"])],
            "engine": {k: getattr(e, k) for k in (
                "_counts", "_rejection_reasons", "_entries_by_day", "_entries_by_month", "_last_entry_index",
                "_open_trade", "_same_day_loss_streak", "_loss_streak_day", "_cooldown_remaining",
                "_detected_source_timeframe_minutes", "_htf_bar_count", "_v96_stream_len", "_v96_htf",
                "_v96_rebased_rows")},
            "diagnostic_rows": list(e._diagnostic_rows[-64:]),
            "atr": e._v96_exact_atr.state(),
        }
        raw = json.dumps(self._json(payload), separators=(",", ":")).encode("utf-8")
        return {"version": self.VERSION, "sha256": hashlib.sha256(raw).hexdigest(),
                "zlib_b64": base64.b64encode(zlib.compress(raw, 6)).decode("ascii"),
                "rows": int(len(df)), "zones": len(zones)}

    def restore(self, snap: Mapping[str, Any]) -> "BoundedV35Stream":
        if snap.get("version") != self.VERSION:
            raise ValueError("V35_SNAPSHOT_VERSION_MISMATCH")
        raw = zlib.decompress(base64.b64decode(snap["zlib_b64"], validate=True))
        if hashlib.sha256(raw).hexdigest() != snap.get("sha256"):
            raise ValueError("V35_SNAPSHOT_HASH_MISMATCH")
        payload = json.loads(raw.decode("utf-8"))
        df = _decode_frame(payload.pop("df"))
        p = self._unjson(payload)
        engine = _BoundedExactV35Engine(df[["Date", "Open", "High", "Low", "Close", "Volume"]].copy())
        zones = [SRZone(**z) for z in p["zones"]]

        def setup(data):
            if data is None:
                return None
            data = dict(data)
            data["zone"] = zones[int(data.pop("zone_ref"))]
            return ActiveSetup(**data)

        archive = zones[: int(p["zone_count_archive"])]
        engine._live_v35_state = {
            "df": df, "zones": archive,
            "active_zones": [zones[int(k)] for k in p["active_zone_refs"]],
            "active_short": setup(p["active_short"]), "active_long": setup(p["active_long"]),
            "resistance_sequence": p["sequences"][0], "support_sequence": p["sequences"][1],
            "setup_sequence": p["sequences"][2],
        }
        for k, v in p["engine"].items():
            setattr(engine, k, v)
        engine._diagnostic_rows = list(p["diagnostic_rows"])
        engine._v96_exact_atr = PandasRollingMean.from_state(p["atr"])
        engine._v96_stream_ready = True
        engine.df = df
        if len(df) != int(engine._v96_stream_len):
            raise ValueError("V35_SNAPSHOT_ROWCOUNT_MISMATCH")
        self.engine = engine
        return self


# ---------------------------------------------------------------------------
# Windowed exact parent
# ---------------------------------------------------------------------------
class V932WindowedExactParent:
    """Bounded-memory, frozen-source V9.32 parent evaluated one closed candle at a time."""

    # V2: positional-ID relabel accounts for the source's leading M5 trim
    # (window trim vs full-history trim); snapshot carries ``full_trim``.
    VERSION = "V932_WINDOWED_EXACT_PARENT_V2"
    DEFAULT_WINDOW_BARS = 6_000
    MIN_WINDOW_BARS = 6_000
    # Audited by the extended-parity tool: the frozen V9.32 source is evaluated
    # on a bounded candle window per closed candle (cost independent of history
    # length); only V3.5 - whose memory is unbounded - is a retained stream.
    PARENT_EVALUATION_SCOPE = "BOUNDED_WINDOW"
    PARENT_REPLAYS_FULL_HISTORY_ON_EACH_CANDLE = False

    def __init__(self, window_bars: int | None = None, **parent_params: Any):
        self.window_bars = int(window_bars or self.DEFAULT_WINDOW_BARS)
        if self.window_bars < self.MIN_WINDOW_BARS:
            raise ValueError("V932_WINDOW_BELOW_VALIDATED_MINIMUM")
        self.parent_params = dict(parent_params)
        self.v35 = BoundedV35Stream()
        self.candles: deque[tuple] = deque(maxlen=self.window_bars)
        self.ledger: deque[tuple] = deque(maxlen=self.window_bars)
        self.abs_index = -1          # frame-absolute row number of the last processed candle
        self.full_trim = 0           # source_m5_trim() of the Mode A history (ID origin)
        self.ready = False
        self.last_seconds: dict[str, float] = {}

    def retained_state_sizes(self) -> dict[str, int]:
        """Bounded-memory evidence: rows/zones actually retained right now."""
        engine = self.v35.engine
        state = engine._live_v35_state if engine is not None else None
        return {
            "parent_window_rows": len(self.candles),
            "parent_ledger_rows": len(self.ledger),
            "v35_frame_rows": len(state["df"]) if state else 0,
            "v35_zone_archive": len(state["zones"]) if state else 0,
        }

    # -- helpers ---------------------------------------------------------------
    def _run_parent(self, frame: pd.DataFrame, ledger: pd.DataFrame) -> pd.DataFrame:
        parent = V932_FilterOnly_Research(frame, **self.parent_params)
        parent._v932_cached_hor_history = ledger
        token = _MEMO.set({})
        try:
            out = parent.generate()
        finally:
            _MEMO.reset(token)
        if len(out) != len(frame):
            raise RuntimeError("V932_PARENT_OUTPUT_LENGTH_MISMATCH")
        return out

    @staticmethod
    def _ledger_tuple(row: Mapping[str, Any]) -> tuple:
        reason = row.get("signal_reason")
        return (pd.Timestamp(row["Date"]),
                int(row["Position"]) if pd.notna(row["Position"]) else 0,
                float(row["strategy_stop_loss"]) if pd.notna(row["strategy_stop_loss"]) else float("nan"),
                float(row["strategy_target"]) if pd.notna(row["strategy_target"]) else float("nan"),
                reason if isinstance(reason, str) else None)

    # -- lifecycle ---------------------------------------------------------------
    def warmup(self, history: pd.DataFrame) -> pd.DataFrame:
        """Full-history batch (Mode A semantics) + retained state for Mode B."""
        if self.ready:
            raise RuntimeError("V932_WINDOWED_ALREADY_WARM")
        frame = history[["Date", "Open", "High", "Low", "Close", "Volume"]].copy().reset_index(drop=True)
        t0 = time.perf_counter()
        ledger = self.v35.warmup(frame)
        t1 = time.perf_counter()
        hor = ledger[["Date", *LEDGER_COLUMNS]].reset_index(drop=True)
        out = self._run_parent(frame, hor)
        t2 = time.perf_counter()
        tail = frame.iloc[-self.window_bars:]
        self.candles.extend(tail.itertuples(index=False, name=None))
        self.ledger.extend(self._ledger_tuple(r) for r in hor.iloc[-self.window_bars:].to_dict("records"))
        self.abs_index = len(frame) - 1
        self.full_trim = source_m5_trim(frame["Date"])
        self.ready = True
        self.last_seconds = {"v35_warmup": t1 - t0, "parent_warmup": t2 - t1}
        return out.reset_index(drop=True)

    def on_closed_bar(self, candle: Mapping[str, Any]) -> dict[str, Any]:
        if not self.ready:
            raise RuntimeError("V932_WINDOWED_NOT_WARM")
        ts = pd.Timestamp(candle["Date"])
        last_ts = self.candles[-1][0]
        if ts <= last_ts:
            raise ValueError("V932_WINDOWED_NON_ADVANCING_CANDLE")
        if (ts - last_ts) % M5 != pd.Timedelta(0):
            raise ValueError("V932_WINDOWED_INVALID_M5_INTERVAL")
        t0 = time.perf_counter()
        hor_row = self.v35.advance(candle)
        t1 = time.perf_counter()
        bar = (ts, float(candle["Open"]), float(candle["High"]), float(candle["Low"]),
               float(candle["Close"]), float(candle.get("Volume", 0.0) or 0.0))
        self.candles.append(bar)
        self.ledger.append(self._ledger_tuple(hor_row))
        self.abs_index += 1
        result = self.evaluate_right_edge(list(self.candles), list(self.ledger), self.abs_index)
        t2 = time.perf_counter()
        self.last_seconds = {"v35": t1 - t0, "parent_window": t2 - t1}
        return {"Date": ts, "Open": bar[1], "High": bar[2], "Low": bar[3], "Close": bar[4], "Volume": bar[5], **result}

    def evaluate_right_edge(self, candles: list[tuple], ledger_rows: list[tuple], abs_index_last: int) -> dict[str, Any]:
        """Evaluate the newest candle of a bounded window exactly as full history would.

        ``candles``: (Date, O, H, L, C, V) tuples, oldest first, newest last.
        ``ledger_rows``: matching V3.5 ledger tuples (Date, Position, SL, TP, reason).
        ``abs_index_last``: frame-absolute row number of the newest candle.
        """
        ts, close = candles[-1][0], candles[-1][4]
        pad_ts = ts + M5
        frame = pd.DataFrame(candles + [(pad_ts, close, close, close, close, 0.0)], columns=["Date", *CANDLE_COLUMNS])
        ledger = pd.DataFrame(ledger_rows + [(pad_ts, 0, float("nan"), float("nan"), None)],
                              columns=["Date", *LEDGER_COLUMNS])
        ledger["signal_reason"] = ledger["signal_reason"].astype(object).where(ledger["signal_reason"].notna(), pd.NA)
        out = self._run_parent(frame, ledger)
        row = out.iloc[-2]
        if pd.Timestamp(row["Date"]) != ts:
            raise RuntimeError("V932_WINDOWED_ROW_ALIGNMENT_ERROR")
        # Window row r -> trimmed-window ID r - window_trim; full-history ID of
        # the same candle is (first_abs + r) - full_trim.
        window_trim = source_m5_trim(c[0] for c in candles)
        offset = abs_index_last - (len(candles) - 1) + window_trim - self.full_trim
        reason = row.get("signal_reason", "")
        reason = relabel_positional_ids(reason if isinstance(reason, str) else "", offset)
        pos = int(row["Position"]) if pd.notna(row["Position"]) else 0
        return {
            "Position": pos,
            "strategy_stop_loss": float(row["strategy_stop_loss"]) if pos and pd.notna(row["strategy_stop_loss"]) else float("nan"),
            "strategy_target": float(row["strategy_target"]) if pos and pd.notna(row["strategy_target"]) else float("nan"),
            "signal_reason": reason if pos else "",
            "v432_source": str(row.get("v432_source", "") or ""),
        }

    # -- snapshot ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        if not self.ready:
            raise RuntimeError("V932_WINDOWED_NOT_WARM")
        c = np.array([[b[1], b[2], b[3], b[4], b[5]] for b in self.candles], dtype="<f8")
        t = np.array([b[0].value for b in self.candles], dtype="<i8")
        lp = np.array([r[1] for r in self.ledger], dtype="<i1")
        lf = np.array([[r[2], r[3]] for r in self.ledger], dtype="<f8")
        lt = np.array([r[0].value for r in self.ledger], dtype="<i8")
        reasons = {str(k): r[4] for k, r in enumerate(self.ledger) if r[4] is not None}
        blob = b"".join([t.tobytes(), c.tobytes(), lt.tobytes(), lp.tobytes(), lf.tobytes()])
        packed = zlib.compress(blob, 6)
        return {
            "version": self.VERSION, "window_bars": self.window_bars,
            "params_sha256": hashlib.sha256(json.dumps(self.parent_params, sort_keys=True, default=str).encode()).hexdigest(),
            "abs_index": int(self.abs_index), "full_trim": int(self.full_trim), "rows": int(len(self.candles)),
            "arrays_zlib_b64": base64.b64encode(packed).decode("ascii"),
            "arrays_sha256": hashlib.sha256(blob).hexdigest(),
            "ledger_reasons": reasons,
            "v35": self.v35.snapshot(),
        }

    def restore(self, snap: Mapping[str, Any]) -> "V932WindowedExactParent":
        if snap.get("version") != self.VERSION or int(snap.get("window_bars", -1)) != self.window_bars:
            raise ValueError("V932_WINDOWED_SNAPSHOT_SCHEMA_MISMATCH")
        params_sha = hashlib.sha256(json.dumps(self.parent_params, sort_keys=True, default=str).encode()).hexdigest()
        if snap.get("params_sha256") != params_sha:
            raise ValueError("V932_WINDOWED_SNAPSHOT_PARAMS_MISMATCH")
        blob = zlib.decompress(base64.b64decode(snap["arrays_zlib_b64"], validate=True))
        if hashlib.sha256(blob).hexdigest() != snap.get("arrays_sha256"):
            raise ValueError("V932_WINDOWED_SNAPSHOT_HASH_MISMATCH")
        n = int(snap["rows"])
        sizes = [8 * n, 40 * n, 8 * n, n, 16 * n]
        if sum(sizes) != len(blob):
            raise ValueError("V932_WINDOWED_SNAPSHOT_SIZE_MISMATCH")
        parts, pos = [], 0
        for size in sizes:
            parts.append(blob[pos:pos + size]); pos += size
        t = np.frombuffer(parts[0], dtype="<i8"); c = np.frombuffer(parts[1], dtype="<f8").reshape(n, 5)
        lt = np.frombuffer(parts[2], dtype="<i8"); lp = np.frombuffer(parts[3], dtype="<i1")
        lf = np.frombuffer(parts[4], dtype="<f8").reshape(n, 2)
        reasons = snap.get("ledger_reasons") or {}
        self.candles = deque(((pd.Timestamp(int(t[k])), *map(float, c[k])) for k in range(n)), maxlen=self.window_bars)
        self.ledger = deque(((pd.Timestamp(int(lt[k])), int(lp[k]), float(lf[k, 0]), float(lf[k, 1]), reasons.get(str(k))) for k in range(n)), maxlen=self.window_bars)
        self.abs_index = int(snap["abs_index"])
        self.full_trim = int(snap["full_trim"])
        self.v35 = BoundedV35Stream().restore(snap["v35"])
        self.ready = True
        return self


__all__ = ["V932WindowedExactParent", "BoundedV35Stream", "relabel_positional_ids"]
