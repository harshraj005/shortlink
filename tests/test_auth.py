import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import jwt
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.security import JWT_ALGORITHM, SESSION_COOKIE_NAME, create_access_token
from app.db.models import Url, User
from app.main import app


async def test_register_success_hashes_password_and_omits_secret_fields(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Registration creates a user with Argon2 hash and never returns password_hash."""
    resp = await async_client.post(
        "/api/v1/auth/register",
        json={"email": "Alice@Example.com", "password": "CorrectHorse!42"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["email"] == "alice@example.com"
    assert body["is_active"] is True
    assert "password" not in body
    assert "password_hash" not in body

    user = (
        await db_session.execute(select(User).where(User.email == "alice@example.com"))
    ).scalar_one()
    assert user.password_hash.startswith("$argon2")
    assert user.password_hash != "CorrectHorse!42"


async def test_register_duplicate_email_returns_409(async_client: httpx.AsyncClient) -> None:
    """Duplicate registration (case-insensitive) returns 409 EMAIL_TAKEN."""
    first = await async_client.post(
        "/api/v1/auth/register",
        json={"email": "dup@example.com", "password": "CorrectHorse!42"},
    )
    assert first.status_code == 201

    second = await async_client.post(
        "/api/v1/auth/register",
        json={"email": "DUP@example.com", "password": "AnotherPassword!99"},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "EMAIL_TAKEN"


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "password": "CorrectHorse!42"},
        {"email": "valid@example.com", "password": "short"},
    ],
)
async def test_register_validation_failures_return_422(
    async_client: httpx.AsyncClient,
    payload: dict[str, str],
) -> None:
    """Invalid email or short password returns 422 VALIDATION_ERROR."""
    resp = await async_client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_login_sets_httponly_cookie_and_me_succeeds(
    async_client: httpx.AsyncClient,
) -> None:
    """Login issues an httpOnly SameSite=Lax JWT cookie and /auth/me returns the user."""
    await async_client.post(
        "/api/v1/auth/register",
        json={"email": "bob@example.com", "password": "CorrectHorse!42"},
    )

    login_resp = await async_client.post(
        "/api/v1/auth/login",
        json={"email": "bob@example.com", "password": "CorrectHorse!42"},
    )
    assert login_resp.status_code == 200
    assert "password_hash" not in login_resp.json()

    set_cookie = login_resp.headers.get("set-cookie", "")
    assert f"{SESSION_COOKIE_NAME}=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie
    assert "Secure" not in set_cookie

    me_resp = await async_client.get("/api/v1/auth/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "bob@example.com"


async def test_login_cookie_has_secure_flag_in_production(
    async_client: httpx.AsyncClient,
) -> None:
    """When ENV=production, the session cookie includes the Secure flag."""
    await async_client.post(
        "/api/v1/auth/register",
        json={"email": "prod@example.com", "password": "CorrectHorse!42"},
    )

    base_settings = get_settings()
    prod_settings = Settings(
        ENV="production",
        BASE_URL=base_settings.BASE_URL,
        SECRET_KEY=base_settings.SECRET_KEY,
        IP_HASH_SALT=base_settings.IP_HASH_SALT,
        DATABASE_URL=base_settings.DATABASE_URL,
        REDIS_URL=base_settings.REDIS_URL,
        ACCESS_TOKEN_EXPIRE_MINUTES=base_settings.ACCESS_TOKEN_EXPIRE_MINUTES,
    )
    app.dependency_overrides[get_settings] = lambda: prod_settings

    login_resp = await async_client.post(
        "/api/v1/auth/login",
        json={"email": "prod@example.com", "password": "CorrectHorse!42"},
    )
    assert login_resp.status_code == 200
    set_cookie = login_resp.headers.get("set-cookie", "")
    assert "HttpOnly" in set_cookie
    assert "Secure" in set_cookie


async def test_login_unknown_email_and_wrong_password_return_identical_401(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Unknown email, wrong password, and inactive account return identical 401 payloads."""
    await async_client.post(
        "/api/v1/auth/register",
        json={"email": "real@example.com", "password": "CorrectHorse!42"},
    )

    unknown_resp = await async_client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "CorrectHorse!42"},
    )
    wrong_pw_resp = await async_client.post(
        "/api/v1/auth/login",
        json={"email": "real@example.com", "password": "WrongPassword!99"},
    )

    user = (
        await db_session.execute(select(User).where(User.email == "real@example.com"))
    ).scalar_one()
    user.is_active = False
    await db_session.commit()

    inactive_resp = await async_client.post(
        "/api/v1/auth/login",
        json={"email": "real@example.com", "password": "CorrectHorse!42"},
    )

    assert unknown_resp.status_code == 401
    assert wrong_pw_resp.status_code == 401
    assert inactive_resp.status_code == 401
    assert unknown_resp.json() == wrong_pw_resp.json() == inactive_resp.json()


