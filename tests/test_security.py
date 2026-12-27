import logging
import socket
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request

from app.api.deps import get_http_client, get_redis
from app.core.config import Settings, get_settings
from app.core.rate_limit import (
    CREATE_LIMIT,
    CREATE_WINDOW_SECONDS,
    REDIRECT_LIMIT,
    REDIRECT_WINDOW_SECONDS,
    get_client_ip,
    parse_trusted_proxies,
)
from app.core.security_headers import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, generate_csrf_token
from app.main import app
from app.services import url_validator


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://localhost/admin",
        "http://api.localhost/v1",
        "http://printer.local/status",
        "http://metadata.internal/latest",
        "http://127.0.0.1/admin",
        "http://10.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[fe80::1]/",
    ],
)
async def test_pre_dns_checks_reject_without_lookup(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    bad_url: str,
) -> None:
    """Pre-DNS checks reject localhost, .local, .internal, and disallowed IPs before DNS."""
    called = False

    async def fail_if_dns_called(_host: str) -> list[str]:
        nonlocal called
        called = True
        return ["93.184.216.34"]

    monkeypatch.setattr(url_validator, "resolve_hostname", fail_if_dns_called)

    resp = await auth_client.post("/api/v1/urls", json={"long_url": bad_url})
    assert resp.status_code == 422
    assert called is False


async def test_dns_resolution_public_private_mixed_and_fail_open(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify mocked DNS behavior for public, private, mixed, gaierror, and timeout."""
    monkeypatch.setattr(
        url_validator, "resolve_hostname", AsyncMock(return_value=["93.184.216.34"])
    )
    ok_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://public.example.com/ok"},
    )
    assert ok_resp.status_code == 201

    monkeypatch.setattr(url_validator, "resolve_hostname", AsyncMock(return_value=["10.0.0.1"]))
    priv_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://rebind.example.com/secret"},
    )
    assert priv_resp.status_code == 422

    monkeypatch.setattr(
        url_validator,
        "resolve_hostname",
        AsyncMock(return_value=["93.184.216.34", "169.254.169.254"]),
    )
    mixed_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://mixed.example.com/secret"},
    )
    assert mixed_resp.status_code == 422

    with caplog.at_level(logging.WARNING):
        monkeypatch.setattr(
            url_validator,
            "resolve_hostname",
            AsyncMock(side_effect=socket.gaierror("dns error")),
        )
        gai_resp = await auth_client.post(
            "/api/v1/urls",
            json={"long_url": "https://gai.example.com/secret-path?token=abc"},
        )
        assert gai_resp.status_code == 201

        monkeypatch.setattr(
            url_validator,
            "resolve_hostname",
            AsyncMock(side_effect=TimeoutError()),
        )
        timeout_resp = await auth_client.post(
            "/api/v1/urls",
            json={"long_url": "https://slow-dns.example.com/secret-path?token=xyz"},
        )
        assert timeout_resp.status_code == 201

    assert "gai.example.com" in caplog.text
    assert "slow-dns.example.com" in caplog.text
    assert "secret-path" not in caplog.text
    assert "token=" not in caplog.text


async def test_self_referencing_base_url_rejected(auth_client: httpx.AsyncClient) -> None:
    """URLs pointing at BASE_URL's own host are rejected with 422."""
    base_settings = get_settings()
    custom_settings = Settings(
        ENV=base_settings.ENV,
        BASE_URL="https://sho.rt",
        SECRET_KEY=base_settings.SECRET_KEY,
        IP_HASH_SALT=base_settings.IP_HASH_SALT,
        DATABASE_URL=base_settings.DATABASE_URL,
        REDIS_URL=base_settings.REDIS_URL,
    )
    app.dependency_overrides[get_settings] = lambda: custom_settings

    resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://sho.rt/some-code"},
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "blocked_url",
    [
        "https://malware.testing.google.test/payload",
        "https://sub.phishing.example.invalid/login",
    ],
)
async def test_blocklisted_domain_and_subdomain_rejected(
    auth_client: httpx.AsyncClient,
    blocked_url: str,
) -> None:
    """Exact and subdomain matches against blocklist.txt return 422."""
    resp = await auth_client.post("/api/v1/urls", json={"long_url": blocked_url})
    assert resp.status_code == 422


async def test_safe_browsing_skipped_when_key_empty(auth_client: httpx.AsyncClient) -> None:
    """When SAFE_BROWSING_API_KEY is empty, Safe Browsing HTTP check is skipped."""
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    app.dependency_overrides[get_http_client] = lambda: mock_http

    resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/clean"},
    )
    assert resp.status_code == 201
    mock_http.post.assert_not_called()


