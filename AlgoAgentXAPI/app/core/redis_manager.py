"""
Redis connection manager with health checks and fallback support.
"""

import logging
import asyncio
import redis.asyncio as aioredis
from typing import Optional, Any
from contextlib import asynccontextmanager
from .config import settings

logger = logging.getLogger(__name__)


class RedisManager:
    """Manages Redis connections with health checks and fallback logic."""

    def __init__(self):
        self._redis_client: Optional[aioredis.Redis] = None
        self._is_connected = False
        self._connection_error = None
        self._connect_lock = asyncio.Lock()

    async def initialize(self) -> bool:
        """Initialize/reconnect Redis without racing concurrent callers."""
        async with self._connect_lock:
            try:
                if self._redis_client is not None:
                    try:
                        await self._redis_client.close()
                    except Exception:
                        pass
                redis_url = self._get_redis_url()
                logger.debug("Initializing Redis connection")
                self._redis_client = aioredis.from_url(
                    redis_url,
                    decode_responses=False,
                    socket_connect_timeout=5,
                    socket_timeout=5,
                    retry_on_timeout=True,
                    health_check_interval=15,
                )
                await self._redis_client.ping()
                self._is_connected = True
                self._connection_error = None
                logger.debug("Redis connection established successfully")
                return True
            except Exception as e:
                self._is_connected = False
                self._connection_error = type(e).__name__
                logger.error(f"Redis connection failed: {e}")
                return False

    async def ensure_connected(self) -> bool:
        """Return a healthy Redis client, reconnecting after transient DNS/network loss."""
        if self._redis_client is not None and self._is_connected:
            try:
                await self._redis_client.ping()
                return True
            except Exception as exc:
                self._is_connected = False
                self._connection_error = type(exc).__name__
        return await self.initialize()

    def _get_redis_url(self) -> str:
        """Get Redis URL from environment variables with fallback logic."""
        # Try REDIS_URL first (most specific)
        redis_url = getattr(settings, 'redis_url', None)
        if redis_url and redis_url != "redis://localhost:6379/0":
            return redis_url
            
        # Try individual components
        redis_host = getattr(settings, 'redis_host', 'localhost')
        redis_port = getattr(settings, 'redis_port', 6379)
        redis_db = getattr(settings, 'redis_db', 0)
        
        return f"redis://{redis_host}:{redis_port}/{redis_db}"

    def _masked_redis_url(self) -> str:
        from urllib.parse import urlsplit, urlunsplit

        try:
            parts = urlsplit(self._get_redis_url())
            host = parts.hostname or ""
            netloc = f"{host}:{parts.port}" if parts.port else host
            if parts.username or parts.password:
                netloc = f"***@{netloc}"
            return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        except Exception:
            return "redis://***"

    @property
    def is_available(self) -> bool:
        """Check if Redis is available and connected."""
        return self._is_connected and self._redis_client is not None

    @property
    def client(self) -> Optional[aioredis.Redis]:
        """Get Redis client if available."""
        if not self.is_available:
            return None
        return self._redis_client

    async def health_check(self) -> dict:
        """
        Perform Redis health check.
        
        Returns:
            dict: Health status with connection details
        """
        status = {
            "redis_available": self.is_available,
            "connection_error": self._connection_error,
            # Never return the password part of the URL (this payload is served by /health/redis).
            "redis_url": self._masked_redis_url(),
        }
        
        if self.is_available:
            try:
                info = await self._redis_client.info()
                status.update({
                    "redis_version": info.get("redis_version"),
                    "used_memory_human": info.get("used_memory_human"),
                    "connected_clients": info.get("connected_clients")
                })
            except Exception as e:
                status["health_check_error"] = type(e).__name__
                status["redis_available"] = False
        
        return status

    async def close(self):
        """Close Redis connection."""
        if self._redis_client:
            await self._redis_client.close()
            self._redis_client = None
            self._is_connected = False


# Global Redis manager instance
redis_manager = RedisManager()


@asynccontextmanager
async def get_redis_client():
    """
    Context manager for Redis client with automatic cleanup.
    
    Usage:
        async with get_redis_client() as redis:
            await redis.ping()
    """
    if not redis_manager.is_available:
        raise RuntimeError("Redis is not available")
    
    try:
        yield redis_manager.client
    except Exception as e:
        logger.error(f"Redis operation failed: {e}")
        raise