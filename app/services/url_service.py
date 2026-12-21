from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CodeGenerationError, UrlGoneError, UrlNotFoundError
from app.db.models import Url
from app.services.cache import CachedUrl, UrlCache
from app.services.code_generator import generate_code

MAX_CODE_ATTEMPTS = 5


def _ensure_url_available(status: str, expires_at: datetime | None) -> None:
    if status != "active":
        raise UrlGoneError()
    if expires_at is not None and expires_at <= datetime.now(UTC):
        raise UrlGoneError()


async def create_url(
    session: AsyncSession,
    long_url: str,
    expires_at: datetime | None = None,
    user_id: UUID | None = None,
    cache: UrlCache | None = None,
) -> Url:
    """Create a shortened URL with a random 7-char Base62 code, retrying on collision."""
    for _ in range(MAX_CODE_ATTEMPTS):
        code = generate_code()
        url = Url(
            code=code,
            long_url=long_url,
            expires_at=expires_at,
            user_id=user_id,
        )
        try:
            async with session.begin_nested():
                session.add(url)
                await session.flush()
            await session.commit()
            await session.refresh(url)
            if cache is not None:
                await cache.clear_miss(url.code)
            return url
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)
            if constraint is not None and constraint != "uq_urls_code":
                raise
            continue

    raise CodeGenerationError()


async def get_active_url(
    session: AsyncSession,
    code: str,
    cache: UrlCache | None = None,
) -> CachedUrl:
    """Resolve an active, unexpired URL via Redis cache with Postgres fallback."""
    if cache is not None:
        lookup = await cache.lookup(code)
        if lookup.url is not None:
            _ensure_url_available(lookup.url.status, lookup.url.expires_at)
            return lookup.url
        if lookup.is_miss:
            raise UrlNotFoundError()

    result = await session.execute(select(Url).where(Url.code == code))
    url = result.scalar_one_or_none()
    if url is None:
        if cache is not None:
            await cache.set_miss(code)
        raise UrlNotFoundError()

    cached = CachedUrl(
        id=url.id,
        long_url=url.long_url,
        status=url.status,
        expires_at=url.expires_at,
    )
    if cache is not None:
        await cache.set_url(url.code, cached)

    _ensure_url_available(cached.status, cached.expires_at)
    return cached
