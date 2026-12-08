"""Sandbox child process. Never import this module from the API or a worker.

Started by ``executor.run_sandbox`` as ``python -I -B runner.py`` with a scrubbed
environment, an empty temporary working directory and OS resource limits.

Protocol: one JSON request on stdin, one JSON response on the ORIGINAL stdout.
Before any user code is loaded, file descriptor 1 is redirected to stderr, so
nothing the strategy does can corrupt or forge the response. Numeric arrays are
exchanged as base64 little-endian buffers (never pickle).

Modes:
  verify   - backtest-compatibility checks against controlled OHLCV data
  signals  - run generate() on the engine's frame and return signal columns
"""
from __future__ import annotations

import base64
import inspect
import json
import os
import sys
import time
import traceback
from pathlib import Path

def _apply_limits(argv: list[str]) -> bool:
    """Lower this process's hard limits before anything else runs. POSIX only."""
    try:
        import resource
    except ImportError:
        return False
    opts = dict(zip(argv[1::2], argv[2::2]))
    memory = int(opts.get("--memory-mb", "1024")) * 1024 * 1024
    cpu = int(opts.get("--cpu-s", "90"))
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return True


RLIMITS_APPLIED = _apply_limits(sys.argv)

API_ROOT = Path(__file__).resolve().parents[3]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

# Take ownership of the response channel before importing anything heavy.
_RESPONSE = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)
sys.stdout = sys.stderr

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

MAX_REQUEST_BYTES = 512 * 1024 * 1024
SIGNAL_COLUMNS_OPTIONAL = ("strategy_stop_loss", "strategy_target")
REQUIRED_ENGINE_COLUMNS = ("Date", "Open", "High", "Low", "Close")


# --------------------------------------------------------------------------- helpers

def _user_error(exc: BaseException) -> str:
    """Exception text plus line numbers inside the user's source only (no host paths)."""
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "<dynamic_strategy>"]
    where = f" (line {frames[-1].lineno}, in {frames[-1].name})" if frames else ""
    message = str(exc).replace(str(API_ROOT), "<app>")
    return f"{type(exc).__name__}: {message[:600]}{where}"


def _encode(array: np.ndarray, dtype: str) -> str:
    return base64.b64encode(np.ascontiguousarray(array, dtype=dtype).tobytes()).decode("ascii")


def _decode(payload: str, dtype: str) -> np.ndarray:
    return np.frombuffer(base64.b64decode(payload), dtype=dtype)


def _load(source_code: str):
    from app.services.dynamic_strategy_loader import load_dynamic_strategy_class
    return load_dynamic_strategy_class(source_code)


def _filter_params(klass, params: dict) -> dict:
    from app.services.dynamic_strategy_loader import _filter_init_params
    return _filter_init_params(klass, params)


def _generate(klass, df: pd.DataFrame, params: dict):
    instance = klass(df.copy(), **_filter_params(klass, params))
    return instance.generate()


def _synthetic_ohlcv(bars: int, seed: int, *, gaps: bool = False, zero_volume: bool = False) -> pd.DataFrame:
    """Deterministic 15m candles with trend-up, range, trend-down and volatility-spike regimes."""
    rng = np.random.default_rng(seed)
    regime = np.repeat([0.08, 0.0, -0.08, 0.0], int(np.ceil(bars / 4)))[:bars]
    vol = np.where(np.arange(bars) % 400 > 360, 1.6, 0.5)
    close = 1000 + np.cumsum(regime + rng.normal(0, vol, bars))
    open_ = np.r_[close[0], close[:-1]] + rng.normal(0, 0.1, bars)
    high = np.maximum(open_, close) + rng.uniform(0.05, 1.0, bars)
    low = np.minimum(open_, close) - rng.uniform(0.05, 1.0, bars)
    volume = np.zeros(bars) if zero_volume else rng.integers(100, 10_000, bars).astype(float)
    df = pd.DataFrame({
        "Date": pd.date_range("2025-01-06 00:00", periods=bars, freq="15min"),
        "Open": open_, "High": high, "Low": low, "Close": close, "Volume": volume,
    })
    if gaps:
        keep = rng.random(bars) > 0.07  # drop ~7% of candles: missing data / session gaps
        keep[:2] = True
        df = df[keep].reset_index(drop=True)
    return df


