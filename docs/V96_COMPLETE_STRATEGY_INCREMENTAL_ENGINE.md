# XAUUSD M5 V9.6 — full-history + incremental engine (windowed-exact V4)

Date: 2026-12-03 · Runtime `XAUUSD_M5_V9_6_NATIVE_WINDOWED_EXACT_V4` · Dataset
`market_data_5m_xauusd_2021_28nov2026.csv` (SHA-256 `508e17c8…0cb4a`, 389,998 real M5 rows after the
155-row daily preamble is trimmed; 2021-07-02 13:35 → 2026-11-27 19:40).

## 1. Outcome

| Requirement | Status |
|---|---|
| Mode A FULL_HISTORY works, rules/results unchanged | ✅ new `generate()` = original runtime `generate()` (0 mismatches, 2 × 80,300-row windows); batch V9.32 = frozen pinned V9.32 on all 389,998 rows |
| Mode B INCREMENTAL, one closed M5 candle at a time, bounded state | ✅ 0 mismatches vs Mode A on 6 chronological windows (1,800 streamed candles, BOS on and off) |
| Same signals **and** executed trade ledger | ✅ trade ledger identical in every window |
| Snapshot / restore / restart | ✅ deterministic JSON, round trip identical, continuation identical; restart needs no 80K warmup |
| Duplicates, out-of-order, conflicting duplicates | ✅ ignored / rejected without state mutation |
| Session gaps vs missing candles | ✅ verified session gaps processed with parity; a skipped *stored* candle is rejected by the runner (fail-closed) |
| No look-ahead | ✅ right-edge evaluation uses only candles ≤ t (synthetic flat pad; 7,685 sampled right-edge rows + all 1,129 pre-gap-start windows) |
| BOS candidate + accepted parity | ✅ 7,688 candidates 0 mismatches; 133/133 allowlist events, exact levels, 0 extras |
| N8/RM1 causal execution | ✅ causal and legacy batch N8 produce **identical** decisions on the full dataset |
| Production loader selects the incremental engine | ✅ DB entrypoint → `NativeIncrementalBridge` over the windowed-exact runtime |
| V9.32 frozen | ✅ no frozen file touched (see §8) |
| Live approval fail-closed | ✅ `LIVE_APPROVED=False`; runner opt-in still needs the DB-committed APPROVED parity report |

Nothing was approved, persisted to the database, enabled for Auto Trade, or sent to a broker.

## 2. Architecture

```
                    ┌──────────── Mode A: generate() ─────────────┐
history (≥80K) ───► │ V3.5 batch (retained engine) → frozen V9.32 │──► V9.42 overlay ─► [V9.5 BOS allowlist] ─► causal N8/RM1 ─► signals
                    └──────────── primes every Mode B state ──────┘
closed candle ────► Mode B: on_closed_bar()
   V9.32 parent  = V932WindowedExactParent
                     • V3.5 zones: retained exact stream (bit-exact pandas ATR, compaction to ≤4,096 rows)
                     • frozen V9.32 source evaluated on the last 6,000 candles + 1 flat pad candle,
                       row −2 read back; trendline IDs relabelled to full-history row numbers
   V9.42         = V942InsideEntryIncrementalState  (bit-exact ATR/EMA/volume kernels)
   V9.5 BOS      = V95BOSRetestIncrementalState + historical allowlist gate (opt-in, default off)
   N8/RM1        = V96N8RM1CausalState (identical state machine in both modes)
```

