import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import (
    DBAPIError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
)
from sqlalchemy.exc import (
    TimeoutError as SQLAlchemyTimeoutError,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from app.api.v1.auth import router as auth_v1_router
from app.api.v1.urls import router as urls_v1_router
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    AppError,
    AuthBusyError,
    RateLimitBackendUnavailableError,
    RateLimitError,
)
from app.core.logging import configure_logging
from app.core.metrics import mark_metrics_process_dead
from app.core.redis_breaker import RedisCircuitBreaker
from app.core.security_headers import SecurityHeadersAndCsrfMiddleware
from app.db.session import DatabaseUnavailableError, create_engine_from_url, create_session_factory
from app.redirect import router as redirect_router
from app.web.routes import render_error_html
from app.web.routes import router as web_router
from app.worker.analytics_worker import fetch_stream_health

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"


def _wants_html(request: Request) -> bool:
    if request.url.path.startswith("/api/"):
        return False
    return "text/html" in request.headers.get("accept", "")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage database engine, Redis client, and shared HTTP client lifecycle."""
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    engine = create_engine_from_url(
        settings.DATABASE_URL,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_timeout=settings.DB_POOL_TIMEOUT_SECONDS,
    )
    redis_client = Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS,
        socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
        max_connections=settings.REDIS_MAX_CONNECTIONS,
    )
    redis_breaker = RedisCircuitBreaker(
        failure_threshold=settings.REDIS_CIRCUIT_FAILURE_THRESHOLD,
        open_seconds=settings.REDIS_CIRCUIT_OPEN_SECONDS,
    )
    http_client = httpx.AsyncClient(timeout=2.0)
    app.state.db_engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.redis = redis_client
    app.state.redis_breaker = redis_breaker
    app.state.http_client = http_client
    try:
        yield
    finally:
        await http_client.aclose()
        await redis_client.aclose()
        await engine.dispose()
        mark_metrics_process_dead()


app = FastAPI(title="ShortLink", version="0.1.0", lifespan=lifespan)
app.add_middleware(SecurityHeadersAndCsrfMiddleware)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(RateLimitError)
async def rate_limit_error_handler(request: Request, exc: RateLimitError) -> Response:
    """Render 429 rate-limit responses with Retry-After header."""
    if _wants_html(request):
        return render_error_html(request, 429, get_settings(), retry_after=exc.retry_after)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(RateLimitBackendUnavailableError)
@app.exception_handler(AuthBusyError)
async def service_unavailable_retry_handler(
    request: Request,
    exc: RateLimitBackendUnavailableError | AuthBusyError,
) -> Response:
    """Return 503 + Retry-After when auth or fail-closed rate limiting is unavailable."""
    if _wants_html(request):
        return render_error_html(request, 503, get_settings(), retry_after=exc.retry_after)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError) -> Response:
    """Render structured error responses or friendly HTML pages for 404/410."""
    if exc.status_code in (404, 410) and _wants_html(request):
        return render_error_html(request, exc.status_code, get_settings())
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
    """Render HTML 404 page for browser requests hitting unknown routes."""
    if exc.status_code == 404 and _wants_html(request):
        return render_error_html(request, 404, get_settings())
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": "HTTP_ERROR", "message": str(exc.detail)}},
    )


@app.exception_handler(DatabaseUnavailableError)
@app.exception_handler(OperationalError)
@app.exception_handler(InterfaceError)
@app.exception_handler(DBAPIError)
@app.exception_handler(SQLAlchemyTimeoutError)
async def db_unavailable_error_handler(request: Request, exc: Exception) -> Response:
    """Return 503 + Retry-After when PostgreSQL is unreachable or restarting."""
    logger.warning("Database unavailable: %s", type(exc).__name__)
    retry_after = 2
    if _wants_html(request):
        return render_error_html(request, 503, get_settings(), retry_after=retry_after)
    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "code": "SERVICE_UNAVAILABLE",
                "message": "Database temporarily unavailable. Please try again.",
            }
        },
        headers={"Retry-After": str(retry_after)},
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


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    """Serve the site favicon directly so it never hits the /{code} redirect route."""
    return FileResponse(STATIC_DIR / "favicon.ico", media_type="image/x-icon")


@app.get("/health/details", include_in_schema=False)
async def health_details(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    """Internal-only health endpoint exposing Redis stream lag when HEALTH_DETAILS_TOKEN matches."""
    provided = request.headers.get("x-health-token", "")
    if not settings.HEALTH_DETAILS_TOKEN or not secrets.compare_digest(
        provided, settings.HEALTH_DETAILS_TOKEN
    ):
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "HTTP_ERROR", "message": "Not Found"}},
        )

    db_status = "ok"
    redis_status = "ok"
    stream_info: dict[str, int | float | bool] | None = None

    try:
        async with request.app.state.db_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except (SQLAlchemyError, DatabaseUnavailableError, OSError, TimeoutError) as exc:
        logger.warning("Health details Postgres error: %s", type(exc).__name__)
        db_status = "error"

    try:
        await request.app.state.redis.ping()
        stream_info = await fetch_stream_health(
            request.app.state.redis,
            lag_warn_threshold=settings.STREAM_LAG_WARN_THRESHOLD,
            pending_warn_threshold=settings.STREAM_PENDING_WARN_THRESHOLD,
        )
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("Health details Redis error: %s", type(exc).__name__)
        redis_status = "error"

    overall = "ok" if db_status == "ok" and redis_status == "ok" else "error"
    status_code = 200 if overall == "ok" else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": overall,
            "db": db_status,
            "redis": redis_status,
            "stream": stream_info,
        },
    )


@app.get("/health")
async def health_check(request: Request) -> JSONResponse:
    """Verify connectivity to PostgreSQL and Redis."""
    db_status = "ok"
    redis_status = "ok"

    try:
        async with request.app.state.db_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except (SQLAlchemyError, DatabaseUnavailableError, OSError, TimeoutError) as exc:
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
app.include_router(web_router)

# Register catch-all /{code} router LAST so it never shadows system, API, or web routes.
app.include_router(redirect_router)
