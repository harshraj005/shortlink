from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Url
from app.services import url_service
from app.services.code_generator import BASE62_ALPHABET, CODE_LENGTH, is_reserved_alias


async def test_create_and_redirect_success(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
) -> None:
    """Creating a valid URL returns 201 and GET /{code} returns 302 with Location."""
    long_url = "https://example.com/articles/hello-world?ref=shortlink"
    create_resp = await auth_client.post("/api/v1/urls", json={"long_url": long_url})

    assert create_resp.status_code == 201
    data = create_resp.json()
    code = data["code"]
    assert len(code) == CODE_LENGTH
    assert all(ch in BASE62_ALPHABET for ch in code)
    assert data["long_url"] == long_url
    assert data["status"] == "active"
    assert data["short_url"].endswith(f"/{code}")

    redirect_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert redirect_resp.status_code == 302
    assert redirect_resp.headers["location"] == long_url


async def test_redirect_future_expiry_succeeds(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
) -> None:
    """A link with expires_at in the future redirects with 302."""
    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "http://example.org/future", "expires_at": future},
    )
    assert create_resp.status_code == 201
    code = create_resp.json()["code"]

    redirect_resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert redirect_resp.status_code == 302
    assert redirect_resp.headers["location"] == "http://example.org/future"


async def test_redirect_unknown_code_returns_404(async_client: httpx.AsyncClient) -> None:
    """Visiting an unknown code returns 404 with a structured error payload."""
    resp = await async_client.get("/NoSuch1", follow_redirects=False)
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "URL_NOT_FOUND"


async def test_redirect_expired_link_returns_410(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Visiting an expired link returns 410."""
    db_session.add(
        Url(
            code="exp1234",
            long_url="https://example.com/expired",
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    resp = await async_client.get("/exp1234", follow_redirects=False)
    assert resp.status_code == 410
    assert resp.json()["error"]["code"] == "URL_GONE"


@pytest.mark.parametrize("status_value", ["disabled", "deleted"])
async def test_redirect_disabled_or_deleted_returns_410(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    status_value: str,
) -> None:
    """Visiting a disabled or deleted link returns 410."""
    code = f"{status_value[:3]}1234"
    db_session.add(
        Url(
            code=code,
            long_url="https://example.com/inactive",
            status=status_value,
        )
    )
    await db_session.commit()

    resp = await async_client.get(f"/{code}", follow_redirects=False)
    assert resp.status_code == 410
    assert resp.json()["error"]["code"] == "URL_GONE"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "https://example.com/has space",
        "javascript:alert(1)",
        "ftp://example.com/file.zip",
        "file:///etc/passwd",
        "https://example.com/" + ("a" * 2040),
        "https://user:pass@example.com/secret",
        "https://user@example.com/secret",
        "http://localhost/admin",
        "http://localhost:8000/test",
        "http://api.localhost/test",
        "http://127.0.0.1/test",
        "http://10.0.0.1/test",
        "http://172.16.0.1/test",
        "http://192.168.1.1/test",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fe80::1]/",
        "http://redis:6379/",
    ],
)
async def test_create_invalid_or_private_url_returns_422(
    auth_client: httpx.AsyncClient,
    bad_url: str,
) -> None:
    """Invalid schemes, oversized URLs, credentials, and private/localhost targets return 422."""
    resp = await auth_client.post("/api/v1/urls", json={"long_url": bad_url})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_create_retries_on_code_collision_and_succeeds(
    auth_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unique constraint collisions trigger retries up to 5 attempts."""
    db_session.add(Url(code="Collide", long_url="https://example.com/existing"))
    await db_session.commit()

    candidates = iter(["Collide", "Collide", "Fresh99"])
    monkeypatch.setattr(url_service, "generate_code", lambda: next(candidates))

    resp = await auth_client.post("/api/v1/urls", json={"long_url": "https://example.com/new"})
    assert resp.status_code == 201
    assert resp.json()["code"] == "Fresh99"


async def test_create_returns_503_after_max_collision_retries(
    auth_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exceeding 5 consecutive code collisions returns 503 with a structured error."""
    db_session.add(Url(code="Collide", long_url="https://example.com/existing"))
    await db_session.commit()

    attempts = 0

    def always_collide() -> str:
        nonlocal attempts
        attempts += 1
        return "Collide"

    monkeypatch.setattr(url_service, "generate_code", always_collide)

    resp = await auth_client.post("/api/v1/urls", json={"long_url": "https://example.com/fail"})
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "CODE_GENERATION_FAILED"
    assert attempts == url_service.MAX_CODE_ATTEMPTS


def test_reserved_aliases_match_case_insensitively() -> None:
    """Reserved aliases are detected case-insensitively."""
    assert is_reserved_alias("health") is True
    assert is_reserved_alias("API") is True
    assert is_reserved_alias("openapi.json") is True
    assert is_reserved_alias("Ab3xK9Q") is False