Why a bounded window is exact: apart from V3.5 (whose zone archive is unbounded, so it stays a retained
stream injected through the source's existing `_v932_cached_hor_history` seam), every V9.32 decision has
bounded memory. A 6,000-bar window was validated against full history row by row (§4.1), 12,000 likewise.
The end-of-frame exclusions in the frozen source (V61/V62/V63 loops stop at `N-1`, V9.12 reads the next
timestamp) are neutralised by a flat pad candle at t+5 min (volume 0, OHLC = close) so the newest real
candle is evaluated as an interior row; the pad's prices are never read by any decision for row t.

Performance work (no rule changes): per-evaluation memo for `detect_trendline_events` / `htf_bias`
(called 4× per evaluation by the frozen source), V3.5 compaction, bit-exact streaming kernels instead of
re-running pandas over history.

## 3. Changed files

Originals of every modified file + a unified diff are preserved in
`D:\Stock_market\algoagentx\.v96_backup_pre_windowed_exact_2026-12-03\`.

Modified:

| File | Change |
|---|---|
| `AlgoAgentXAPI/strategies/v96_native_runtime.py` | Rewritten: Mode A + Mode B on the windowed-exact parent; bounded snapshot (schema V4); native-eligible, `LIVE_APPROVED=False` |
| `AlgoAgentXAPI/strategies/v942_inside_entry_incremental_state.py` | Bit-exact ATR/EMA/volume kernels (state V3) |
| `AlgoAgentXAPI/strategies/v95_bos_retest_incremental_state.py` | Bit-exact ATR kernel (state V2) — fixed a 1-ulp stop drift vs batch |
| `AlgoAgentXAPI/strategies/v96_batch_reference.py` | `v96_n8_execution="legacy"|"causal"` option (default legacy, unchanged) |
| `AlgoAgentXAPI/app/services/live/retained_strategy_state.py` | Runner accepts a session gap only for `LIVE_INCREMENTAL_GAP_TOLERANT` strategies when the DB predecessor is the retained candle |
| `AlgoAgentXAPI/app/tools/run_xauusd_v96_extended_parity.py` | Parent audit inspects the real parent class; gap gate tests the runner-level skipped-candle rejection |
| `AlgoAgentXAPI/tests/test_v96_bos_optional_mode.py` | BOS-off routing tests against the new methods |
| `AlgoAgentXAPI/tests/test_v96_current_runtime_release_blockers.py` | New release contract + fail-closed opt-in assertions |
| `AlgoAgentXAPI/tests/test_v96_dynamic_runtime_entrypoint.py` | Loader now returns the native bridge |
| `AlgoAgentXAPI/tests/test_v96_trusted_dynamic_import.py` | Same |
| `AlgoAgentXAPI/tests/test_v96_native_runtime_orchestration.py` | Lifecycle, duplicate/gap/order, snapshot/restart, guard tests |

New: `strategies/v96_exact_rolling.py`, `strategies/v96_windowed_parent.py`,
`tests/test_v96_windowed_exact_components.py`, `tests/test_v96_dataset_parity.py`,
`scripts/v96_research/*.py` (10 tools), `scripts/v96_research/reports/*.json` (evidence), this document.

## 4. Validation results (actual)

### 4.1 Full-history vs bounded-window parent (every row of the dataset)

| Window | Rows checked | Mismatches | Genuine | Max SL diff on matching rows |
|---|---|---|---|---|
| 6,000 | 383,997 | 1 | 0 | 0.0 |
| 12,000 | 377,997 | 1 | 0 | 0.0 |

The single row is 2023-04-25 05:55 (row 127474), a numerical tie: the **full-history engine itself**
flips there depending on where history starts (start 0 and 37: HOLD; start 3: LONG @ SL 1992.4715 — the
value the incremental engine produces). Cause: pandas' online rolling accumulators carry ~1e-9 relative
history dependence and a fitted threshold equals the in-sample value at that bar.

### 4.2 Right edge (live evaluation path: newest candle + pad + memo + relabel)

7,685 unique rows: every full-history signal (1,655), every V62 and V9.24/25 candidate (incl. vetoed), every
pre-gap candle and 1,500 random rows; then all 1,129 windows that start on a pre-gap candle.
Result after the fix below: **0 genuine mismatches** (row 127474 tie only).

Found and fixed during validation: at 2024-07-24 19:00 the trendline ID inside the reason string was off
by one (`TL-SHORT-0215684-0215700` vs `…0215685-0215701`; side/SL/TP identical). Cause: the frozen V4.x
callers drop leading rows until the first 5-minute step, so a window opening on the candle before a
session gap is trimmed by one row. The relabel offset now includes that trim (`source_m5_trim`,
parent snapshot V2). All 1,129 affected windows re-validated: 0 mismatches.

### 4.3 End-to-end runtime parity (Mode A `generate()` vs Mode B stream, real runtime class)

| Stream window | BOS | Gaps in stream | Signals A/B | Trade-ledger events | Mismatches |
|---|---|---|---|---|---|
| 2023-06-27 14:35 → 06-28 16:30 | off | 1 | 4 / 4 | 6 identical | 0 |
| 2024-05-20 20:00 → 05-21 22:55 | off | 2 | 4 / 4 | 8 identical | 0 |
| 2024-07-02 05:40 → 07-03 07:35 | **on** | 1 | 11 / 11 | 20 identical | 0 |
| 2025-04-07 21:30 → 04-08 22:25 | off | 0 | 7 / 7 | 12 identical | 0 |
| 2026-02-12 00:10 → 02-13 01:05 | off | 0 | 6 / 6 | 9 identical | 0 |
| 2026-08-10 03:00 → 08-11 04:55 | off | 1 | 6 / 6 | 10 identical | 0 |

Each window: 80,000-bar warmup, 300 streamed candles, exact duplicate ignored, conflicting duplicate and
out-of-order candle rejected, JSON snapshot at mid-window → restore into a one-row instance → restored
snapshot byte-identical → both instances continue with identical output.

Production gate workflow (`_run_checks`, offline against the CSV, DB entrypoint source, nothing persisted):
4 windows × 24 candles, **all 11 gates true, `approval_eligible=true`, 0 mismatches.**

### 4.4 Mode A unchanged

* Original runtime `generate()` (from backup) vs new `generate()`: 2022-05-08 → 2023-06-28 (329 signals)
  and 2025-01-27 → 2026-02-13 (440 signals): **0 mismatches** in Position/SL/TP/reason.
* Batch-reference V9.32 vs frozen pinned V9.32, full dataset: 0 mismatches, 1,655 signals each.

### 4.5 V3.5 retained stream

80,000-bar warmup (0 ledger mismatches) then 120,000 candles streamed with a JSON restore every 20,000:
0 mismatches; working frame ≤ 4,096 rows; zone archive 497; snapshot ≤ 203 KB; 26.9 ms median per candle.

### 4.6 BOS (V9.5 BOS_RETEST)

Batch detector vs incremental state, 210,000 streamed candles (2024-01 → 2026-11), restore every 25,000:

| Baseline | Candidates | Mismatches | Allowlist events | Accepted | Wrong levels | Accepted outside allowlist |
|---|---|---|---|---|---|---|
| all HOLD | 7,688 | 0 | 133 | 133 | 0 | 0 |
| real V9.32+V9.42 | 7,643 | 0 | 133 | 133 | 0 | 0 |

Found and fixed: one stop level differed by 1 ulp (2025-11-03 03:45) because the incremental ATR used
`atr + (tr-atr)/14`; it now uses the bit-exact replica of the batch's pandas EWM.
BOS stays **off by default** and remains a historical allowlist, not a model for future events.

### 4.7 N8/RM1

Full dataset, baseline = frozen V9.32 + V9.42 (1,736 signals):

| Variant | Signals | Trades | Win rate | Total R | Expectancy | Max DD (R) |
|---|---|---|---|---|---|---|
| no N8 | 1,736 | 1,625 | 58.4% | 1,221.4 | 0.752 | 12.3 |
| legacy batch N8 | 1,717 | 1,607 | 58.7% | 1,224.5 | 0.762 | 16.2 |
| causal N8 (both modes) | 1,717 | 1,607 | 58.7% | 1,224.5 | 0.762 | 16.2 |

Legacy vs causal: **0 differing rows** — the legacy open-time look-ahead never changed a decision on this
data, so the causal policy preserves the V9.6 edge. (Simulator: next-open entry, one position, stop
checked first inside a bar; same for every variant.)

### 4.8 Unit / integration tests

`pytest tests/` → 165 tests: **153 passed, 10 skipped, 2 failed.**
Skips: 9 need an isolated Redis; 1 is the opt-in real-data test (run separately: passed, 60 candles,
0 mismatches). The 2 failures are pre-existing and unrelated: `test_gold_recovery_regression.py`
(dated 2026-11-17) fakes a DB `Result` without `.mappings()`, which `strategy_runner.py` started calling in
the 2026-11-19 commit; neither file was touched here.

## 5. Performance (8-core machine, unloaded unless noted)

| Operation | Time |
|---|---|
| Mode A `generate()` on 80K bars | 73–93 s |
| Mode B cold warmup (80K) | 68–136 s (once per cold start) |
| Mode B per closed candle | median 0.98–1.45 s, p95 1.5–2.0 s, max 2.6 s (≈0.5% of the 300 s M5 budget) |
| Snapshot | 0.13–0.38 s, 340–410 KB JSON |
| Restore (restart, no warmup) | 0.09–0.23 s |
| V3.5 stream / V9.5 BOS / N8 per candle | 27 ms / 45 µs / negligible |

Under heavy parallel load (11 CPU-bound jobs on 8 cores) per-candle medians rose to 3.3–4.7 s.
The previous runtime recalculated the full 80K+ parent history on every candle (its audit flagged
`SOURCE_REPLAY_DETECTED`); the new per-candle cost is independent of history length. The remaining cost
is the frozen V9.32 source evaluated on 6,000 candles; further speed-up would require re-implementing
frozen rules, which was deliberately not done.

## 6. Known limitations

1. **Numerical ties at fitted thresholds** (1 bar in 384K): the result follows the window's float path,
   which equals a valid full-history start but not necessarily the 2021-07-02 start.
2. **V9.12 next-bar contiguity**: at the right edge the next candle is assumed to be t+5 min (the pad).
   The session calendar is unstable (since 2025 the 16:55 ET bar often has no gap), so a "last candle
   before a gap" cannot be known in real time; full history knows it in hindsight. No mismatch was observed
   on the 1,151 pre-gap rows tested.
3. **BOS** is a finite historical allowlist (133 events up to 2026-11); it produces nothing for future
   events. A causal future-BOS model needs separate research and approval.
4. **`check_native_right_edge_parity`** (admin 3-candle smoke check) compares against as-of-prefix
   `generate()`, which suppresses end-of-frame families; it may disagree with Mode B on a signal bar. It is
   not wired into any approval path; the extended parity tool is the gate.
5. **Missing-candle detection is the runner's job**: the strategy accepts any 5-minute-aligned gap
   (required for parity). The runner rejects an advance whose DB predecessor is not the retained candle.
6. Snapshot schemas changed (runtime V4, parent V2, V9.42 V3, V9.5 V2): older checkpoints are rejected
   and trigger a cold warmup — by design.
7. `v932_incremental.py` currently hashes `29f892cb…`, not the `ac90ef2c…` quoted in an earlier patch
   README; the file was last changed 2026-12-02 13:11 (before this work) and was not modified here.

## 7. Install and verify (PowerShell)

```powershell
# 1. Install the patch over the project (back up first; credentials/.env are not in the ZIP)
cd D:\Stock_market
Copy-Item -Recurse algoagentx\AlgoAgentXAPI\strategies "algoagentx_strategies_backup_$(Get-Date -Format yyyyMMdd_HHmm)"
Expand-Archive -LiteralPath D:\Stock_market\algoagentx_v96_deliverables\AlgoAgentX_V96_WINDOWED_EXACT_PATCH.zip -DestinationPath D:\Stock_market\algoagentx -Force

# 2. Verify every installed file against the manifest
cd D:\Stock_market\algoagentx
Get-Content D:\Stock_market\algoagentx_v96_deliverables\PATCH_MANIFEST.sha256 | ForEach-Object {
  $hash, $path = $_ -split '\s+\*?', 2
  $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLower()
  if ($actual -ne $hash) { Write-Host "MISMATCH $path" -ForegroundColor Red } }
Write-Host "manifest check done"

# 3. Unit + integration tests (~2 min)
cd D:\Stock_market\algoagentx\AlgoAgentXAPI
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests

# 4. Real-data Mode A vs Mode B parity through the dynamic loader (~5 min)
$env:V96_DATASET_PARITY = "1"
$env:V96_XAUUSD_CSV = "$env:USERPROFILE\Downloads\market_data_5m_xauusd_2021_28nov2026.csv"
.\.venv\Scripts\python.exe -m pytest -q -s -p no:cacheprovider tests\test_v96_dataset_parity.py
Remove-Item Env:V96_DATASET_PARITY

# 5. Production gate workflow offline (no DB access, nothing persisted, ~15 min)
.\.venv\Scripts\python.exe scripts\v96_research\v96_offline_release_gates.py --out $env:TEMP\v96_gates.json

# 6. Optional deep checks (long): tile, right-edge, V3.5 stream, BOS, N8 — see scripts\v96_research\*.py --help
```

Approval stays an operator decision. When you choose to, the DB-bound tool (read-only unless
`--approve-on-pass`) runs against the deployment's own stored candles:

```powershell
.\.venv\Scripts\python.exe -m app.tools.run_xauusd_v96_extended_parity --deployment-id <UUID> --report-file $env:TEMP\v96_db_parity.json
```

Rollback: copy the files under
`D:\Stock_market\algoagentx\.v96_backup_pre_windowed_exact_2026-12-03\originals\AlgoAgentXAPI\` back over
`AlgoAgentXAPI\` and delete the new files listed in §3.

## 8. Safety statement

No `.env` or credential file was read for modification or written; no database row, approval flag, Auto
Trade setting or broker order was touched. Frozen V9.32 / V3.5 sources (`v932_pinned_strategy.py`,
`v932_incremental.py`, `v932_original_db_source.py`, `v932_trendline_stream.py`, `v64_hybrid_incremental.py`,
`v96_v35_parent_stream.py`) all have modification times before this work and were not changed.
