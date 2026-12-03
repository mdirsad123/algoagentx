"""Causal, bounded-state N8/RM1 shadow filter for V9.6 research.

Unlike the legacy batch reducer, this state machine never uses a candle's
completed High/Low to retroactively decide whether a different trade could
have entered at that candle's Open. A signal is assessed at its own candle
close using only completed eligible-trade R values then known. It is queued
for the next candle open. If a shadow position was already open at that next
open, the queued signal is skipped even if that existing position exits later
inside the candle. Entry-bar exits are intentionally not processed; later bars
use STOP_FIRST. This is a new causal execution definition, not exact parity
with the legacy batch N8/RM1 output.

This module is a filter-state component only. It requires a parent signal row
for each completed candle and does not implement the V9.32/V9.42 parent.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
from typing import Any, Mapping
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY = ZoneInfo("America/New_York")


def _utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _finite(mapping: Mapping[str, Any], key: str) -> float:
    value = float(mapping[key])
    if not isfinite(value):
        raise ValueError(f"V96_N8_CAUSAL_NONFINITE_{key.upper()}")
    return value


def _fingerprint(bar: Mapping[str, Any], signal: Mapping[str, Any]) -> str:
    value = {
        "Date": _utc(bar.get("Date", bar.get("candle_time"))).isoformat(),
        "Open": _finite(bar, "Open"), "High": _finite(bar, "High"),
        "Low": _finite(bar, "Low"), "Close": _finite(bar, "Close"),
        "Volume": float(bar.get("Volume", bar.get("volume", 0.0))),
        "Position": int(float(signal.get("Position", 0) or 0)),
        "SL": signal.get("strategy_stop_loss"), "TP": signal.get("strategy_target"),
    }
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class _Trade:
    side: int
    entry_price: float
    stop: float
    target: float
    risk: float
    entry_index: int
    eligible: bool
    vetoed: bool
    signal_time: str
    entry_time: str


@dataclass
class _Pending:
    side: int
    stop: float
    target: float
    eligible: bool
    vetoed: bool
    signal_time: str
    signal_reason: str


class V96N8RM1CausalState:
    VERSION = "V96_N8_RM1_CAUSAL_STATE_V1"

    def __init__(self, lookback: int = 8, threshold_r: float = -1.0,
                 target_rr: float = 2.0, minimum_history_bars: int = 80_000):
        self.lookback = int(lookback)
        self.threshold_r = float(threshold_r)
        self.target_rr = float(target_rr)
        self.minimum_history_bars = int(minimum_history_bars)
        if self.lookback < 1 or self.target_rr <= 0 or self.minimum_history_bars < 2:
            raise ValueError("V96_N8_CAUSAL_INVALID_CONFIGURATION")
        self._reset()

    def _reset(self) -> None:
        self.last_ts: datetime | None = None
        self.bar_index = -1
        self.history: deque[float] = deque(maxlen=self.lookback)
        self.active: _Trade | None = None
        self.pending: _Pending | None = None
        self.last_fingerprint: str | None = None
        self.shadow_entries = 0
        self.shadow_completions = 0
        self.eligible_completions = 0
        self.eligible_signals = 0
        self.vetoed_signals = 0
        self.blocked_signals = 0
        self.invalid_next_open = 0
        self.stop_exits = 0
        self.target_exits = 0
        self.gap_count = 0
        self.veto_records: list[dict[str, Any]] = []
        self.completed: list[dict[str, Any]] = []

    @staticmethod
    def _eligible(signal_ts: datetime) -> bool:
        local = signal_ts.astimezone(NY)
        minute = local.hour * 60 + local.minute
        return 180 <= minute < 480

    @staticmethod
    def _bar_values(bar: Mapping[str, Any]):
        ts = _utc(bar.get("Date", bar.get("candle_time")))
        op = _finite(bar, "Open")
        hi = _finite(bar, "High")
        lo = _finite(bar, "Low")
        cl = _finite(bar, "Close")
        volume = float(bar.get("Volume", bar.get("volume", 0.0)))
        if not isfinite(volume) or volume < 0:
            raise ValueError("V96_N8_CAUSAL_INVALID_VOLUME")
        if hi < max(op, lo, cl) or lo > min(op, hi, cl):
            raise ValueError("V96_N8_CAUSAL_INVALID_OHLC_ENVELOPE")
        return ts, op, hi, lo, cl

    def _finish(self, bar_ts: datetime, high: float, low: float) -> dict[str, Any] | None:
        trade = self.active
        if trade is None or self.bar_index <= trade.entry_index:
            return None
        hit_sl = low <= trade.stop if trade.side > 0 else high >= trade.stop
        hit_tp = high >= trade.target if trade.side > 0 else low <= trade.target
        if not (hit_sl or hit_tp):
            return None
        reason = "SL" if hit_sl else "TP"  # STOP_FIRST if both hit
        price = trade.stop if hit_sl else trade.target
        realized_r = (price - trade.entry_price) * trade.side / trade.risk
        self.shadow_completions += 1
        if reason == "SL":
            self.stop_exits += 1
        else:
            self.target_exits += 1
        record = {
            "signal_time": trade.signal_time,
            "entry_time": trade.entry_time,
            "exit_time": bar_ts.isoformat(),
            "side": "LONG" if trade.side > 0 else "SHORT",
            "realized_r": float(realized_r),
            "eligible": bool(trade.eligible),
            "was_vetoed": bool(trade.vetoed),
            "exit_reason": reason,
        }
        if trade.eligible:
            self.history.append(float(realized_r))
            self.eligible_completions += 1
            self.completed.append(record)
            if len(self.completed) > 256:
                del self.completed[:-256]
        self.active = None
        return record

    def on_closed_bar(self, bar: Mapping[str, Any], parent_signal: Mapping[str, Any]) -> dict[str, Any]:
        """Process exactly one completed bar and its same-bar parent signal.

        The signal decision is made at this bar's close, using only completed
        shadow outcomes available by that close. It may be executed in the
        shadow path only at the next bar's Open.
        """
        ts, op, hi, lo, _cl = self._bar_values(bar)
        fp = _fingerprint(bar, parent_signal)
        if self.last_ts is not None:
            if ts == self.last_ts and fp == self.last_fingerprint:
                return {"status": "DUPLICATE", "Date": ts.isoformat(), "veto": False,
                        "Position": 0, "signal_reason": "V96_N8_CAUSAL_DUPLICATE_IGNORE"}
            if ts <= self.last_ts:
                raise ValueError("V96_N8_CAUSAL_OUT_OF_ORDER_OR_CONFLICTING_DUPLICATE")
            elapsed = (ts - self.last_ts).total_seconds()
            if elapsed < 300:
                raise ValueError("V96_N8_CAUSAL_SUB5MIN_BAR_INTERVAL")
            if elapsed > 300:
                self.gap_count += 1  # session/weekend gaps are permitted

        self.bar_index += 1
        had_position_at_open = self.active is not None
        entered_this_bar = False
        skipped_pending = False
        entry_record = None

        # At this bar's Open, a shadow position already active at the prior
        # close owns the slot. A later intrabar exit cannot retroactively free
        # the slot for a second entry at this same Open.
        pending = self.pending
        self.pending = None
        if pending is not None:
            if had_position_at_open:
                self.blocked_signals += 1
                skipped_pending = True
            else:
                invalid = ((pending.side > 0 and pending.stop >= op)
                           or (pending.side < 0 and pending.stop <= op))
                risk = abs(op - pending.stop)
                target = pending.target
                if not isfinite(target) or pending.side * (target - op) <= 0:
                    target = op + pending.side * self.target_rr * risk
                if invalid or not isfinite(risk) or risk <= 0:
                    self.invalid_next_open += 1
                else:
                    self.active = _Trade(
                        side=pending.side, entry_price=op, stop=pending.stop,
                        target=float(target), risk=float(risk), entry_index=self.bar_index,
                        eligible=pending.eligible, vetoed=pending.vetoed,
                        signal_time=pending.signal_time, entry_time=ts.isoformat(),
                    )
                    self.shadow_entries += 1
                    entered_this_bar = True
                    entry_record = {"entry_time": ts.isoformat(), "entry_price": op,
                                    "side": pending.side, "vetoed": pending.vetoed}

        # Only an already-open trade can be evaluated against this completed
        # candle's range. Entry-bar exit is excluded by the execution contract.
        closed = None
        if had_position_at_open:
            closed = self._finish(ts, hi, lo)

        side = int(float(parent_signal.get("Position", 0) or 0))
        if side not in (-1, 0, 1):
            raise ValueError("V96_N8_CAUSAL_POSITION_INVALID")
        stop_raw = parent_signal.get("strategy_stop_loss")
        target_raw = parent_signal.get("strategy_target")
        signal_ts = ts
        veto = False
        prior_sum = float(sum(self.history)) if len(self.history) >= self.lookback else None
        eligible = self._eligible(signal_ts)
        queued = False
        reason = str(parent_signal.get("signal_reason", "") or "")

        if side != 0:
            if self.active is not None:
                self.blocked_signals += 1
            else:
                try:
                    stop = float(stop_raw)
                except (TypeError, ValueError):
                    stop = float("nan")
                try:
                    target = float(target_raw)
                except (TypeError, ValueError):
                    target = float("nan")
                if not isfinite(stop):
                    self.invalid_next_open += 1
                else:
                    veto = bool(eligible and prior_sum is not None and prior_sum <= self.threshold_r)
                    if eligible:
                        self.eligible_signals += 1
                    if veto:
                        self.vetoed_signals += 1
                        self.veto_records.append({
                            "signal_time": ts.isoformat(),
                            "side": "LONG" if side > 0 else "SHORT",
                            "prior_8_completed_eligible_r": prior_sum,
                            "signal_reason": reason,
                        })
                        if len(self.veto_records) > 256:
                            del self.veto_records[:-256]
                    self.pending = _Pending(
                        side=side, stop=stop, target=target, eligible=eligible,
                        vetoed=veto, signal_time=ts.isoformat(), signal_reason=reason,
                    )
                    queued = True

        self.last_ts = ts
        self.last_fingerprint = fp
        return {
            "status": "PROCESSED", "Date": ts.isoformat(),
            "Position": 0 if veto else side,
            "strategy_stop_loss": float("nan") if veto else stop_raw,
            "strategy_target": float("nan") if veto else target_raw,
            "signal_reason": "" if veto else reason,
            "veto": bool(veto), "eligible": bool(eligible),
            "prior_8_eligible_completed_r": prior_sum,
            "pending_for_next_open": queued,
            "pending_skipped_due_to_open_position": skipped_pending,
            "entered_shadow_trade": entered_this_bar,
            "entry": entry_record, "closed_trade": closed,
            "shadow_position_open": self.active is not None,
        }

    def initialize(self, history: Any, parent_signals: Any, context: Any = None):
        bars = history.to_dict("records") if hasattr(history, "to_dict") else list(history)
        signals = parent_signals.to_dict("records") if hasattr(parent_signals, "to_dict") else list(parent_signals)
        if len(bars) != len(signals):
            raise ValueError("V96_N8_CAUSAL_HISTORY_SIGNAL_LENGTH_MISMATCH")
        if len(bars) < self.minimum_history_bars:
            raise ValueError(f"V96_N8_CAUSAL_REQUIRES_{self.minimum_history_bars}_BARS")
        self._reset()
        previous = None
        for bar, sig in zip(bars, signals):
            ts, *_ = self._bar_values(bar)
            if previous is not None and ts <= previous:
                raise ValueError("V96_N8_CAUSAL_HISTORY_NOT_ASCENDING")
            if previous is not None and (ts - previous).total_seconds() < 300:
                raise ValueError("V96_N8_CAUSAL_HISTORY_SUB5MIN_INTERVAL")
            self.on_closed_bar(bar, sig)
            previous = ts
        return self

    def snapshot(self) -> dict[str, Any]:
        if self.last_ts is None:
            raise ValueError("V96_N8_CAUSAL_NOT_INITIALIZED")
        return {
            "version": self.VERSION,
            "config": {"lookback": self.lookback, "threshold_r": self.threshold_r,
                       "target_rr": self.target_rr, "minimum_history_bars": self.minimum_history_bars},
            "last_ts": self.last_ts.isoformat(), "bar_index": self.bar_index,
            "last_fingerprint": self.last_fingerprint,
            "history": list(self.history),
            "active": asdict(self.active) if self.active else None,
            "pending": ({**asdict(self.pending), "target": (float(self.pending.target) if isfinite(float(self.pending.target)) else None)} if self.pending else None),
            "counters": {k: getattr(self, k) for k in (
                "shadow_entries", "shadow_completions", "eligible_completions",
                "eligible_signals", "vetoed_signals", "blocked_signals",
                "invalid_next_open", "stop_exits", "target_exits", "gap_count")},
            "veto_records": list(self.veto_records[-256:]),
            "completed": list(self.completed[-256:]),
        }

    def restore(self, snapshot: Mapping[str, Any], context: Any = None):
        if snapshot.get("version") != self.VERSION:
            raise ValueError("V96_N8_CAUSAL_SNAPSHOT_VERSION_MISMATCH")
        expected = {"lookback": self.lookback, "threshold_r": self.threshold_r,
                    "target_rr": self.target_rr, "minimum_history_bars": self.minimum_history_bars}
        if snapshot.get("config") != expected:
            raise ValueError("V96_N8_CAUSAL_SNAPSHOT_CONFIG_MISMATCH")
        self._reset()
        self.last_ts = _utc(snapshot["last_ts"])
        self.bar_index = int(snapshot["bar_index"])
        self.last_fingerprint = snapshot.get("last_fingerprint")
        values = [float(v) for v in snapshot.get("history", [])]
        if len(values) > self.lookback or not all(isfinite(v) for v in values):
            raise ValueError("V96_N8_CAUSAL_SNAPSHOT_HISTORY_INVALID")
        self.history.extend(values)
        self.active = _Trade(**snapshot["active"]) if snapshot.get("active") else None
        if snapshot.get("pending"):
            pending_data = dict(snapshot["pending"])
            if pending_data.get("target") is None:
                pending_data["target"] = float("nan")
            self.pending = _Pending(**pending_data)
        else:
            self.pending = None
        counters = snapshot.get("counters", {})
        for key in ("shadow_entries", "shadow_completions", "eligible_completions", "eligible_signals",
                    "vetoed_signals", "blocked_signals", "invalid_next_open", "stop_exits", "target_exits", "gap_count"):
            val = int(counters.get(key, 0))
            if val < 0:
                raise ValueError("V96_N8_CAUSAL_SNAPSHOT_COUNTER_INVALID")
            setattr(self, key, val)
        self.veto_records = list(snapshot.get("veto_records", []))[-256:]
        self.completed = list(snapshot.get("completed", []))[-256:]
        return self

    def diagnostics(self) -> dict[str, Any]:
        return {
            "version": self.VERSION, "last_timestamp": self.last_ts.isoformat() if self.last_ts else None,
            "shadow_entries": self.shadow_entries, "shadow_completions": self.shadow_completions,
            "eligible_completions": self.eligible_completions, "eligible_signals": self.eligible_signals,
            "vetoed_signals": self.vetoed_signals, "blocked_signals": self.blocked_signals,
            "invalid_next_open": self.invalid_next_open, "stop_exits": self.stop_exits,
            "target_exits": self.target_exits, "gap_count": self.gap_count,
            "pending": ({**asdict(self.pending), "target": (float(self.pending.target) if isfinite(float(self.pending.target)) else None)} if self.pending else None),
            "active": asdict(self.active) if self.active else None,
        }
