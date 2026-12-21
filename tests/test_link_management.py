from datetime import UTC, datetime, timedelta

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import create_access_token, hash_password
from app.db.models import User
from app.services.cache import miss_key, url_key


async def _create_user_headers(db_session: AsyncSession, email: str) -> dict[str, str]:
    user = User(email=email, password_hash=await hash_password("CorrectHorse!42"))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    token = create_access_token(user.id, get_settings())
    return {"Authorization": f"Bearer {token}"}


async def test_custom_alias_create_redirect_and_clears_miss_cache(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    test_redis: Redis,
) -> None:
    """Creating a valid custom alias clears any prior miss cache and redirects 302."""
    alias = "My_Alias-1"
    miss_resp = await async_client.get(f"/{alias}", follow_redirects=False)
    assert miss_resp.status_code == 404
    assert await test_redis.get(miss_key(alias)) == "1"

    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/custom", "custom_alias": alias},
    )
    assert create_resp.status_code == 201
    data = create_resp.json()
    assert data["code"] == alias
    assert data["is_custom"] is True
    assert data["short_url"].endswith(f"/{alias}")
    assert await test_redis.get(miss_key(alias)) is None

    redirect_resp = await async_client.get(f"/{alias}", follow_redirects=False)
    assert redirect_resp.status_code == 302
    assert redirect_resp.headers["location"] == "https://example.com/custom"


@pytest.mark.parametrize(
    "bad_alias",
    [
        "ab",
        "a" * 33,
        "bad alias",
        "bad/alias",
        "bad.alias",
        "bad!alias",
        "api",
        "API",
        "login",
        "health",
        "docs",
        "openapi.json",
        "admin",
        "favicon.ico",
        "robots.txt",
    ],
)
async def test_custom_alias_invalid_or_reserved_returns_422(
    auth_client: httpx.AsyncClient,
    bad_alias: str,
) -> None:
    """Invalid alias formats and reserved aliases are rejected with 422."""
    resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/target", "custom_alias": bad_alias},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_custom_alias_conflict_returns_409(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Duplicate custom alias returns 409 ALIAS_TAKEN across users."""
    first = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/one", "custom_alias": "taken-alias"},
    )
    assert first.status_code == 201

    user_b_headers = await _create_user_headers(db_session, "userb@example.com")
    second = await async_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/two", "custom_alias": "taken-alias"},
        headers=user_b_headers,
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "ALIAS_TAKEN"


async def test_list_urls_filters_searches_and_paginates_own_links(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """GET /urls lists only caller's non-deleted links with search, status, and pagination."""
    assert (await async_client.get("/api/v1/urls")).status_code == 401

    user_b_headers = await _create_user_headers(db_session, "other@example.com")
    await async_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/other-user", "custom_alias": "other-link"},
        headers=user_b_headers,
    )

    for idx, alias in enumerate(["alpha-1", "beta-2", "alpha-3"]):
        resp = await auth_client.post(
            "/api/v1/urls",
            json={"long_url": f"https://example.com/item/{idx}", "custom_alias": alias},
        )
        assert resp.status_code == 201

    await auth_client.patch("/api/v1/urls/beta-2", json={"status": "disabled"})

    page1 = await auth_client.get("/api/v1/urls", params={"page": 1, "page_size": 2})
    assert page1.status_code == 200
    body1 = page1.json()
    assert body1["total"] == 3
    assert body1["pages"] == 2
    assert len(body1["items"]) == 2

    page2 = await auth_client.get("/api/v1/urls", params={"page": 2, "page_size": 2})
    assert len(page2.json()["items"]) == 1

    search_resp = await auth_client.get("/api/v1/urls", params={"q": "ALPHA"})
    assert search_resp.json()["total"] == 2
    assert {item["code"] for item in search_resp.json()["items"]} == {"alpha-1", "alpha-3"}

    wildcard_resp = await auth_client.get("/api/v1/urls", params={"q": "%"})
    assert wildcard_resp.json()["total"] == 0

    disabled_resp = await auth_client.get("/api/v1/urls", params={"status": "disabled"})
    assert disabled_resp.json()["total"] == 1
    assert disabled_resp.json()["items"][0]["code"] == "beta-2"


