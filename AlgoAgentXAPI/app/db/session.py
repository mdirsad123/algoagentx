from contextlib import asynccontextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from ..core.config import settings

# Create async engine with safe long-running query tolerance.
# Broker/SMTP/Redis external timeouts are intentionally not changed here.
connect_args = {}
if settings.database_url.startswith("postgresql+asyncpg"):
    connect_args = {
        "command_timeout": 14400,
        # Fail fast during a transient Docker DNS/network outage.  The old
        # asyncpg default could leave browser requests hanging for ~60-90s.
        "timeout": max(3, int(settings.db_connect_timeout_seconds)),
    }



from .query_metrics import finish_database_query_timer, start_database_query_timer


def _before_cursor_execute(connection, cursor, statement, parameters, context, executemany) -> None:
    start_database_query_timer(connection)


def _after_cursor_execute(connection, cursor, statement, parameters, context, executemany) -> None:
    finish_database_query_timer(connection)


def _handle_db_error(exception_context) -> None:
    finish_database_query_timer(getattr(exception_context, "connection", None), failed=True)


engine = create_async_engine(
    settings.database_url,
    echo=False,  # Set to True for SQL logging in development
    future=True,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_size=max(1, int(settings.db_pool_size)),
    max_overflow=max(0, int(settings.db_max_overflow)),
    pool_timeout=max(3, int(settings.db_pool_timeout_seconds)),
    connect_args=connect_args,
)

# Context-scoped SQL timing. No SQL text or bind parameters are recorded.
event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
event.listen(engine.sync_engine, "after_cursor_execute", _after_cursor_execute)
event.listen(engine.sync_engine, "handle_error", _handle_db_error)

# Create async session factory
async_session = sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


@asynccontextmanager
async def get_db_session() -> AsyncSession:
    """
    Dependency to get async database session
    """
    session = async_session()
    try:
        yield session
    finally:
        await session.close()
