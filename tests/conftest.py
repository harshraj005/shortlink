import asyncio
import os
import subprocess
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.db.session import create_engine_from_url, create_session_factory, get_db
from app.main import app


def get_test_database_url() -> str:
    """Return an isolated test database URL derived from settings or env."""
    if explicit := os.environ.get("TEST_DATABASE_URL"):
        return explicit
    parsed = make_url(get_settings().DATABASE_URL)
    db_name = parsed.database or "shortlink"
    test_db = db_name if db_name.endswith("_test") else f"{db_name}_test"
    return parsed.set(database=test_db).render_as_string(hide_password=False)


async def ensure_test_database_exists(test_url: str) -> None:
    """Create the test database if it does not yet exist."""
    parsed = make_url(test_url)
    test_db = parsed.database
    admin_url = parsed.set(database="postgres").render_as_string(hide_password=False)
    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as conn:
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": test_db},
            )
            if not exists:
                await conn.execute(text(f'CREATE DATABASE "{test_db}"'))
    finally:
        await admin_engine.dispose()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """Provide the test database URL."""
    return get_test_database_url()


@pytest.fixture(scope="session")
def migrated_test_db(test_database_url: str) -> str:
    """Ensure the test database exists and is migrated to head."""
    asyncio.run(ensure_test_database_exists(test_database_url))
    env = os.environ.copy()
    env["DATABASE_URL"] = test_database_url
    subprocess.run(["alembic", "upgrade", "head"], env=env, check=True)
    return test_database_url


@pytest.fixture
async def db_session(migrated_test_db: str) -> AsyncIterator[AsyncSession]:
    """Provide an isolated async session backed by the migrated test database."""
    engine = create_engine_from_url(migrated_test_db)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            yield session
            await session.rollback()
        async with engine.begin() as conn:
            await conn.execute(
                text("TRUNCATE TABLE click_events, urls, users RESTART IDENTITY CASCADE")
            )
    finally:
        await engine.dispose()


@pytest.fixture
async def async_client(db_session: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    """Provide an HTTPX async client wired to the isolated test database."""

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()
