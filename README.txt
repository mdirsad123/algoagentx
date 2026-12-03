V9.6 diagnostic-only patch

Extract this ZIP into the repository root (the folder containing docker-compose.yml).
It adds this new file next to the existing V9.32/V9.33 diagnostic:
  AlgoAgentXAPI/app/tools/diagnose_xauusd_v96_incremental.py

It does not overwrite diagnose_xauusd_incremental.py.

After extraction, from the repository root:
  docker compose --env-file .env.prod -f docker-compose.yml build api
  $D = "YOUR_DEPLOYMENT_UUID"
  docker compose --env-file .env.prod -f docker-compose.yml run --rm --no-deps api python -m app.tools.diagnose_xauusd_v96_incremental --deployment-id $D

The one-off api container reads the DB and current API service settings. It does not recreate/restart the running api or any worker. The diagnostic is read-only and never submits orders.
