# Strategy Single-File Migration — Stage 1 Audit

Date: 2026-12-09. Scope: **Stage 1 only (read-only audit)**. No source file, test, database row, deployment or
configuration was changed. The only write is this document. Commands that were run are listed in §12.

Status legend: **VERIFIED** (checked against source/DB/test output) · **NOT RUN** · **BLOCKED** ·
**REQUIRES OPERATOR APPROVAL**.

---

## 0. Executive summary

| # | Finding | Status |
|---|---|---|
| 1 | GOLD V9.6 production logic is spread over **8 strategy modules + 1 shared parent module tree** (§1). The DB record stores only a **712-character wrapper**, and its live-incremental approval SHA (`fa5efdaf…`) is bound to that wrapper, not to the logic. | VERIFIED |
| 2 | NAS100 V4.24: the DB stores the **complete 314,250-char V4.24 source** (SHA `e90e05b0…`), but its lifecycle methods unconditionally `raise`. The native lifecycle comes from `nas100_v424_native_runtime.py`, which is selected **by SHA match** and works by AST-rewriting the DB source at runtime (§2). | VERIFIED |
| 3 | **The existing sandbox cannot load either runtime as a single uploaded file.** The incremental helpers use imports (`hashlib`, `json`, `zlib`, `base64`, `collections`, `re`, `contextvars`, `zoneinfo`, `fractions`, `ast`, `copy`, `time`, `logging`) and builtins (`isinstance`, `hasattr`, `getattr`, `RuntimeError`, `type`, `id`) that the loader forbids. The frozen trading sources themselves (V9.32, V4.24) are already sandbox-clean (§5). | VERIFIED — **decision needed** |
| 4 | Both "native" runtimes rely on **process-global monkey-patching**: GOLD patches functions in `v932_pinned_strategy` (and `v933_causal_pinned_strategy`). NAS100 patches **pandas itself** (`ExponentialMovingWindow.mean`, `DatetimeArray.strftime`). A single self-contained file cannot do this without a security concern (§5.3). | VERIFIED — **decision needed** |
| 5 | Both runtimes are **bounded-window exact re-evaluation** engines: per candle, the frozen rule set is re-run on the last 6,000 candles (+1 synthetic pad), with retained streams only where memory is unbounded (V3.5 zones; EWM heads). This is not full-history replay, and it is not a pure O(1) state machine either (§6). | VERIFIED — **decision needed** |
| 6 | Several modules used by GOLD V9.6 are **shared with other DB strategies** (V9.32, V9.33, V6.4 hybrid). They cannot be deleted during GOLD cleanup (§8). | VERIFIED |
| 7 | Source-SHA functions disagree on canonicalization (strip vs no strip). Working-tree files are CRLF (§4). | VERIFIED |
| 8 | Platform code is **keyed to the old module names**: the backtest 80K warmup is triggered by an import string, the frontend import check, extended-parity tools and gates (§7). These generic paths need small, strategy-independent changes. | VERIFIED — **REQUIRES OPERATOR APPROVAL** |
| 9 | The only running database is **PRODUCTION** (`algoagentx_postgres_prod`). The dev stack is stopped. Stage 8 ("dev/staging DB") cannot proceed against a running dev DB as things stand. | BLOCKED until operator decides |
| 10 | Baseline tests: 127 strategy-related tests gave **126 passed, 1 skipped, 0 failed**. The real-data parity runs were not repeated in Stage 1. | VERIFIED / NOT RUN |

---

## 1. GOLD (XAUUSD M5 V9.6): complete dependency tree

### 1.1 Production entry chain (actual, from DB + loader)

```
DB strategies.id = c4972ee7-1f48-41af-86dd-dd2d06dfaedf  "XAUUSD Supply and Demand S&R V9.6"
  parameters.source_code  (712 chars, sha256 fa5efdaf79f31add514c750136a907729abba7ee0365077980fddce2a975c3cb)
    "from strategies.v96_native_runtime import V96NativeIncrementalStrategy
     class Strategy(V96NativeIncrementalStrategy): <5 pass-through methods>"
  │
  ▼ dynamic_strategy_loader._safe_import  (TRUSTED_STRATEGY_IMPORTS whitelist, one entry)
strategies/v96_native_runtime.py            V96NativeIncrementalStrategy  (orchestrator; Mode A + Mode B)
  ├── strategies/v96_windowed_parent.py     V932WindowedExactParent, BoundedV35Stream, relabel_positional_ids
  │     ├── strategies/v932_pinned_strategy.py      V932_FilterOnly_Research  ← the V9.32 trading rules actually executed
  │     │       (frozen V9.32 + 2 edits: `_v932_cached_hor_history` injection seam; V3.5 `active_zones` scan list)
  │     ├── strategies/v932_trendline_stream.py     side-effect import: replaces v932_pinned_strategy.detect_trendline_events
  │     │     └── (try) strategies/v933_causal_pinned_strategy.py   side-effect: patches its detector too
  │     ├── strategies/v96_exact_rolling.py         PandasRollingMean, _enc/_dec (bit-exact pandas replicas)
  │     └── strategies/v96_v35_parent_stream.py     _V35StreamingEngine, ActiveSetup, SRZone
  │           └── strategies/v64_hybrid_incremental.py   stateful V3.5 class (lines 1–3662 used; rest = V6.4 hybrid)
  │     (module import also monkey-patches v932_pinned_strategy.detect_trendline_events / htf_bias with a ContextVar memo)
  ├── strategies/v942_inside_entry_incremental_state.py   V9.42 INSIDE_BREAK incremental state → v96_exact_rolling
  ├── strategies/v95_bos_retest_incremental_state.py      V9.5 BOS_RETEST state + allowlist gate → v96_exact_rolling
  ├── strategies/v96_n8_rm1_causal_state.py               N8/RM1 causal state machine (stdlib: zoneinfo, hashlib, json)
  └── strategies/v96_batch_reference.py  (imported as `batch_reference`)
        v942_additional_closed_candle_mask, V942_LABEL, v95_build_smc_additions,
        _v95_load_embedded_events (133-event allowlist embedded as CSV text), _v95_merge_allowlisted_events
        (its own lines 1–3787 are a byte-identical copy of the original V9.32 DB source; lazy import of v96_n8_rm1_causal_state)
```

