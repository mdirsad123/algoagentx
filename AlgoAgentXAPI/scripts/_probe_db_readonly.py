import asyncio
import sys
sys.path.insert(0, ".")
from app.core.config import settings
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text


async def main():
    url = settings.database_url
    safe = url.split("@")[-1] if "@" in url else url
    print("TARGET", safe)
    engine = create_async_engine(url, pool_pre_ping=True, connect_args={"timeout": 5})
    try:
        async with engine.connect() as conn:
            value = (await conn.execute(text("SELECT 1"))).scalar()
            print("SELECT1", value)
    except Exception as exc:
        print("FAILED", type(exc).__name__, str(exc)[:200])
    finally:
        await engine.dispose()


asyncio.run(main())