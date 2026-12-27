import asyncio
import logging
import random
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_analytics_publisher
from app.core.config import get_settings
from app.core.security import create_access_token, hash_password
from app.db.models import ClickEvent, Url, User
from app.db.session import create_engine_from_url, create_session_factory
from app.main import app
from app.services.analytics import CLICKS_STREAM_KEY, AnalyticsPublisher, hash_ip
from app.worker.analytics_worker import (
    CLICKS_CONSUMER_GROUP,
    DEFAULT_CLAIM_MIN_IDLE_MS,
    AnalyticsWorker,
)


async def _create_user_headers(db_session: AsyncSession, email: str) -> dict[str, str]:
    user = User(email=email, password_hash=await hash_password("CorrectHorse!42"))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    token = create_access_token(user.id, get_settings())
    return {"Authorization": f"Bearer {token}"}


async def test_redirect_pushes_click_to_stream_with_salted_ip_hash(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
) -> None:
    """GET /{code} appends a click event with salted ip_hash and ignores X-Forwarded-For."""
    create_resp = await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/tracked", "custom_alias": "track-1"},
    )
    assert create_resp.status_code == 201
    url_row = (await db_session.execute(select(Url).where(Url.code == "track-1"))).scalar_one()

    resp = await async_client.get(
        "/track-1",
        headers={
            "Referer": "https://news.example/story",
            "User-Agent": "ShortLinkTest/1.0",
            "X-Forwarded-For": "203.0.113.99",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    entries = await test_redis.xrange(CLICKS_STREAM_KEY)
    assert len(entries) == 1
    _entry_id, fields = entries[0]
    assert fields["url_id"] == str(url_row.id)
    assert fields["referrer"] == "https://news.example/story"
    assert fields["user_agent"] == "ShortLinkTest/1.0"
    assert fields["ip_hash"] != ""
    assert fields["ip_hash"] != "203.0.113.99"
    assert fields["ip_hash"] != hash_ip("203.0.113.99", get_settings().IP_HASH_SALT)
    assert fields["ip_hash"] == hash_ip("127.0.0.1", get_settings().IP_HASH_SALT)


async def test_worker_flushes_n_redirects_and_updates_counts(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
    migrated_test_db: str,
) -> None:
    """N redirects result in click_count == N and N ClickEvent rows after worker flush."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/counted", "custom_alias": "count-n"},
    )

    total_redirects = 5
    for _ in range(total_redirects):
        resp = await async_client.get("/count-n", follow_redirects=False)
        assert resp.status_code == 302

    engine = create_engine_from_url(migrated_test_db)
    try:
        worker = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=create_session_factory(engine),
            consumer_name="test-worker-1",
            claim_min_idle_ms=0,
        )
        processed = await worker.process_once()
        assert processed == total_redirects
    finally:
        await engine.dispose()

    db_session.expire_all()
    url_row = (await db_session.execute(select(Url).where(Url.code == "count-n"))).scalar_one()
    assert url_row.click_count == total_redirects
    assert url_row.last_accessed_at is not None

    event_count = await db_session.scalar(
        select(func.count()).select_from(ClickEvent).where(ClickEvent.url_id == url_row.id)
    )
    assert event_count == total_redirects

    pending = await test_redis.xpending(CLICKS_STREAM_KEY, CLICKS_CONSUMER_GROUP)
    assert pending["pending"] == 0


async def test_worker_restart_recovers_unacked_batch_via_xautoclaim(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
    migrated_test_db: str,
) -> None:
    """Reading a batch without ACKing and restarting the worker still processes all events."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/crash-safe", "custom_alias": "crash-1"},
    )

    for _ in range(3):
        assert (await async_client.get("/crash-1", follow_redirects=False)).status_code == 302

    engine = create_engine_from_url(migrated_test_db)
    try:
        dead_worker = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=create_session_factory(engine),
            consumer_name="dead-consumer",
            claim_min_idle_ms=0,
        )
        await dead_worker.ensure_group()

        # Simulate reading a batch and crashing before DB commit / XACK.
        unacked = await test_redis.xreadgroup(
            groupname=CLICKS_CONSUMER_GROUP,
            consumername="dead-consumer",
            streams={CLICKS_STREAM_KEY: ">"},
            count=500,
        )
        assert len(unacked[0][1]) == 3
        pending_before = await test_redis.xpending(CLICKS_STREAM_KEY, CLICKS_CONSUMER_GROUP)
        assert pending_before["pending"] == 3

        restarted_worker = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=create_session_factory(engine),
            consumer_name="restarted-worker",
            claim_min_idle_ms=0,
        )
        recovered = await restarted_worker.process_once()
        assert recovered == 3
    finally:
        await engine.dispose()

    db_session.expire_all()
    url_row = (await db_session.execute(select(Url).where(Url.code == "crash-1"))).scalar_one()
    assert url_row.click_count == 3

    event_count = await db_session.scalar(
        select(func.count()).select_from(ClickEvent).where(ClickEvent.url_id == url_row.id)
    )
    assert event_count == 3
    pending_after = await test_redis.xpending(CLICKS_STREAM_KEY, CLICKS_CONSUMER_GROUP)
    assert pending_after["pending"] == 0


