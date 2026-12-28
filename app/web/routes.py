import hashlib
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_cache, get_http_client, get_redis, get_redis_breaker
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    AliasTakenError,
    AppError,
    EmailTakenError,
    RateLimitBackendUnavailableError,
    RateLimitError,
    UnauthorizedError,
    UrlNotFoundError,
)
from app.core.rate_limit import (
    CREATE_LIMIT,
    CREATE_RATE_LIMIT_FAIL_OPEN,
    CREATE_WINDOW_SECONDS,
    LOGIN_LIMIT,
    LOGIN_RATE_LIMIT_FAIL_OPEN,
    LOGIN_WINDOW_SECONDS,
    check_rate_limit,
    get_client_ip,
)
from app.core.redis_breaker import RedisCircuitBreaker
from app.core.security import (
    SESSION_COOKIE_NAME,
    create_access_token,
    decode_access_token,
    is_secure_cookie,
)
from app.core.security_headers import (
    CSRF_COOKIE_NAME,
    UI_CSP_HEADER,
    ensure_csrf_token,
    generate_csrf_token,
    require_csrf,
)
from app.db.models import User
from app.db.session import get_db
from app.schemas.analytics import DailyClickPoint
from app.schemas.auth import LoginRequest, RegisterRequest
from app.schemas.url import UrlCreateRequest
from app.services import analytics as analytics_service
from app.services import auth_service, url_service
from app.services.cache import UrlCache
from app.services.url_validator import validate_url_target

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["web"])

PAGE_SIZE = 20


def _session_csrf_binding(access_token: str) -> str:
    return hashlib.sha256(access_token.encode("utf-8")).hexdigest()[:16]


def _set_csrf_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_secure_cookie(settings),
        path="/",
    )


def _set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_secure_cookie(settings),
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )


def _apply_ui_headers(response: Response) -> Response:
    response.headers["Content-Security-Policy"] = UI_CSP_HEADER
    response.headers["Cache-Control"] = "no-store"
    return response


def render_error_html(
    request: Request,
    status_code: int,
    settings: Settings,
    retry_after: int | None = None,
) -> HTMLResponse:
    """Render a public HTML error page (404, 410, 429, or 503) with UI CSP headers."""
    template_map = {
        404: "errors/404.html",
        410: "errors/410.html",
        429: "errors/429.html",
        503: "errors/503.html",
    }
    template_name = template_map.get(status_code, "errors/404.html")
    csrf_token, needs_cookie = ensure_csrf_token(request, settings.SECRET_KEY)
    response = templates.TemplateResponse(
        request=request,
        name=template_name,
        context={"current_user": None, "csrf_token": csrf_token},
        status_code=status_code,
    )
    _apply_ui_headers(response)
    if retry_after is not None:
        response.headers["Retry-After"] = str(max(1, retry_after))
    if needs_cookie:
        _set_csrf_cookie(response, csrf_token, settings)
    return response


