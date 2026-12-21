import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

MAX_CACHE_TTL_SECONDS = 86400
NEGATIVE_CACHE_TTL_SECONDS = 60


def url_key(code: str) -> str:
    """Return Redis cache key for an active/known short code."""
    return f"url:{code}"


def miss_key(code: str) -> str:
    """Return Redis negative-cache key for an unknown short code."""
    return f"miss:{code}"


@dataclass(slots=True, frozen=True)
class CachedUrl:
    """Cached redirect metadata stored in Redis under url:{code}."""

    id: int
    long_url: str
    status: str
    expires_at: datetime | None


@dataclass(slots=True, frozen=True)
class CacheLookupResult:
    """Result of a single-round-trip MGET lookup for url:{code} and miss:{code}."""

    url: CachedUrl | None = None
    is_miss: bool = False


def _serialize(cached: CachedUrl) -> str:
    payload = {
        "id": cached.id,
        "long_url": cached.long_url,
        "status": cached.status,
        "expires_at": cached.expires_at.isoformat() if cached.expires_at is not None else None,
    }
    return json.dumps(payload)


def _deserialize(raw: str) -> CachedUrl:
    data = json.loads(raw)
    raw_expires = data.get("expires_at")
    expires_at: datetime | None = None
    if raw_expires is not None:
        expires_at = datetime.fromisoformat(raw_expires)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
    return CachedUrl(
        id=int(data["id"]),
        long_url=str(data["long_url"]),
        status=str(data["status"]),
        expires_at=expires_at,
    )


class UrlCache:
    """Redis cache wrapper for redirect lookups with graceful error fallback."""

    def __init__(self, redis_client: Redis) -> None:
        self._redis = redis_client

    async def lookup(self, code: str) -> CacheLookupResult:
        """Fetch url:{code} and miss:{code} in one MGET; url:{code} takes precedence."""
        try:
            raw_url, raw_miss = await self._redis.mget(url_key(code), miss_key(code))
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis cache error in lookup: %s", type(exc).__name__)
            return CacheLookupResult()

        if raw_url is not None:
            try:
                return CacheLookupResult(url=_deserialize(raw_url))
            except (ValueError, KeyError, TypeError) as exc:
                logger.warning("Redis cache decode error: %s", type(exc).__name__)
                return CacheLookupResult()

        if raw_miss is not None:
            return CacheLookupResult(is_miss=True)

        return CacheLookupResult()

    async def get_url(self, code: str) -> CachedUrl | None:
        """Return cached URL metadata for code, or None on miss or Redis error."""
        try:
            raw_url = await self._redis.get(url_key(code))
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis cache error in get_url: %s", type(exc).__name__)
            return None

        if raw_url is None:
            return None
        try:
            return _deserialize(raw_url)
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("Redis cache decode error: %s", type(exc).__name__)
            return None

    async def set_url(self, code: str, cached: CachedUrl) -> None:
        """Cache URL metadata under url:{code} with TTL capped at 24h or link expiry."""
        ttl = MAX_CACHE_TTL_SECONDS
        if cached.expires_at is not None:
            remaining = (cached.expires_at - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                return
            ttl = min(MAX_CACHE_TTL_SECONDS, max(1, int(remaining)))

        try:
            await self._redis.set(url_key(code), _serialize(cached), ex=ttl)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis cache error in set_url: %s", type(exc).__name__)

    async def set_miss(self, code: str) -> None:
        """Negative-cache an unknown code under miss:{code} for 60 seconds."""
        try:
            await self._redis.set(miss_key(code), "1", ex=NEGATIVE_CACHE_TTL_SECONDS)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis cache error in set_miss: %s", type(exc).__name__)

    async def clear_miss(self, code: str) -> None:
        """Remove any stale negative-cache entry for a newly created code."""
        try:
            await self._redis.delete(miss_key(code))
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis cache error in clear_miss: %s", type(exc).__name__)

    async def invalidate(self, code: str) -> None:
        """Invalidate both url:{code} and miss:{code} cache entries."""
        try:
            await self._redis.delete(url_key(code), miss_key(code))
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis cache error in invalidate: %s", type(exc).__name__)
