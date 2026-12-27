from datetime import date, datetime

from pydantic import BaseModel


class DailyClickPoint(BaseModel):
    """Daily click count bucket in UTC."""

    date: date
    clicks: int


class RecentClickItem(BaseModel):
    """Sanitized recent click event (never includes raw IP addresses)."""

    clicked_at: datetime
    referrer: str | None
    user_agent: str | None


class UrlAnalyticsResponse(BaseModel):
    """Analytics summary, daily series, and recent clicks for a single owned link."""

    code: str
    days: int
    total_clicks: int
    period_clicks: int
    last_accessed_at: datetime | None
    daily_series: list[DailyClickPoint]
    recent_clicks: list[RecentClickItem]
