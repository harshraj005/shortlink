import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.session import create_engine_from_url, create_session_factory

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage database engine and Redis client lifecycle."""
    settings = get_settings()
    engine = create_engine_from_url(settings.DATABASE_URL)
    redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    app.state.db_engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.redis = redis_client
    try:
        yield
    finally:
        await redis_client.aclose()
        await engine.dispose()


app = FastAPI(title="ShortLink", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health_check(request: Request) -> JSONResponse:
    """Verify connectivity to PostgreSQL and Redis."""
    db_status = "ok"
    redis_status = "ok"

    try:
        async with request.app.state.db_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        logger.warning("Health check Postgres error: %s", type(exc).__name__)
        db_status = "error"

    try:
        await request.app.state.redis.ping()
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("Health check Redis error: %s", type(exc).__name__)
        redis_status = "error"

    overall = "ok" if db_status == "ok" and redis_status == "ok" else "error"
    status_code = 200 if overall == "ok" else 503
    return JSONResponse(
        status_code=status_code,
        content={"status": overall, "db": db_status, "redis": redis_status},
    )