### 1.2 What each piece does in each mode

| Component | Mode A `generate()` | Mode B `initialize/on_closed_bar` | Snapshot |
|---|---|---|---|
| V3.5 S/D zones | `BoundedV35Stream.warmup` (v64 stateful V3.5 over full history) | `advance()` one candle; ATR via bit-exact rolling replica; frame compaction ≤4,096 rows | zones/setups/frame JSON+zlib |
| V9.32 parent (V4.x trendlines, V58–V63, V8/V9 HTF, V9.13–V9.32 filters, arbitration) | `V932_FilterOnly_Research(full_df)` with V3.5 ledger injected | frozen source re-run on the last 6,000 candles + 1 flat pad candle; row −2 read back; trendline IDs relabelled | candle+ledger window (zlib+base64, sha256) |
| V9.42 INSIDE_BREAK | `batch_reference.v942_additional_closed_candle_mask` | `V942InsideEntryIncrementalState` (bit-exact ATR/EMA/volume) | JSON |
| V9.5 BOS_RETEST (default **off**) | `v95_build_smc_additions` + allowlist merge | `V95BOSRetestIncrementalState` + `V95HistoricalAllowlistGate` | JSON |
| N8/RM1 | `V96N8RM1CausalState` replayed bar by bar | same object, one bar | JSON |

### 1.3 Module classification (GOLD)

| Module | Trading logic | Incremental state | Platform/infra | Used by other strategies? |
|---|---|---|---|---|
| `v932_pinned_strategy.py` | **Yes**: all V9.32 rules (V3.5 original, V4.24–V4.31 trendlines, V58–V63, V8/V9, V9.13–V9.32) | seam only | – | **Yes**: V9.32 hybrid (`v932_incremental`), `v932_trendline_stream` |
| `v932_original_db_source.py` | Yes (original V9.32 = DB V9.32 SHA `a63659f9…`) | – | – | **Yes**: `v932_hybrid_gate`, `readiness_service`, `diagnose_xauusd_incremental` |
| `v96_batch_reference.py` | **Yes**: V9.42 mask, V9.5 BOS builder + allowlist, legacy/causal N8 batch filter, V9.32 copy | – | – | Research scripts/tests only |
| `v64_hybrid_incremental.py` | Yes (stateful V3.5 rules; V6.4 hybrid) | **Yes** (`_live_v35_state`) | – | **Yes**: `v64_hybrid_gate`, `v932_incremental`, `v933_causal_hybrid_incremental` |
| `v96_v35_parent_stream.py` | no new rules | **Yes** | – | V9.6 only |
| `v96_windowed_parent.py` | no new rules (pad/relabel/trim mechanics) | **Yes** | – | V9.6 only |
| `v932_trendline_stream.py` | no new rules | cache (not used by the V9.6 windowed path, which uses `_ORIGINAL_DETECTOR`) | – | **Yes**: V9.32 / V9.33 hybrids |
| `v96_exact_rolling.py` | – | **Yes** (bit-exact pandas rolling/EWM replicas, FMA via `Fraction`) | – | V9.6 only |
| `v942_inside_entry_incremental_state.py` | V9.42 rule re-expressed per bar | **Yes** | – | V9.6 only |
| `v95_bos_retest_incremental_state.py` | V9.5 rule re-expressed per bar + allowlist gate | **Yes** | – | V9.6 only |
| `v96_n8_rm1_causal_state.py` | **Yes**: N8/RM1 filter + shadow execution | **Yes** | – | V9.6 only (batch ref lazy-imports it) |
| `v96_native_runtime.py` | orchestration, validation, BOS flag parsing | **Yes** | – | V9.6 only |
| `deploy/v96/DB_STRATEGY_SOURCE.py` | – | – | entry wrapper (**differs from the DB copy**: the DB copy lacks 2 BOS comment lines) | – |
| `tests/fixtures/XAUUSD_M5_V9_6_MERGED_STANDALONE.py` | batch V9.6 (older allowlist-scope variant) | **placeholders** (tests assert rejection) | – | test fixture |