def _render_page(
    request: Request,
    template_name: str,
    context: dict[str, Any],
    settings: Settings,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    csrf_token, needs_cookie = ensure_csrf_token(request, settings.SECRET_KEY)
    merged_context = {
        "base_url": settings.BASE_URL.rstrip("/"),
        "csrf_token": csrf_token,
        "now": datetime.now(UTC),
        **context,
    }
    response = templates.TemplateResponse(
        request=request,
        name=template_name,
        context=merged_context,
        status_code=status_code,
        headers=headers,
    )
    _apply_ui_headers(response)
    if needs_cookie:
        _set_csrf_cookie(response, csrf_token, settings)
    return response


async def _get_optional_user(
    request: Request,
    db: AsyncSession,
    settings: Settings,
) -> User | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    user_id = decode_access_token(token, settings)
    if user_id is None:
        return None
    return await auth_service.get_active_user_by_id(db, user_id)


def _extract_field_errors(exc: ValidationError) -> dict[str, str]:
    errors: dict[str, str] = {}
    for err in exc.errors():
        loc = err.get("loc", ())
        field = str(loc[-1]) if loc else "form"
        msg = str(err.get("msg", "Invalid value."))
        errors[field] = msg.removeprefix("Value error, ")
    return errors


def _parse_optional_datetime(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    parsed = datetime.fromisoformat(raw.strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _build_chart_bars(daily_series: list[DailyClickPoint]) -> tuple[int, list[dict[str, Any]]]:
    chart_width = 600
    baseline_y = 130
    max_bar_height = 110
    count = max(1, len(daily_series))
    max_clicks = max((point.clicks for point in daily_series), default=0)
    slot_width = chart_width / count
    gap = 6 if count <= 7 else 3
    bar_width = max(4.0, slot_width - gap)

    bars: list[dict[str, Any]] = []
    for idx, point in enumerate(daily_series):
        height = (point.clicks / max_clicks) * max_bar_height if max_clicks > 0 else 0
        if point.clicks > 0 and height < 4:
            height = 4
        bars.append(
            {
                "x": round(idx * slot_width + gap / 2, 1),
                "y": round(baseline_y - height, 1),
                "width": round(bar_width, 1),
                "height": round(height, 1),
                "date": point.date.isoformat(),
                "clicks": point.clicks,
            }
        )
    return chart_width, bars


@router.get("/", response_class=HTMLResponse)
async def landing_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Render public landing page."""
    user = await _get_optional_user(request, db, settings)
    return _render_page(request, "landing.html", {"current_user": user}, settings)


@router.get("/register", response_class=HTMLResponse)
async def register_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Render registration form."""
    if await _get_optional_user(request, db, settings):
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return _render_page(
        request,
        "auth/register.html",
        {"current_user": None, "email": "", "field_errors": {}, "form_error": None},
        settings,
    )


@router.post("/register", dependencies=[Depends(require_csrf)])
async def register_submit(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    email: str = Form(""),
    password: str = Form(""),
) -> Response:
    """Process registration form, set session and bound CSRF cookies, redirect to dashboard."""
    try:
        payload = RegisterRequest(email=email, password=password)
    except ValidationError as exc:
        return _render_page(
            request,
            "auth/register.html",
            {
                "current_user": None,
                "email": email,
                "field_errors": _extract_field_errors(exc),
                "form_error": "Please fix the errors below.",
            },
            settings,
            status_code=422,
        )

    try:
        user = await auth_service.register_user(db, str(payload.email), payload.password)
    except EmailTakenError as exc:
        return _render_page(
            request,
            "auth/register.html",
            {
                "current_user": None,
                "email": email,
                "field_errors": {"email": exc.message},
                "form_error": exc.message,
            },
            settings,
            status_code=409,
        )

    token = create_access_token(user.id, settings)
    bound_csrf = generate_csrf_token(settings.SECRET_KEY, _session_csrf_binding(token))
    response = RedirectResponse(url="/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    _set_session_cookie(response, token, settings)
    _set_csrf_cookie(response, bound_csrf, settings)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Render login form."""
    if await _get_optional_user(request, db, settings):
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return _render_page(
        request,
        "auth/login.html",
        {"current_user": None, "email": "", "field_errors": {}, "form_error": None},
        settings,
    )


@router.post("/login", dependencies=[Depends(require_csrf)])
async def login_submit(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis_client: Annotated[Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
    breaker: Annotated[RedisCircuitBreaker | None, Depends(get_redis_breaker)],
    email: str = Form(""),
    password: str = Form(""),
) -> Response:
    """Process login form using rate limiting and shared auth_service."""
    client_ip = get_client_ip(request, settings) or "unknown"
    if email.strip():
        identity = hashlib.sha256(f"{client_ip}|{email.strip().lower()}".encode()).hexdigest()[:32]
        try:
            await check_rate_limit(
                redis_client=redis_client,
                scope="login",
                identifier=identity,
                limit=LOGIN_LIMIT,
                window_seconds=LOGIN_WINDOW_SECONDS,
                fail_open=LOGIN_RATE_LIMIT_FAIL_OPEN,
                breaker=breaker,
            )
        except RateLimitBackendUnavailableError as exc:
            return render_error_html(request, 503, settings, retry_after=exc.retry_after)
        except RateLimitError as exc:
            return _render_page(
                request,
                "auth/login.html",
                {
                    "current_user": None,
                    "email": email,
                    "field_errors": {},
                    "form_error": "Too many login attempts. Please try again in a minute.",
                },
                settings,
                status_code=429,
                headers={"Retry-After": str(exc.retry_after)},
            )

    try:
        payload = LoginRequest(email=email, password=password)
    except ValidationError as exc:
        return _render_page(
            request,
            "auth/login.html",
            {
                "current_user": None,
                "email": email,
                "field_errors": _extract_field_errors(exc),
                "form_error": "Please enter a valid email and password.",
            },
            settings,
            status_code=422,
        )

    try:
        user = await auth_service.authenticate_user(db, str(payload.email), payload.password)
    except UnauthorizedError as exc:
        return _render_page(
            request,
            "auth/login.html",
            {
                "current_user": None,
                "email": email,
                "field_errors": {},
                "form_error": exc.message,
            },
            settings,
            status_code=401,
        )

    token = create_access_token(user.id, settings)
    bound_csrf = generate_csrf_token(settings.SECRET_KEY, _session_csrf_binding(token))
    response = RedirectResponse(url="/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    _set_session_cookie(response, token, settings)
    _set_csrf_cookie(response, bound_csrf, settings)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/logout", dependencies=[Depends(require_csrf)])
async def logout_submit(
    settings: Annotated[Settings, Depends(get_settings)],
) -> RedirectResponse:
    """Clear session cookie and redirect home."""
    fresh_csrf = generate_csrf_token(settings.SECRET_KEY, "anon")
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        samesite="lax",
        secure=is_secure_cookie(settings),
        path="/",
    )
    _set_csrf_cookie(response, fresh_csrf, settings)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    page: int = Query(1, ge=1),
    q: str = Query("", max_length=200),
    status_filter: str = Query("", alias="status"),
    url: str = Query("", max_length=2048),
) -> Response:
    """Render authenticated user's dashboard."""
    user = await _get_optional_user(request, db, settings)
    if user is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    valid_status = status_filter if status_filter in {"active", "disabled"} else None
    links, total = await url_service.list_urls(
        session=db,
        user_id=user.id,
        page=page,
        page_size=PAGE_SIZE,
        q=q or None,
        status_filter=valid_status,
    )
    pages = math.ceil(total / PAGE_SIZE) if total > 0 else 0
    return _render_page(
        request,
        "dashboard/index.html",
        {
            "current_user": user,
            "links": links,
            "total": total,
            "page": page,
            "pages": pages,
            "q": q,
            "status_filter": valid_status or "",
            "prefill_url": url,
        },
        settings,
    )


@router.get("/dashboard/links", response_class=HTMLResponse)
async def dashboard_links_partial(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    page: int = Query(1, ge=1),
    q: str = Query("", max_length=200),
    status_filter: str = Query("", alias="status"),
) -> Response:
    """Return HTMX partial containing the filtered, paginated links table."""
    user = await _get_optional_user(request, db, settings)
    if user is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    valid_status = status_filter if status_filter in {"active", "disabled"} else None
    links, total = await url_service.list_urls(
        session=db,
        user_id=user.id,
        page=page,
        page_size=PAGE_SIZE,
        q=q or None,
        status_filter=valid_status,
    )
    pages = math.ceil(total / PAGE_SIZE) if total > 0 else 0
    return _render_page(
        request,
        "dashboard/_links_table.html",
        {
            "current_user": user,
            "links": links,
            "total": total,
            "page": page,
            "pages": pages,
            "q": q,
            "status_filter": valid_status or "",
        },
        settings,
    )


@router.post("/dashboard/links", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
async def dashboard_create_link(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis_client: Annotated[Redis, Depends(get_redis)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    settings: Annotated[Settings, Depends(get_settings)],
    http_client: Annotated[httpx.AsyncClient | None, Depends(get_http_client)],
    breaker: Annotated[RedisCircuitBreaker | None, Depends(get_redis_breaker)],
    long_url: str = Form(""),
    custom_alias: str = Form(""),
    expires_at: str = Form(""),
) -> Response:
    """Create a short link via HTMX/form reusing validation, rate limit, and url_service."""
    user = await _get_optional_user(request, db, settings)
    if user is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    try:
        await check_rate_limit(
            redis_client=redis_client,
            scope="create",
            identifier=str(user.id),
            limit=CREATE_LIMIT,
            window_seconds=CREATE_WINDOW_SECONDS,
            fail_open=CREATE_RATE_LIMIT_FAIL_OPEN,
            breaker=breaker,
        )
    except RateLimitError as exc:
        return _render_page(
            request,
            "dashboard/_create_feedback.html",
            {"created_url": None, "create_error": exc.message, "oob_link": None},
            settings,
            status_code=429,
            headers={"Retry-After": str(exc.retry_after)},
        )

    try:
        parsed_expiry = _parse_optional_datetime(expires_at)
    except ValueError:
        return _render_page(
            request,
            "dashboard/_create_feedback.html",
            {
                "created_url": None,
                "create_error": "Invalid expiration date/time.",
                "oob_link": None,
            },
            settings,
            status_code=422,
        )

    try:
        payload = UrlCreateRequest(
            long_url=long_url.strip(),
            custom_alias=custom_alias.strip() or None,
            expires_at=parsed_expiry,
        )
    except ValidationError as exc:
        first = _extract_field_errors(exc)
        message = next(iter(first.values()), "Invalid URL payload.")
        return _render_page(
            request,
            "dashboard/_create_feedback.html",
            {"created_url": None, "create_error": message, "oob_link": None},
            settings,
            status_code=422,
        )

    try:
        await validate_url_target(payload.long_url, settings, http_client=http_client)
        created = await url_service.create_url(
            session=db,
            long_url=payload.long_url,
            expires_at=payload.expires_at,
            user_id=user.id,
            cache=cache,
            custom_alias=payload.custom_alias,
        )
    except (AliasTakenError, AppError) as exc:
        return _render_page(
            request,
            "dashboard/_create_feedback.html",
            {"created_url": None, "create_error": exc.message, "oob_link": None},
            settings,
            status_code=exc.status_code,
        )

    return _render_page(
        request,
        "dashboard/_create_feedback.html",
        {"created_url": created, "create_error": None, "oob_link": created},
        settings,
        status_code=201,
    )


@router.get("/dashboard/links/{code}", response_class=HTMLResponse)
async def analytics_page(
    code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    days: int = Query(30),
) -> Response:
    """Render per-link analytics page with inline SVG daily bar chart."""
    user = await _get_optional_user(request, db, settings)
    if user is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    selected_days = days if days in (7, 30) else 30
    try:
        link = await url_service.get_user_url(db, user.id, code)
        analytics = await analytics_service.get_url_analytics(db, user.id, code, selected_days)
    except UrlNotFoundError:
        return render_error_html(request, 404, settings)

    chart_width, chart_bars = _build_chart_bars(analytics.daily_series)
    return _render_page(
        request,
        "dashboard/analytics.html",
        {
            "current_user": user,
            "link": link,
            "analytics": analytics,
            "chart_width": chart_width,
            "chart_bars": chart_bars,
            "action_message": None,
            "action_error": None,
        },
        settings,
    )


@router.post("/dashboard/links/{code}/toggle", dependencies=[Depends(require_csrf)])
async def dashboard_toggle_link(
    code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    settings: Annotated[Settings, Depends(get_settings)],
    from_page: str = Form(""),
) -> Response:
    """Toggle an owned link between active and disabled."""
    user = await _get_optional_user(request, db, settings)
    if user is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    try:
        existing = await url_service.get_user_url(db, user.id, code)
        next_status = "active" if existing.status == "disabled" else "disabled"
        updated = await url_service.update_user_url(
            session=db,
            user_id=user.id,
            code=code,
            status_update=next_status,
            cache=cache,
        )
    except UrlNotFoundError:
        return render_error_html(request, 404, settings)

    if from_page == "analytics":
        return RedirectResponse(
            url=f"/dashboard/links/{code}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return _render_page(
        request,
        "dashboard/_link_row.html",
        {"current_user": user, "link": updated},
        settings,
    )


@router.post("/dashboard/links/{code}/expiry", dependencies=[Depends(require_csrf)])
async def dashboard_update_expiry(
    code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    settings: Annotated[Settings, Depends(get_settings)],
    expires_at: str = Form(""),
) -> Response:
    """Update or clear expiration date on an owned link from the analytics page."""
    user = await _get_optional_user(request, db, settings)
    if user is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    try:
        parsed_expiry = _parse_optional_datetime(expires_at)
    except ValueError:
        try:
            link = await url_service.get_user_url(db, user.id, code)
            analytics = await analytics_service.get_url_analytics(db, user.id, code, 30)
        except UrlNotFoundError:
            return render_error_html(request, 404, settings)
        chart_width, chart_bars = _build_chart_bars(analytics.daily_series)
        return _render_page(
            request,
            "dashboard/analytics.html",
            {
                "current_user": user,
                "link": link,
                "analytics": analytics,
                "chart_width": chart_width,
                "chart_bars": chart_bars,
                "action_message": None,
                "action_error": "Invalid expiration date/time.",
            },
            settings,
            status_code=422,
        )

    try:
        await url_service.update_user_url(
            session=db,
            user_id=user.id,
            code=code,
            expires_at=parsed_expiry,
            update_expires_at=True,
            cache=cache,
        )
    except UrlNotFoundError:
        return render_error_html(request, 404, settings)

    return RedirectResponse(
        url=f"/dashboard/links/{code}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.delete("/dashboard/links/{code}", dependencies=[Depends(require_csrf)])
async def dashboard_delete_link(
    code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Soft-delete an owned link via HTMX."""
    user = await _get_optional_user(request, db, settings)
    if user is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    try:
        await url_service.soft_delete_user_url(
            session=db,
            user_id=user.id,
            code=code,
            cache=cache,
        )
    except UrlNotFoundError:
        return render_error_html(request, 404, settings)

    response = HTMLResponse(content="", status_code=200)
    _apply_ui_headers(response)
    if request.headers.get("X-From-Analytics") == "1":
        response.headers["HX-Redirect"] = "/dashboard"
    return response