async def test_me_requires_valid_session(async_client: httpx.AsyncClient) -> None:
    """Protected /auth/me rejects missing, malformed, and expired tokens with 401."""
    missing = await async_client.get("/api/v1/auth/me")
    assert missing.status_code == 401

    bad_cookie = await async_client.get(
        "/api/v1/auth/me",
        headers={"Cookie": f"{SESSION_COOKIE_NAME}=not-a-valid-jwt"},
    )
    assert bad_cookie.status_code == 401

    settings = get_settings()
    expired_token = jwt.encode(
        {
            "sub": "00000000-0000-0000-0000-000000000001",
            "exp": int((datetime.now(UTC) - timedelta(minutes=5)).timestamp()),
        },
        settings.SECRET_KEY,
        algorithm=JWT_ALGORITHM,
    )
    expired = await async_client.get(
        "/api/v1/auth/me",
        headers={"Cookie": f"{SESSION_COOKIE_NAME}={expired_token}"},
    )
    assert expired.status_code == 401


async def test_me_accepts_bearer_token(
    async_client: httpx.AsyncClient,
    auth_user: User,
) -> None:
    """Protected endpoints also accept Authorization: Bearer tokens."""
    token = create_access_token(auth_user.id, get_settings())
    resp = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert UUID(resp.json()["id"]) == auth_user.id


async def test_logout_clears_cookie_and_invalidates_client_session(
    async_client: httpx.AsyncClient,
) -> None:
    """POST /auth/logout clears the session cookie so subsequent /auth/me returns 401."""
    await async_client.post(
        "/api/v1/auth/register",
        json={"email": "logout@example.com", "password": "CorrectHorse!42"},
    )
    await async_client.post(
        "/api/v1/auth/login",
        json={"email": "logout@example.com", "password": "CorrectHorse!42"},
    )
    assert (await async_client.get("/api/v1/auth/me")).status_code == 200

    logout_resp = await async_client.post("/api/v1/auth/logout")
    assert logout_resp.status_code == 200
    assert (await async_client.get("/api/v1/auth/me")).status_code == 401


async def test_create_url_requires_auth_and_records_user_id(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """POST /api/v1/urls returns 401 when unauthenticated and stores user_id when logged in."""
    unauth = await async_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/unauthenticated"},
    )
    assert unauth.status_code == 401

    reg_resp = await async_client.post(
        "/api/v1/auth/register",
        json={"email": "owner@example.com", "password": "CorrectHorse!42"},
    )
    user_id = UUID(reg_resp.json()["id"])

    await async_client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "CorrectHorse!42"},
    )

    create_resp = await async_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/owned-link"},
    )
    assert create_resp.status_code == 201
    code = create_resp.json()["code"]

    url_row = (await db_session.execute(select(Url).where(Url.code == code))).scalar_one()
    assert url_row.user_id == user_id


async def test_no_passwords_or_secrets_logged(
    async_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Plaintext passwords, hashes, and SECRET_KEY never appear in logs."""
    secret_pw = "SuperSecretPass!99"
    with caplog.at_level(logging.DEBUG):
        await async_client.post(
            "/api/v1/auth/register",
            json={"email": "nolog@example.com", "password": secret_pw},
        )
        await async_client.post(
            "/api/v1/auth/login",
            json={"email": "nolog@example.com", "password": secret_pw},
        )
        await async_client.post(
            "/api/v1/auth/login",
            json={"email": "nolog@example.com", "password": "WrongSecretPass!00"},
        )

    logs = caplog.text
    assert secret_pw not in logs
    assert "WrongSecretPass!00" not in logs
    assert "$argon2" not in logs
    assert get_settings().SECRET_KEY not in logs