Note: V3.5 exists in two forms that must both be preserved unless they are proven equivalent: the
**original** class inside the V9.32 source, which runs whenever no ledger is injected, and the **stateful
streaming** class from `v64_hybrid_incremental`, which produces the injected ledger in both V9.6 modes.

---

## 2. NAS100 (M5 V4.24): complete dependency tree

```
DB strategies.id = effa4f81-acb0-4dfe-8ee5-f860c76bd75e  "NAS100 Supply and Demand S&R V4.24"
  parameters.source_code  (314,250 chars, 5,497 lines; sha256(strip) e90e05b0722d834ba8708af6fdcbea58b806a319f77a37b971d8c2a376e0d5b1)
    50 classes: V1.4 → V4.24 lineage; final `Strategy = NAS100V424CombinedFilterResearch`
    imports: __future__, numpy, pandas only; sandbox-clean
    initialize/on_closed_bar/snapshot/restore → `raise ValueError('V4.24 research only …')`
  │
  ▼ dynamic_strategy_loader._load_dynamic_strategy_class_cached
     → app/services/live/pinned_native_runtimes.pinned_runtime_for_source(source)   (sha256(strip) == SOURCE_SHA256)
        → strategies/nas100_v424_native_runtime.build_native_class(DB class, source)
             ├─ WindowEvaluator: ast-rewrites the DB source (63 literal 80000 sites = 59 expr + 4 defaults,
             │    34 LIVE_HISTORY_BARS loads) into an *absolute* warmup gate `_NAS100_V424_ABSOLUTE_WARMUP_GATE[0]`;
             │    `exec`s it with the loader's ALLOWED_BUILTINS/_safe_import; memoizes 9 pure feature-bank fns (deepcopy)
             ├─ EWMTracker: exact EWM continuation for all 84 `.ewm(adjust=False).mean()` sites
             │    via a **global patch of pandas ExponentialMovingWindow.mean** (ContextVar-gated)
             ├─ strftime memo: **global patch of pandas DatetimeArray.strftime** (ContextVar-gated)
             ├─ NAS100V424NativeState: bounded 6,000-candle window + EWM heads (zlib/base64/sha256 JSON)
             ├─ synthetic pad candle (t+5m, flat at close, vol 0) → decision row = row −2
             └─ app.services.live.universal_incremental.make_incremental_strategy_class (generic bridge)
```

| Item | Detail |
|---|---|
| Trading logic | 100 % inside the DB source text (no repo copy exists: the source is **only in the prod DB**, and in `_ide_versions` there) |
| Incremental logic | 100 % in `nas100_v424_native_runtime.py` |
| Absolute warmup gate | AST rewrite at runtime; inventory asserted `{"constant": 59, "attribute": 34, "default": 4}` |
| Right edge | `< n-1` guards (12 textual `n-1/N-1` patterns) neutralised by the pad candle, not by editing |
| Warmup | `initialize` requires **exactly** 80,000 candles; it runs the full 80K evaluation, then a window bootstrap verified bit-for-bit |
| Gaps | `LIVE_INCREMENTAL_GAP_TOLERANT=True`; the runner rejects any skipped *stored* candle |
| Approval family | `NATIVE_REPORT_SCHEMA = NAS100_V424_EXTENDED_INCREMENTAL_PARITY_V1`; **mode-scoped DEMO/PAPER** |
| Unrelated | `nas100_v48_incremental.py` + `frozen_sources/NAS100_M5_V4_8_…py` serve **V4.8** (a different DB strategy). They are not a V4.24 dependency. |

---

## 3. Current production / DB entrypoints and identities (read-only query of the PROD DB)

| Strategy | DB id | Source length | stored `source_code_sha256` | `live_incremental_approved_source_sha256` | Approval report |
|---|---|---|---|---|---|
| XAUUSD V9.6 | `c4972ee7-…` | **712** | `fa5efdaf79f31add514c750136a907729abba7ee0365077980fddce2a975c3cb` | same (**wrapper-bound**) | `V96_EXTENDED_INCREMENTAL_PARITY_V1`, APPROVED 2026-12-03T11:23Z, 4 windows / **96 bars**, mismatches 0, data sha `1d803058…`; `live_incremental_enabled=true` |
| NAS100 V4.24 | `effa4f81-…` | 314,250 | `e90e05b0722d834ba8708af6fdcbea58b806a319f77a37b971d8c2a376e0d5b1` | same | `NAS100_V424_EXTENDED_INCREMENTAL_PARITY_V1`, APPROVED 2026-12-03T18:12Z, 4 windows / 480 bars, mismatches 0, 405,358 rows, data sha `f1d6105c…`, modes **DEMO, PAPER**; `live_incremental_enabled=true` |
| XAUUSD V9.32 (shared deps) | `7af4a589-…` | 241,363 | `a63659f9…` (= `v932_original_db_source.py` stripped) | – | – |
| NAS100 V4.8 | `01a40391-…` | 247,292 | `2fc05d1d…` | – | – |

