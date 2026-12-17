# AlgoAgentX Deploy Commands

Compose projects (from the `com.docker.compose.project` labels on the existing containers):

| Stack | Project (`-p`) | Compose file | Env file | Database |
|---|---|---|---|---|
| Development | `algoagentx_dev` | `docker-compose.dev.yml` | `.env.dev` | `algoagentx_dev` |
| Production | `algoagentx` | `docker-compose.yml` | `.env.prod` | `algoagentx_prod` |

Run every command from the repository root (`D:\Stock_market\algoagentx`).

- **start / stop**: only starts or stops containers that already exist. No build, no image change, no recreate.
- **build + up -d --no-deps**: rebuilds images and recreates only the named services (redeploy).
- Both stacks bind the same host ports (3000, 8000, 5432, 6379), so stop one stack before starting the other.
- Never run `down -v`, remove containers, or prune volumes. Database and Redis data live in the named volumes.

# 1. Development (`algoagentx_dev`)

## 1.1 Check existing containers
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml ps
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml ps -a
docker ps -a --filter "label=com.docker.compose.project=algoagentx_dev"

## 1.2 Start existing containers (no build)
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml start

## 1.3 Stop existing containers (containers and volumes are kept)
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml stop

## 1.4 Rebuild and redeploy API and Web
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml build api web
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml up -d --no-deps api web

## 1.5 Redeploy workers after a backend change
All dev workers run the `algoagentx_dev-api` image, so build `api` first (1.4), then recreate the workers:
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml up -d --no-deps celery_worker backtest_dispatcher backtest_worker strategy_verify_worker alert_worker market_data_history_worker market_data_history_scheduler

## 1.6 Database migrations (development database only)
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml exec api alembic current
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml exec api alembic heads
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml exec api alembic upgrade head

## 1.7 Health
curl http://localhost:8000/health
curl -I http://localhost:3000/

## 1.8 Logs
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml logs -f --tail=100 api web
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml logs -f --tail=100 celery_worker backtest_dispatcher backtest_worker strategy_verify_worker
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml logs -f --tail=100 alert_worker market_data_history_worker market_data_history_scheduler postgres_dev redis_dev

## 1.9 Live workers (opt-in "live" profile; not started by default in development)
docker compose -p algoagentx_dev --env-file .env.dev -f docker-compose.dev.yml --profile live ps -a

---

# 2. Production (`algoagentx`)

The production `backtest_worker` and `backtest_dispatcher` services use the `backtest` profile, and `celery_worker` uses the `worker` profile. Pass the profiles so start, stop and ps include them.

## 2.1 Check existing containers
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile backtest --profile worker ps -a
docker ps -a --filter "label=com.docker.compose.project=algoagentx"

## 2.2 Start existing production containers (no build)
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile backtest --profile worker start

## 2.3 Stop existing production containers (containers and volumes are kept)
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile backtest --profile worker stop

## 2.4 Rebuild and redeploy production API and Web
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml build api web
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml up -d --no-deps api web

## 2.5 Rebuild and redeploy production workers
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile backtest --profile worker build
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile backtest --profile worker up -d --no-deps backtest_worker backtest_dispatcher celery_worker
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml up -d --no-deps alert_worker strategy_verify_worker market_data_history_worker market_data_history_scheduler live_market_worker live_strategy_worker live_reconcile_worker live_position_manager_worker live_legacy_runner_worker live_tradelocker_candle_worker live_history_worker live_dry_test_worker live_runonce_worker

# all service build of prod (full stack, including dependencies)
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml stop
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml up -d --build
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile backtest up -d

# stop service backtest related and keep running live-trading
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile backtest --profile worker stop market_data_history_worker market_data_history_scheduler strategy_verify_worker live_dry_test_worker backtest_dispatcher backtest_worker celery_worker

# stop service live-trading related and keep backtest service
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml stop live_market_worker live_strategy_worker live_reconcile_worker live_position_manager_worker live_legacy_runner_worker live_tradelocker_candle_worker live_history_worker live_runonce_worker

## 2.6 Database migrations (production database only; take a verified backup first)
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml exec api alembic current
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml exec api alembic upgrade head

## 2.7 Logs
# below command live 100 logs watch
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml logs -f api web live_market_worker live_strategy_worker live_reconcile_worker live_position_manager_worker live_history_worker redis postgres_prod live_legacy_runner_worker live_tradelocker_candle_worker

docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml logs -f --tail=100 api live_legacy_runner_worker live_history_worker live_tradelocker_candle_worker

## 2.8 If a backtest is stuck, start the celery worker
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile worker build celery_worker
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml --profile worker up -d --no-deps celery_worker

