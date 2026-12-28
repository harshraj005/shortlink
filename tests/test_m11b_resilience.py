"""M11b resilience tests: Redis breaker, Argon2 limiter, NOGROUP recovery, and DB pool timeout."""

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import select
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.api.deps import get_analytics_publisher, get_cache, get_redis, get_redis_breaker
from app.core import security
from app.core.config import Settings, get_settings
from app.core.exceptions import AuthBusyError, RateLimitBackendUnavailableError
from app.core.rate_limit import check_rate_limit
from app.core.redis_breaker import RedisCircuitBreaker
from app.db.models import Url, User
from app.db.session import create_engine_from_url, create_session_factory, get_db
from app.main import app
from app.services.analytics import CLICKS_STREAM_KEY, AnalyticsPublisher
from app.services.cache import CachedUrl, UrlCache
from app.services.redirect_hot_path import execute_redirect_hot_path
from app.worker.analytics_worker import CLICKS_CONSUMER_GROUP, AnalyticsWorker


def test_m11b_default_settings() -> None:
    """Confirm approved M11b timeout, breaker, Argon2, and DB pool defaults."""
    settings = Settings(DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/shortlink")
    assert settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS == 0.1
    assert settings.REDIS_SOCKET_TIMEOUT_SECONDS == 0.15
    assert settings.REDIS_CIRCUIT_FAILURE_THRESHOLD == 5
    assert settings.REDIS_CIRCUIT_OPEN_SECONDS == 5.0
    assert settings.ARGON2_MAX_CONCURRENCY == 1
    assert settings.ARGON2_MAX_WAITERS == 20
    assert settings.ARGON2_MAX_WAIT_SECONDS == 3.0
    assert settings.DB_POOL_TIMEOUT_SECONDS == 2.0


def test_circuit_breaker_transitions_and_logs_transitions_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaker opens after 5 connectivity errors, ignores ResponseError, logs transitions only."""
    now = [100.0]
    breaker = RedisCircuitBreaker(failure_threshold=5, open_seconds=5.0, clock=lambda: now[0])

    with caplog.at_level(logging.INFO, logger="app.core.redis_breaker"):
        # Application ResponseError never counts toward opening the breaker.
        for _ in range(10):
            breaker.record_failure(ResponseError("WRONGTYPE"))
        assert breaker.state == "closed"
        assert breaker.consecutive_failures == 0

        # Four connectivity errors keep the breaker closed.
        for i in range(4):
            breaker.record_failure(RedisTimeoutError("timeout") if i % 2 else OSError("down"))
        assert breaker.state == "closed"

        # Fifth consecutive connectivity error opens the breaker.
        breaker.record_failure(RedisConnectionError("refused"))
        assert breaker.state == "open"

        # Calls while OPEN fast-skip without emitting additional logs.
        for _ in range(20):
            assert breaker.allow_request() is False
        transition_logs = [r for r in caplog.records if "transition" in r.message]
        assert len(transition_logs) == 1

        # After cooldown elapses, exactly ONE probe is allowed in HALF_OPEN.
        now[0] += 5.0
        assert breaker.allow_request() is True
        assert breaker.state == "half_open"
        assert breaker.allow_request() is False

        # Cancelled probe re-opens instead of stranding HALF_OPEN.
        breaker.release_cancelled_probe()
        assert breaker.state == "open"

        # Next cooldown probe failure re-opens immediately.
        now[0] += 5.0
        assert breaker.allow_request() is True
        assert breaker.state == "half_open"
        breaker.record_failure(RedisConnectionError("still down"))
        assert breaker.state == "open"

        # Recovery probe success closes the breaker and resets counter.
        now[0] += 5.0
        assert breaker.allow_request() is True
        breaker.record_success()
        assert breaker.state == "closed"
        assert breaker.consecutive_failures == 0


@pytest.mark.asyncio
async def test_breaker_open_skips_redis_for_redirect_and_fails_closed_for_login() -> None:
    """Open breaker skips Redis immediately: redirect falls back, login returns 503."""
    now = [0.0]
    breaker = RedisCircuitBreaker(failure_threshold=1, open_seconds=5.0, clock=lambda: now[0])
    breaker.record_failure(RedisConnectionError("down"))
    assert breaker.state == "open"

    mock_redis = AsyncMock()
    outcome, payload = await execute_redirect_hot_path(
        redis_client=mock_redis,
        code="abc1234",
        client_ip="127.0.0.1",
        rl_limit=300,
        rl_window_seconds=60,
        referrer=None,
        user_agent=None,
        ip_hash_salt="salt",
        breaker=breaker,
    )
    assert (outcome, payload) == ("MISS", None)
    mock_redis.eval.assert_not_called()

    cache = UrlCache(mock_redis, breaker=breaker)
    assert (await cache.lookup("abc1234")).url is None
    mock_redis.mget.assert_not_called()

    publisher = AnalyticsPublisher(mock_redis, "salt", breaker=breaker)
    await publisher.publish_click(1, None, None, "127.0.0.1")
    mock_redis.xadd.assert_not_called()

    # Fail-open create skips Redis cleanly.
    await check_rate_limit(
        mock_redis,
        "create",
        "user-1",
        30,
        3600,
        fail_open=True,
        breaker=breaker,
    )
    mock_redis.eval.assert_not_called()

    # Fail-closed login raises 503 immediately without calling Redis.
    with pytest.raises(RateLimitBackendUnavailableError):
        await check_rate_limit(
            mock_redis,
            "login",
            "user-1",
            5,
            60,
            fail_open=False,
            breaker=breaker,
        )
    mock_redis.eval.assert_not_called()


@pytest.mark.asyncio
async def test_argon2_semaphore_waiter_bound_timeout_and_dummy_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Argon2 runs off event loop, bounds active+waiters, applies to dummy hash, and times out."""
    settings = get_settings().model_copy(
        update={
            "ARGON2_MAX_CONCURRENCY": 1,
            "ARGON2_MAX_WAITERS": 2,
            "ARGON2_MAX_WAIT_SECONDS": 0.2,
        }
    )
    monkeypatch.setattr(security, "get_settings", lambda: settings)
    security.reset_argon2_limiter_for_tests()

    lock = threading.Lock()
    active = 0
    peak_active = 0
    main_thread_id = threading.get_ident()
    worker_threads: set[int] = set()

    def slow_verify(_password: str, _password_hash: str) -> bool:
        nonlocal active, peak_active
        worker_threads.add(threading.get_ident())
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        try:
            time.sleep(0.08)
            return True
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(security, "_verify_sync", slow_verify)
    try:
        # 1 active + 2 waiters = 3 admitted; 4th and 5th rejected immediately with AuthBusyError.
        # Mix real verify_password and dummy verify_dummy_password to prove both share the limiter.
        tasks = [
            asyncio.create_task(security.verify_password("pw", "hash")),
            asyncio.create_task(security.verify_dummy_password("pw")),
            asyncio.create_task(security.verify_password("pw", "hash")),
            asyncio.create_task(security.verify_dummy_password("pw")),
            asyncio.create_task(security.verify_password("pw", "hash")),
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        assert peak_active == 1
        assert main_thread_id not in worker_threads
        busy_errors = [r for r in results if isinstance(r, AuthBusyError)]
        assert len(busy_errors) >= 2
        assert all(err.status_code == 503 and err.retry_after >= 1 for err in busy_errors)

        # Max wait timeout triggers AuthBusyError when slot is held past ARGON2_MAX_WAIT_SECONDS.
        def blocking_verify(_password: str, _password_hash: str) -> bool:
            time.sleep(0.35)
            return False

        monkeypatch.setattr(security, "_verify_sync", blocking_verify)
        security.reset_argon2_limiter_for_tests()
        t1 = asyncio.create_task(security.verify_password("pw", "hash"))
        await asyncio.sleep(0.02)
        with pytest.raises(AuthBusyError):
            await security.verify_dummy_password("pw")
        await t1
    finally:
        security.reset_argon2_limiter_for_tests()


@pytest.mark.asyncio
async def test_redirect_latency_stays_low_during_concurrent_logins(
    migrated_test_db: str,
    test_redis: Redis,
) -> None:
    """Warm GET /{code} redirects remain responsive while concurrent Argon2 logins run."""
    engine = create_engine_from_url(migrated_test_db, pool_size=4, max_overflow=4, pool_timeout=2.0)
    session_factory = create_session_factory(engine)
    security.reset_argon2_limiter_for_tests()

    try:
        pw_hash = await security.hash_password("CorrectHorse!42")
        async with session_factory() as session:
            user = User(email="conc@example.com", password_hash=pw_hash)
            url = Url(code="fast123", long_url="https://example.com/target", user=user)
            session.add_all([user, url])
            await session.commit()
            await session.refresh(url)
            url_id = url.id

        cache = UrlCache(test_redis)
        await cache.set_url(
            "fast123",
            CachedUrl(
                id=url_id, long_url="https://example.com/target", status="active", expires_at=None
            ),
        )

        async def override_get_db() -> AsyncIterator[object]:
            async with session_factory() as sess:
                yield sess

        breaker = RedisCircuitBreaker(failure_threshold=5, open_seconds=5.0)
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_redis] = lambda: test_redis
        app.dependency_overrides[get_redis_breaker] = lambda: breaker
        app.dependency_overrides[get_cache] = lambda: UrlCache(test_redis, breaker=breaker)
        app.dependency_overrides[get_analytics_publisher] = lambda: AnalyticsPublisher(
            test_redis, get_settings().IP_HASH_SALT, breaker=breaker
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login_tasks = [
                asyncio.create_task(
                    client.post(
                        "/api/v1/auth/login",
                        json={"email": f"u{i}@example.com", "password": "wrong"},
                    )
                )
                for i in range(6)
            ]

            redirect_ms: list[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                resp = await client.get("/fast123", follow_redirects=False)
                redirect_ms.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 302
                await asyncio.sleep(0.005)

            login_responses = await asyncio.gather(*login_tasks)
            assert all(r.status_code in (401, 429, 503) for r in login_responses)

            redirect_ms.sort()
            p95_ms = redirect_ms[int(len(redirect_ms) * 0.95) - 1]
            assert p95_ms < 50.0, f"Redirect p95 spiked to {p95_ms:.2f} ms during logins"
    finally:
        app.dependency_overrides.clear()
        security.reset_argon2_limiter_for_tests()
        async with engine.begin() as conn:
            await conn.execute(select(1))
            from sqlalchemy import text

            await conn.execute(
                text("TRUNCATE TABLE click_events, urls, users RESTART IDENTITY CASCADE")
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_analytics_worker_recovers_from_nogroup_and_flushdb(
    migrated_test_db: str,
    test_redis: Redis,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Worker recreates group at ID 0 with MKSTREAM after FLUSHDB/NOGROUP across all read calls."""
    engine = create_engine_from_url(migrated_test_db)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            url = Url(code="ng12345", long_url="https://example.com/ng")
            session.add(url)
            await session.commit()
            await session.refresh(url)
            url_id = url.id

        worker = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=session_factory,
            consumer_name="nogroup-test-worker",
            batch_size=100,
            block_ms=100,
            claim_interval_seconds=0.05,
        )
        await worker.ensure_group()
        # Racing worker calling ensure_group handles BUSYGROUP as success.
        await worker.ensure_group()

        # Simulate Redis flush on test DB /1 only (never FLUSHALL in tests).
        await test_redis.flushdb()

        # 1) check_stream_health handles NOGROUP from XPENDING.
        with caplog.at_level(logging.WARNING, logger="app.worker.analytics_worker"):
            await worker.check_stream_health()
        groups = await test_redis.xinfo_groups(CLICKS_STREAM_KEY)
        assert any(g.get("name") == CLICKS_CONSUMER_GROUP for g in groups)

        # 2) reclaim_pending handles NOGROUP from XREADGROUP/XAUTOCLAIM.
        await test_redis.flushdb()
        assert await worker.reclaim_pending() == 0
        groups = await test_redis.xinfo_groups(CLICKS_STREAM_KEY)
        assert any(g.get("name") == CLICKS_CONSUMER_GROUP for g in groups)

        # 3) Continuous run() loop recovers from mid-flight FLUSHDB and persists new events.
        run_task = asyncio.create_task(worker.run())
        await asyncio.sleep(0.2)
        await test_redis.flushdb()
        await asyncio.sleep(0.35)

        publisher = AnalyticsPublisher(test_redis, "salt")
        await publisher.publish_click(url_id, "https://ref.example", "pytest", "127.0.0.1")
        await asyncio.sleep(0.45)
        worker.request_stop()
        await asyncio.wait_for(run_task, timeout=3.0)

        async with session_factory() as session:
            refreshed = (await session.execute(select(Url).where(Url.id == url_id))).scalar_one()
            assert refreshed.click_count == 1
        assert any("NOGROUP" in r.message for r in caplog.records)
    finally:
        from sqlalchemy import text

        async with engine.begin() as conn:
            await conn.execute(
                text("TRUNCATE TABLE click_events, urls, users RESTART IDENTITY CASCADE")
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_db_pool_wait_timeout_fails_fast(migrated_test_db: str) -> None:
    """Short pool_timeout raises SQLAlchemy TimeoutError quickly when pool is exhausted."""
    engine = create_engine_from_url(
        migrated_test_db, pool_size=1, max_overflow=0, pool_timeout=0.15
    )
    try:
        async with engine.connect():
            t0 = time.monotonic()
            with pytest.raises(SQLAlchemyTimeoutError):
                async with engine.connect():
                    pass
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0
    finally:
        await engine.dispose()
