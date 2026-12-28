from collections.abc import AsyncIterator

import asyncpg
from fastapi import Request
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


class DatabaseUnavailableError(Exception):
    """Raised when opening a PostgreSQL connection fails (outage, reset, or DNS failure)."""


def create_engine_from_url(
    database_url: str,
    pool_size: int = 8,
    max_overflow: int = 8,
    pool_timeout: float = 2.0,
) -> AsyncEngine:
    """Create an async SQLAlchemy engine with bounded pool sizing and short wait timeout."""
    url = make_url(database_url)
    if url.get_backend_name() == "postgresql" and url.get_driver_name() == "asyncpg":
        connect_kwargs: dict[str, object] = {
            "user": url.username,
            "password": url.password,
            "host": url.host,
            "port": url.port or 5432,
            "database": url.database,
        }
        if "ssl" in url.query:
            connect_kwargs["ssl"] = url.query["ssl"]

        async def _connect_asyncpg() -> asyncpg.Connection:
            try:
                return await asyncpg.connect(**connect_kwargs)
            except (
                asyncpg.PostgresConnectionError,
                asyncpg.CannotConnectNowError,
                OSError,
                TimeoutError,
            ) as exc:
                raise DatabaseUnavailableError(type(exc).__name__) from exc

        return create_async_engine(
            url,
            async_creator=_connect_asyncpg,
            pool_pre_ping=True,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
        )

    return create_async_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory bound to the given engine."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a request-scoped async database session."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        yield session
