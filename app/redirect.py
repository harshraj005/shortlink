from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_analytics_publisher, get_cache
from app.core.config import Settings, get_settings
from app.core.rate_limit import get_client_ip, limit_redirect
from app.db.session import get_db
from app.services import url_service
from app.services.analytics import AnalyticsPublisher
from app.services.cache import UrlCache

router = APIRouter(tags=["redirect"])


@router.get("/{code}", dependencies=[Depends(limit_redirect)])
async def redirect_short_url(
    code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    analytics: Annotated[AnalyticsPublisher, Depends(get_analytics_publisher)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> RedirectResponse:
    """Redirect visitor to the original long URL using HTTP 302."""
    url = await url_service.get_active_url(session=db, code=code, cache=cache)
    client_ip = get_client_ip(request, settings) or None
    await analytics.publish_click(
        url_id=url.id,
        referrer=request.headers.get("referer"),
        user_agent=request.headers.get("user-agent"),
        client_ip=client_ip,
    )
    return RedirectResponse(url=url.long_url, status_code=status.HTTP_302_FOUND)
