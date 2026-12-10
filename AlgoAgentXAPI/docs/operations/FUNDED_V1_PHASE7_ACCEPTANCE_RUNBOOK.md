# AlgoAgentX Funded V1 — Phase 7 Acceptance & DEMO Soak

**Purpose:** Validate the complete Funded V1 release candidate before Phase 8 production release.

**Current source head:** `20270105_funded_profile_versions` (verify again before running).

**Priority broker:** TradeLocker DEMO. cTrader, MT5 and other providers remain unsupported for funded execution unless their provider-specific exposure and protection tests are explicitly passed.

## Safety boundary

- Use a dedicated disposable PostgreSQL database and a dedicated non-zero Redis database for automated tests.
- Never point test variables at development or production databases.
- Do not load `.env.prod` into the test process.
- Automated tests must use fake brokers; they must not submit, modify, cancel or close real broker orders.
- The TradeLocker read-only verification script uses GET requests only.
- Actual DEMO order/close/cancel tests require separate explicit operator approval and a designated DEMO account.
- No LIVE broker account or LIVE order is permitted in Phase 7.
- Do not apply migrations to production as part of Phase 7.

## Gate 0 — Source and migration readiness

From `AlgoAgentXAPI/`:

```bash
python -m alembic heads
python -m alembic history
```

Expected single head for this source snapshot: `20270105_funded_profile_versions`.

Confirm the Phase 1A–Phase 6 migration chain is linear and render the offline upgrade SQL from the known pre-funded head through the current head. Offline SQL generation does not apply anything:

```bash
python -m alembic upgrade 20261230:20270105_funded_profile_versions --sql > /tmp/funded-v1-phase7-upgrade.sql
```

Do not infer the database's applied revision from the source tree. Query only the dedicated acceptance database when its owner has confirmed it is disposable.

## Gate 1 — Automated PostgreSQL + Redis acceptance suite

Prepare:

- `FUNDED_STATE_TEST_DATABASE_URL`: an empty disposable PostgreSQL database whose database name contains `test`, `scratch`, `disposable`, or `acceptance`; never use a database named or intended for dev/prod.
- `FUNDED_STATE_TEST_REDIS_URL`: a dedicated Redis logical database numbered 1–15 (DB 15 is the established test convention). The tests use isolated keys/streams; do not use Redis DB 0.
- Install the backend's pinned `requirements.txt` dependencies in the test environment.

Run:

```bash
./scripts/run_funded_phase7_acceptance.sh
```

The script sets the app's `DATABASE_URL` and `REDIS_URL` to those test-only endpoints, disables SMTP and broker order execution, checks required Python dependencies, and runs the complete backend test suite. It does not run Alembic against a database and does not contact a broker.

Required coverage from the existing Phase 1–6 tests:

- Account ownership, profile/phase snapshot and state recovery.
- Outbox delivery, Redis rebuild and stale/out-of-order event handling.
- Concurrent reservations across deployments sharing one broker account.
- External positions, pending entries, fills, partial fills, cancellations and UNKNOWN reservations.
- TradeLocker position/order classification, risk sizing and contract checks using fixtures.
- Funded backtest drawdown, target, qualification and reporting behavior.
- Market closure, bounded gap recovery, chronological replay, stale-signal suppression and restart recovery.
- Account lock, close/cancel protection workflow, flat verification, retry and manual-action state.
- Independent funded follower sizing, dispatch idempotency and failure isolation.
- Profile ownership, template lineage, optimistic version updates and frozen account snapshots.
- Standard Live and Standard Backtest regressions.

A test suite that reports database-backed cases as skipped is **not** a passing Phase 7 gate. Investigate every skip and distinguish intentional platform/data skips from missing PostgreSQL/Redis prerequisites.

## Gate 2 — TradeLocker DEMO read-only verification

Run this from the API project environment with the designated TradeLocker DEMO broker-account UUID:

```bash
python scripts/tradelocker_funded_readonly_check.py <TRADELOCKER_DEMO_BROKER_ACCOUNT_UUID>
```

The script is read-only and refuses non-TradeLocker or non-DEMO accounts. It must not be modified to bypass those checks.

Review and record:

1. Account currency, balance and equity fields.
2. Whether `sum(position.unrealizedPl)` matches gross or net open PnL; repeat if small quote movement affects comparison.
3. Actual active-order and history status words, including final/refused/rejected/cancelled cases.
4. Position and order field shapes, protective-order classification and completeness.
5. XAUUSD and NAS100 broker specifications versus the instrument master: tick size, lot size, lot step, min/max lot and quote currency.
6. Trade session calendar response and OPEN/CLOSED/UNKNOWN classification.
7. Any mismatch must remain fail-closed; do not override contract checks using guessed values.

