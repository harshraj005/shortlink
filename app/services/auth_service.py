from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import EmailTakenError, UnauthorizedError
from app.core.security import hash_password, verify_dummy_password, verify_password
from app.db.models import User

INVALID_CREDENTIALS_MESSAGE = "Invalid email or password."


async def register_user(session: AsyncSession, email: str, password: str) -> User:
    """Register a new user with an Argon2-hashed password."""
    normalized_email = email.strip().lower()
    password_hash = await hash_password(password)
    user = User(email=normalized_email, password_hash=password_hash)

    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        constraint = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)
        if constraint in (None, "uq_users_email"):
            raise EmailTakenError() from None
        raise

    await session.refresh(user)
    return user


async def authenticate_user(session: AsyncSession, email: str, password: str) -> User:
    """Verify email and password, raising identical 401 errors on any mismatch."""
    normalized_email = email.strip().lower()
    result = await session.execute(select(User).where(User.email == normalized_email))
    user = result.scalar_one_or_none()

    if user is None:
        await verify_dummy_password(password)
        raise UnauthorizedError(code="INVALID_CREDENTIALS", message=INVALID_CREDENTIALS_MESSAGE)

    password_ok = await verify_password(password, user.password_hash)
    if not password_ok or not user.is_active:
        raise UnauthorizedError(code="INVALID_CREDENTIALS", message=INVALID_CREDENTIALS_MESSAGE)

    return user


async def get_active_user_by_id(session: AsyncSession, user_id: UUID) -> User | None:
    """Return an active user by UUID, or None if missing or inactive."""
    result = await session.execute(select(User).where(User.id == user_id, User.is_active.is_(True)))
    return result.scalar_one_or_none()