async def test_stream_failure_does_not_break_redirect(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
) -> None:
    """Redis stream errors during XADD are swallowed and redirects still succeed."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/resilient", "custom_alias": "resil-1"},
    )

    failing_redis = AsyncMock(spec=Redis)
    failing_redis.xadd.side_effect = RedisConnectionError("stream down")
    app.dependency_overrides[get_analytics_publisher] = lambda: AnalyticsPublisher(
        failing_redis, "test-salt"
    )

    resp = await async_client.get("/resil-1", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://example.com/resilient"


async def test_analytics_endpoint_returns_totals_series_and_last_20_clicks(
    auth_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """GET /urls/{code}/analytics returns totals, UTC daily series, and last 20 clicks."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/stats", "custom_alias": "stats-1"},
    )
    url_row = (await db_session.execute(select(Url).where(Url.code == "stats-1"))).scalar_one()

    now = datetime.now(UTC)
    two_days_ago = now - timedelta(days=2)
    url_row.click_count = 25
    url_row.last_accessed_at = now
    for idx in range(25):
        ts = now - timedelta(seconds=idx) if idx < 22 else two_days_ago
        db_session.add(
            ClickEvent(
                url_id=url_row.id,
                clicked_at=ts,
                referrer=f"https://ref.example/{idx}",
                user_agent="Agent/1.0",
                ip_hash="hashed-ip",
            )
        )
    await db_session.commit()

    resp_7 = await auth_client.get("/api/v1/urls/stats-1/analytics", params={"days": 7})
    assert resp_7.status_code == 200
    body_7 = resp_7.json()
    assert body_7["code"] == "stats-1"
    assert body_7["days"] == 7
    assert body_7["total_clicks"] == 25
    assert body_7["period_clicks"] == 25
    assert len(body_7["daily_series"]) == 7
    assert body_7["daily_series"][-1]["clicks"] == 22
    assert body_7["daily_series"][-3]["clicks"] == 3
    assert len(body_7["recent_clicks"]) == 20
    assert body_7["recent_clicks"][0]["referrer"] == "https://ref.example/0"
    assert "ip_hash" not in body_7["recent_clicks"][0]

    resp_30 = await auth_client.get("/api/v1/urls/stats-1/analytics", params={"days": 30})
    assert resp_30.status_code == 200
    assert len(resp_30.json()["daily_series"]) == 30

    bad_days = await auth_client.get("/api/v1/urls/stats-1/analytics", params={"days": 14})
    assert bad_days.status_code == 422