## 2.9 Check strategy speed (Windows PowerShell)
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml logs -f --tail 0 --no-color live_legacy_runner_worker | ForEach-Object {
    if ($_ -match 'RUNNER_GENERATE_COMPLETE.*deployment=([a-f0-9-]+).*total_wall_s=([\d.]+)') {
        $strategy = if ($matches[1] -eq '5270c9bb-44ec-4fe6-859a-770713e90fc1') { 'NAS100' } elseif ($matches[1] -eq '37b58214-6e8a-4224-8bcf-7f6828159db0') { 'GOLD' } else { 'OTHER' }
        "$strategy : $($matches[2]) seconds"
    }
}

## 2.10 Check strategy speed (Oracle bash)
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml logs -f --tail 0 --no-color live_legacy_runner_worker 2>&1 | grep --line-buffered 'RUNNER_GENERATE_COMPLETE' | awk '{
  if (match($0, /deployment=[a-f0-9-]+/)) {
    id=substr($0, RSTART+11, RLENGTH-11)
    mode="?"; if (match($0, /mode=[A-Z_]+/)) mode=substr($0, RSTART+5, RLENGTH-5)
    if (match($0, /total_wall_s=[0-9.]+/)) {
      seconds=substr($0, RSTART+13, RLENGTH-13)
      strategy=(id=="9d99f5d7-c813-4400-b1aa-7e0a0dde4b31" ? "NAS100" : id=="5589b40d-b090-4098-a69a-6dcb810d3a92" ? "GOLD" : id=="82983fd6-dc53-4a8b-8d4e-0c205fc41143" ? "GBPUSD" : "OTHER")
      print strftime("%H:%M:%S") " | " strategy " | " mode " | " seconds " seconds"
      fflush()
    }
  }
}'

## 2.11 GBPUSD V11.1 native incremental: parity proof + approval (Oracle bash)
The runtime is pinned to the exact DB source (`AlgoAgentXAPI/strategies/gbpusd_v111_native_runtime.py`).
Without a passed DB-bound report the deployment keeps FULL_HISTORY. Editing the strategy source removes the approval automatically (SHA-bound); rerun this after any edit.
Runs with 1 CPU / 3 GB so live trading keeps the other CPU; takes about 60-90 minutes.
```bash
docker exec algoagentx_api env | grep -v -E '^(PATH|HOSTNAME|HOME)=' > /tmp/gbp_api.env && chmod 600 /tmp/gbp_api.env
docker run --rm --network algoagentx_default --cpus 1 --memory 3g --env-file /tmp/gbp_api.env -e HOME=/tmp \
  -v "$PWD/strategy_research_plan/gbpusd_all_research_version:/data:ro" -v /tmp:/out \
  algoagentx-api:latest python -m app.tools.run_gbpusd_v111_extended_parity \
  --strategy-id usr-61d9b7ff67e547018b57fcc56cbc7d87 \
  --csv /data/market_data_5m_GBPUSD_2021-4oct2026.csv \
  --stream-bars 144 --restore-every 24 --report-file /out/gbpusd_v111_parity_report.json --approve-on-pass
rm -f /tmp/gbp_api.env
```
Check: `RUNNER_EXECUTION_POLICY deployment=82983fd6-... decision=RETAINED_INCREMENTAL reason=native_approved` in the live_legacy_runner_worker log.
The first candle after approval (or after a cold restart without checkpoint) cold-primes (about 45-65 s), then about 2-4 s per candle.
Requirements: `LIVE_STRATEGY_HISTORY_OVERRIDE_BARS=0` in `.env.prod` (with 80000 every strategy is capped at 80K and the GBPUSD prime fails with "requires exactly 160000"), and at least 160,000 stored GBPUSD.X M5 candles (backfilled on 2026-12-16, back to 2024-10-25).

## 2.12 Rollback of the 2026-12-16 GBPUSD incremental deploy
```bash
for s in api live_legacy_runner_worker live_strategy_worker live_runonce_worker live_reconcile_worker live_position_manager_worker live_market_worker live_history_worker live_tradelocker_candle_worker alert_worker; do docker tag algoagentx-$s:rollback-20261216-gbpinc algoagentx-$s:latest; done
docker compose -p algoagentx --env-file .env.prod -f docker-compose.yml up -d --no-deps api live_legacy_runner_worker live_strategy_worker live_runonce_worker live_reconcile_worker live_position_manager_worker live_market_worker live_history_worker live_tradelocker_candle_worker alert_worker
```
The old code ignores the GBPUSD approval fields (no pinned runtime -> FULL_HISTORY), so no DB change is needed to roll back.