`live_strategy_revisions` (the immutable revision table) is **empty** in prod (0 rows). Source history currently
lives in `parameters._ide_versions`: 8 entries for V9.6, 2 for V4.24.

Implication: the existing V9.6 approval proves nothing about the *logic* SHA. Whatever happens, the consolidated
GOLD file will have a new SHA and must earn a fresh approval. That is the intended fail-closed behaviour.

---

## 4. Source SHA-256 calculation paths

| Location | Formula | Strips? |
|---|---|---|
| `app/api/v1/admin_strategy_requests.py:714` (admin save) | stores `source_code = source.strip()` then `sha256(stripped)` | yes (stored text is pre-stripped) |
| `admin_strategy_requests.py:1145, 1259` | `sha256(source.strip())` | yes |
| `app/services/live/execution_policy.py:109` (approval check) | `sha256(str(source).strip())` | yes |
| `app/services/live/pinned_native_runtimes.py:58`, `nas100_v424_native_runtime.source_digest` | `sha256(str(source).strip())` | yes |
| `app/services/live/strategy_runner.py:814` | `.strip()` then sha256 | yes |
| `app/tools/run_*_extended_parity.py` `_sha` | `sha256(str(source).strip())` | yes |
| `app/services/live/incremental_contract.py:61` `source_digest` | `sha256(source)`: **"Do not strip"** | **no** |
| `app/services/live/incremental_adapter_registry.py:30` | `sha256(source)` | **no** |
| `app/services/live/universal_incremental.inspect_incremental_source` | `sha256(source.strip())` | yes |
| `app/services/user_strategy_service.snapshot_sha256` | `compute_content_sha256(canonical JSON snapshot)`: a **different identity** (the content snapshot, not the raw source) | n/a |
| `dynamic_strategy_loader.load_dynamic_strategy_class` | cache key = `source.strip()` | yes |

Because admin save stores pre-stripped text, the stripped and unstripped variants agree **for admin-saved
sources**. They diverge for any path that hashes unsaved or user text. Line endings also matter. The working-tree
files are CRLF (Windows checkout), so `sha256(file bytes)` ≠ `sha256(stored LF text)`. Rule for later stages:
**canonical source = LF line endings, `.strip()`-ed, UTF-8**. Record its SHA, and verify the stored DB text
hashes back to it with both formulas.

### 4.1 Baseline file hashes (working tree, raw bytes)

| File | Bytes | Lines | EOL | SHA-256 |
|---|---|---|---|---|
| `deploy/v96/DB_STRATEGY_SOURCE.py` | 885 | 22 | CRLF | `515c23252dca6c6f305eb42adcd58132b95cdf99de7d80bbc7290bbe03e50aa0` |
| `strategies/v96_native_runtime.py` | 25,999 | 451 | CRLF | `df48d8be591f2d338f821186e4be5f0e69f206c261ff9dcf670c104ca42edf8d` |
| `strategies/v96_windowed_parent.py` | 30,868 | 619 | CRLF | `ece16158fcd332a2b0e565eb36d36aa21c21b02d89f9f56b043229af215eb5c8` |
| `strategies/v96_v35_parent_stream.py` | 23,065 | 458 | CRLF | `65625624bc6578656809744092955e77e0e9569c1ab69fbdfcebeca20986abc0` |
| `strategies/v96_exact_rolling.py` | 11,401 | 272 | CRLF | `358bf42b0a1e199f6d2f8045b684324234355abaf218bb4ac4c8c3b254941269` |
| `strategies/v96_n8_rm1_causal_state.py` | 17,786 | 385 | CRLF | `ec215eb93f3efaae2e2b9175618512c2a8da39f319de5e5b0940f226bf263d3f` |
| `strategies/v942_inside_entry_incremental_state.py` | 13,108 | 262 | CRLF | `0e6fd6b242251b0c17c918af850fc05cfc9a1da4aca5bd4cb4406be1b7debe21` |
| `strategies/v95_bos_retest_incremental_state.py` | 19,926 | 391 | CRLF | `3338647b3e852f568c9f6e9003047d10bccd889ebefab6ff6d2282849d9f80a0` |
| `strategies/v96_batch_reference.py` | 323,597 | 4,989 | CRLF | `0bbd088c63a7350027d992ebbe79fccff1e92b8de89b062e4c463db0ce9c75fb` |
| `strategies/v932_pinned_strategy.py` | 246,593 | 3,803 | CRLF | `6f23e45eed9326d74bad41c86cd503a585b28478a07d306dee3d0e880238243f` |
| `strategies/v932_trendline_stream.py` | 12,932 | 266 | CRLF | `74873a285b31b4c6c125b04d9bc327a83e82cbc657818624400abda4e1c09058` |
| `strategies/v932_original_db_source.py` | 241,364 | 3,786 | LF | `a14039584670be7b21ae1c14068b1a071291e2f6860e9e7511cbbd33ae37097c` |
| `strategies/v932_incremental.py` | 4,817 | 104 | CRLF | `021d13bfe47032604ec467bb67c7bd5dca0170c039d15540f27ed5fbf186da8d` |
| `strategies/v64_hybrid_incremental.py` | 253,697 | 4,842 | CRLF | `7e9f953673cac079bd85b455d663a73afe463862870d377ae997e8ae1d972f00` |
| `strategies/v933_causal_pinned_strategy.py` | 242,149 | 3,798 | LF | `3b51e200273fe35aa25aa8350f376830677ef24c83040c2b7d6272c47dec7012` |
| `strategies/nas100_v424_native_runtime.py` | 36,801 | 733 | CRLF | `1f1972cacf9076d8abb6aacc4c6a3080d741e630b85b2585d601b7c6314f1699` |
| `tests/fixtures/XAUUSD_M5_V9_6_MERGED_STANDALONE.py` | 318,277 | 4,904 | CRLF | `8f72d714251de5e1fbc692ae8c436ec10326bdea3d16407e925650d0c3ee023a` |
| NAS100 V4.24 DB source (exported read-only) | 314,250 chars | 5,497 | LF | strip-sha `e90e05b0…d0d5b1` |

