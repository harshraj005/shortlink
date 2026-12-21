from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_cache
from app.db.session import get_db
from app.services import url_service
from app.services.cache import UrlCache

router = APIRouter(tags=["redirect"])


@router.get("/{code}")
async def redirect_short_url(
    code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
) -> RedirectResponse:
    """Redirect visitor to the original long URL using HTTP 302."""
    url = await url_service.get_active_url(session=db, code=code, cache=cache)
    return RedirectResponse(url=url.long_url, status_code=status.HTTP_302_FOUND)
