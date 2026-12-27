import json
import logging
import re
import socket
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_http_client, get_redis
from app.core.config import Settings, get_settings
from app.core.exceptions import RateLimitError, UrlNotFoundError
from app.core.logging import JsonLogFormatter, configure_logging
from app.db.models import ClickEvent, Url
from app.db.session import DatabaseUnavailableError, create_engine_from_url, create_session_factory
from app.main import app
from app.services import url_validator
from app.services.analytics import CLICKS_STREAM_KEY
from app.services.cache import miss_key, url_key
from app.services.redirect_hot_path import execute_redirect_hot_path
from app.worker.analytics_worker import AnalyticsWorker

_SERVER_TIMING_RE = re.compile(r"app;dur=([0-9]+(?:\.[0-9]+)?)")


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


async def test_all_non_stream_redis_keys_have_ttl_and_stream_has_none(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    test_redis: Redis,
) -> None:
    """Every non-stream Redis key written by ShortLink has a TTL; clicks stream has no TTL."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/ttl-check", "custom_alias": "ttlchk1"},
    )
    # 1st miss -> populates url:ttlchk1, rl:redirect:*, and clicks stream.
    assert (await async_client.get("/ttlchk1", follow_redirects=False)).status_code == 302
    # 2nd hit -> warm cache + XADD.
    assert (await async_client.get("/ttlchk1", follow_redirects=False)).status_code == 302
    # Unknown code -> populates miss:ttlmiss1.
    assert (await async_client.get("/ttlmiss1", follow_redirects=False)).status_code == 404

    keys = [key async for key in test_redis.scan_iter(match="*")]
    assert CLICKS_STREAM_KEY in keys
    assert url_key("ttlchk1") in keys
    assert miss_key("ttlmiss1") in keys

    for key in keys:
        ttl = await test_redis.ttl(key)
        if key == CLICKS_STREAM_KEY:
            assert ttl == -1, f"clicks stream must not expire (got ttl={ttl})"
        else:
            assert ttl > 0, f"non-stream key {key!r} must have a positive TTL (got ttl={ttl})"


async def test_future_expiry_link_records_all_clicks_after_worker_flush(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
    migrated_test_db: str,
) -> None:
    """Links with a future expires_at record every click on both cache miss and cache hits."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={
            "long_url": "https://example.com/expiring-tracked",
            "custom_alias": "exptrk1",
            "expires_at": future,
        },
    )
    assert create_resp.status_code == 201

    total_visits = 4
    for _ in range(total_visits):
        resp = await async_client.get("/exptrk1", follow_redirects=False)
        assert resp.status_code == 302

    engine = create_engine_from_url(migrated_test_db)
    try:
        worker = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=create_session_factory(engine),
            consumer_name="expiry-click-worker",
            claim_min_idle_ms=0,
        )
        assert await worker.process_once() == total_visits
    finally:
        await engine.dispose()

    db_session.expire_all()
    url_row = (await db_session.execute(select(Url).where(Url.code == "exptrk1"))).scalar_one()
    assert url_row.click_count == total_visits
    event_count = await db_session.scalar(
        select(func.count()).select_from(ClickEvent).where(ClickEvent.url_id == url_row.id)
    )
    assert event_count == total_visits