Verified equalities: `v96_batch_reference.py[1:3787]` ≡ `v932_original_db_source.py` (ignoring EOL), and
`v932_original_db_source.py` strip-sha = DB V9.32 SHA `a63659f9…`. The pinned file differs from the original only
in the injection seam and the V3.5 `active_zones` scan list. The 2026-12-03 report states a full-dataset batch
comparison of the two at 0 mismatches over 1,655 signals.

---

## 5. Loader / security policy analysis (actual code: `app/services/dynamic_strategy_loader.py`)

### 5.1 Policy

* Imports allowed: `pandas, numpy, math, datetime, statistics, __future__, dataclasses, typing`, plus
  `.base_strategy.BaseStrategy` and **one** trusted name: `strategies.v96_native_runtime.V96NativeIncrementalStrategy`.
* Banned names/calls: `open eval exec compile input help dir globals locals vars __import__ getattr setattr
  delattr breakpoint memoryview`. Banned: any dunder attribute except `super().__init__`.
* Builtins provided: `abs all any bool dict enumerate float int len list map max min pow range reversed round
  set slice sorted str sum tuple zip object super staticmethod classmethod __build_class__ Exception
  ValueError TypeError`. **Not provided:** `isinstance, hasattr, type, id, iter, next, repr, property,
  RuntimeError, KeyError, IndexError, NotImplementedError`, and others.
* User uploads go through the same loader (`strategy_sandbox/runner.py:81`) plus process isolation, with
  `MAX_SOURCE_BYTES = 1 MiB`.

### 5.2 Compatibility scan of every module (AST scan against the policy above)

| Module | Forbidden imports | Project imports | Banned names | Missing builtins |
|---|---|---|---|---|
| V9.32 original DB source | – | – | – | – ✅ |
| NAS100 V4.24 DB source | – | – | – | – ✅ |
| `v932_pinned_strategy` | – | – | `getattr`×1 | `hasattr`, `RuntimeError` |
| `v64_hybrid_incremental` | – | – | – | `RuntimeError, AssertionError, isinstance, IndexError` |
| `v96_batch_reference` | – | `strategies.v96_n8_rm1_causal_state` (lazy) | – | `isinstance`×2 |
| `v96_native_runtime` | `hashlib json logging time` | 5 strategy modules | – | `isinstance×9, RuntimeError×6, hasattr, __name__` |
| `v96_windowed_parent` | `base64 collections contextvars hashlib json re time zlib` | 4 | `.compile×2, getattr×3, setattr` + `__dict__`, `__name__` | `isinstance×13, RuntimeError×11, id×6, type` |
| `v96_v35_parent_stream` | `base64 collections inspect io json zlib` | 1 | `getattr` + `__dict__`, `__name__` | `isinstance×11, RuntimeError×10, hasattr, type` |
| `v96_exact_rolling` | `collections fractions` | – | – | `isinstance×3, RuntimeError×2` |
| `v96_n8_rm1_causal_state` | `collections hashlib json zoneinfo` | – | `getattr, setattr` | `isinstance, hasattr×2` |
| `v942_inside_entry_incremental_state` | – | 1 | – | `hasattr, RuntimeError×2` |
| `v95_bos_retest_incremental_state` | `collections` | 1 | – | `hasattr×2, RuntimeError` |
| `v932_trendline_stream` | `contextvars inspect json` | 1 | `getattr` + `__name__` | `isinstance×7, property, ImportError, AttributeError, OSError, type` |
| `nas100_v424_native_runtime` | `ast base64 contextvars copy hashlib json time warnings zlib` | `app.services…` ×2 | `getattr×3, compile, exec, globals` + `__name__`, `__qualname__` | `type×3, property, isinstance×8, UserWarning, repr` |