Never paste tokens, passwords, account numbers or raw credential-bearing responses into a report.

## Gate 3 — Controlled DEMO functional scenarios

Only after Gate 1 and Gate 2 pass, and after the operator separately approves broker actions, use designated DEMO accounts only.

Run scenarios in this order:

1. **Single account:** one TradeLocker DEMO account, one funded profile/phase, one deployment. Verify account state activation, fresh equity, complete exposure, position sizing, reservation-before-submit, fill reconciliation and close reconciliation.
2. **Shared account:** two funded deployments on the same broker account. Verify one common risk budget and no overspending under concurrent eligible signals.
3. **Independent accounts:** two different DEMO broker accounts with different account sizes/profile phases. Verify separate snapshots, budgets, status and locks.
4. **Follower isolation:** one source and at least two eligible TradeLocker DEMO followers with different balances and fixed-risk settings. Verify independently calculated quantities. Reject/timeout/lock one follower and verify the other eligible follower still receives its independent result.
5. **Target on source:** verify only the source account locks and protection runs; followers and unrelated accounts remain active.
6. **Target on follower:** verify only that follower locks and protects its own broker account.
7. **Breach on one account:** verify no global strategy stop and no effect on another account.
8. **Protection failures:** test partial close, cancel failure, timeout/ambiguous result, retry, worker restart and final fresh flat verification. Do not force these failures against a real broker; use adapter fault injection where possible.
9. **Market closure/reopen:** verify confirmed closure suppresses needless recovery, then bounded backfill and strategy rebuild/restore occur after reopening. The first candle after a verified closure remains non-trading by the current design; the next eligible fresh closed candle is processed once.
10. **Manual lifecycle:** confirm official pass and phase transition require explicit owner action; no broker account is created and no phase is auto-assigned.

Capture a sanitized result for each scenario. Do not expose credentials or full account identifiers.

## Gate 4 — DEMO soak (2–4 weeks target)

This is an observation period, not a background task ChatGPT can perform. Record one daily entry while the controlled DEMO deployments run.

Daily record:

- Date/time and build identifier.
- Sanitized account alias, provider, DEMO environment, profile version and phase.
- Broker snapshot age and exposure snapshot age/completeness.
- Account status, daily/max drawdown headroom, reserved risk and counted open exposure.
- Number of signals, reservations, submitted/filled/rejected/UNKNOWN orders.
- Copy dispatch results per follower.
- Protection runs/actions and flat-verification status.
- Candle session/gap state, recovery attempts and last processed candle.
- API/worker/Redis restarts and state-rebuild result.
- Anomalies, operator action and resolution.

### Immediate stop conditions

Pause new funded DEMO entries and investigate if any of these occurs:

- Approved order risk exceeds the computed account budget or firm cap.
- Stale, incomplete or unknown exposure authorizes an order.
- Two deployments overspend the same account budget.
- One account's lock, target or breach affects another account.
- Guard-generated close/cancel action is copied as a strategy order.
- A duplicate or stale historical signal reaches the broker.
- Protection reports VERIFIED_FLAT without a fresh complete empty broker book.
- An ambiguous order submission is resent without reconciliation.
- A profile/phase snapshot changes without explicit application and revalidation.
- Standard Live or Standard Backtest behavior regresses.

Resume only after root cause, corrective change, focused regression and explicit operator approval.

## Phase 7 exit criteria

Phase 7 is accepted only when:

- Gate 0 passes and the acceptance database schema is at the intended source head.
- Gate 1 passes with all PostgreSQL/Redis workflow tests executed; no infrastructure-related skips remain.
- Gate 2 passes against the actual designated TradeLocker DEMO account, with no unresolved contract, PnL, order-status or session-calendar mismatch.
- Gate 3 passes for the supported TradeLocker DEMO paths, with sanitized evidence.
- Gate 4 completes the planned soak period with no unresolved stop-condition incident.
- Standard regression remains clean.
- Unsupported providers remain explicitly blocked.

A code-only or fake-broker test pass is not equivalent to real broker acceptance. Passing Phase 7 does not guarantee a challenge pass or payout.

## Current known carry-over blockers

- Phase 3 PostgreSQL advisory-lock/JSONB recovery test was not run in the prior report.
- Phase 4 PostgreSQL protection workflow tests were not run in the prior report.
- Phase 5 PostgreSQL follower mapping/dispatch tests were not run in the prior report.
- Phase 6 did not include a real PostgreSQL profile-version transaction test in the reported test set.
- TradeLocker DEMO read-only verification has not been run in the prior reports.
- Phase 1A–Phase 6 migrations were not applied to a persistent development or production database in the prior reports.

Resolve these in the dedicated acceptance environment before declaring Funded V1 ready for production.