async def test_safe_browsing_rejects_match_and_fails_open_without_logging_key(
    auth_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Confirmed threat match returns 422; timeout/5xx fail open without logging API key."""
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

    fake_key = "sb-super-secret-api-key-12345"
    base_settings = get_settings()
    sb_settings = Settings(
        ENV=base_settings.ENV,
        BASE_URL=base_settings.BASE_URL,
        SECRET_KEY=base_settings.SECRET_KEY,
        IP_HASH_SALT=base_settings.IP_HASH_SALT,
        DATABASE_URL=base_settings.DATABASE_URL,
        REDIS_URL=base_settings.REDIS_URL,
        SAFE_BROWSING_API_KEY=fake_key,
    )
    app.dependency_overrides[get_settings] = lambda: sb_settings

    mock_http = AsyncMock(spec=httpx.AsyncClient)
    app.dependency_overrides[get_http_client] = lambda: mock_http

    mock_http.post.return_value = httpx.Response(
        200,
        json={"matches": [{"threatType": "MALWARE"}]},
    )
    flagged = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://evil.example.com/malware"},
    )
    assert flagged.status_code == 422

    with caplog.at_level(logging.DEBUG):
        mock_http.post.return_value = httpx.Response(503, text="upstream error")
        err_5xx = await auth_client.post(
            "/api/v1/urls",
            json={"long_url": "https://example.com/sb-503"},
        )
        assert err_5xx.status_code == 201

        mock_http.post.side_effect = httpx.ReadTimeout("timed out")
        err_timeout = await auth_client.post(
            "/api/v1/urls",
            json={"long_url": "https://example.com/sb-timeout"},
        )
        assert err_timeout.status_code == 201

    assert fake_key not in caplog.text


async def test_create_rate_limit_429_with_retry_after(
    auth_client: httpx.AsyncClient,
    auth_user: object,
    test_redis: Redis,
) -> None:
    """31st link creation within an hour returns 429 with Retry-After."""
    window_id = int(time.time()) // CREATE_WINDOW_SECONDS
    key = f"rl:create:{auth_user.id}:{window_id}"
    await test_redis.set(key, str(CREATE_LIMIT - 1), ex=CREATE_WINDOW_SECONDS)

    ok_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/limit-30"},
    )
    assert ok_resp.status_code == 201

    limited_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/limit-31"},
    )
    assert limited_resp.status_code == 429
    assert limited_resp.json()["error"]["code"] == "RATE_LIMITED"
    assert int(limited_resp.headers["retry-after"]) >= 1


async def test_login_rate_limit_429_with_retry_after(
    async_client: httpx.AsyncClient,
) -> None:
    """6th login attempt per IP+email in a minute returns 429 with Retry-After."""
    payload = {"email": "ratelimit@example.com", "password": "WrongPassword!1"}
    for _ in range(5):
        resp = await async_client.post("/api/v1/auth/login", json=payload)
        assert resp.status_code == 401

    limited = await async_client.post("/api/v1/auth/login", json=payload)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "RATE_LIMITED"
    assert int(limited.headers["retry-after"]) >= 1

    other_email = await async_client.post(
        "/api/v1/auth/login",
        json={"email": "other@example.com", "password": "WrongPassword!1"},
    )
    assert other_email.status_code == 401


async def test_redirect_rate_limit_and_redis_down_fail_open(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    test_redis: Redis,
) -> None:
    """301st redirect in a minute returns 429; Redis failure fails open."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/rl-redir", "custom_alias": "rl-redir"},
    )

    window_id = int(time.time()) // REDIRECT_WINDOW_SECONDS
    await test_redis.set(
        f"rl:redirect:127.0.0.1:{window_id}",
        str(REDIRECT_LIMIT - 1),
        ex=REDIRECT_WINDOW_SECONDS,
    )

    ok_resp = await async_client.get("/rl-redir", follow_redirects=False)
    assert ok_resp.status_code == 302

    limited_resp = await async_client.get("/rl-redir", follow_redirects=False)
    assert limited_resp.status_code == 429
    assert limited_resp.json()["error"]["code"] == "RATE_LIMITED"
    assert int(limited_resp.headers["retry-after"]) >= 1

    broken_redis = AsyncMock(spec=Redis)
    broken_redis.eval.side_effect = RedisConnectionError("redis down")
    app.dependency_overrides[get_redis] = lambda: broken_redis

    fail_open_resp = await async_client.get("/rl-redir", follow_redirects=False)
    assert fail_open_resp.status_code == 302