**Conclusion.** A literal concatenation of the existing modules would be rejected by the loader. To pass the
loader *unchanged*, the consolidated files must re-express the incremental helpers using only the permitted
subset. All the trading rules already comply. Feasible substitutions, all strategy-local and keeping the
security policy as it is:

| Need | Sandbox-compatible substitute |
|---|---|
| `deque` | list + explicit bound / ring index |
| `json`/`zlib`/`base64` snapshot packing | plain JSON-compatible lists of floats encoded with `float.hex()` (snapshots grow ~2–4×; NAS100/GOLD window ≈ 6,000×6 values) |
| `hashlib` checksums/frame SHA | dropped from the strategy. The platform already checksums state (`native_checkpoint_store`: `sha256(canonical)`), and the runner binds checkpoints to the source SHA. Alternatively, a deterministic numpy-based digest. |
| `re` (trendline ID relabel) | hand-written scanner over the fixed `TL-(LONG|SHORT)-NNNNNNN-NNNNNNN[|:N…]` grammar |
| `contextvars` memo | instance-held memo dict passed explicitly; inside one file the memo wrapper becomes a module-local dispatch, with no cross-module patching |
| `zoneinfo` (N8 NY session) | `pd.Timestamp(...).tz_localize("UTC").tz_convert("America/New_York")` |
| `fractions.Fraction` (exact FMA) | exact integer arithmetic via `float.as_integer_ratio()`. `math.fma` exists only in Python ≥3.13; the project runs 3.12.9. |
| `isinstance`/`hasattr`/`type` | `try/except`, explicit type tags, `pd.api.types`/`np` predicates |
| `RuntimeError` | `ValueError`/`Exception` subclasses defined in-file (`class V96Error(Exception)`). The runner's handling of exception types must be checked in Stage 2. |
| `ast` gate rewrite (NAS100) | apply the absolute-gate rewrite **statically** once, and embed the rewritten text. Gate value 80000 at absolute start 0 ⇒ `generate()` identical to the original. |
| `copy.deepcopy` (NAS100 memo) | `DataFrame.copy(deep=True)` / explicit copies; or drop the memo (it is a performance optimisation only) |

Each substitution changes *implementation text*, not trading rules. Each still needs bit-exact proof in Stages 3 and 6.

### 5.3 Global monkey-patching (must not survive consolidation)

* GOLD: `v96_windowed_parent` replaces `v932_pinned_strategy.detect_trendline_events` and `htf_bias` at import.
  `v932_trendline_stream` replaces the same detector in `v932_pinned_strategy` **and** in
  `v933_causal_pinned_strategy`, and imports that 240 KB module as a side effect. In a single file these become
  local functions. No other module is touched.
* NAS100: `ExponentialMovingWindow.mean` and `DatetimeArray.strftime` are patched **process-wide**. A
  self-contained file must instead route its 84 EWM call sites through a file-local `_ewm_mean(series, …)`
  helper that calls the same pandas function. This is a mechanical rewrite with identical arithmetic, and it
  needs bit-exact proof.
* **Pre-existing sandbox observation (not changed here):** `from pandas.core.window.ewm import
  ExponentialMovingWindow` passes the import check, because the root is `pandas`. Attribute assignment to
  library classes is not blocked by the AST visitor. Sandboxed DB/user code could therefore monkey-patch
  pandas/numpy process-wide in a shared worker. Recommend a separate hardening ticket. The consolidated files
  will not rely on this.

---

## 6. What "native incremental" means today (must be decided before Stage 2)

Both approved engines are **bounded-window exact re-evaluation**:

* GOLD: retained V3.5 stream, V9.42/V9.5/N8 per-bar states, and a **frozen V9.32 re-run on 6,000 candles + pad
  per closed candle**. The documented cost is a median of ~1–1.5 s per candle. Full-history replay was explicitly
  removed (`PARENT_REPLAYS_FULL_HISTORY_ON_EACH_CANDLE = False`).
* NAS100: **frozen V4.24 re-run on 6,000 candles + pad per closed candle**, with exact EWM state continuation.

This is not "re-running full history on every candle", but it is also not a per-bar state machine for the
parent rule stack. Rewriting V9.32 (~3,800 lines, dozens of families) or V4.24 (50 layered classes) as pure
per-bar state would mean **re-implementing frozen rules**. The 2026-12-03 report deliberately avoided that, and it
carries the highest parity risk. **Recommendation:** consolidate the *existing, validated* windowed-exact design
into each file unchanged in semantics. Keep `generate()` as the authoritative full-history path. Document
the window design explicitly in each file.

---

## 7. Generic platform touch-points keyed to old module names

