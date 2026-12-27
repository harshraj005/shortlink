from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_json_content_type
from app.core.config import Settings, get_settings
from app.core.rate_limit import limit_login
from app.core.security import SESSION_COOKIE_NAME, create_access_token, is_secure_cookie
from app.db.models import User
from app.db.session import get_db
from app.schemas.auth import LoginRequest, RegisterRequest, UserResponse
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_json_content_type)],
)
async def register(
    payload: RegisterRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    """Create a new user account."""
    return await auth_service.register_user(
        session=db,
        email=payload.email,
        password=payload.password,
    )


@router.post(
    "/login",
    response_model=UserResponse,
    dependencies=[Depends(require_json_content_type), Depends(limit_login)],
)
async def login(
    payload: LoginRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> User:
    """Authenticate a user and set an httpOnly JWT session cookie."""
    user = await auth_service.authenticate_user(
        session=db,
        email=payload.email,
        password=payload.password,
    )
    token = create_access_token(user.id, settings)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_secure_cookie(settings),
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )
    return user


@router.post("/logout")
async def logout(
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, str]:
    """Clear the session cookie."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        samesite="lax",
        secure=is_secure_cookie(settings),
        path="/",
    )
    return {"status": "ok"}


@router.get("/me", response_model=UserResponse)
async def me(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Return the currently authenticated user's profile."""
    return current_user
