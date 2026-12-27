import math
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_cache, get_current_user, get_http_client, require_json_content_type
from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.rate_limit import limit_create_url
from app.db.models import Url, User
from app.db.session import get_db
from app.schemas.analytics import UrlAnalyticsResponse
from app.schemas.url import (
    UrlCreateRequest,
    UrlCreateResponse,
    UrlDetailResponse,
    UrlListResponse,
    UrlUpdateRequest,
)
from app.services import analytics as analytics_service
from app.services import url_service
from app.services.cache import UrlCache
from app.services.url_validator import validate_url_target

router = APIRouter(prefix="/urls", tags=["urls"])


def _build_short_url(settings: Settings, code: str) -> str:
    return f"{settings.BASE_URL.rstrip('/')}/{code}"


def _to_detail_response(url: Url, settings: Settings) -> UrlDetailResponse:
    return UrlDetailResponse(
        code=url.code,
        short_url=_build_short_url(settings, url.code),
        long_url=url.long_url,
        is_custom=url.is_custom,
        status=url.status,
        expires_at=url.expires_at,
        click_count=url.click_count,
        last_accessed_at=url.last_accessed_at,
        created_at=url.created_at,
        updated_at=url.updated_at,
    )


@router.post(
    "",
    response_model=UrlCreateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_json_content_type), Depends(limit_create_url)],
)
async def create_short_url(
    payload: UrlCreateRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    settings: Annotated[Settings, Depends(get_settings)],
    current_user: Annotated[User, Depends(get_current_user)],
    http_client: Annotated[httpx.AsyncClient | None, Depends(get_http_client)],
) -> UrlCreateResponse:
    """Create a new short URL owned by the authenticated user."""
    await validate_url_target(payload.long_url, settings, http_client=http_client)
    url = await url_service.create_url(
        session=db,
        long_url=payload.long_url,
        expires_at=payload.expires_at,
        user_id=current_user.id,
        cache=cache,
        custom_alias=payload.custom_alias,
    )
    return UrlCreateResponse(
        code=url.code,
        short_url=_build_short_url(settings, url.code),
        long_url=url.long_url,
        is_custom=url.is_custom,
        status=url.status,
        expires_at=url.expires_at,
        created_at=url.created_at,
    )


@router.get("", response_model=UrlListResponse)
async def list_short_urls(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    current_user: Annotated[User, Depends(get_current_user)],
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    q: str | None = Query(None, max_length=200),
    status_filter: Literal["active", "disabled"] | None = Query(None, alias="status"),
) -> UrlListResponse:
    """List links owned by the authenticated user with search, status filter, and pagination."""
    items, total = await url_service.list_urls(
        session=db,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
        q=q,
        status_filter=status_filter,
    )
    pages = math.ceil(total / page_size) if total > 0 else 0
    return UrlListResponse(
        items=[_to_detail_response(item, settings) for item in items],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )


@router.get("/{code}", response_model=UrlDetailResponse)
async def get_short_url(
    code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> UrlDetailResponse:
    """Return details for a link owned by the authenticated user."""
    url = await url_service.get_user_url(session=db, user_id=current_user.id, code=code)
    return _to_detail_response(url, settings)


@router.patch(
    "/{code}",
    response_model=UrlDetailResponse,
    dependencies=[Depends(require_json_content_type)],
)
async def update_short_url(
    code: str,
    payload: UrlUpdateRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    settings: Annotated[Settings, Depends(get_settings)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> UrlDetailResponse:
    """Update status or expiration on an owned link and invalidate its cache entry."""
    url = await url_service.update_user_url(
        session=db,
        user_id=current_user.id,
        code=code,
        status_update=payload.status,
        expires_at=payload.expires_at,
        update_expires_at="expires_at" in payload.model_fields_set,
        cache=cache,
    )
    return _to_detail_response(url, settings)


@router.delete("/{code}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_short_url(
    code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Response:
    """Soft-delete an owned link and invalidate its cache entry."""
    await url_service.soft_delete_user_url(
        session=db,
        user_id=current_user.id,
        code=code,
        cache=cache,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{code}/analytics", response_model=UrlAnalyticsResponse)
async def get_short_url_analytics(
    code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    days: int = Query(30),
) -> UrlAnalyticsResponse:
    """Return click analytics (totals, daily series, recent clicks) for an owned link."""
    if days not in (7, 30):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="days must be 7 or 30.",
        )
    return await analytics_service.get_url_analytics(
        session=db,
        user_id=current_user.id,
        code=code,
        days=days,
    )