async def test_db_unavailable_returns_503_with_retry_after(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only DB errors return 503 + Retry-After; non-DB gaierror/Redis/HTTP errors do not."""
    for exc in (
        OperationalError("SELECT 1", {}, ConnectionRefusedError("postgres down")),
        DBAPIError("SELECT 1", {}, ConnectionResetError("connection lost")),
        SQLAlchemyTimeoutError("pool exhausted"),
        DatabaseUnavailableError("gaierror"),
    ):

        async def raise_db_err(*_args: object, _exc: Exception = exc, **_kwargs: object) -> object:
            raise _exc

        monkeypatch.setattr(db_session, "execute", raise_db_err)

        json_resp = await async_client.get("/colddb1", follow_redirects=False)
        assert json_resp.status_code == 503
        assert int(json_resp.headers["retry-after"]) >= 1
        assert json_resp.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

        html_resp = await async_client.get(
            "/colddb2",
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert html_resp.status_code == 503
        assert int(html_resp.headers["retry-after"]) >= 1
        assert "Service temporarily unavailable" in html_resp.text

    # Uncaught socket.gaierror outside the DB layer must NOT be converted to 503.
    async def raise_raw_gaierror(*_args: object, **_kwargs: object) -> object:
        raise socket.gaierror(-3, "Temporary failure in name resolution")

    monkeypatch.setattr(db_session, "execute", raise_raw_gaierror)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as raw_client:
        raw_resp = await raw_client.get("/colddb3", follow_redirects=False)
    assert raw_resp.status_code == 500

    # Restore normal execute and verify resolver gaierror, Redis, and HTTP errors do not 503.
    monkeypatch.undo()
    monkeypatch.setattr(
        url_validator,
        "resolve_hostname",
        AsyncMock(side_effect=socket.gaierror(-3, "resolver failed")),
    )
    base_settings = get_settings()
    sb_settings = Settings(
        ENV=base_settings.ENV,
        BASE_URL=base_settings.BASE_URL,
        SECRET_KEY=base_settings.SECRET_KEY,
        IP_HASH_SALT=base_settings.IP_HASH_SALT,
        DATABASE_URL=base_settings.DATABASE_URL,
        REDIS_URL=base_settings.REDIS_URL,
        SAFE_BROWSING_API_KEY="sb-test-key",
    )
    app.dependency_overrides[get_settings] = lambda: sb_settings
    app.dependency_overrides[get_http_client] = lambda: AsyncMock(
        spec=httpx.AsyncClient,
        post=AsyncMock(side_effect=httpx.ConnectError("outbound http down")),
    )
    broken_redis = AsyncMock(spec=Redis)
    broken_redis.eval.side_effect = RedisConnectionError("redis down")
    broken_redis.get.side_effect = RedisConnectionError("redis down")
    broken_redis.delete.side_effect = RedisConnectionError("redis down")
    app.dependency_overrides[get_redis] = lambda: broken_redis

    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://resolver-fail.example.com/ok"},
    )
    assert create_resp.status_code == 201


async def test_server_timing_header_on_redirect_only(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server-Timing is off by default and emitted on redirects only when enabled."""
    db_session.add(Url(code="timing1", long_url="https://example.com/timing"))
    await db_session.commit()

    redir_default = await async_client.get("/timing1", follow_redirects=False)
    assert redir_default.status_code == 302
    assert "server-timing" not in redir_default.headers

    base = get_settings()
    enabled = Settings(
        ENV="production",
        BASE_URL=base.BASE_URL,
        SECRET_KEY=base.SECRET_KEY,
        IP_HASH_SALT=base.IP_HASH_SALT,
        DATABASE_URL=base.DATABASE_URL,
        REDIS_URL=base.REDIS_URL,
        ENABLE_SERVER_TIMING=True,
    )
    monkeypatch.setattr("app.core.security_headers.get_settings", lambda: enabled)

    redir_on = await async_client.get("/timing1", follow_redirects=False)
    assert redir_on.status_code == 302
    match = _SERVER_TIMING_RE.search(redir_on.headers.get("server-timing", ""))
    assert match is not None
    assert float(match.group(1)) >= 0.0

    # Auth endpoints never expose Server-Timing even when the flag is on.
    broken_redis = AsyncMock(spec=Redis)
    broken_redis.eval = AsyncMock(return_value=1)
    app.dependency_overrides[get_redis] = lambda: broken_redis
    login = await async_client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "WrongPassword!1"},
    )
    assert login.status_code == 401
    assert "server-timing" not in login.headers