def _validate_output(out, source: pd.DataFrame) -> tuple[list[str], list[str], pd.Series | None]:
    """Same acceptance rules the engine applies, made explicit. Returns (errors, warnings, position)."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(out, pd.DataFrame):
        return [f"generate() must return a pandas DataFrame, got {type(out).__name__}."], warnings, None
    if len(out) != len(source):
        errors.append(f"generate() returned {len(out)} rows for {len(source)} input candles. Keep every input row, in order.")
    missing = [c for c in REQUIRED_ENGINE_COLUMNS if c not in out.columns]
    if missing:
        errors.append(f"Returned DataFrame dropped required columns: {', '.join(missing)}.")
    if "Position" not in out.columns:
        errors.append("Returned DataFrame has no 'Position' column.")
        return errors, warnings, None
    raw = out["Position"]
    numeric = pd.to_numeric(raw, errors="coerce")
    non_numeric = int((numeric.isna() & raw.notna()).sum())
    if non_numeric:
        errors.append(f"Position contains {non_numeric} non-numeric value(s). Use only 1, -1 or 0.")
    nan_count = int(raw.isna().sum())
    if nan_count:
        warnings.append(f"Position contains {nan_count} missing value(s); the engine treats them as 0 (no entry). Use fillna(0).")
    finite = numeric.dropna()
    fractional = int((finite != finite.round()).sum())
    if fractional:
        errors.append(f"Position contains {fractional} fractional value(s). Signals must be whole numbers 1, -1 or 0.")
    invalid = sorted({float(v) for v in finite.round().unique() if v not in (-1, 0, 1)})
    if invalid:
        errors.append(f"Position contains unsupported value(s) {invalid[:5]}. Use only 1 (long), -1 (short) or 0.")
    if len(out) == len(source) and not errors:
        for column in ("Open", "High", "Low", "Close"):
            if column in out.columns and not np.allclose(pd.to_numeric(out[column], errors="coerce").values, source[column].values, equal_nan=True):
                warnings.append(f"generate() modified the input '{column}' column. The engine fills trades from the returned prices; do not overwrite OHLC.")
                break
    for column in SIGNAL_COLUMNS_OPTIONAL:
        if column in out.columns and pd.to_numeric(out[column], errors="coerce").notna().sum() < out[column].notna().sum():
            warnings.append(f"'{column}' contains non-numeric values; they are ignored.")
    position = numeric.fillna(0).round().astype(int) if not errors else None
    return errors, warnings, position


# --------------------------------------------------------------------------- verify

def _check(checks: list, check_id: str, label: str, status: str, detail: str | None = None) -> None:
    checks.append({"id": check_id, "label": label, "status": status, "detail": detail})


def verify(request: dict) -> dict:
    from app.services.dynamic_strategy_loader import DynamicStrategyLoadError, DynamicStrategySecurityError

    source = str(request.get("source_code") or "")
    params = request.get("strategy_params") or {}
    runtime_config = request.get("runtime_config") or {}
    checks: list[dict] = []
    stats: dict = {}

    def done() -> dict:
        errors = [f"{c['label']}: {c['detail']}" if c.get("detail") else c["label"] for c in checks if c["status"] == "fail"]
        warnings = [f"{c['label']}: {c['detail']}" if c.get("detail") else c["label"] for c in checks if c["status"] == "warn"]
        return {"ok": True, "passed": not errors, "checks": checks, "errors": errors, "warnings": warnings, "stats": stats}

    # 1. Syntax
    import ast
    try:
        ast.parse(source)
        _check(checks, "syntax", "Python syntax", "pass")
    except SyntaxError as exc:
        _check(checks, "syntax", "Python syntax", "fail", f"line {exc.lineno}: {exc.msg}")
        return done()

    # 2-3. Sandbox policy + strategy class (exact loader used by the backtest engine)
    try:
        klass = _load(source)
        _check(checks, "policy", "Imports and language features", "pass")
        _check(checks, "class", "Strategy class", "pass", f"Using class '{klass.__name__}'.")
    except DynamicStrategySecurityError as exc:
        _check(checks, "policy", "Imports and language features", "fail", str(exc))
        return done()
    except DynamicStrategyLoadError as exc:
        _check(checks, "policy", "Imports and language features", "pass")
        _check(checks, "class", "Strategy class", "fail", str(exc))
        return done()
    except Exception as exc:  # module-level code raised while defining the class
        _check(checks, "class", "Strategy class", "fail", _user_error(exc))
        return done()

    # 4. Constructor compatibility
    try:
        signature = inspect.signature(klass.__init__)
        positional = [p for p in signature.parameters.values() if p.name != "self" and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        has_varargs = any(p.kind == p.VAR_POSITIONAL for p in signature.parameters.values())
        if not positional and not has_varargs:
            raise TypeError("__init__ must accept the candle DataFrame as its first argument: def __init__(self, df, ...)")
        filtered = _filter_params(klass, params)
        required = [
            p.name for p in positional[1:]
            if p.default is inspect.Parameter.empty and p.name not in filtered
        ] + [
            p.name for p in signature.parameters.values()
            if p.kind == p.KEYWORD_ONLY and p.default is inspect.Parameter.empty and p.name not in filtered
        ]
        if required:
            raise TypeError(f"constructor arguments without defaults: {', '.join(required)}. Give every parameter a default value.")
        dropped = sorted(set(params) - set(filtered))
        detail = f"Accepts df and {len(filtered)} parameter(s)."
        if dropped:
            _check(checks, "constructor", "Constructor compatibility", "warn",
                   f"Stored parameters not accepted by __init__ will be ignored: {', '.join(dropped[:8])}.")
        else:
            _check(checks, "constructor", "Constructor compatibility", "pass", detail)
    except (TypeError, ValueError) as exc:
        _check(checks, "constructor", "Constructor compatibility", "fail", str(exc))
        return done()

    # 5-7. Execute on controlled OHLCV and validate the output contract
    main = _synthetic_ohlcv(2000, seed=11)
    try:
        started = time.perf_counter()
        out = _generate(klass, main, params)
        stats["generate_ms_2000_bars"] = round((time.perf_counter() - started) * 1000, 1)
        _check(checks, "generate", "generate() runs on test candles", "pass", f"2,000 candles in {stats['generate_ms_2000_bars']} ms.")
    except MemoryError:
        _check(checks, "generate", "generate() runs on test candles", "fail", "Exceeded the sandbox memory limit.")
        return done()
    except Exception as exc:
        _check(checks, "generate", "generate() runs on test candles", "fail", _user_error(exc))
        return done()

    errors, warnings, position = _validate_output(out, main)
    if errors:
        _check(checks, "output", "Output format and signal values", "fail", " ".join(errors))
        return done()
    _check(checks, "output", "Output format and signal values", "warn" if warnings else "pass", " ".join(warnings) or "Position is integer 1 / -1 / 0 for every candle.")
    stats["long_signals"] = int((position == 1).sum())
    stats["short_signals"] = int((position == -1).sum())
    if stats["long_signals"] + stats["short_signals"] == 0:
        _check(checks, "signals", "Signals produced", "warn", "No entry signals on 2,000 varied test candles. Check your conditions and warm-up.")
    else:
        _check(checks, "signals", "Signals produced", "pass", f"{stats['long_signals']} long / {stats['short_signals']} short on test candles.")
    if stats["generate_ms_2000_bars"] > 10_000:
        _check(checks, "performance", "Performance", "warn", "generate() is slow; long backtests may hit the time limit.")

    # 8. Insufficient warm-up data
    problems = []
    for bars in (1, 5, 30):
        try:
            tiny = _synthetic_ohlcv(bars, seed=3)
            e, _, _ = _validate_output(_generate(klass, tiny, params), tiny)
            if e:
                problems.append(f"{bars} candle(s): {e[0]}")
        except Exception as exc:
            problems.append(f"{bars} candle(s): {_user_error(exc)}")
    _check(checks, "warmup", "Short history (warm-up) handling", "fail" if problems else "pass",
           " ".join(problems) if problems else "Runs on 1, 5 and 30 candles without errors.")
    if problems:
        return done()

    # 9. Missing data: gaps in time and zero volume
    try:
        gappy = _synthetic_ohlcv(800, seed=5, gaps=True, zero_volume=True)
        e, _, _ = _validate_output(_generate(klass, gappy, params), gappy)
        _check(checks, "missing_data", "Gaps and zero volume", "fail" if e else "pass", e[0] if e else "Handles missing candles and zero volume.")
        if e:
            return done()
    except Exception as exc:
        _check(checks, "missing_data", "Gaps and zero volume", "fail", _user_error(exc))
        return done()

    # 10. Determinism and look-ahead (warnings: they do not break the engine contract)
    try:
        again = _validate_output(_generate(klass, main, params), main)[2]
        if again is None or not np.array_equal(again.values, position.values):
            _check(checks, "determinism", "Deterministic output", "warn", "Two runs on identical data produced different signals.")
        changed_at = []
        for cut in (700, 1300):
            part = _validate_output(_generate(klass, main.iloc[:cut].copy(), params), main.iloc[:cut])[2]
            if part is None or not np.array_equal(part.values, position.values[:cut]):
                changed_at.append(cut)
        if changed_at:
            _check(checks, "lookahead", "No future data (look-ahead)", "warn",
                   "Signals on earlier candles changed when later candles were removed, which suggests the strategy reads future data "
                   "(negative shift, centered windows, full-history statistics).")
        else:
            _check(checks, "lookahead", "No future data (look-ahead)", "pass", "Earlier signals are unchanged when later candles are removed.")
    except Exception as exc:
        _check(checks, "lookahead", "No future data (look-ahead)", "warn", f"Could not complete: {_user_error(exc)}")

    # 11. Standard backtest engine compatibility (same engine as real backtests)
    try:
        from app.services.trading.runtime_config_service import resolve_runtime_config, validate_runtime_config
        from engine.backtest_engine import BacktestParams, run_backtest_engine

        class _Row:
            default_runtime_config = runtime_config
        config = resolve_runtime_config(strategy=_Row())
        config["risk"]["initial_capital"] = 10_000
        validation = validate_runtime_config(config)
        if not validation.get("valid"):
            _check(checks, "runtime_config", "Default risk & exit settings", "fail", "; ".join(validation.get("errors") or []))
            return done()
        spec = {"quantity_mode": "SHARES", "tick_size": 0.01, "min_quantity": 1, "quantity_step": 1, "account_currency": "USD", "currency_symbol": "$"}
        params_engine = BacktestParams(
            initial_capital=10_000, runtime_config=config, instrument_spec=spec,
            rr_ratio=float(config["sl_tp"]["rr_ratio"]),
        )
        result = run_backtest_engine(main, klass, dict(params), params_engine)
        stats["engine_trades"] = int(getattr(result, "total_trades", 0) or 0)
        _check(checks, "engine", "Standard backtest engine", "pass", f"Completed a test backtest with {stats['engine_trades']} trade(s).")
    except Exception as exc:
        _check(checks, "engine", "Standard backtest engine", "fail", _user_error(exc))
    return done()


# --------------------------------------------------------------------------- signals

def signals(request: dict) -> dict:
    frame = request["frame"]
    length = int(frame["length"])
    columns: dict = {}
    for name, payload in frame["columns"].items():
        columns[name] = _decode(payload, "<f8")
    dates = pd.to_datetime(_decode(frame["date_ns"], "<i8"), unit="ns", utc=bool(frame.get("tz")))
    if frame.get("tz"):
        dates = dates.tz_convert(frame["tz"])
    df = pd.DataFrame({"Date": dates, **columns})
    df = df[["Date", *[c for c in frame["column_order"] if c in columns]]]
    if len(df) != length:
        return {"ok": False, "error": "Frame decoding failed."}
    try:
        klass = _load(str(request.get("source_code") or ""))
        out = _generate(klass, df, request.get("strategy_params") or {})
    except MemoryError:
        return {"ok": False, "error": "Strategy exceeded the sandbox memory limit."}
    except Exception as exc:
        return {"ok": False, "error": _user_error(exc)}
    errors, _, position = _validate_output(out, df)
    if errors:
        return {"ok": False, "error": " ".join(errors)}
    response = {"ok": True, "length": length, "position": _encode(position.values, "<i1")}
    for column in SIGNAL_COLUMNS_OPTIONAL:
        if column in out.columns:
            response[column] = _encode(pd.to_numeric(out[column], errors="coerce").values, "<f8")
    if "signal_reason" in out.columns:
        reasons = out["signal_reason"]
        response["signal_reason"] = [None if pd.isna(v) else str(v)[:300] for v in reasons.tolist()]
    return response


# --------------------------------------------------------------------------- main

def _require_seccomp(argv: list[str]) -> bool:
    opts = dict(zip(argv[1::2], argv[2::2]))
    return str(opts.get("--require-seccomp", "0")) == "1"


SECCOMP_APPLIED = False


def _lock_down() -> str | None:
    """Install the kernel syscall filter before any user code is loaded.

    Returns an error message when isolation is required but could not be applied
    (the request is then refused without executing anything)."""
    global SECCOMP_APPLIED
    try:
        from app.services.strategy_sandbox import seccomp
        seccomp.install()
        SECCOMP_APPLIED = True
        return None
    except Exception as exc:  # noqa: BLE001
        if _require_seccomp(sys.argv):
            return f"Sandbox isolation unavailable ({type(exc).__name__}); strategy was not executed."
        return None


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            response = {"ok": False, "error": "Sandbox request too large."}
        else:
            request = json.loads(raw)
            mode = request.get("mode")
            # Pre-import the loader while the process is still unrestricted, then lock down.
            import app.services.dynamic_strategy_loader  # noqa: F401
            lockdown_error = _lock_down()
            if lockdown_error:
                response = {"ok": False, "error": lockdown_error, "code": "isolation_unavailable"}
            else:
                response = verify(request) if mode == "verify" else signals(request) if mode == "signals" else {"ok": False, "error": "Unknown mode."}
    except MemoryError:
        response = {"ok": False, "error": "Strategy exceeded the sandbox memory limit."}
    except BaseException as exc:  # noqa: BLE001 - every failure must produce a response
        response = {"ok": False, "error": f"Sandbox internal error: {type(exc).__name__}"}
    response["rlimits_applied"] = RLIMITS_APPLIED
    response["seccomp_applied"] = SECCOMP_APPLIED
    _RESPONSE.write(json.dumps(response, default=str))
    _RESPONSE.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
