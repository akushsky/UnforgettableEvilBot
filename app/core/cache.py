import hashlib
import json
import time
from collections.abc import Callable
from functools import wraps
from typing import Any, TypeVar

import redis

from config.logging_config import get_logger
from config.settings import settings


def serialize_for_cache(obj: Any) -> Any:
    """Serialize objects for caching, handling SQLAlchemy objects"""
    if hasattr(obj, "__dict__"):
        # Handle SQLAlchemy objects
        if hasattr(obj, "_sa_instance_state"):
            # Convert SQLAlchemy object to dict
            result = {}
            for key, value in obj.__dict__.items():
                if not key.startswith("_"):
                    if hasattr(value, "isoformat"):  # datetime objects
                        result[key] = value.isoformat()
                    elif hasattr(value, "__dict__") and hasattr(
                        value, "_sa_instance_state"
                    ):
                        # Nested SQLAlchemy object
                        result[key] = serialize_for_cache(value)
                    else:
                        result[key] = value
            return result
        else:
            # Regular object, convert to dict
            return {k: v for k, v in obj.__dict__.items() if not k.startswith("_")}
    elif hasattr(obj, "isoformat"):  # datetime objects
        return obj.isoformat()
    elif isinstance(obj, list | tuple):
        return [serialize_for_cache(item) for item in obj]
    elif isinstance(obj, dict):
        return {k: serialize_for_cache(v) for k, v in obj.items()}
    else:
        return obj


logger = get_logger(__name__)


