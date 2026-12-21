from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AliasTakenError,
    CodeGenerationError,
    UrlGoneError,
    UrlNotFoundError,
)
from app.db.models import Url
from app.services.cache import CachedUrl, UrlCache
from app.services.code_generator import generate_code

MAX_CODE_ATTEMPTS = 5


def _ensure_url_available(status: str, expires_at: datetime | None) -> None:
    if status != "active":
        raise UrlGoneError()
    if expires_at is not None and expires_at <= datetime.now(UTC):
        raise UrlGoneError()


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _insert_url_once(session: AsyncSession, url: Url) -> None:
    async with session.begin_nested():
        session.add(url)
        await session.flush()


async def create_url(
    session: AsyncSession,
    long_url: str,
    expires_at: datetime | None = None,
    user_id: UUID | None = None,
    cache: UrlCache | None = None,
    custom_alias: str | None = None,
) -> Url:
    """Create a shortened URL with a custom alias or random 7-char Base62 code."""
    if custom_alias is not None:
        url = Url(
            code=custom_alias,
            long_url=long_url,
            expires_at=expires_at,
            user_id=user_id,
            is_custom=True,
        )
        try:
            await _insert_url_once(session, url)
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)
            if constraint in (None, "uq_urls_code"):
                raise AliasTakenError() from None
            raise

        await session.commit()
        await session.refresh(url)
        if cache is not None:
            await cache.clear_miss(url.code)
        return url

    for _ in range(MAX_CODE_ATTEMPTS):
        code = generate_code()
        url = Url(
            code=code,
            long_url=long_url,
            expires_at=expires_at,
            user_id=user_id,
        )
        try:
            await _insert_url_once(session, url)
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


async def list_urls(
    session: AsyncSession,
    user_id: UUID,
    page: int = 1,
    page_size: int = 20,
    q: str | None = None,
    status_filter: str | None = None,
) -> tuple[list[Url], int]:
    """Return a paginated list of non-deleted links owned by user_id and total count."""
    conditions = [Url.user_id == user_id, Url.status != "deleted"]
    if status_filter is not None:
        conditions.append(Url.status == status_filter)
    if q is not None and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        conditions.append(
            or_(
                Url.code.ilike(pattern, escape="\\"),
                Url.long_url.ilike(pattern, escape="\\"),
            )
        )

    total = await session.scalar(select(func.count()).select_from(Url).where(*conditions))
    rows = (
        await session.execute(
            select(Url)
            .where(*conditions)
            .order_by(Url.created_at.desc(), Url.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars()
    return list(rows), int(total or 0)


async def get_user_url(session: AsyncSession, user_id: UUID, code: str) -> Url:
    """Return a non-deleted link owned by user_id, or raise 404."""
    result = await session.execute(
        select(Url).where(
            Url.code == code,
            Url.user_id == user_id,
            Url.status != "deleted",
        )
    )
    url = result.scalar_one_or_none()
    if url is None:
        raise UrlNotFoundError()
    return url


async def update_user_url(
    session: AsyncSession,
    user_id: UUID,
    code: str,
    status_update: str | None = None,
    expires_at: datetime | None = None,
    update_expires_at: bool = False,
    cache: UrlCache | None = None,
) -> Url:
    """Update status and/or expiry on an owned link and invalidate its cache entry."""
    url = await get_user_url(session=session, user_id=user_id, code=code)
    if status_update is not None:
        url.status = status_update
    if update_expires_at:
        url.expires_at = expires_at
    url.updated_at = datetime.now(UTC)

    await session.commit()
    await session.refresh(url)
    if cache is not None:
        await cache.invalidate(url.code)
    return url


async def soft_delete_user_url(
    session: AsyncSession,
    user_id: UUID,
    code: str,
    cache: UrlCache | None = None,
) -> None:
    """Soft-delete an owned link (reserving its code permanently) and invalidate cache."""
    url = await get_user_url(session=session, user_id=user_id, code=code)
    url.status = "deleted"
    url.updated_at = datetime.now(UTC)

    await session.commit()
    if cache is not None:
        await cache.invalidate(url.code)