async def test_analytics_endpoint_enforces_auth_and_ownership(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Analytics requires auth (401) and returns 404 for other users or deleted links."""
    await auth_client.post(
        "/api/v1/urls",
        json={"long_url": "https://example.com/private-stats", "custom_alias": "priv-stat"},
    )

    assert (await async_client.get("/api/v1/urls/priv-stat/analytics")).status_code == 401

    other_headers = await _create_user_headers(db_session, "other-stats@example.com")
    other_resp = await async_client.get(
        "/api/v1/urls/priv-stat/analytics",
        headers=other_headers,
    )
    assert other_resp.status_code == 404

    await auth_client.delete("/api/v1/urls/priv-stat")
    deleted_resp = await auth_client.get("/api/v1/urls/priv-stat/analytics")
    assert deleted_resp.status_code == 404


async def test_two_workers_concurrent_and_mid_batch_crash_recovery(
    db_session: AsyncSession,
    test_redis: Redis,
    migrated_test_db: str,
) -> None:
    """Two concurrent workers avoid deadlocks/double counting and reclaim abandoned batches."""
    assert DEFAULT_CLAIM_MIN_IDLE_MS == 60_000

    urls = [Url(code=f"mw{i}", long_url=f"https://example.com/mw/{i}") for i in range(5)]
    db_session.add_all(urls)
    await db_session.commit()
    url_ids = [u.id for u in urls]

    expected_per_url: dict[int, int] = {uid: 0 for uid in url_ids}
    rng = random.Random(42)
    publisher_ts = datetime.now(UTC).isoformat()
    for _ in range(120):
        uid = rng.choice(url_ids)
        expected_per_url[uid] += 1
        await test_redis.xadd(
            CLICKS_STREAM_KEY,
            {"url_id": str(uid), "clicked_at": publisher_ts, "ip_hash": "h"},
        )
    # Invalid url_id must be filtered cleanly by JOIN urls without failing the batch.
    await test_redis.xadd(
        CLICKS_STREAM_KEY,
        {"url_id": "999999999", "clicked_at": publisher_ts, "ip_hash": "h"},
    )

    engine = create_engine_from_url(migrated_test_db, pool_size=4, max_overflow=4)
    try:
        sf = create_session_factory(engine)
        worker_a = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=sf,
            consumer_name="worker-a",
            batch_size=15,
            claim_min_idle_ms=0,
        )
        worker_b = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=sf,
            consumer_name="worker-b",
            batch_size=15,
            claim_min_idle_ms=DEFAULT_CLAIM_MIN_IDLE_MS,
        )
        await worker_a.ensure_group()

        # Simulate worker-a dying mid-batch with 15 unacked entries.
        abandoned = await test_redis.xreadgroup(
            groupname=CLICKS_CONSUMER_GROUP,
            consumername="worker-a",
            streams={CLICKS_STREAM_KEY: ">"},
            count=15,
        )
        assert len(abandoned[0][1]) == 15

        # Live workers with 60s min-idle never steal each other's (or worker-a's fresh) batch.
        worker_c = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=sf,
            consumer_name="worker-c",
            batch_size=15,
            claim_min_idle_ms=DEFAULT_CLAIM_MIN_IDLE_MS,
        )
        live_totals = await asyncio.gather(worker_b.process_once(), worker_c.process_once())
        assert sum(live_totals) == 105

        # Once idle timeout elapses (simulated with claim_min_idle_ms=0), survivor reclaims it.
        reclaimer = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=sf,
            consumer_name="worker-b",
            batch_size=15,
            claim_min_idle_ms=0,
        )
        reclaimed = await reclaimer.process_once()
        assert reclaimed == 15
    finally:
        await engine.dispose()

    db_session.expire_all()
    for uid, expected in expected_per_url.items():
        row = (await db_session.execute(select(Url).where(Url.id == uid))).scalar_one()
        assert row.click_count == expected
        raw_count = await db_session.scalar(
            select(func.count()).select_from(ClickEvent).where(ClickEvent.url_id == uid)
        )
        assert raw_count == expected

    pending = await test_redis.xpending(CLICKS_STREAM_KEY, CLICKS_CONSUMER_GROUP)
    assert pending["pending"] == 0


async def test_worker_logs_warning_when_stream_lag_exceeds_threshold(
    test_redis: Redis,
    migrated_test_db: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """check_stream_health warns on lag/pending and >50% MAXLEN only, never on xlen alone."""
    now_iso = datetime.now(UTC).isoformat()
    for _ in range(5):
        await test_redis.xadd(CLICKS_STREAM_KEY, {"url_id": "1", "clicked_at": now_iso})

    engine = create_engine_from_url(migrated_test_db)
    try:
        worker = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=create_session_factory(engine),
            consumer_name="lag-warn-worker",
            lag_warn_threshold=2,
        )
        await worker.ensure_group()
        with caplog.at_level(logging.WARNING):
            health = await worker.check_stream_health()
        assert health["lag"] == 5
        assert health["trim_risk"] is False
        assert health["warn"] is True
        assert "Click stream threshold exceeded" in caplog.text

        # High xlen with lag=0 and pending=0 must NOT trigger a warning.
        mock_redis = AsyncMock(spec=Redis)
        mock_redis.xlen = AsyncMock(return_value=1_000_000)
        mock_redis.xpending = AsyncMock(return_value={"pending": 0})
        mock_redis.xinfo_groups = AsyncMock(
            return_value=[{"name": CLICKS_CONSUMER_GROUP, "lag": 0, "consumers": 2}]
        )
        quiet_worker = AnalyticsWorker(
            redis_client=mock_redis,
            session_factory=create_session_factory(engine),
            consumer_name="quiet-worker",
            lag_warn_threshold=5000,
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            quiet_health = await quiet_worker.check_stream_health()
        assert quiet_health["xlen"] == 1_000_000
        assert quiet_health["warn"] is False
        assert quiet_health["trim_risk"] is False
        assert caplog.text == ""

        # lag > 50% of MAXLEN logs an explicit trimming-risk WARNING.
        mock_redis.xinfo_groups = AsyncMock(
            return_value=[{"name": CLICKS_CONSUMER_GROUP, "lag": 550_000, "consumers": 2}]
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            risk_health = await quiet_worker.check_stream_health()
        assert risk_health["trim_risk"] is True
        assert risk_health["warn"] is True
        assert "risk of trimming unprocessed events" in caplog.text
    finally:
        await engine.dispose()
