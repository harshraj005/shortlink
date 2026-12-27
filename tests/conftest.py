import asyncio
import os
import subprocess
from collections.abc import AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.deps import get_analytics_publisher, get_cache, get_redis
from app.core.config import get_settings
from app.core.security import SESSION_COOKIE_NAME, create_access_token, hash_password
from app.db.models import User
from app.db.session import create_engine_from_url, create_session_factory, get_db
from app.main import app
from app.services import url_validator
from app.services.analytics import AnalyticsPublisher
from app.services.cache import UrlCache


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


def get_test_redis_url() -> str:
    """Return an isolated test Redis URL on DB /1 and abort if misconfigured."""
    if explicit := os.environ.get("TEST_REDIS_URL"):
        parsed = urlsplit(explicit)
        if parsed.path != "/1":
            pytest.exit(
                f"Refusing to run tests against non-test Redis DB: {parsed.path!r} (must be '/1').",
                returncode=1,
            )
        return explicit

    parsed = urlsplit(get_settings().REDIS_URL)
    test_url = urlunsplit(parsed._replace(path="/1"))
    if urlsplit(test_url).path != "/1":
        pytest.exit("Test Redis URL must use DB /1.", returncode=1)
    return test_url


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """Provide the test database URL."""
    return get_test_database_url()


@pytest.fixture(scope="session")
def test_redis_url() -> str:
    """Provide the isolated test Redis URL on DB /1."""
    return get_test_redis_url()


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
async def test_redis(test_redis_url: str) -> AsyncIterator[Redis]:
    """Provide an isolated Redis DB /1 client flushed via FLUSHDB per test."""
    if urlsplit(test_redis_url).path != "/1":
        pytest.exit("Refusing to flush non-test Redis DB.", returncode=1)

    client = Redis.from_url(
        test_redis_url,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
    )
    if client.connection_pool.connection_kwargs.get("db") != 1:
        await client.aclose()
        pytest.exit("Redis client is not connected to test DB /1.", returncode=1)

    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent real external DNS lookups across the test suite."""

    async def _public_ip(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(url_validator, "resolve_hostname", _public_ip)


@pytest.fixture
async def async_client(
    db_session: AsyncSession,
    test_redis: Redis,
) -> AsyncIterator[httpx.AsyncClient]:
    """Provide an HTTPX async client wired to the isolated test DB and Redis DB /1."""

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    def override_get_cache() -> UrlCache:
        return UrlCache(test_redis)

    def override_get_analytics() -> AnalyticsPublisher:
        return AnalyticsPublisher(test_redis, get_settings().IP_HASH_SALT)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: test_redis
    app.dependency_overrides[get_cache] = override_get_cache
    app.dependency_overrides[get_analytics_publisher] = override_get_analytics
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
async def auth_user(db_session: AsyncSession) -> User:
    """Create and persist an active test user."""
    user = User(
        email="tester@example.com",
        password_hash=await hash_password("CorrectHorse!42"),
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest.fixture
async def auth_client(
    db_session: AsyncSession,
    test_redis: Redis,
    auth_user: User,
) -> AsyncIterator[httpx.AsyncClient]:
    """Provide an authenticated HTTPX async client with a valid session cookie."""

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    def override_get_cache() -> UrlCache:
        return UrlCache(test_redis)

    def override_get_analytics() -> AnalyticsPublisher:
        return AnalyticsPublisher(test_redis, get_settings().IP_HASH_SALT)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: test_redis
    app.dependency_overrides[get_cache] = override_get_cache
    app.dependency_overrides[get_analytics_publisher] = override_get_analytics
    token = create_access_token(auth_user.id, get_settings())
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={SESSION_COOKIE_NAME: token},
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
