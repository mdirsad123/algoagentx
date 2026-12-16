# AlgoAgentX Strategy Authoring Guide

This guide explains how to write a Python strategy that the AlgoAgentX backtest engine can load and run. It describes the contract the platform actually enforces today. It applies to all three ways of creating a strategy on the **Strategies → Create Strategy** page:

| Method | What you provide | Result |
| --- | --- | --- |
| Indicator Builder | Indicators, entry rules, exits and risk settings chosen visually | Python source generated for you (follows this contract) |
| Python Code | Source typed or pasted into the editor | Your Python source |
| Upload .py File | A UTF-8 `.py` file | The file's text (it is read as text, never run from your disk) |

> Save a strategy to your account, verify it, then backtest it. See [section 13](#13-saving-verification-and-publishing) for how saving, verification and publishing work.

---

## 1. How the engine runs your strategy

For every backtest the engine:

1. Loads candles for the chosen instrument and timeframe, plus extra **warm-up candles** before your selected start date.
2. Creates your class: `Strategy(df, **params)`.
3. Calls `generate()` **once** on the whole history.
4. Reads the `Position` column of the DataFrame you return, candle by candle.
5. When the candle **i − 1** has a non-zero `Position`, it opens a trade at the **open of candle i**.
6. Manages the open trade itself: stop loss, target, break-even, trailing stop, position sizing and P&L.

Your strategy only produces **entry signals**. Exits, sizing and order handling belong to the engine.

---

## 2. The required class

The contract is defined by `strategies/base_strategy.py`:

```python
class BaseStrategy:
    def __init__(self, df, **kwargs):
        self.df = df.copy()

    def generate(self):
        # Must return a DataFrame with a Position column:
        #    1 = LONG, -1 = SHORT, 0 = FLAT
        raise NotImplementedError("Strategy must implement generate()")
```

Your source must define **one top-level class with its own `generate(self)` method**. You can write a plain class or inherit from `BaseStrategy`.

```python
# Option A: plain class (recommended)
class Strategy:
    def __init__(self, df, period=20, **kwargs):
        self.df = df.copy()
        self.period = int(period)

    def generate(self):
        ...

# Option B: inherit the base class (only this exact import is allowed)
from .base_strategy import BaseStrategy

class Strategy(BaseStrategy):
    def __init__(self, df, period=20, **kwargs):
        super().__init__(df)
        self.period = int(period)

    def generate(self):
        ...
```

How the class is selected:

1. A class named **`Strategy`** that defines its own `generate()` is always preferred.
2. Otherwise, the **only** class that defines its own `generate()` is used.
3. If several classes define `generate()` and none is named `Strategy`, loading fails with *"Multiple executable strategy classes found. Rename the intended class to Strategy."*

Helper classes without a `generate()` method are fine.

### Constructor and parameters

* The first argument after `self` must be the candle DataFrame, `df`.
* Every other argument should have a **default value**. The engine passes only the parameters your strategy has stored (and any runtime overrides), as keyword arguments.
* If the constructor has **no** `**kwargs`, the engine passes only the parameters whose names match your arguments. If it **has** `**kwargs`, it passes all of them. Adding `**kwargs` is the safest choice: other settings such as `rr_ratio` may also be passed.
* Convert parameter types yourself (`int(period)`, `float(level)`), because stored values may arrive as floats or strings.
* Keep a copy of the data: `self.df = df.copy()`.

---

## 3. Input DataFrame

`df` passed to your constructor has:

| Column | Type | Notes |
| --- | --- | --- |
| `Date` | pandas datetime | Candle open time, sorted oldest → newest |
| `Open`, `High`, `Low`, `Close` | float | Rows with missing OHLC values are removed before your strategy runs |
| `Volume` | float | May be `0` for instruments whose data feed does not report volume (common for spot FX/CFDs) |

* The index is a plain `0 … n-1` range.
* The frame contains the **warm-up candles** before your selected start date, so your indicators can settle. Signals during the warm-up period are not included in the report.
* Advanced filters you select in the backtest form may remove candles before your strategy runs. Do not assume a continuous time series.
* Do **not** create your own columns whose names start with `_aax_`. The engine adds `_aax_atr` and `_aax_ema20` after `generate()` returns.

---

## 4. Output: required and optional columns

`generate()` must **return a pandas DataFrame** containing all input rows (same order, same length) plus a `Position` column.

### `Position` (required)

| Value | Meaning |
| --- | --- |
| `1` | **Long entry signal.** The engine buys at the next candle's open. |
| `-1` | **Short entry signal.** The engine sells short at the next candle's open. |
| `0` | No new entry. |

Important behaviour:

* `Position` is an **entry signal**, not a "hold" state. A `0` **does not close** an open trade.
* Only one trade is open at a time. While a trade is open, signals in the same direction are ignored.
* An opposite signal closes the open trade at the next open **only** when *Exit on opposite signal* is enabled in the runtime configuration (it is off by default). If it is off, the opposite signal is ignored while the trade is open.
* Values are converted to integers and missing values become `0`. Only use `1`, `-1` and `0`.
* Long or short signals may be disabled by the runtime configuration (`allow_long` / `allow_short`). Disabled signals are skipped.
* A signal on the last candle cannot be acted on, because there is no next candle.

### Optional columns

| Column | Type | Used for |
| --- | --- | --- |
| `signal_reason` | string | Stored on the trade and shown in reports (e.g. `"EMA cross up + RSI > 50"`). |
| `strategy_stop_loss` | float price | Used as the stop loss when the runtime stop-loss mode is **Strategy suggested**. If it is missing, an ATR stop is used instead. A long stop must be below the entry price, and a short stop above it. Otherwise the trade is rejected. |
| `strategy_target` | float price | Used as the take-profit when it is on the profitable side of the entry. Otherwise the engine uses the reward:risk target. |

Your returned frame can keep any additional indicator columns you compute. They are useful for debugging.

---

## 5. Exits and risk are engine-managed

The engine closes trades. Configure the exits through the runtime configuration. In the Indicator Builder, this is the **Exits** and **Risk management** section:

| Setting | Values |
| --- | --- |
| Stop-loss mode | `ATR` (ATR × multiplier), `SWING` (lowest low / highest high of the last *N* candles), `FIXED_PERCENT` (% of entry), `STRATEGY_SUGGESTED` (your `strategy_stop_loss` column) |
| Reward : risk | Target = entry ± stop distance × RR (0 < RR ≤ 10) |
| Break-even | Move the stop to the entry price after reaching *X* R |
| Trailing stop | `ATR_TRAIL`, `EMA20_TRAIL` or `SWING_TRAIL`, starting from *X* R. It only tightens the stop. |
| Exit on opposite signal | Close at the next open when the opposite `Position` appears |
| Risk per trade | Percentage of capital risked, used to size the position from the stop distance (maximum 10%) |
| Max trades per day | Optional daily cap |

If a strategy needs a rule-based exit (for example, "exit when RSI crosses 50"), the closest supported option today is to emit the opposite signal and enable *Exit on opposite signal*. Remember that the opposite signal can also open a new trade in that direction.

---

## 6. Sandbox: allowed imports and Python features

Uploaded and pasted strategies run in a restricted sandbox. Code that breaks these rules is rejected before it runs.

**Allowed imports** (and their submodules):

```
pandas  numpy  math  datetime  statistics  dataclasses  typing  __future__
```

You can also use `from .base_strategy import BaseStrategy`. `pd`, `np` and `math` are already available without importing them, but explicit imports are clearer.

**Not available:**

* Any other import, including `os`, `sys`, `subprocess`, `socket`, `requests`, `urllib`, `pathlib`, `pickle`, `importlib`, `talib`, `pandas_ta`, `scipy`, `sklearn`, and `from strategies.base_strategy import ...` (use the relative form above).
* Function calls and names such as `open`, `eval`, `exec`, `compile`, `input`, `help`, `dir`, `globals`, `locals`, `vars`, `__import__`, `getattr`, `setattr`, `delattr`, `breakpoint`, `memoryview`.
* Access to double-underscore attributes such as `obj.__dict__` or `obj.__class__`. The only exception is `super().__init__(...)`.

**Built-in functions available:**
`abs all any bool dict enumerate float int len list map max min pow range reversed round set slice sorted str sum tuple zip object super staticmethod classmethod Exception ValueError TypeError`

Other built-ins are **not** available, including `print`, `isinstance`, `hasattr`, `type`, `iter`, `next`, `property`, `format` and `NotImplementedError`. Only `Exception`, `ValueError` and `TypeError` can be raised. Code that calls them fails when it runs. Use pandas and numpy methods instead. For debugging, write values into extra DataFrame columns.

No file, network or database access is possible from a strategy.

---

## 7. Indicators

The engine has no shared indicator library, so your strategy computes its own indicators with pandas and numpy. The Indicator Builder supports, and generates code for, the following:

| Indicator | pandas recipe (`close = df["Close"]`) |
| --- | --- |
| SMA | `close.rolling(n, min_periods=n).mean()` |
| EMA | `close.ewm(span=n, adjust=False, min_periods=n).mean()` |
| RSI (Wilder) | see example below |
| MACD | `ema(fast) - ema(slow)`; signal = `macd.ewm(span=signal, adjust=False).mean()`; histogram = `macd - signal` |
| ATR (Wilder) | true range `max(H-L, |H-prevC|, |L-prevC|)` → `.ewm(alpha=1/n, adjust=False, min_periods=n).mean()` |
| ADX / +DI / −DI | Wilder-smoothed directional movement divided by ATR |
| Bollinger Bands | `mid = close.rolling(n).mean()`; `mid ± k * close.rolling(n).std(ddof=0)` |
| Stochastic %K/%D | `100 * (C - lowest_low(n)) / (highest_high(n) - lowest_low(n))`, smoothed with rolling means |
| VWAP (session) | cumulative `typical_price * Volume` / cumulative `Volume`, grouped by calendar date. **Requires real volume.** |

```python
# RSI (Wilder smoothing)
delta = close.diff()
gain = delta.clip(lower=0).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
loss = (-delta.clip(upper=0)).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
rsi = 100 - 100 / (1 + gain / loss.replace(0, np.nan))

# ATR (Wilder smoothing)
prev_close = df["Close"].shift(1)
tr = pd.concat([
    df["High"] - df["Low"],
    (df["High"] - prev_close).abs(),
    (df["Low"] - prev_close).abs(),
], axis=1).max(axis=1)
atr = tr.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
```

---

## 8. Warm-up and missing data

* Rolling and EWM indicators return `NaN` until they have enough history. Pass `min_periods` so that partial windows stay `NaN` instead of producing misleading values.
* In pandas, a comparison with `NaN` is `False`, so a condition such as `rsi > 50` will not trigger during warm-up. Still call `.fillna(False)` on boolean masks before you combine them.
* EMAs, and indicators built on them, keep converging for roughly **3 × period** candles. Suppress signals until the slowest indicator has settled:

  ```python
  warmup = self.slow_period * 3
  ready = pd.Series(np.arange(len(df)) >= warmup, index=df.index)
  long_signal = long_signal & ready
  ```

* Use `.replace(0, np.nan)` on denominators to avoid division-by-zero infinities.
* Before you return, make sure `Position` contains no `NaN`: `df["Position"] = df["Position"].fillna(0).astype(int)`.

---

## 9. No look-ahead (future data)

A signal on candle *i* can only use information available at the **close of candle i**. The engine already enters on the next candle's open, so you do not need to shift signals yourself.

Avoid the following:

| ❌ Look-ahead | ✅ Causal alternative |
| --- | --- |
| `df["Close"].shift(-1)` (any negative shift) | `df["Close"].shift(1)` (previous candle) |
| `rolling(n, center=True)` | `rolling(n)` (trailing window) |
| `df["High"].max()` over the whole frame | `df["High"].rolling(n).max()` |
| Normalising with full-history mean/std | Rolling mean/std |
| `.bfill()` / `fillna(method="bfill")` | `.ffill()` or leave `NaN` |
| Swing highs/lows confirmed with future candles, placed on the pivot candle | Mark the swing on the candle where it becomes **confirmed** (pivot index + right-hand bars) |
| Resampling to a higher timeframe and merging the *unfinished* higher-timeframe candle | Use only the previously **closed** higher-timeframe candle (`.shift(1)` after resampling) |

A good test: if you delete the last candle and run `generate()` again, the signals on all earlier candles must not change.

---

## 10. Complete example: long/short EMA trend with RSI filter

```python
"""
EMA trend + RSI filter.
Long:  fast EMA crosses above slow EMA and RSI > rsi_level
Short: fast EMA crosses below slow EMA and RSI < rsi_level
Exits are handled by the engine runtime config (e.g. ATR stop, 2R target).
"""
import numpy as np
import pandas as pd


class Strategy:
    def __init__(self, df, fast_period=9, slow_period=21, rsi_period=14, rsi_level=50, **kwargs):
        self.df = df.copy()
        self.fast_period = int(fast_period)
        self.slow_period = int(slow_period)
        self.rsi_period = int(rsi_period)
        self.rsi_level = float(rsi_level)

    def generate(self):
        df = self.df.copy()
        close = df["Close"]

        df["ema_fast"] = close.ewm(span=self.fast_period, adjust=False, min_periods=self.fast_period).mean()
        df["ema_slow"] = close.ewm(span=self.slow_period, adjust=False, min_periods=self.slow_period).mean()

        delta = close.diff()
        gain = delta.clip(lower=0).ewm(alpha=1.0 / self.rsi_period, adjust=False, min_periods=self.rsi_period).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1.0 / self.rsi_period, adjust=False, min_periods=self.rsi_period).mean()
        df["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))

        cross_up = (df["ema_fast"] > df["ema_slow"]) & (df["ema_fast"].shift(1) <= df["ema_slow"].shift(1))
        cross_down = (df["ema_fast"] < df["ema_slow"]) & (df["ema_fast"].shift(1) >= df["ema_slow"].shift(1))

        long_signal = (cross_up & (df["rsi"] > self.rsi_level)).fillna(False)
        short_signal = (cross_down & (df["rsi"] < self.rsi_level)).fillna(False)

        warmup = max(self.slow_period, self.rsi_period) * 3
        ready = pd.Series(np.arange(len(df)) >= warmup, index=df.index)

        df["Position"] = 0
        df.loc[ready & long_signal, "Position"] = 1
        df.loc[ready & short_signal, "Position"] = -1
        df["Position"] = df["Position"].astype(int)

        df["signal_reason"] = None
        df.loc[df["Position"] == 1, "signal_reason"] = "EMA cross up + RSI above level"
        df.loc[df["Position"] == -1, "signal_reason"] = "EMA cross down + RSI below level"
        return df
```

### Example: strategy-suggested stop loss

```python
import numpy as np
import pandas as pd


class Strategy:
    def __init__(self, df, lookback=20, **kwargs):
        self.df = df.copy()
        self.lookback = int(lookback)

    def generate(self):
        df = self.df.copy()
        # Breakout of the previous N-candle range (shift(1) excludes the current candle)
        upper = df["High"].rolling(self.lookback, min_periods=self.lookback).max().shift(1)
        lower = df["Low"].rolling(self.lookback, min_periods=self.lookback).min().shift(1)

        long_signal = (df["Close"] > upper).fillna(False)
        short_signal = (df["Close"] < lower).fillna(False)

        df["Position"] = 0
        df.loc[long_signal, "Position"] = 1
        df.loc[short_signal, "Position"] = -1

        # Used when the runtime stop-loss mode is STRATEGY_SUGGESTED
        df["strategy_stop_loss"] = np.nan
        df.loc[long_signal, "strategy_stop_loss"] = lower
        df.loc[short_signal, "strategy_stop_loss"] = upper
        return df
```

---

## 11. Common compatibility errors

| Message / symptom | Cause | Fix |
| --- | --- | --- |
| `No strategy source code attached` | Empty source | Provide the class source |
| `Syntax check failed: ...` | Python syntax error | Fix the reported line. Use spaces for indentation, not tabs. |
| `Strategy code must define a class with a generate(self) method` | No top-level class | Define `class Strategy:` at module level |
| `No executable strategy class found...` | No class defines its own `generate` (inheriting `BaseStrategy` is not enough) | Add `def generate(self):` to your class |
| `Multiple executable strategy classes found. Rename the intended class to Strategy.` | Several classes define `generate` | Name the class to run `Strategy` |
| `Import 'X' is not allowed` / `Import from 'X' is not allowed` | Import outside the allowed list | Use pandas/numpy/math only, or `from .base_strategy import BaseStrategy` |
| `Only BaseStrategy may be imported from .base_strategy` | Importing other names from the base module | Import only `BaseStrategy` |
| `Call to 'X' is not allowed` / `Use of 'X' is not allowed` | Blocked built-in such as `getattr`, `open` or `eval` | Remove it. Use direct attribute access and DataFrame columns instead. |
| `Access to attribute '__x__' is not allowed` | Dunder attribute access | Remove it (only `super().__init__` is permitted) |
| `NameError: name 'print' is not defined` (or `isinstance`, `hasattr`...) | The built-in is not provided in the sandbox | Remove the call. Store debug values in DataFrame columns instead. |
| `Strategy must return a DataFrame with Position column.` | `generate()` returned something else, or forgot `Position` | Return `df` with `df["Position"]` set |
| A parameter change has no effect | Without `**kwargs`, parameters whose names don't match a constructor argument are silently dropped | Use the same name in the constructor and in the stored parameters |
| No trades at all | Signals only during warm-up, `NaN` masks, both sides true on the same candle, long/short disabled in the runtime config, or VWAP without volume | Check the signal counts in your returned columns and check the runtime settings |
| Trades rejected: *stop_loss is not below/above entry* | `strategy_stop_loss` on the wrong side of the next open | Put long stops below the price and short stops above it, with a buffer |
| Results look too good | Look-ahead bias | Review section 9 |
| VWAP or volume filters are always `NaN` / never trigger | The instrument's feed reports zero volume | Avoid volume-based logic for that market |

---

## 12. Checklist before you submit

- [ ] One class named `Strategy` with `__init__(self, df, ..., **kwargs)` and `generate(self)`
- [ ] Only allowed imports, with no `print`, `getattr` or file/network access
- [ ] `generate()` returns the full DataFrame with an integer `Position` column of `1`, `-1` or `0`
- [ ] Indicators use only current and past candles (no negative shifts, centred windows or full-history statistics)
- [ ] Signals are suppressed during warm-up, and `NaN` values are handled with `fillna(False)` / `min_periods`
- [ ] All parameters have defaults and are converted with `int()` / `float()`
- [ ] Exits are configured in the runtime settings (stop-loss mode, RR, break-even, trailing)

---

## 13. Saving, verification and publishing

**Saving.** **Save to my account** stores the strategy as a **private draft** that only you can see. Until you save it, a draft exists only in your browser. You can open, edit, duplicate, archive and restore your strategies from **Strategies → My Strategies → My Created Strategies**.

**Verification.** Click **Verify** (or **Save & verify**). Your exact saved version runs in an isolated sandbox, a separate process with CPU, memory and time limits and no access to platform credentials. It checks, in order:

1. Python syntax and the allowed imports and features (section 6)
2. A `Strategy` class with `generate()`, and a constructor whose parameters all have defaults
3. For the Indicator Builder: valid indicator, condition, exit and risk settings
4. `generate()` on 2,000 test candles, which must return the full DataFrame with a `Position` column of `1`, `-1` or `0`
5. Very short histories (1, 5 and 30 candles), which must not crash (section 8)
6. Gaps and zero-volume candles
7. A test run through the standard backtest engine with your exit settings

Some results are **warnings** rather than failures, for example a strategy that produced no signals on the test candles, or signals that change when future candles are added (section 9). Read them before you backtest. Verification usually takes a few seconds. It checks compatibility with the engine, not whether the strategy is profitable.

**Status.** Each strategy shows one of these statuses:

| Status | Meaning |
| --- | --- |
| Draft · not verified | Saved, but this version has not passed verification |
| Verification queued / Verifying… | A run is waiting or in progress |
| Verification failed | Fix the reported errors, save, and verify again |
| Backtest ready | This exact version passed. You can backtest it |
| Archived | Hidden from your list. Restore it to edit or verify |

**Editing.** Any change to the code, the builder settings, the parameters or the exit settings creates a new version that must be verified again. The strategy returns to *Draft*, and if it was public it is unpublished automatically. Changing only the name, description, market, timeframe or type does not need reverification, **except** for Indicator Builder strategies: their name is part of the generated code.

**Publishing.** A *Backtest ready* strategy can be published. Other users can then find it under **Templates → Community Strategies** and backtest it. They see the name, description, market, timeframe and your display name, **never your source code or builder settings**. You can unpublish at any time.

**What verification does not do.** Passing verification enables backtesting only. It is **not** approval for live trading, broker connections, incremental execution or deployment. User-created strategies cannot be deployed to live trading.
