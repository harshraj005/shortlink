import asyncio
import logging
import time
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.exceptions import RateLimitError, UrlGoneError, UrlNotFoundError
from app.core.metrics import record_cache_event
from app.core.redis_breaker import RedisCircuitBreaker
from app.services.analytics import (
    CLICKS_STREAM_KEY,
    CLICKS_STREAM_MAXLEN,
    hash_ip,
)
from app.services.cache import _deserialize, miss_key, url_key

logger = logging.getLogger(__name__)

# Single Redis round trip for the redirect hot path:
# 1) Atomic fixed-window rate limit check
# 2) Cache lookup (url:{code} takes precedence over miss:{code})
# 3) Conditional XADD to clicks stream when url:{code} is active with no expiry
_REDIRECT_HOT_PATH_LUA = """
local count = redis.call("INCR", KEYS[1])
if count == 1 then
    redis.call("EXPIRE", KEYS[1], ARGV[1])
end
if count > tonumber(ARGV[2]) then
    return {"RATE_LIMITED", ""}
end

local raw_url = redis.call("GET", KEYS[2])
if raw_url then
    local ok, data = pcall(cjson.decode, raw_url)
    if ok and type(data) == "table" and data["status"] == "active" and data["expires_at"] == cjson.null then
        pcall(
            redis.call,
            "XADD",
            KEYS[4],
            "MAXLEN",
            "~",
            ARGV[7],
            "*",
            "url_id",
            tostring(data["id"]),
            "clicked_at",
            ARGV[3],
            "referrer",
            ARGV[4],
            "user_agent",
            ARGV[5],
            "ip_hash",
            ARGV[6]
        )
        return {"HIT_RECORDED", raw_url}
    end
    return {"HIT", raw_url}
end

local raw_miss = redis.call("GET", KEYS[3])
if raw_miss then
    return {"MISS_NEG", ""}
end

return {"MISS", ""}
"""


async def execute_redirect_hot_path(
    redis_client: Redis,
    code: str,
    client_ip: str | None,
    rl_limit: int,
    rl_window_seconds: int,
    referrer: str | None,
    user_agent: str | None,
    ip_hash_salt: str,
    breaker: RedisCircuitBreaker | None = None,
) -> tuple[str, str | None]:
    """Run rate limit + cache lookup + conditional XADD in one Redis round trip.

    Returns a tuple (outcome, long_url):
      - ("REDIRECT", long_url): active URL resolved and click already pushed to stream.
      - ("HIT_NEEDS_CHECK", raw_url): cached URL requires Python status/expiry check.
      - ("MISS", None): cache miss or Redis error/open breaker; fall back to Postgres.
    Raises RateLimitError (429), UrlNotFoundError (404), or UrlGoneError (410).
    """
    if breaker is not None and not breaker.allow_request():
        record_cache_event("error")
        return ("MISS", None)

    now_epoch = int(time.time())
    window_id = now_epoch // rl_window_seconds
    rl_identifier = client_ip or "unknown"
    rl_key = f"rl:redirect:{rl_identifier}:{window_id}"

    try:
        result = await redis_client.eval(
            _REDIRECT_HOT_PATH_LUA,
            4,
            rl_key,
            url_key(code),
            miss_key(code),
            CLICKS_STREAM_KEY,
            str(rl_window_seconds),
            str(rl_limit),
            datetime.now(UTC).isoformat(),
            (referrer or "")[:2048],
            (user_agent or "")[:1024],
            hash_ip(client_ip, ip_hash_salt) or "",
            str(CLICKS_STREAM_MAXLEN),
        )
    except asyncio.CancelledError:
        if breaker is not None:
            breaker.release_cancelled_probe()
        raise
    except (RedisError, OSError, TimeoutError) as exc:
        if breaker is not None:
            breaker.record_failure(exc)
            logger.debug("Redis hot-path error: %s", type(exc).__name__)
        else:
            logger.warning("Redis hot-path error: %s", type(exc).__name__)
        record_cache_event("error")
        return ("MISS", None)

    if breaker is not None:
        breaker.record_success()

    outcome, payload = str(result[0]), str(result[1])
    if outcome == "RATE_LIMITED":
        retry_after = max(1, rl_window_seconds - (now_epoch % rl_window_seconds))
        raise RateLimitError(retry_after=retry_after)
    if outcome == "MISS_NEG":
        record_cache_event("hit")
        raise UrlNotFoundError()
    if outcome == "HIT_RECORDED":
        record_cache_event("hit")
        try:
            cached = _deserialize(payload)
        except (ValueError, KeyError, TypeError):
            return ("MISS", None)
        if cached.status != "active":
            raise UrlGoneError()
        return ("REDIRECT", cached.long_url)
    if outcome == "HIT":
        record_cache_event("hit")
        return ("HIT_NEEDS_CHECK", payload)
    record_cache_event("miss")
    return ("MISS", None)
