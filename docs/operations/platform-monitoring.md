# Platform monitoring: what it covers and what needs an external monitor

Admin → **Platform Operations** (`GET /api/v1/admin/platform-operations`) is a read-only snapshot
built by `app/services/platform_monitoring.py`. The alert worker evaluates the same snapshot every
`PLATFORM_MONITOR_INTERVAL_SECONDS` (default 300) and notifies admins in-app, at most once per
condition per `PLATFORM_ALERT_COOLDOWN_SECONDS` (default 3600).

## External uptime monitoring is required

The API cannot report its own total outage: if the API container, its network or the reverse proxy
is down, nobody can load Platform Operations, and the alert worker does not watch the API.

Configure an external uptime check (any hosted uptime service, or a probe on a different machine):

| Check | Target | Expect | Suggested interval |
|---|---|---|---|
| API liveness | `https://<api-domain>/health` | HTTP 200 | 1 min |
| Database through the API | `https://<api-domain>/health/db` | HTTP 200, `db_available: true` | 5 min |
| Web app | `https://<web-domain>/` | HTTP 200 | 5 min |

Alert after 2–3 consecutive failures, and send the alert to a channel that does not depend on
AlgoAgentX (email/SMS from the monitoring service itself). The health endpoints return no
credentials or connection strings.

## What each section measures

- **Workers.** Healthy when either the Celery `inspect ping` answers or the Redis heartbeat is
  fresh. *Stale* means the heartbeat is older than its TTL. *Not reporting* means there is no
  heartbeat and no ping reply.
  - Heartbeat keys: `live:worker_health:<role>` (live workers), `alerts:worker:heartbeat`, and
    `backtest:dispatcher:heartbeat` (TTL 120 s, written after every successful dispatch cycle).
- **Email.** Notification emails only. A failure is an SMTP send error, or SMTP not ready, recorded
  in `notifications.email_error` as an error class only. OTP, password-reset and login-alert emails
  are not counted.
- **Server.** The **API container only**: disk, memory as seen inside the container, and load
  average. Database, Redis and worker containers and the Docker host need host-level monitoring
  (for example `docker stats`, node exporter, or the cloud provider's metrics).
