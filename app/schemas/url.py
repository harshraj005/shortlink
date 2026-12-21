from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, field_validator

from app.services.url_validator import validate_long_url


class UrlCreateRequest(BaseModel):
    """Request payload for creating a shortened URL."""

    long_url: str
    expires_at: datetime | None = None

    @field_validator("long_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """Validate the destination long URL."""
        return validate_long_url(value)

    @field_validator("expires_at")
    @classmethod
    def normalize_expires_at(cls, value: datetime | None) -> datetime | None:
        """Ensure expires_at is timezone-aware in UTC."""
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class UrlCreateResponse(BaseModel):
    """Response payload returned after creating a shortened URL."""

    model_config = ConfigDict(from_attributes=True)

    code: str
    short_url: str
    long_url: str
    status: str
    expires_at: datetime | None
    created_at: datetime