async def test_cross_user_access_returns_404(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """User B receives 404 (not 403) when trying to read, patch, or delete User A's link."""
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/private-owner", "custom_alias": "owner-only"},
    )
    assert create_resp.status_code == 201

    user_b_headers = await _create_user_headers(db_session, "intruder@example.com")

    get_resp = await async_client.get("/api/v1/urls/owner-only", headers=user_b_headers)
    patch_resp = await async_client.patch(
        "/api/v1/urls/owner-only",
        json={"status": "disabled"},
        headers=user_b_headers,
    )
    del_resp = await async_client.delete("/api/v1/urls/owner-only", headers=user_b_headers)

    assert get_resp.status_code == 404
    assert patch_resp.status_code == 404
    assert del_resp.status_code == 404

    still_active = await async_client.get("/owner-only", follow_redirects=False)
    assert still_active.status_code == 302


async def test_patch_disable_enable_and_expiry_invalidates_cache_immediately(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    test_redis: Redis,
) -> None:
    """PATCH invalidates Redis immediately for status and expires_at changes."""
    alias = "patch-me"
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/patchable", "custom_alias": alias},
    )

    assert (await async_client.get(f"/{alias}", follow_redirects=False)).status_code == 302
    assert await test_redis.get(url_key(alias)) is not None

    disable_resp = await auth_client.patch(f"/api/v1/urls/{alias}", json={"status": "disabled"})
    assert disable_resp.status_code == 200
    assert disable_resp.json()["status"] == "disabled"
    assert await test_redis.get(url_key(alias)) is None
    assert (await async_client.get(f"/{alias}", follow_redirects=False)).status_code == 410

    enable_resp = await auth_client.patch(f"/api/v1/urls/{alias}", json={"status": "active"})
    assert enable_resp.status_code == 200
    assert enable_resp.json()["status"] == "active"
    assert (await async_client.get(f"/{alias}", follow_redirects=False)).status_code == 302

    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    expire_resp = await auth_client.patch(f"/api/v1/urls/{alias}", json={"expires_at": past})
    assert expire_resp.status_code == 200
    assert (await async_client.get(f"/{alias}", follow_redirects=False)).status_code == 410

    clear_exp_resp = await auth_client.patch(f"/api/v1/urls/{alias}", json={"expires_at": None})
    assert clear_exp_resp.status_code == 200
    assert clear_exp_resp.json()["expires_at"] is None
    assert (await async_client.get(f"/{alias}", follow_redirects=False)).status_code == 302


async def test_patch_rejects_invalid_status_values(auth_client: httpx.AsyncClient) -> None:
    """PATCH rejects null or 'deleted' status with 422."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/val", "custom_alias": "val-alias"},
    )
    null_resp = await auth_client.patch("/api/v1/urls/val-alias", json={"status": None})
    del_status_resp = await auth_client.patch("/api/v1/urls/val-alias", json={"status": "deleted"})
    assert null_resp.status_code == 422
    assert del_status_resp.status_code == 422


async def test_soft_delete_invalidates_cache_hides_from_api_and_reserves_code(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    test_redis: Redis,
) -> None:
    """Soft-deleted links return 410 on redirect, 404 on API, and cannot be reused."""
    alias = "delete-me"
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/delete", "custom_alias": alias},
    )
    assert (await async_client.get(f"/{alias}", follow_redirects=False)).status_code == 302
    assert await test_redis.get(url_key(alias)) is not None

    del_resp = await auth_client.delete(f"/api/v1/urls/{alias}")
    assert del_resp.status_code == 204
    assert await test_redis.get(url_key(alias)) is None

    assert (await async_client.get(f"/{alias}", follow_redirects=False)).status_code == 410
    assert (await auth_client.get(f"/api/v1/urls/{alias}")).status_code == 404
    assert (
        await auth_client.patch(f"/api/v1/urls/{alias}", json={"status": "active"})
    ).status_code == 404
    assert (await auth_client.delete(f"/api/v1/urls/{alias}")).status_code == 404

    list_resp = await auth_client.get("/api/v1/urls")
    assert all(item["code"] != alias for item in list_resp.json()["items"])

    reuse_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/hijack", "custom_alias": alias},
    )
    assert reuse_resp.status_code == 409
    assert reuse_resp.json()["error"]["code"] == "ALIAS_TAKEN"
