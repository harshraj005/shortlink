import time
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import RedirectResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_analytics_publisher, get_cache, get_redis, get_redis_breaker
from app.core.config import Settings, get_settings
from app.core.exceptions import RateLimitError, UrlGoneError, UrlNotFoundError
from app.core.metrics import record_redirect
from app.core.rate_limit import REDIRECT_WINDOW_SECONDS, check_rate_limit, get_client_ip
from app.core.redis_breaker import RedisCircuitBreaker
from app.db.session import get_db
from app.services import url_service
from app.services.analytics import AnalyticsPublisher
from app.services.cache import UrlCache, _deserialize
from app.services.redirect_hot_path import execute_redirect_hot_path

router = APIRouter(tags=["redirect"])


@router.get("/{code}")
async def redirect_short_url(
    code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis_client: Annotated[Redis, Depends(get_redis)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    analytics: Annotated[AnalyticsPublisher, Depends(get_analytics_publisher)],
    settings: Annotated[Settings, Depends(get_settings)],
    breaker: Annotated[RedisCircuitBreaker | None, Depends(get_redis_breaker)],
) -> RedirectResponse:
    """Redirect visitor to the original long URL using HTTP 302."""
    start = time.perf_counter()
    client_ip = get_client_ip(request, settings) or None
    referrer = request.headers.get("referer")
    user_agent = request.headers.get("user-agent")

    # Fast path: 1 Redis round trip (rate limit + cache lookup + conditional XADD)
    # when cache, analytics, and rate limiter share the same Redis client.
    if cache._redis is redis_client and analytics._redis is redis_client:
        try:
            outcome, payload = await execute_redirect_hot_path(
                redis_client=redis_client,
                code=code,
                client_ip=client_ip,
                rl_limit=settings.REDIRECT_RATE_LIMIT_PER_MIN,
                rl_window_seconds=REDIRECT_WINDOW_SECONDS,
                referrer=referrer,
                user_agent=user_agent,
                ip_hash_salt=settings.IP_HASH_SALT,
                breaker=breaker,
            )
        except RateLimitError:
            record_redirect("rate_limited", "rate_limited", time.perf_counter() - start)
            raise
        except UrlNotFoundError:
            record_redirect("miss_neg", "neg", time.perf_counter() - start)
            raise
        except UrlGoneError:
            record_redirect("gone", "hit", time.perf_counter() - start)
            raise

        if outcome == "REDIRECT" and payload is not None:
            record_redirect("hit_recorded", "hit", time.perf_counter() - start)
            return RedirectResponse(url=payload, status_code=status.HTTP_302_FOUND)

        if outcome == "HIT_NEEDS_CHECK" and payload is not None:
            try:
                cached = _deserialize(payload)
            except (ValueError, KeyError, TypeError):
                cached = None
            if cached is not None:
                if cached.status != "active":
                    record_redirect("gone", "hit", time.perf_counter() - start)
                    raise UrlGoneError()
                if cached.expires_at is not None and cached.expires_at <= datetime.now(UTC):
                    record_redirect("gone", "hit", time.perf_counter() - start)
                    raise UrlGoneError()
                await analytics.publish_click(
                    url_id=cached.id,
                    referrer=referrer,
                    user_agent=user_agent,
                    client_ip=client_ip,
                )
                record_redirect("hit_check", "hit", time.perf_counter() - start)
                return RedirectResponse(url=cached.long_url, status_code=status.HTTP_302_FOUND)

        # Cache miss or Redis fallback; resolve via cache/DB.
        try:
            url = await url_service.get_active_url(session=db, code=code, cache=cache)
        except UrlNotFoundError:
            record_redirect("miss_not_found", "miss", time.perf_counter() - start)
            raise
        except UrlGoneError:
            record_redirect("gone", "miss", time.perf_counter() - start)
            raise
        await analytics.publish_click(
            url_id=url.id,
            referrer=referrer,
            user_agent=user_agent,
            client_ip=client_ip,
        )
        record_redirect("miss_db", "miss", time.perf_counter() - start)
        return RedirectResponse(url=url.long_url, status_code=status.HTTP_302_FOUND)

    # Separate/mocked client path (used when tests override individual dependencies).
    await check_rate_limit(
        redis_client=redis_client,
        scope="redirect",
        identifier=client_ip or "unknown",
        limit=settings.REDIRECT_RATE_LIMIT_PER_MIN,
        window_seconds=REDIRECT_WINDOW_SECONDS,
        breaker=breaker,
    )
    url = await url_service.get_active_url(session=db, code=code, cache=cache)
    await analytics.publish_click(
        url_id=url.id,
        referrer=referrer,
        user_agent=user_agent,
        client_ip=client_ip,
    )
    record_redirect("fallback", "miss", time.perf_counter() - start)
    return RedirectResponse(url=url.long_url, status_code=status.HTTP_302_FOUND)
