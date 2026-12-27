from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_analytics_publisher, get_cache
from app.db.session import get_db
from app.services import url_service
from app.services.analytics import AnalyticsPublisher
from app.services.cache import UrlCache

router = APIRouter(tags=["redirect"])


@router.get("/{code}")
async def redirect_short_url(
    code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    analytics: Annotated[AnalyticsPublisher, Depends(get_analytics_publisher)],
) -> RedirectResponse:
    """Redirect visitor to the original long URL using HTTP 302."""
    url = await url_service.get_active_url(session=db, code=code, cache=cache)
    # TODO(M7): Add TRUSTED_PROXY_IPS setting (explicit IPs/CIDRs only) before reading X-Forwarded-For.
    client_ip = request.client.host if request.client else None
    await analytics.publish_click(
        url_id=url.id,
        referrer=request.headers.get("referer"),
        user_agent=request.headers.get("user-agent"),
        client_ip=client_ip,
    )
    return RedirectResponse(url=url.long_url, status_code=status.HTTP_302_FOUND)