async def test_login_fails_closed_503_while_create_fails_open_when_redis_down(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Login rate limit fails closed (503 + Retry-After) while create stays fail-open."""
    broken_redis = AsyncMock(spec=Redis)
    broken_redis.eval.side_effect = RedisConnectionError("redis down")
    broken_redis.delete.side_effect = RedisConnectionError("redis down")
    app.dependency_overrides[get_redis] = lambda: broken_redis

    csrf_token = generate_csrf_token(get_settings().SECRET_KEY)
    with caplog.at_level(logging.WARNING):
        create_resp = await auth_client.post(
            "/api/v1/urls",
            json={"long_url": "https://example.com/redis-down-create"},
        )
        assert create_resp.status_code == 201

        login_api = await async_client.post(
            "/api/v1/auth/login",
            json={"email": "nobody@example.com", "password": "WrongPassword!1"},
        )
        assert login_api.status_code == 503
        assert login_api.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert int(login_api.headers["retry-after"]) >= 1

        login_web = await async_client.post(
            "/login",
            data={
                "email": "nobody@example.com",
                "password": "WrongPassword!1",
                "csrf_token": csrf_token,
            },
            headers={"Cookie": f"{CSRF_COOKIE_NAME}={csrf_token}"},
        )
        assert login_web.status_code == 503
        assert int(login_web.headers["retry-after"]) >= 1

    assert "scope=create, fail_open=True" in caplog.text
    assert "scope=login, fail_open=False" in caplog.text


def _make_request(peer_ip: str, xff: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": headers,
        "client": (peer_ip, 12345),
    }
    return Request(scope)


def test_trusted_proxy_ips_rejects_wildcard_and_ignores_untrusted_xff() -> None:
    """Forged X-Forwarded-For from untrusted peers is ignored; '*' is rejected."""
    with pytest.raises(ValueError, match="TRUSTED_PROXY_IPS"):
        parse_trusted_proxies("*")

    untrusted_settings = SimpleNamespace(TRUSTED_PROXY_IPS="")
    forged_req = _make_request("198.51.100.20", xff="1.2.3.4")
    assert get_client_ip(forged_req, untrusted_settings) == "198.51.100.20"

    trusted_settings = SimpleNamespace(TRUSTED_PROXY_IPS="10.0.0.0/8, 172.16.0.1")
    untrusted_peer = _make_request("198.51.100.20", xff="1.2.3.4")
    assert get_client_ip(untrusted_peer, trusted_settings) == "198.51.100.20"

    trusted_peer = _make_request("10.1.2.3", xff="203.0.113.50, 172.16.0.1")
    assert get_client_ip(trusted_peer, trusted_settings) == "203.0.113.50"


async def test_security_headers_and_form_csrf_protection(
    async_client: httpx.AsyncClient,
) -> None:
    """Security headers are set on responses and form POSTs require a matching CSRF token."""
    get_resp = await async_client.get("/NoSuchLink", follow_redirects=False)
    assert get_resp.headers["x-content-type-options"] == "nosniff"
    assert get_resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert get_resp.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in get_resp.headers["content-security-policy"]

    missing_csrf = await async_client.post(
        "/api/v1/auth/logout",
        data={"unused": "1"},
    )
    assert missing_csrf.status_code == 403
    assert missing_csrf.json()["error"]["code"] == "CSRF_FAILED"

    token = generate_csrf_token(get_settings().SECRET_KEY)
    mismatch_csrf = await async_client.post(
        "/api/v1/auth/logout",
        data={"csrf_token": "wrong-token"},
        headers={"Cookie": f"{CSRF_COOKIE_NAME}={token}"},
    )
    assert mismatch_csrf.status_code == 403

    valid_form_csrf = await async_client.post(
        "/api/v1/auth/logout",
        data={"csrf_token": token},
        headers={"Cookie": f"{CSRF_COOKIE_NAME}={token}"},
    )
    assert valid_form_csrf.status_code == 200

    valid_header_csrf = await async_client.post(
        "/api/v1/auth/logout",
        data={"unused": "1"},
        headers={
            "Cookie": f"{CSRF_COOKIE_NAME}={token}",
            CSRF_HEADER_NAME: token,
        },
    )
    assert valid_header_csrf.status_code == 200
