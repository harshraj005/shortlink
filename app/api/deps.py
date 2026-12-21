from fastapi import Request

from app.services.cache import UrlCache


def get_cache(request: Request) -> UrlCache:
    """Provide a UrlCache backed by the application's Redis client."""
    return UrlCache(request.app.state.redis)
