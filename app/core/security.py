import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import Settings

SESSION_COOKIE_NAME = "access_token"
JWT_ALGORITHM = "HS256"

_password_hasher = PasswordHasher()
_DUMMY_PASSWORD_HASH = _password_hasher.hash("shortlink-constant-time-dummy")


def _verify_sync(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


async def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id without blocking the event loop."""
    return await asyncio.to_thread(_password_hasher.hash, password)


async def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against an Argon2 hash."""
    return await asyncio.to_thread(_verify_sync, password, password_hash)


async def verify_dummy_password(password: str) -> None:
    """Perform a constant-time dummy Argon2 check when an account does not exist."""
    await verify_password(password, _DUMMY_PASSWORD_HASH)


def create_access_token(user_id: UUID, settings: Settings) -> str:
    """Issue a signed HS256 JWT for the given user ID."""
    if not settings.SECRET_KEY:
        raise ValueError("SECRET_KEY must be configured.")

    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = {
        "sub": str(user_id),
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str, settings: Settings) -> UUID | None:
    """Decode and validate an access token, returning the user UUID or None."""
    if not settings.SECRET_KEY:
        return None
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[JWT_ALGORITHM])
        subject = payload.get("sub")
        if subject is None:
            return None
        return UUID(str(subject))
    except (jwt.InvalidTokenError, ValueError, TypeError):
        return None


def is_secure_cookie(settings: Settings) -> bool:
    """Return whether session cookies should set the Secure attribute."""
    return settings.ENV.lower() == "production"
