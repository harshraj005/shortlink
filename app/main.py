import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.v1.auth import router as auth_v1_router
from app.api.v1.urls import router as urls_v1_router
from app.core.config import get_settings
from app.core.exceptions import AppError, RateLimitError
from app.core.security_headers import SecurityHeadersAndCsrfMiddleware
from app.db.session import create_engine_from_url, create_session_factory
from app.redirect import router as redirect_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage database engine, Redis client, and shared HTTP client lifecycle."""
    settings = get_settings()
    engine = create_engine_from_url(settings.DATABASE_URL)
    redis_client = Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
    )
    http_client = httpx.AsyncClient(timeout=2.0)
    app.state.db_engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.redis = redis_client
    app.state.http_client = http_client
    try:
        yield
    finally:
        await http_client.aclose()
        await redis_client.aclose()
        await engine.dispose()


app = FastAPI(title="ShortLink", version="0.1.0", lifespan=lifespan)
app.add_middleware(SecurityHeadersAndCsrfMiddleware)


@app.exception_handler(RateLimitError)
async def rate_limit_error_handler(_request: Request, exc: RateLimitError) -> JSONResponse:
    """Render 429 rate-limit responses with Retry-After header."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(AppError)
async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
    """Render structured error responses for domain exceptions."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Render structured error responses for Pydantic request validation failures."""
    first_error = exc.errors()[0] if exc.errors() else {}
    message = first_error.get("msg", "Invalid request payload.")
    return JSONResponse(
        status_code=422,
        content={"error": {"code": "VALIDATION_ERROR", "message": message}},
    )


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


app.include_router(auth_v1_router, prefix="/api/v1")
app.include_router(urls_v1_router, prefix="/api/v1")

# Register catch-all /{code} router LAST so it never shadows system or API routes.
app.include_router(redirect_router)
