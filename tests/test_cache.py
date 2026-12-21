import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_cache
from app.db.models import Url
from app.main import app
from app.services import url_service
from app.services.cache import (
    MAX_CACHE_TTL_SECONDS,
    NEGATIVE_CACHE_TTL_SECONDS,
    UrlCache,
    miss_key,
    url_key,
)


async def test_redirect_miss_populates_cache_and_second_request_hits_cache(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First redirect populates url:{code}; second redirect hits cache without querying DB."""
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/cached-target"},
    )
    assert create_resp.status_code == 201
    code = create_resp.json()["code"]

    assert await test_redis.get(url_key(code)) is None

    first_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert first_resp.status_code == 302
    assert first_resp.headers["location"] == "https://example.com/cached-target"

    raw_cached = await test_redis.get(url_key(code))
    assert raw_cached is not None
    cached_payload = json.loads(raw_cached)
    assert cached_payload["long_url"] == "https://example.com/cached-target"
    assert cached_payload["status"] == "active"
    assert cached_payload["expires_at"] is None
    assert isinstance(cached_payload["id"], int)

    ttl = await test_redis.ttl(url_key(code))
    assert 0 < ttl <= MAX_CACHE_TTL_SECONDS

    async def fail_if_db_called(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("Database should not be queried on cache hit")

    monkeypatch.setattr(db_session, "execute", fail_if_db_called)

    second_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert second_resp.status_code == 302
    assert second_resp.headers["location"] == "https://example.com/cached-target"


async def test_cache_ttl_capped_at_link_expiry(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    test_redis: Redis,
) -> None:
    """Cached url:{code} TTL is capped at the remaining lifetime of the link."""
    expires_at = datetime.now(UTC) + timedelta(seconds=120)
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/short-ttl", "expires_at": expires_at.isoformat()},
    )
    assert create_resp.status_code == 201
    code = create_resp.json()["code"]

    resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert resp.status_code == 302

    ttl = await test_redis.ttl(url_key(code))
    assert 0 < ttl <= 120


async def test_expired_entry_in_cache_returns_410(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expiry is enforced directly from cached payload without querying Postgres."""
    past = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    await test_redis.set(
        url_key("expcach"),
        json.dumps(
            {
                "id": 999,
                "long_url": "https://example.com/expired",
                "status": "active",
                "expires_at": past,
            }
        ),
        ex=60,
    )

    async def fail_if_db_called(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("Database should not be queried when cache entry is present")

    monkeypatch.setattr(db_session, "execute", fail_if_db_called)

    resp = await async_client.get("/expcach", follow_redirects=False)
    assert resp.status_code == 410
    assert resp.json()["error"]["code"] == "URL_GONE"


async def test_negative_cache_sets_miss_key_and_avoids_db(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown code sets miss:{code} for 60s and subsequent 404 hits cache without DB."""
    first_resp = await async_client.get("/miss001", follow_redirects=False)
    assert first_resp.status_code == 404
    assert await test_redis.get(miss_key("miss001")) == "1"

    ttl = await test_redis.ttl(miss_key("miss001"))
    assert 0 < ttl <= NEGATIVE_CACHE_TTL_SECONDS

    async def fail_if_db_called(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("Database should not be queried on negative cache hit")

    monkeypatch.setattr(db_session, "execute", fail_if_db_called)

    second_resp = await async_client.get("/miss001", follow_redirects=False)
    assert second_resp.status_code == 404


async def test_unknown_visit_then_create_clears_negative_cache(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    test_redis: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Visiting unknown code then creating it immediately redirects 302 (no stale miss key)."""
    code = "NewCode"
    miss_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert miss_resp.status_code == 404
    assert await test_redis.get(miss_key(code)) == "1"

    monkeypatch.setattr(url_service, "generate_code", lambda: code)
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/freshly-created"},
    )
    assert create_resp.status_code == 201
    assert create_resp.json()["code"] == code
    assert await test_redis.get(miss_key(code)) is None

    redirect_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert redirect_resp.status_code == 302
    assert redirect_resp.headers["location"] == "https://example.com/freshly-created"


async def test_url_key_wins_when_both_url_and_miss_keys_exist(
    async_client: httpx.AsyncClient,
    test_redis: Redis,
) -> None:
    """If both url:{code} and miss:{code} exist in Redis, url:{code} takes precedence."""
    code = "both123"
    await test_redis.set(
        url_key(code),
        json.dumps(
            {
                "id": 42,
                "long_url": "https://example.com/winner",
                "status": "active",
                "expires_at": None,
            }
        ),
        ex=60,
    )
    await test_redis.set(miss_key(code), "1", ex=60)

    resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://example.com/winner"


async def test_redis_down_falls_back_to_postgres(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
) -> None:
    """Redis failures are logged and fall back to Postgres without breaking redirects."""
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/fallback"},
    )
    assert create_resp.status_code == 201
    code = create_resp.json()["code"]

    failing_redis = AsyncMock(spec=Redis)
    failing_redis.mget.side_effect = RedisConnectionError("redis unavailable")
    failing_redis.set.side_effect = RedisConnectionError("redis unavailable")
    failing_redis.delete.side_effect = RedisConnectionError("redis unavailable")

    app.dependency_overrides[get_cache] = lambda: UrlCache(failing_redis)

    redirect_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert redirect_resp.status_code == 302
    assert redirect_resp.headers["location"] == "https://example.com/fallback"

    unknown_resp = await async_client.get("/NoRedis1", follow_redirects=False)
    assert unknown_resp.status_code == 404


async def test_invalidate_deletes_both_keys_and_disables_immediately(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
) -> None:
    """cache.invalidate(code) clears both keys so disabling a link returns 410 immediately."""
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/to-disable"},
    )
    assert create_resp.status_code == 201
    code = create_resp.json()["code"]

    warm_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert warm_resp.status_code == 302
    assert await test_redis.get(url_key(code)) is not None

    await test_redis.set(miss_key(code), "1", ex=60)
    await db_session.execute(update(Url).where(Url.code == code).values(status="disabled"))
    await db_session.commit()

    cache = UrlCache(test_redis)
    await cache.invalidate(code)

    assert await test_redis.get(url_key(code)) is None
    assert await test_redis.get(miss_key(code)) is None

    disabled_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert disabled_resp.status_code == 410
