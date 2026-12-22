"""
Redis Cache Layer for VisionRAG
Provides a fast, shared query and embedding cache with an in-memory fallback.

The Redis client is created once and shared by the application. When Redis is
unavailable, reads and writes fall back to a local in-memory cache so the
application keeps working. A failed Redis operation is reported through
is_healthy() and structured logging instead of being silently ignored.
"""

import logging
import os
import pickle
import threading
import time
from typing import Any, Optional

import redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

logger = logging.getLogger("visionrag.cache.redis")

_SERIALIZATION_PROTOCOL = pickle.HIGHEST_PROTOCOL
# Never let a single operation block the request thread for long.
MAX_CONNECT_TIMEOUT_SECONDS = 2.0


class RedisCacheError(RuntimeError):
    """Raised when a value cannot be serialized or a cached payload is corrupt."""


class RedisCacheManager:
    """High-speed query and embedding cache backed by Redis.

    Values are pickled so any Python object (numpy arrays, nested dicts of
    results) can be cached. A TTL is applied on every write.

    Args:
        host: Redis host. Defaults to REDIS_HOST.
        port: Redis port. Defaults to REDIS_PORT.
        db: Redis database index. Defaults to REDIS_DB.
        password: Redis password. Defaults to REDIS_PASSWORD.
        username: Optional Redis username for ACL users (Redis 6+).
        ssl: Enable TLS. Defaults to REDIS_SSL.
        default_ttl_seconds: TTL used by set() when none is given.
        connect_timeout_seconds: TCP connect timeout, capped at 2 seconds.
        socket_timeout_seconds: Per-command timeout.
        fallback_enabled: Use the in-memory cache when Redis is down.
        max_memory_items: Entry cap for the in-memory fallback (LRU by insert).
    """

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        db: Optional[int] = None,
        password: Optional[str] = None,
        username: Optional[str] = None,
        ssl: Optional[bool] = None,
        default_ttl_seconds: Optional[int] = None,
        connect_timeout_seconds: Optional[float] = None,
        socket_timeout_seconds: Optional[float] = None,
        fallback_enabled: bool = True,
        max_memory_items: int = 2000,
    ) -> None:
        self.host = host or os.getenv("REDIS_HOST", "localhost")
        self.port = int(port or os.getenv("REDIS_PORT", "6379"))
        self.db = int(db if db is not None else os.getenv("REDIS_DB", "0"))
        self.password = password if password is not None else (os.getenv("REDIS_PASSWORD") or None)
        self.username = username or os.getenv("REDIS_USERNAME") or None
        self.ssl = bool(
            ssl if ssl is not None else os.getenv("REDIS_SSL", "false").lower() in ("1", "true", "yes")
        )
        self.default_ttl_seconds = int(
            default_ttl_seconds or os.getenv("REDIS_TTL_SECONDS", "3600")
        )
        self.connect_timeout_seconds = min(
            float(connect_timeout_seconds or os.getenv("REDIS_CONNECT_TIMEOUT_SECONDS", "1.0")),
            MAX_CONNECT_TIMEOUT_SECONDS,
        )
        self.socket_timeout_seconds = float(
            socket_timeout_seconds or os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS", "2.0")
        )
        self.fallback_enabled = fallback_enabled
        self.max_memory_items = max_memory_items

        self._redis: Optional[redis.Redis] = None
        self._memory_cache: dict[str, tuple[Any, Optional[float]]] = {}
        self._memory_order: list[str] = []
        self._memory_lock = threading.Lock()
        self._lock = threading.RLock()
        self._last_health_check = 0.0
        self._last_health_result = False
        # After a failed connect, wait before probing again so that a dead
        # Redis does not add latency to every cache call.
        self._reconnect_cooldown_seconds = float(
            os.getenv("REDIS_RECONNECT_COOLDOWN_SECONDS", "15")
        )
        self._next_reconnect_at = 0.0

        self._connect()
        logger.info(
            "Redis cache configured for %s:%s db=%s ssl=%s fallback=%s",
            self.host,
            self.port,
            self.db,
            self.ssl,
            self.fallback_enabled,
        )

    # ------------------------------------------------------------------ #
    # Connection handling
    # ------------------------------------------------------------------ #
    def _build_client(self) -> redis.Redis:
        """Build a client with short, bounded timeouts.

        A refused TCP connection must fail quickly. Retrying a refused
        connection in the constructor would add seconds of latency to every
        startup while Redis is still booting.
        """
        kwargs: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "db": self.db,
            "socket_connect_timeout": self.connect_timeout_seconds,
            "socket_timeout": self.socket_timeout_seconds,
            "health_check_interval": 30,
            # No internal retries: an unreachable Redis must fail in about
            # one connect timeout, not after dozens of attempts.
            "retry": Retry(NoBackoff(), 0),
        }
        if self.password:
            kwargs["password"] = self.password
        if self.username:
            kwargs["username"] = self.username
        if self.ssl:
            kwargs["ssl"] = True
        # decode_responses=False: we own the binary protocol and always
        # deserialize our own pickled payloads.
        return redis.Redis(decode_responses=False, **kwargs)

    def _connect(self) -> None:
        """Create the client and verify it with PING.

        The client is kept even when unreachable so that a Redis started
        after the application can be picked up by the next health check.
        """
        try:
            client = self._build_client()
            client.ping()
            self._redis = client
            self._last_health_result = True
            self._last_health_check = time.monotonic()
            logger.info("Connected to Redis at %s:%s (db=%s)", self.host, self.port, self.db)
        except RedisError as exc:
            self._redis = self._build_client()
            self._last_health_result = False
            self._last_health_check = time.monotonic()
            self._next_reconnect_at = time.monotonic() + self._reconnect_cooldown_seconds
            log = logger.warning if self.fallback_enabled else logger.error
            log(
                "Redis unreachable at %s:%s (%s). %s",
                self.host,
                self.port,
                exc,
                "Using in-memory fallback." if self.fallback_enabled else "Fallback disabled.",
            )

    def _get_client(self) -> Optional[redis.Redis]:
        """Return a connected Redis client, reconnecting if needed.

        Returns None when Redis is unavailable so callers can fall back.
        """
        with self._lock:
            if self._redis is None:
                return None
            now = time.monotonic()
            if not self._last_health_result and now < self._next_reconnect_at:
                return None
            try:
                self._redis.ping()
            except RedisError as exc:
                logger.debug("Redis ping failed: %s", exc)
                try:
                    self._redis = self._build_client()
                    self._redis.ping()
                    self._last_health_result = True
                    self._last_health_check = time.monotonic()
                    logger.info("Reconnected to Redis at %s:%s", self.host, self.port)
                except RedisError as reconnect_exc:
                    self._next_reconnect_at = now + self._reconnect_cooldown_seconds
                    logger.warning(
                        "Redis unavailable at %s:%s: %s",
                        self.host,
                        self.port,
                        reconnect_exc,
                    )
                    return None
            self._last_health_result = True
            self._last_health_check = time.monotonic()
            return self._redis

    def close(self) -> None:
        """Close the Redis connection pool. Safe to call multiple times."""
        with self._lock:
            if self._redis is not None:
                try:
                    self._redis.close()
                except RedisError:
                    pass
                self._redis = None
            self._last_health_result = False
        logger.info("Redis cache connection closed")

    # ------------------------------------------------------------------ #
    # Serialization
    # ------------------------------------------------------------------ #
    @staticmethod
    def _dumps(value: Any) -> bytes:
        try:
            return pickle.dumps(value, protocol=_SERIALIZATION_PROTOCOL)
        except Exception as exc:  # noqa: BLE001 - object may not be picklable
            raise RedisCacheError(f"Value is not serializable: {exc}") from exc

    @staticmethod
    def _loads(raw: bytes) -> Any:
        try:
            return pickle.loads(raw)
        except Exception as exc:  # noqa: BLE001 - corrupted or foreign payload
            raise RedisCacheError(f"Cached value could not be deserialized: {exc}") from exc

    # ------------------------------------------------------------------ #
    # In-memory fallback (insert-ordered eviction, approximates LRU)
    # ------------------------------------------------------------------ #
    def _memory_get(self, key: str) -> Optional[Any]:
        with self._memory_lock:
            item = self._memory_cache.get(key)
            if item is None:
                return None
            value, expiry = item
            if expiry is not None and expiry <= time.time():
                self._memory_cache.pop(key, None)
                try:
                    self._memory_order.remove(key)
                except ValueError:
                    pass
                return None
            return value

    def _memory_set(self, key: str, value: Any, ttl_seconds: Optional[int]) -> None:
        expiry = time.time() + ttl_seconds if ttl_seconds else None
        with self._memory_lock:
            if key not in self._memory_cache:
                self._memory_order.append(key)
            self._memory_cache[key] = (value, expiry)
            while len(self._memory_cache) > self.max_memory_items and self._memory_order:
                oldest = self._memory_order.pop(0)
                self._memory_cache.pop(oldest, None)

    def _memory_delete(self, key: str) -> bool:
        with self._memory_lock:
            existed = self._memory_cache.pop(key, None) is not None
            try:
                self._memory_order.remove(key)
            except ValueError:
                pass
            return existed

    def _memory_clear(self) -> int:
        with self._memory_lock:
            count = len(self._memory_cache)
            self._memory_cache.clear()
            self._memory_order.clear()
            return count

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def get(self, key: str) -> Optional[Any]:
        """Retrieve a value by key, or None when missing/expired."""
        if not isinstance(key, str) or not key:
            raise ValueError("key must be a non-empty string")

        client = self._get_client()
        if client is not None:
            try:
                raw = client.get(key)
                if raw is None:
                    # Missing in Redis: do not serve stale memory.
                    return None
                return self._loads(raw)
            except RedisError as exc:
                logger.warning("Redis GET failed for key %r: %s", key, exc)
            except RedisCacheError as exc:
                logger.warning("Corrupted cache entry for key %r: %s", key, exc)

        return self._memory_get(key)

    def set(self, key: str, value: Any, ttl_seconds: Optional[int] = None) -> bool:
        """Store a value with a TTL. False when neither store could take it."""
        if not isinstance(key, str) or not key:
            raise ValueError("key must be a non-empty string")
        if ttl_seconds is None:
            ttl_seconds = self.default_ttl_seconds
        if ttl_seconds is not None and ttl_seconds <= 0:
            return bool(self.delete(key))

        try:
            payload = self._dumps(value)
        except RedisCacheError as exc:
            logger.error("Cannot serialize value for key %r: %s", key, exc)
            return False

        client = self._get_client()
        if client is not None:
            try:
                if ttl_seconds:
                    client.set(key, payload, ex=int(ttl_seconds))
                else:
                    client.set(key, payload)
                # Keep memory cache consistent with Redis.
                with self._memory_lock:
                    self._memory_cache.pop(key, None)
                    try:
                        self._memory_order.remove(key)
                    except ValueError:
                        pass
                return True
            except RedisError as exc:
                logger.warning("Redis SET failed for key %r: %s", key, exc)

        self._memory_set(key, value, ttl_seconds)
        return True

    def delete(self, *keys: str) -> int:
        """Delete one or more keys. Returns the number of keys removed."""
        if not keys:
            return 0
        removed = 0
        client = self._get_client()
        if client is not None:
            try:
                removed += int(client.delete(*keys))
            except RedisError as exc:
                logger.warning("Redis DEL failed for keys %r: %s", keys, exc)
        for key in keys:
            if self._memory_delete(key):
                removed += 1
        return removed

    def exists(self, key: str) -> bool:
        """Return True when the key exists in Redis or the fallback cache."""
        if not isinstance(key, str) or not key:
            raise ValueError("key must be a non-empty string")
        client = self._get_client()
        if client is not None:
            try:
                if bool(client.exists(key)):
                    return True
            except RedisError as exc:
                logger.warning("Redis EXISTS failed for key %r: %s", key, exc)
        return self._memory_get(key) is not None

    def ttl(self, key: str) -> int:
        """Remaining TTL in seconds; -1 without expiry, -2 when missing."""
        client = self._get_client()
        if client is not None:
            try:
                return int(client.ttl(key))
            except RedisError as exc:
                logger.warning("Redis TTL failed for key %r: %s", key, exc)
        item = self._memory_cache.get(key)
        if item is None:
            return -2
        _, expiry = item
        if expiry is None:
            return -1
        return max(0, int(expiry - time.time()))

    def clear(self, pattern: Optional[str] = None) -> int:
        """Clear cached entries.

        With a pattern, only matching Redis keys are removed. Without a
        pattern the in-memory cache is always cleared; flushing the Redis
        database requires the explicit REDIS_ALLOW_FLUSH=1 opt-in because it
        is destructive for shared instances.
        """
        if pattern:
            removed = 0
            client = self._get_client()
            if client is not None:
                try:
                    for key in client.scan_iter(match=pattern, count=500):
                        removed += int(client.delete(key))
                except RedisError as exc:
                    logger.warning("Redis SCAN/DEL failed for pattern %r: %s", pattern, exc)
            # Remove the literal key matching the pattern string from memory.
            if self._memory_cache:
                with self._memory_lock:
                    if pattern in self._memory_cache:
                        self._memory_cache.pop(pattern, None)
                        try:
                            self._memory_order.remove(pattern)
                        except ValueError:
                            pass
                        removed += 1
            return removed

        removed = self._memory_clear()
        if os.getenv("REDIS_ALLOW_FLUSH", "false").lower() in ("1", "true", "yes"):
            client = self._get_client()
            if client is not None:
                try:
                    removed += int(client.flushdb())
                    logger.info("Flushed Redis database %s", self.db)
                except RedisError as exc:
                    logger.warning("Redis FLUSHDB failed: %s", exc)
        else:
            logger.warning(
                "clear() without pattern only cleared the in-memory cache. "
                "Set REDIS_ALLOW_FLUSH=1 to flush Redis too."
            )
        return removed

    def is_healthy(self) -> bool:
        """True when the last Redis health check succeeded."""
        return self._last_health_result

    def ping(self) -> bool:
        """Force a liveness check now. Returns True when Redis responds."""
        client = self._get_client()
        if client is None:
            self._last_health_result = False
            return False
        try:
            client.ping()
            self._last_health_result = True
            self._last_health_check = time.monotonic()
            return True
        except RedisError as exc:
            logger.warning("Redis ping failed: %s", exc)
            self._last_health_result = False
            return False

    def close_quietly(self) -> None:
        """close() that never raises, for application shutdown paths."""
        try:
            self.close()
        except Exception:  # noqa: BLE001 - shutdown must not fail
            logger.debug("Error while closing Redis cache", exc_info=True)


# Shared instance used by the application. Settings come from the environment so
# topology and credentials stay outside the code.
cache_manager = RedisCacheManager()
redis_cache = cache_manager