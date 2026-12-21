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
