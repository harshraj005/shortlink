from typing import Annotated

import httpx
from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import UnauthorizedError, UnsupportedMediaTypeError
from app.core.redis_breaker import RedisCircuitBreaker
from app.core.security import SESSION_COOKIE_NAME, decode_access_token
from app.db.models import User
from app.db.session import get_db
from app.services import auth_service
from app.services.analytics import AnalyticsPublisher
from app.services.cache import UrlCache


def get_redis(request: Request) -> Redis:
    """Return the application's async Redis client."""
    return request.app.state.redis


def get_redis_breaker(request: Request) -> RedisCircuitBreaker | None:
    """Return the application's per-process Redis circuit breaker if initialized."""
    return getattr(request.app.state, "redis_breaker", None)


def get_http_client(request: Request) -> httpx.AsyncClient | None:
    """Return shared httpx AsyncClient from app state if initialized."""
    return getattr(request.app.state, "http_client", None)


def get_cache(request: Request) -> UrlCache:
    """Provide a UrlCache backed by the application's Redis client."""
    return UrlCache(get_redis(request), breaker=get_redis_breaker(request))


def get_analytics_publisher(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> AnalyticsPublisher:
    """Provide an AnalyticsPublisher backed by Redis and IP_HASH_SALT."""
    return AnalyticsPublisher(
        get_redis(request),
        settings.IP_HASH_SALT,
        breaker=get_redis_breaker(request),
    )


def require_json_content_type(request: Request) -> None:
    """Require Content-Type: application/json on JSON API write endpoints."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise UnsupportedMediaTypeError()


def _extract_token(request: Request) -> str | None:
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        return cookie_token

    auth_header = request.headers.get("Authorization")
    if auth_header:
        scheme, _, value = auth_header.partition(" ")
        if scheme.lower() == "bearer" and value:
            return value.strip()

    return None


async def get_current_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> User:
    """Resolve the currently authenticated active user from cookie or Bearer JWT."""
    token = _extract_token(request)
    if not token:
        raise UnauthorizedError()

    user_id = decode_access_token(token, settings)
    if user_id is None:
        raise UnauthorizedError(message="Invalid or expired session.")

    user = await auth_service.get_active_user_by_id(db, user_id)
    if user is None:
        raise UnauthorizedError(message="Invalid or expired session.")

    return user