| Location | Current coupling | Needed (strategy-independent) |
|---|---|---|
| `dynamic_strategy_loader.TRUSTED_STRATEGY_IMPORTS` | whitelists `strategies.v96_native_runtime` | remove only **after** GOLD cutover and rollback window |
| `backtest_service.py:129` | 80K sandbox warmup only if source contains the exact V9.6 import string | generic: read a declared `REQUIRED_HISTORY_BARS` from the loaded class (or a param). Without this, a consolidated GOLD sandbox backtest gets 0 warmup and fails (`<80000 bars`). |
| `AlgoAgentXApp/lib/strategy-authoring/python-source.ts:103` | client-side import allowance for the same module | remove with the trusted import |
| `pinned_native_runtimes` / `incremental_adapter_registry` | NAS100 native selected by **SHA of the V4.24 source** | a consolidated NAS100 file with real lifecycle methods takes the generic `inspect_incremental_source` → `make_incremental_strategy_class` path; no SHA pin is needed |
| `execution_policy.NATIVE_APPROVAL_POLICIES` | V9.6 matched by `VERSION` prefix `XAUUSD_M5_V9_6`; NAS100 by declared `NATIVE_REPORT_SCHEMA` | keep the same VERSION prefix / declare the schema in the new files ⇒ no change |
| `run_xauusd_v96_extended_parity.py:528` | parent audit imports `strategies.v96_native_runtime` | audit the loaded class instead |
| `run_nas100_v424_extended_parity.py` | gate `pinned_native_runtime_selected`, `rt.SOURCE_SHA256`, `_frame_from` imports | generalise the gate to "native lifecycle loaded from DB source". **Changing gate definitions requires approval.** |
| `strategy_runner`, `retained_strategy_state`, `universal_incremental`, `native_checkpoint_store` | generic; no change needed | – |

---

## 8. Consolidation / retention classification

| File | After GOLD/NAS100 migration | Reason |
|---|---|---|
| `v96_native_runtime.py`, `v96_windowed_parent.py`, `v96_v35_parent_stream.py`, `v96_exact_rolling.py`, `v96_n8_rm1_causal_state.py`, `v942_inside_entry_incremental_state.py`, `v95_bos_retest_incremental_state.py` | **retire → archive** (`strategies/archive/` or `tests/reference/`) | V9.6-only. Keep them importable by regression tests as the "old implementation" reference. |
| `v96_batch_reference.py` | **archive as immutable reference** | independent batch oracle for parity |
| `deploy/v96/DB_STRATEGY_SOURCE.py` | archive | wrapper superseded |
| `nas100_v424_native_runtime.py` | **retire → archive** | V4.24-only; reference for parity |
| `v932_pinned_strategy.py`, `v932_trendline_stream.py`, `v932_incremental.py`, `v932_original_db_source.py`, `v64_hybrid_incremental.py`, `v933_*` | **must remain** | used by the V9.32 / V9.33 / V6.4 gates, readiness, diagnostics (other DB strategies) |
| `nas100_v48_incremental.py`, `frozen_sources/…V4_8…` | **must remain** | V4.8 strategy |
| NAS100 V4.24 original source | **add** an immutable copy to the repo (e.g. `tests/reference/NAS100_M5_V4_24_ORIGINAL.py`) | today it exists only in the prod DB |
| Universal engine, loader, contract, checkpoint store, runner, execution policy | must remain | generic infrastructure |

Projected single-file sizes. GOLD: V9.32 ≈241 KB + stateful V3.5 ≈181 KB + V9.42/V9.5/allowlist/N8 ≈78 KB +
re-expressed helpers ≈100–140 KB ⇒ **≈600–700 KB**. NAS100: ≈314 KB + ≈40–60 KB ⇒ **≈360–380 KB**. Both are under
the 1 MiB user upload limit. Admin save has no source-length limit.

---

## 9. Existing tests, evidence and known limitations

**Baseline run (2026-12-09)**, `.venv` Python 3.12.9:
`pytest tests/test_v932_parent_warmup_optimization.py tests/test_v95_*.py tests/test_v96_*.py
tests/test_broker_market_session_gap.py tests/test_tradelocker_mode_neutral_gap_recovery.py
tests/test_nas100_copy_pipeline.py tests/test_nas100_gap_recovery_retry.py`
→ **127 tests: 126 passed, 1 skipped, 0 failed, 124.5 s**. Skip: `test_v96_dataset_parity.py`
(opt-in, `V96_DATASET_PARITY=1`).

| Area | Existing evidence | Gap |
|---|---|---|
| GOLD unit/integration | 18 `test_v96_*` + V9.5/V9.32 tests | real-data test is opt-in |
| GOLD real data | `docs/V96_COMPLETE_STRATEGY_INCREMENTAL_ENGINE.md` + `scripts/v96_research/reports/*.json` (tile 6,000/12,000; right edge 7,685 rows; 6×300 e2e windows; BOS 210K streamed; N8 legacy=causal) | not re-run in Stage 1 (multi-hour) — **NOT RUN** |
| NAS100 unit tests | **none in `tests/`** exercise `nas100_v424_native_runtime` | must add in Stage 6 |
| NAS100 real data | `scripts/nas100_v424_research/*` + extended parity tool; DB report 4 windows/480 bars | not re-run — **NOT RUN** |
| Full suite | last recorded 2026-12-08: 1195 passed, 3 skipped (needs disposable PG + Redis) | to be re-run at Stage 2 start |

