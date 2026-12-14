"""Context-scoped SQL timing. Collects durations only; never records SQL or bind values."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from time import perf_counter

_ACTIVE_DB_QUERY_METRICS = ContextVar("algoagentx_active_db_query_metrics", default=None)
_DB_QUERY_STACK_KEY = "_algoagentx_db_query_timers"


def start_database_query_timer(connection) -> None:
    metrics = _ACTIVE_DB_QUERY_METRICS.get()
    if metrics is not None:
        connection.info.setdefault(_DB_QUERY_STACK_KEY, []).append((metrics, perf_counter()))


def finish_database_query_timer(connection, *, failed: bool = False) -> None:
    if connection is None:
        return
    stack = connection.info.get(_DB_QUERY_STACK_KEY) or []
    if not stack:
        return
    metrics, started_at = stack.pop()
    metrics["query_count"] = int(metrics.get("query_count", 0)) + 1
    metrics["query_duration_ms"] = float(metrics.get("query_duration_ms", 0.0)) + (perf_counter() - started_at) * 1000
    if failed:
        metrics["query_failures"] = int(metrics.get("query_failures", 0)) + 1


@contextmanager
def collect_database_query_metrics(metrics: dict):
    """Collect SQL execution time in the current async context without logging SQL/params."""
    token = _ACTIVE_DB_QUERY_METRICS.set(metrics)
    try:
        yield metrics
    finally:
        _ACTIVE_DB_QUERY_METRICS.reset(token)


def measure_database_queries(logger, event_name: str):
    """Decorate an async endpoint helper and emit query count/time without SQL or bind values."""
    def decorate(func):
        @wraps(func)
        async def wrapped(*args, **kwargs):
            metrics = {"query_count": 0, "query_duration_ms": 0.0, "query_failures": 0}
            deployment = args[1] if len(args) > 1 else kwargs.get("row")
            deployment_id = getattr(deployment, "id", None)
            started_at = perf_counter()
            try:
                with collect_database_query_metrics(metrics):
                    return await func(*args, **kwargs)
            finally:
                logger.info(
                    "%s deployment=%s query_count=%s query_failures=%s db_query_ms=%.1f total_ms=%.1f",
                    event_name, deployment_id, metrics["query_count"], metrics["query_failures"],
                    metrics["query_duration_ms"], (perf_counter() - started_at) * 1000,
                )
        return wrapped
    return decorate
