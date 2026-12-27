import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_http_client
from app.core.config import Settings, get_settings
from app.core.exceptions import RateLimitError, UrlNotFoundError
from app.core.logging import JsonLogFormatter, configure_logging
from app.db.models import Url
from app.main import app
from app.services.analytics import CLICKS_STREAM_KEY
from app.services.cache import miss_key, url_key
from app.services.redirect_hot_path import execute_redirect_hot_path


def test_default_redirect_rate_limit_remains_300_per_minute() -> None:
    """Default REDIRECT_RATE_LIMIT_PER_MIN stays 300/min/IP outside load-test overrides."""
    settings = Settings(DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db")
    assert settings.REDIRECT_RATE_LIMIT_PER_MIN == 300
    assert settings.TRUSTED_PROXY_IPS == ""
    assert (
        settings.UVICORN_WORKERS * (settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW)
        + (settings.WORKER_DB_POOL_SIZE + settings.WORKER_DB_MAX_OVERFLOW)
        < 100
    )


def test_json_log_formatter_emits_valid_json_with_safe_fields() -> None:
    """JsonLogFormatter produces single-line JSON with expected metadata."""
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="app.http",
        level=logging.INFO,
        pathname="app/core/security_headers.py",
        lineno=1,
        msg="http_request",
        args=(),
        exc_info=None,
    )
    record.method = "GET"
    record.path = "/api/v1/urls"
    record.status_code = 200
    record.duration_ms = 1.25

    parsed = json.loads(formatter.format(record))
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "app.http"
    assert parsed["message"] == "http_request"
    assert parsed["method"] == "GET"
    assert parsed["path"] == "/api/v1/urls"
    assert parsed["status_code"] == 200
    assert parsed["duration_ms"] == 1.25
    assert "timestamp" in parsed


async def test_failed_login_and_safe_browsing_failure_leak_no_secrets_in_json_logs(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failed login and Safe Browsing outages never log passwords, API keys, queries, or cookies."""
    configure_logging("INFO")
    fake_password = "MyTopSecretLoginPass!99"
    fake_api_key = "sb-json-log-secret-key-xyz"

    base_settings = get_settings()
    sb_settings = Settings(
        ENV=base_settings.ENV,
        BASE_URL=base_settings.BASE_URL,
        SECRET_KEY=base_settings.SECRET_KEY,
        IP_HASH_SALT=base_settings.IP_HASH_SALT,
        DATABASE_URL=base_settings.DATABASE_URL,
        REDIS_URL=base_settings.REDIS_URL,
        SAFE_BROWSING_API_KEY=fake_api_key,
    )
    app.dependency_overrides[get_http_client] = lambda: AsyncMock(
        spec=httpx.AsyncClient,
        post=AsyncMock(side_effect=httpx.ReadTimeout("timeout")),
    )
    app.dependency_overrides[get_settings] = lambda: sb_settings

    formatter = JsonLogFormatter()
    with caplog.at_level(logging.INFO):
        await async_client.post(
            "/api/v1/auth/login?secret_query=do_not_log",
            json={"email": "nobody@example.com", "password": fake_password},
            headers={
                "Authorization": "Bearer secret-bearer-token",
                "Cookie": "access_token=secret-cookie-value",
            },
        )
        await auth_client.post(
            "/api/v1/urls?another_query=hide_me",
            json={"long_url": "https://example.com/sb-json-check"},
        )

    serialized = "\n".join(formatter.format(rec) for rec in caplog.records)
    for rec in caplog.records:
        json.loads(formatter.format(rec))

    assert fake_password not in serialized
    assert fake_api_key not in serialized
    assert "do_not_log" not in serialized
    assert "hide_me" not in serialized
    assert "secret-bearer-token" not in serialized
    assert "secret-cookie-value" not in serialized
    assert "127.0.0.1" not in serialized


async def test_successful_redirect_not_logged_at_info(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Successful 302 redirects are omitted from INFO http_request logs."""
    db_session.add(Url(code="quiet302", long_url="https://example.com/quiet"))
    await db_session.commit()

    with caplog.at_level(logging.INFO, logger="app.http"):
        resp = await async_client.get("/quiet302", follow_redirects=False)
    assert resp.status_code == 302
    assert all(rec.getMessage() != "http_request" for rec in caplog.records)


async def test_redirect_hot_path_lua_handles_hit_expiry_miss_rl_and_error(
    test_redis: Redis,
) -> None:
    """Single-round-trip Lua hot path handles hits, expiry, negative cache, 429, and errors."""
    await test_redis.set(
        url_key("hot1"),
        json.dumps(
            {
                "id": 10,
                "long_url": "https://example.com/hot1",
                "status": "active",
                "expires_at": None,
            }
        ),
        ex=60,
    )
    outcome, dest = await execute_redirect_hot_path(
        redis_client=test_redis,
        code="hot1",
        client_ip="127.0.0.1",
        rl_limit=10,
        rl_window_seconds=60,
        referrer="https://ref.example",
        user_agent="TestUA",
        ip_hash_salt="salt",
    )
    assert (outcome, dest) == ("REDIRECT", "https://example.com/hot1")
    entries = await test_redis.xrange(CLICKS_STREAM_KEY)
    assert len(entries) == 1
    assert entries[0][1]["url_id"] == "10"

    future_exp = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    await test_redis.set(
        url_key("exp1"),
        json.dumps(
            {
                "id": 11,
                "long_url": "https://example.com/exp1",
                "status": "active",
                "expires_at": future_exp,
            }
        ),
        ex=60,
    )
    outcome_exp, payload_exp = await execute_redirect_hot_path(
        redis_client=test_redis,
        code="exp1",
        client_ip="127.0.0.1",
        rl_limit=10,
        rl_window_seconds=60,
        referrer=None,
        user_agent=None,
        ip_hash_salt="salt",
    )
    assert outcome_exp == "HIT_NEEDS_CHECK"
    assert payload_exp is not None

    await test_redis.set(miss_key("neg1"), "1", ex=60)
    with pytest.raises(UrlNotFoundError):
        await execute_redirect_hot_path(
            redis_client=test_redis,
            code="neg1",
            client_ip="127.0.0.1",
            rl_limit=10,
            rl_window_seconds=60,
            referrer=None,
            user_agent=None,
            ip_hash_salt="salt",
        )

    outcome_miss, payload_miss = await execute_redirect_hot_path(
        redis_client=test_redis,
        code="cold1",
        client_ip="127.0.0.1",
        rl_limit=10,
        rl_window_seconds=60,
        referrer=None,
        user_agent=None,
        ip_hash_salt="salt",
    )
    assert (outcome_miss, payload_miss) == ("MISS", None)

    with pytest.raises(RateLimitError):
        await execute_redirect_hot_path(
            redis_client=test_redis,
            code="hot1",
            client_ip="127.0.0.2",
            rl_limit=0,
            rl_window_seconds=60,
            referrer=None,
            user_agent=None,
            ip_hash_salt="salt",
        )

    failing_redis = AsyncMock(spec=Redis)
    failing_redis.eval.side_effect = RedisConnectionError("down")
    fallback = await execute_redirect_hot_path(
        redis_client=failing_redis,
        code="hot1",
        client_ip="127.0.0.1",
        rl_limit=10,
        rl_window_seconds=60,
        referrer=None,
        user_agent=None,
        ip_hash_salt="salt",
    )
    assert fallback == ("MISS", None)
