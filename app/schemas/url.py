import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.services.code_generator import is_reserved_alias
from app.services.url_validator import validate_long_url

CUSTOM_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,32}$")


def _normalize_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class UrlCreateRequest(BaseModel):
    """Request payload for creating a shortened URL."""

    long_url: str
    custom_alias: str | None = None
    expires_at: datetime | None = None

    @field_validator("long_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """Validate the destination long URL."""
        return validate_long_url(value)

    @field_validator("custom_alias")
    @classmethod
    def validate_custom_alias(cls, value: str | None) -> str | None:
        """Validate custom alias format and check against reserved names."""
        if value is None:
            return None
        if not CUSTOM_ALIAS_PATTERN.fullmatch(value):
            raise ValueError(
                "Custom alias must be 3-32 characters of letters, numbers, '-' or '_'."
            )
        if is_reserved_alias(value):
            raise ValueError("Custom alias is reserved and cannot be used.")
        return value

    @field_validator("expires_at")
    @classmethod
    def normalize_expires_at(cls, value: datetime | None) -> datetime | None:
        """Ensure expires_at is timezone-aware in UTC."""
        return _normalize_utc(value)

    @model_validator(mode="after")
    def validate_status_not_explicit_null(self) -> "UrlUpdateRequest":
        """Reject explicit null for status when included in PATCH payload."""
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status cannot be null.")
        return self


class UrlCreateResponse(BaseModel):
    """Response payload returned after creating a shortened URL."""

    model_config = ConfigDict(from_attributes=True)

    code: str
    short_url: str
    long_url: str
    is_custom: bool
    status: str
    expires_at: datetime | None
    created_at: datetime


class UrlDetailResponse(BaseModel):
    """Detailed link representation returned by link management endpoints."""

    model_config = ConfigDict(from_attributes=True)

    code: str
    short_url: str
    long_url: str
    is_custom: bool
    status: str
    expires_at: datetime | None
    click_count: int
    last_accessed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class UrlListResponse(BaseModel):
    """Paginated list of links owned by the current user."""

    items: list[UrlDetailResponse]
    total: int
    page: int
    page_size: int
    pages: int


class UrlUpdateRequest(BaseModel):
    """Request payload for updating status or expiration on an existing link."""

    status: Literal["active", "disabled"] | None = None
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def normalize_expires_at(cls, value: datetime | None) -> datetime | None:
        """Ensure expires_at is timezone-aware in UTC."""
        return _normalize_utc(value)

    @model_validator(mode="after")
    def validate_status_not_explicit_null(self) -> "UrlUpdateRequest":
        """Reject explicit null for status when included in PATCH payload."""
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status cannot be null.")
        return self
