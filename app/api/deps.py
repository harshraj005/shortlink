from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import UnauthorizedError
from app.core.security import SESSION_COOKIE_NAME, decode_access_token
from app.db.models import User
from app.db.session import get_db
from app.services import auth_service
from app.services.analytics import AnalyticsPublisher
from app.services.cache import UrlCache


def get_cache(request: Request) -> UrlCache:
    """Provide a UrlCache backed by the application's Redis client."""
    return UrlCache(request.app.state.redis)


def get_analytics_publisher(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> AnalyticsPublisher:
    """Provide an AnalyticsPublisher backed by Redis and IP_HASH_SALT."""
    return AnalyticsPublisher(request.app.state.redis, settings.IP_HASH_SALT)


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
