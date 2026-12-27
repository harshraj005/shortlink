from unittest.mock import AsyncMock

import httpx

from app.main import app


async def test_health_ok() -> None:
    """GET /health returns 200 and ok statuses when Postgres and Redis are reachable."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": "ok", "redis": "ok"}


async def test_health_degraded_when_redis_unavailable() -> None:
    """GET /health returns 503 when Redis ping raises an error."""
    async with app.router.lifespan_context(app):
        original_redis = app.state.redis
        failing_redis = AsyncMock()
        failing_redis.ping.side_effect = ConnectionError("redis down")
        app.state.redis = failing_redis
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get("/health")
        finally:
            app.state.redis = original_redis

    assert response.status_code == 503
    assert response.json() == {"status": "error", "db": "ok", "redis": "error"}


async def test_health_details_requires_token_and_reports_stream_lag(caplog: object) -> None:
    """GET /health/details hides stream lag behind X-Health-Token and never logs the token."""
    import logging

    from app.core.config import Settings, get_settings

    token = "internal-health-secret"
    wrong_token = "wrong-health-secret"
    base = get_settings()
    app.dependency_overrides[get_settings] = lambda: Settings(
        DATABASE_URL=base.DATABASE_URL,
        REDIS_URL=base.REDIS_URL,
        HEALTH_DETAILS_TOKEN=token,
    )
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                with caplog.at_level(logging.DEBUG):  # type: ignore[attr-defined]
                    missing = await client.get("/health/details")
                    assert missing.status_code == 404

                    wrong = await client.get(
                        "/health/details", headers={"X-Health-Token": wrong_token}
                    )
                    assert wrong.status_code == 404

                    ok = await client.get("/health/details", headers={"X-Health-Token": token})
                    assert ok.status_code == 200
                    body = ok.json()
                    assert body["status"] == "ok"
                    assert {
                        "xlen",
                        "maxlen",
                        "pending",
                        "lag",
                        "lag_ratio",
                        "consumers",
                        "trim_risk",
                        "warn",
                    }.issubset(body["stream"])
        assert token not in caplog.text  # type: ignore[attr-defined]
        assert wrong_token not in caplog.text  # type: ignore[attr-defined]
    finally:
        app.dependency_overrides.pop(get_settings, None)
