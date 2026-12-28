import asyncio
import hashlib
import ipaddress
import json
import logging
import time
from collections.abc import Awaitable, Callable
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.api.deps import get_current_user, get_redis, get_redis_breaker
from app.core.config import Settings, get_settings
from app.core.exceptions import RateLimitBackendUnavailableError, RateLimitError
from app.core.redis_breaker import RedisCircuitBreaker
from app.db.models import User

logger = logging.getLogger(__name__)

CREATE_LIMIT = 30
CREATE_WINDOW_SECONDS = 3600
CREATE_RATE_LIMIT_FAIL_OPEN = True

LOGIN_LIMIT = 5
LOGIN_WINDOW_SECONDS = 60
LOGIN_RATE_LIMIT_FAIL_OPEN = False

REDIRECT_LIMIT = 300
REDIRECT_WINDOW_SECONDS = 60
REDIRECT_RATE_LIMIT_FAIL_OPEN = True

_INCR_WITH_EXPIRE_LUA = """
local current = redis.call("INCR", KEYS[1])
if current == 1 then
    redis.call("EXPIRE", KEYS[1], ARGV[1])
end
return current
"""


@lru_cache(maxsize=16)
def parse_trusted_proxies(
    raw: str,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse comma-separated explicit IPs/CIDRs; reject wildcards like '*'."""
    if not raw.strip():
        return ()
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        candidate = item.strip()
        if not candidate:
            continue
        if candidate == "*":
            raise ValueError("TRUSTED_PROXY_IPS cannot contain '*'; specify explicit IPs or CIDRs.")
        networks.append(ipaddress.ip_network(candidate, strict=False))
    return tuple(networks)


def _is_trusted_proxy(
    ip_str: str,
    trusted_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    if not ip_str or not trusted_networks:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    return any(ip_obj in network for network in trusted_networks)


def get_client_ip(request: Request, settings: Settings) -> str:
    """Resolve client IP from direct peer, honoring X-Forwarded-For only for trusted proxies."""
    peer_ip = request.client.host if request.client else ""
    trusted_networks = parse_trusted_proxies(settings.TRUSTED_PROXY_IPS)
    if not _is_trusted_proxy(peer_ip, trusted_networks):
        return peer_ip

    forwarded_for = request.headers.get("x-forwarded-for", "")
    if not forwarded_for:
        return peer_ip

    hops = [part.strip() for part in forwarded_for.split(",") if part.strip()]
    for hop in reversed(hops):
        if not _is_trusted_proxy(hop, trusted_networks):
            return hop

    return hops[0] if hops else peer_ip


async def check_rate_limit(
    redis_client: Redis,
    scope: str,
    identifier: str,
    limit: int,
    window_seconds: int,
    *,
    fail_open: bool = True,
    breaker: RedisCircuitBreaker | None = None,
) -> None:
    """Enforce a Redis fixed-window limit; behavior on Redis outage is controlled by fail_open."""
    if breaker is not None and not breaker.allow_request():
        if fail_open:
            return
        raise RateLimitBackendUnavailableError()

    now = int(time.time())
    window_id = now // window_seconds
    key = f"rl:{scope}:{identifier}:{window_id}"
    try:
        count = int(await redis_client.eval(_INCR_WITH_EXPIRE_LUA, 1, key, str(window_seconds)))
    except asyncio.CancelledError:
        if breaker is not None:
            breaker.release_cancelled_probe()
        raise
    except (RedisError, OSError, TimeoutError, ValueError) as exc:
        if breaker is not None:
            breaker.record_failure(exc)
        logger.warning(
            "Redis rate limiter unavailable (scope=%s, fail_open=%s): %s",
            scope,
            fail_open,
            type(exc).__name__,
        )
        if fail_open:
            return
        raise RateLimitBackendUnavailableError() from exc

    if breaker is not None:
        breaker.record_success()

    if count > limit:
        retry_after = max(1, window_seconds - (now % window_seconds))
        raise RateLimitError(retry_after=retry_after)


def rate_limit_dependency(
    scope: str,
    limit: int,
    window_seconds: int,
    key_fn: Callable[[Request, Settings], Awaitable[str | None]],
    *,
    fail_open: bool = True,
) -> Callable[..., Awaitable[None]]:
    """Build a reusable FastAPI dependency for Redis-backed rate limiting."""

    async def _dependency(
        request: Request,
        redis_client: Annotated[Redis, Depends(get_redis)],
        settings: Annotated[Settings, Depends(get_settings)],
        breaker: Annotated[RedisCircuitBreaker | None, Depends(get_redis_breaker)],
    ) -> None:
        identifier = await key_fn(request, settings)
        if not identifier:
            return
        await check_rate_limit(
            redis_client=redis_client,
            scope=scope,
            identifier=identifier,
            limit=limit,
            window_seconds=window_seconds,
            fail_open=fail_open,
            breaker=breaker,
        )

    return _dependency


async def _redirect_key(request: Request, settings: Settings) -> str | None:
    return get_client_ip(request, settings) or "unknown"


async def limit_redirect(
    request: Request,
    redis_client: Annotated[Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
    breaker: Annotated[RedisCircuitBreaker | None, Depends(get_redis_breaker)],
) -> None:
    """Enforce configurable per-IP redirect rate limit (default 300/min/IP, fails open)."""
    identifier = await _redirect_key(request, settings)
    if not identifier:
        return
    await check_rate_limit(
        redis_client=redis_client,
        scope="redirect",
        identifier=identifier,
        limit=settings.REDIRECT_RATE_LIMIT_PER_MIN,
        window_seconds=REDIRECT_WINDOW_SECONDS,
        fail_open=REDIRECT_RATE_LIMIT_FAIL_OPEN,
        breaker=breaker,
    )


async def _login_key(request: Request, settings: Settings) -> str | None:
    try:
        body = await request.body()
        payload = json.loads(body) if body else {}
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    email = payload.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    client_ip = get_client_ip(request, settings) or "unknown"
    raw_identity = f"{client_ip}|{email.strip().lower()}"
    return hashlib.sha256(raw_identity.encode("utf-8")).hexdigest()[:32]


limit_login = rate_limit_dependency(
    scope="login",
    limit=LOGIN_LIMIT,
    window_seconds=LOGIN_WINDOW_SECONDS,
    key_fn=_login_key,
    fail_open=LOGIN_RATE_LIMIT_FAIL_OPEN,
)


async def limit_create_url(
    redis_client: Annotated[Redis, Depends(get_redis)],
    current_user: Annotated[User, Depends(get_current_user)],
    breaker: Annotated[RedisCircuitBreaker | None, Depends(get_redis_breaker)],
) -> None:
    """Enforce 30 link creations per hour per user (explicitly fails open on Redis outage)."""
    await check_rate_limit(
        redis_client=redis_client,
        scope="create",
        identifier=str(current_user.id),
        limit=CREATE_LIMIT,
        window_seconds=CREATE_WINDOW_SECONDS,
        fail_open=CREATE_RATE_LIMIT_FAIL_OPEN,
        breaker=breaker,
    )