class CacheManager:
    """Cache manager with Redis and in-memory cache support"""

    def __init__(self):
        """Init  ."""
        self.logger = get_logger(__name__)
        self._redis_client = None
        self._memory_cache = {}
        self._memory_cache_ttl = {}
        self._hits = {"redis": 0, "memory": 0}
        self._misses = {"redis": 0, "memory": 0}

        if not settings.REDIS_ENABLED:
            self.logger.info("Redis cache disabled (REDIS_ENABLED=false)")
            return

        # Initialize Redis if available; bounded timeouts so a dead Redis
        # cannot hang startup or a request on the OS TCP timeout.
        try:
            self._redis_client = redis.from_url(
                settings.REDIS_URL,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            self._redis_client.ping()
            self.logger.info("Redis cache initialized successfully")
        except Exception as e:
            self.logger.warning(f"Redis not available, using in-memory cache: {e}")
            self._redis_client = None

    def _generate_key(self, prefix: str, *args, **kwargs) -> str:
        """Generate a cache key based on arguments"""
        key_data = f"{prefix}:{args!s}:{sorted(kwargs.items())!s}"
        return hashlib.sha256(key_data.encode()).hexdigest()

    def get(self, key: str, default: Any = None) -> Any:
        """Get a value from cache"""
        try:
            # Try Redis first
            if self._redis_client:
                value = self._redis_client.get(key)
                if value:
                    # Record cache hit
                    self._hits["redis"] += 1
                    self._record_cache_operation("get", "redis", True)
                    cached_value = json.loads(value)
                    # Note: Redis values are already serialized, so we return as-is
                    return cached_value
                else:
                    # Record cache miss
                    self._misses["redis"] += 1
                    self._record_cache_operation("miss", "redis", False)

            # Then the in-memory cache
            if key in self._memory_cache:
                # Check TTL
                if (
                    key in self._memory_cache_ttl
                    and time.time() > self._memory_cache_ttl[key]
                ):
                    del self._memory_cache[key]
                    del self._memory_cache_ttl[key]
                    self._misses["memory"] += 1
                    self._record_cache_operation("miss", "memory", False)
                    return default
                # Record cache hit
                self._hits["memory"] += 1
                self._record_cache_operation("get", "memory", True)
                return self._memory_cache[key]

            # Record cache miss
            self._misses["memory"] += 1
            self._record_cache_operation("miss", "memory", False)
            return default

        except Exception as e:
            self.logger.error(f"Error getting from cache: {e}")
            return default

    def set(self, key: str, value: Any, ttl: int = 3600) -> bool:
        """Set a value in cache"""
        try:
            # Serialize the value for caching
            serialized_value = serialize_for_cache(value)

            # Save to Redis
            if self._redis_client:
                self._redis_client.setex(key, ttl, json.dumps(serialized_value))

            # Save to the in-memory cache
            self._memory_cache[key] = serialized_value
            if ttl > 0:
                self._memory_cache_ttl[key] = time.time() + ttl

            return True

        except Exception as e:
            self.logger.error(f"Error setting cache: {e}")
            return False

    def delete(self, key: str) -> bool:
        """Delete a value from cache"""
        try:
            # Remove from Redis
            if self._redis_client:
                self._redis_client.delete(key)

            # Remove from the in-memory cache
            if key in self._memory_cache:
                del self._memory_cache[key]
            if key in self._memory_cache_ttl:
                del self._memory_cache_ttl[key]

            return True

        except Exception as e:
            self.logger.error(f"Error deleting from cache: {e}")
            return False

    def _record_cache_operation(self, operation: str, cache_type: str, hit: bool):
        """Record cache operation for metrics"""
        try:
            from app.core.metrics import metrics_collector

            if metrics_collector:
                metrics_collector.record_cache_operation(operation, cache_type, hit)
        except ImportError:
            # Metrics collector not available, skip recording
            pass

    def clear(self, pattern: str = "*") -> bool:
        """Clear cache by pattern"""
        try:
            # Clear Redis (SCAN instead of KEYS so we never block the server)
            if self._redis_client:
                batch = []
                for key in self._redis_client.scan_iter(match=pattern, count=500):
                    batch.append(key)
                    if len(batch) >= 500:
                        self._redis_client.delete(*batch)
                        batch.clear()
                if batch:
                    self._redis_client.delete(*batch)

            # Clear memory cache
            if pattern == "*":
                self._memory_cache.clear()
                self._memory_cache_ttl.clear()
            else:
                # Simple prefix-based cleanup for memory cache
                keys_to_delete = [
                    k for k in self._memory_cache if k.startswith(pattern[:-1])
                ]
                for key in keys_to_delete:
                    del self._memory_cache[key]
                    if key in self._memory_cache_ttl:
                        del self._memory_cache_ttl[key]

            return True

        except Exception as e:
            self.logger.error(f"Error clearing cache: {e}")
            return False

    @staticmethod
    def _hit_ratio(hits: int, misses: int) -> float:
        total = hits + misses
        return round(hits / total, 4) if total else 0.0

    def get_stats(self) -> dict[str, Any]:
        """Get cache statistics"""
        stats: dict[str, Any] = {
            "memory_cache_size": len(self._memory_cache),
            "memory_cache_ttl_size": len(self._memory_cache_ttl),
            "redis_available": self._redis_client is not None,
            "redis_enabled": bool(settings.REDIS_ENABLED),
            "memory_hits": self._hits["memory"],
            "memory_misses": self._misses["memory"],
            "redis_hits": self._hits["redis"],
            "redis_misses": self._misses["redis"],
            "memory_hit_ratio": self._hit_ratio(
                self._hits["memory"], self._misses["memory"]
            ),
            "redis_hit_ratio": self._hit_ratio(
                self._hits["redis"], self._misses["redis"]
            ),
        }

        if self._redis_client:
            try:
                info = self._redis_client.info()
                stats.update(
                    {
                        "redis_used_memory": info.get("used_memory_human", "N/A"),
                        "redis_connected_clients": info.get("connected_clients", 0),
                        "redis_keyspace_hits": info.get("keyspace_hits", 0),
                        "redis_keyspace_misses": info.get("keyspace_misses", 0),
                    }
                )
            except Exception as e:
                stats["redis_error"] = str(e)

        return stats


# Global instance of the cache manager
cache_manager = CacheManager()

F = TypeVar("F", bound=Callable[..., Any])


def cached(prefix: str = "cache", ttl: int = 3600):
    """Decorator for caching function results"""

    def decorator(func: F) -> F:
        """Decorator function.

        Args:
            func: Description of func.
        """

        @wraps(func)
        async def async_wrapper(*args, **kwargs):
            """Async Wrapper."""
            cache_key = cache_manager._generate_key(prefix, *args, **kwargs)

            # Try to get from cache
            cached_result = cache_manager.get(cache_key)
            if cached_result is not None:
                logger.debug(f"Cache hit for {func.__name__}")
                return cached_result

            # Execute the function
            result = await func(*args, **kwargs)

            # Save to cache
            cache_manager.set(cache_key, result, ttl)
            logger.debug(f"Cache miss for {func.__name__}, stored result")

            return result

        @wraps(func)
        def sync_wrapper(*args, **kwargs):
            """Sync Wrapper."""
            cache_key = cache_manager._generate_key(prefix, *args, **kwargs)

            # Try to get from cache
            cached_result = cache_manager.get(cache_key)
            if cached_result is not None:
                logger.debug(f"Cache hit for {func.__name__}")
                return cached_result

            # Execute the function
            result = func(*args, **kwargs)

            # Save to cache
            cache_manager.set(cache_key, result, ttl)
            logger.debug(f"Cache miss for {func.__name__}, stored result")

            return result

        # Return an async or sync wrapper
        if hasattr(func, "__code__") and func.__code__.co_flags & 0x80:  # CO_COROUTINE
            return async_wrapper  # type: ignore
        else:
            return sync_wrapper  # type: ignore

    return decorator


def invalidate_cache(pattern: str = "*"):
    """Decorator for cache invalidation"""

    def decorator(func):
        @wraps(func)
        async def async_wrapper(*args, **kwargs):
            """Async Wrapper."""
            result = await func(*args, **kwargs)
            cache_manager.clear(pattern)
            logger.debug(f"Cache invalidated for pattern: {pattern}")
            return result

        @wraps(func)
        def sync_wrapper(*args, **kwargs):
            """Sync Wrapper."""
            result = func(*args, **kwargs)
            cache_manager.clear(pattern)
            logger.debug(f"Cache invalidated for pattern: {pattern}")
            return result

        # Return an async or sync wrapper
        if hasattr(func, "__code__") and func.__code__.co_flags & 0x80:  # CO_COROUTINE
            return async_wrapper
        else:
            return sync_wrapper

    return decorator
