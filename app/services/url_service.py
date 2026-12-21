from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CodeGenerationError, UrlGoneError, UrlNotFoundError
from app.db.models import Url
from app.services.code_generator import generate_code

MAX_CODE_ATTEMPTS = 5


async def create_url(
    session: AsyncSession,
    long_url: str,
    expires_at: datetime | None = None,
    user_id: UUID | None = None,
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
            return url
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)
            if constraint is not None and constraint != "uq_urls_code":
                raise
            continue

    raise CodeGenerationError()


async def get_active_url(session: AsyncSession, code: str) -> Url:
    """Return an active, unexpired URL record for the given code or raise 404/410."""
    result = await session.execute(select(Url).where(Url.code == code))
    url = result.scalar_one_or_none()
    if url is None:
        raise UrlNotFoundError()

    if url.status != "active":
        raise UrlGoneError()

    if url.expires_at is not None and url.expires_at <= datetime.now(UTC):
        raise UrlGoneError()

    return url
