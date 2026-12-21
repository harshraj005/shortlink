from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_cache, get_current_user
from app.core.config import Settings, get_settings
from app.db.models import User
from app.db.session import get_db
from app.schemas.url import UrlCreateRequest, UrlCreateResponse
from app.services import url_service
from app.services.cache import UrlCache

router = APIRouter(prefix="/urls", tags=["urls"])


@router.post("", response_model=UrlCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_short_url(
    payload: UrlCreateRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[UrlCache, Depends(get_cache)],
    settings: Annotated[Settings, Depends(get_settings)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> UrlCreateResponse:
    """Create a new short URL owned by the authenticated user."""
    url = await url_service.create_url(
        session=db,
        long_url=payload.long_url,
        expires_at=payload.expires_at,
        user_id=current_user.id,
        cache=cache,
    )
    return UrlCreateResponse(
        code=url.code,
        short_url=f"{settings.BASE_URL.rstrip('/')}/{url.code}",
        long_url=url.long_url,
        status=url.status,
        expires_at=url.expires_at,
        created_at=url.created_at,
    )