Datasets (located): `C:\Users\mdsah\Downloads\market_data_5m_xauusd_2021_28nov2026.csv` (+ `.v96_m5.pkl`) and
`…\market_data_5m_nas100_2021_28nov2026.csv`.

Known limitations to preserve verbatim (GOLD `KNOWN_LIMITATIONS` + report §6): numerical ties at fitted
thresholds (row 127474, 2023-04-25 05:55); V9.12 next-bar contiguity assumed at the right edge; BOS is a
133-event historical allowlist (off by default); missing-candle detection is the runner's job; the snapshot
schema bump forces a cold warmup. NAS100: approval is DEMO/PAPER only; warmup requires exactly 80,000 candles.

Other observations: `deploy/v96/DB_STRATEGY_SOURCE.py` ≠ DB text. The `.v96_backup_pre_windowed_exact_2026-12-03`
directory cited by the V9.6 report no longer exists; git history is the remaining rollback source. The
approval evidence in the DB is thinner than the report's 6×300 windows (GOLD 4×24).

---

## 10. Proposed final architecture

```
AlgoAgentXAPI/strategies/GOLD_V9_6.py      (one file, sandbox-clean, LF, ~650 KB)
  §A frozen V9.32 source (pinned variant incl. injection seam), verbatim
  §B stateful V3.5 streaming engine (from v64), verbatim rules
  §C V9.42 mask + V9.5 BOS builder/allowlist (from batch reference), verbatim rules
  §D N8/RM1 causal state
  §E bit-exact rolling kernels, V9.42/V9.5 incremental states, bounded V3.5 stream, windowed parent
     (re-expressed with sandbox-allowed constructs; no cross-module patching)
  §F class Strategy: generate / initialize / on_closed_bar / snapshot / restore / diagnostics
     VERSION keeps prefix XAUUSD_M5_V9_6 (new suffix), REQUIRED_HISTORY_BARS=80000, LIVE_APPROVED=False

AlgoAgentXAPI/strategies/NAS100_V4_24.py   (one file, sandbox-clean, ~370 KB)
  §A V4.24 source with the absolute warmup gate applied statically (every rule otherwise verbatim)
     and its EWM sites routed through a file-local helper
  §B EWM state continuation, bounded window state, pad/right-edge logic
  §C class Strategy (real lifecycle), NATIVE_REPORT_SCHEMA declared, LIVE_APPROVED=False

Shared, unchanged: dynamic loader (policy unchanged), universal_incremental bridge, incremental contract,
execution_policy, retained_strategy_state, native_checkpoint_store, strategy_runner, risk/broker layers.
Generic tweaks (approval needed): backtest warmup from declared REQUIRED_HISTORY_BARS; parity tools/gates
generalised; trusted import removed after cutover.
```

---

## 11. Decisions required before Stage 2

1. **Sandbox approach.** (A, recommended) Re-express the helpers using only the existing allowed
   imports/builtins. No security change. Snapshot format and checksum responsibility change as described in
   §5.2. (B) Extend the allowlist (e.g. `json`, `collections`, `re`, `isinstance`). This is a security-policy
   change.
2. **Incremental design.** Preserve the validated windowed-exact design (recommended) **or** demand a pure
   per-bar re-implementation of the frozen parent rules (high risk, large effort).
3. **Database target for Stage 8.** Only PROD is running. Options: start the dev stack (requires stopping prod,
   per the one-stack rule); use a scratch DB restored from a dump; or defer DB writes. Prod is not touched in
   any case.
4. **Generic platform changes** in §7 (backtest warmup, parity tool gates, trusted-import removal timing).
5. **Branch hygiene.** The working tree holds uncommitted, unrelated Funded V1 work (9 modified + 15 untracked
   files). Either commit or stash it first, or create the migration branch on top of it untouched.
6. **NAS100 reference copy.** Approve adding the exported V4.24 DB source to the repo as an immutable reference.

---

## 12. Commands run in Stage 1 (all read-only)

* `git status`, `git ls-files`, `git log` — the strategy files are committed and unmodified.
* `grep`/`sed`/`diff --strip-trailing-cr` over `strategies/`, `app/`, `tests/`, `scripts/`, `deploy/`, `docs/`, frontend.
* `docker exec algoagentx_postgres_prod psql … SELECT …` on `strategies`, `live_strategy_revisions`: SELECT only.
* V4.24 DB source exported to the session scratchpad (outside the repo) for AST analysis.
* AST policy scan (`sandbox_scan.py`, scratchpad) importing the loader's real constants.
* Baseline pytest subset (§9).
