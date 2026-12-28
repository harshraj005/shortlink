import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID
from weakref import WeakKeyDictionary

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthBusyError

SESSION_COOKIE_NAME = "access_token"
JWT_ALGORITHM = "HS256"

_password_hasher = PasswordHasher()
_DUMMY_PASSWORD_HASH = _password_hasher.hash("shortlink-constant-time-dummy")


class _Argon2Limiter:
    """Concurrency semaphore + bounded waiter queue + max wait timeout (per event loop)."""

    def __init__(self, max_concurrency: int, max_waiters: int, max_wait_seconds: float) -> None:
        self._max_concurrency = max(1, max_concurrency)
        self._max_total = self._max_concurrency + max(0, max_waiters)
        self._max_wait_seconds = max(0.05, max_wait_seconds)
        self._sem = asyncio.Semaphore(self._max_concurrency)
        self._in_flight = 0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        # Check-and-increment has no await between them, so total active + queued is strictly bounded.
        if self._in_flight >= self._max_total:
            raise AuthBusyError()
        self._in_flight += 1
        acquired = False
        try:
            try:
                await asyncio.wait_for(self._sem.acquire(), timeout=self._max_wait_seconds)
            except TimeoutError as exc:
                raise AuthBusyError() from exc
            acquired = True
            yield
        finally:
            if acquired:
                self._sem.release()
            self._in_flight -= 1


_limiters: WeakKeyDictionary[asyncio.AbstractEventLoop, _Argon2Limiter] = WeakKeyDictionary()


def _get_argon2_limiter() -> _Argon2Limiter:
    loop = asyncio.get_running_loop()
    limiter = _limiters.get(loop)
    if limiter is None:
        settings = get_settings()
        limiter = _Argon2Limiter(
            max_concurrency=settings.ARGON2_MAX_CONCURRENCY,
            max_waiters=settings.ARGON2_MAX_WAITERS,
            max_wait_seconds=settings.ARGON2_MAX_WAIT_SECONDS,
        )
        _limiters[loop] = limiter
    return limiter


def reset_argon2_limiter_for_tests() -> None:
    """Clear per-loop Argon2 limiters so tests can override concurrency settings."""
    _limiters.clear()


def _verify_sync(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


async def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id off the event loop under the concurrency bound."""
    async with _get_argon2_limiter().slot():
        return await asyncio.to_thread(_password_hasher.hash, password)


async def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against an Argon2 hash off the event loop with bounded queue."""
    async with _get_argon2_limiter().slot():
        return await asyncio.to_thread(_verify_sync, password, password_hash)


async def verify_dummy_password(password: str) -> None:
    """Perform a constant-time dummy Argon2 check (uses the same semaphore and queue)."""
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
