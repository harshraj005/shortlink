import asyncio
import hashlib
import hmac
import logging
from datetime import UTC, datetime, time, timedelta
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_breaker import RedisCircuitBreaker
from app.db.models import ClickEvent
from app.schemas.analytics import DailyClickPoint, RecentClickItem, UrlAnalyticsResponse
from app.services import url_service

logger = logging.getLogger(__name__)

CLICKS_STREAM_KEY = "clicks"
CLICKS_STREAM_MAXLEN = 1_000_000
RECENT_CLICKS_LIMIT = 20


def hash_ip(ip_address: str | None, salt: str) -> str | None:
    """Return a salted HMAC-SHA256 digest of a client IP, or None if unavailable."""
    if not ip_address:
        return None
    return hmac.new(
        salt.encode("utf-8"),
        ip_address.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


class AnalyticsPublisher:
    """Pushes redirect click events to the Redis Stream without failing redirects."""

    def __init__(
        self,
        redis_client: Redis,
        ip_hash_salt: str,
        breaker: RedisCircuitBreaker | None = None,
    ) -> None:
        self._redis = redis_client
        self._ip_hash_salt = ip_hash_salt
        self._breaker = breaker

    async def publish_click(
        self,
        url_id: int,
        referrer: str | None,
        user_agent: str | None,
        client_ip: str | None,
    ) -> None:
        """Append a click event to the Redis Stream; swallow and log Redis errors."""
        if self._breaker is not None and not self._breaker.allow_request():
            return
        fields = {
            "url_id": str(url_id),
            "clicked_at": datetime.now(UTC).isoformat(),
            "referrer": (referrer or "")[:2048],
            "user_agent": (user_agent or "")[:1024],
            "ip_hash": hash_ip(client_ip, self._ip_hash_salt) or "",
        }
        try:
            await self._redis.xadd(
                CLICKS_STREAM_KEY,
                fields,
                maxlen=CLICKS_STREAM_MAXLEN,
                approximate=True,
            )
        except asyncio.CancelledError:
            if self._breaker is not None:
                self._breaker.release_cancelled_probe()
            raise
        except (RedisError, OSError, TimeoutError) as exc:
            if self._breaker is not None:
                self._breaker.record_failure(exc)
                logger.debug("Redis stream error in publish_click: %s", type(exc).__name__)
            else:
                logger.warning("Redis stream error in publish_click: %s", type(exc).__name__)
            return
        if self._breaker is not None:
            self._breaker.record_success()


async def get_url_analytics(
    session: AsyncSession,
    user_id: UUID,
    code: str,
    days: int,
) -> UrlAnalyticsResponse:
    """Return click totals, UTC daily series, and last 20 clicks for an owned URL."""
    url = await url_service.get_user_url(session=session, user_id=user_id, code=code)

    today_utc = datetime.now(UTC).date()
    start_date = today_utc - timedelta(days=days - 1)
    cutoff = datetime.combine(start_date, time.min, tzinfo=UTC)

    day_expr = func.date(func.timezone("UTC", ClickEvent.clicked_at))
    series_rows = (
        await session.execute(
            select(day_expr.label("day"), func.count().label("clicks"))
            .where(ClickEvent.url_id == url.id, ClickEvent.clicked_at >= cutoff)
            .group_by(day_expr)
            .order_by(day_expr.asc())
        )
    ).all()
    counts_by_day = {row.day: int(row.clicks) for row in series_rows}

    daily_series = [
        DailyClickPoint(
            date=start_date + timedelta(days=offset),
            clicks=counts_by_day.get(start_date + timedelta(days=offset), 0),
        )
        for offset in range(days)
    ]

    recent_rows = (
        await session.execute(
            select(ClickEvent)
            .where(ClickEvent.url_id == url.id)
            .order_by(ClickEvent.clicked_at.desc(), ClickEvent.id.desc())
            .limit(RECENT_CLICKS_LIMIT)
        )
    ).scalars()
    recent_clicks = [
        RecentClickItem(
            clicked_at=row.clicked_at,
            referrer=row.referrer,
            user_agent=row.user_agent,
        )
        for row in recent_rows
    ]

    return UrlAnalyticsResponse(
        code=url.code,
        days=days,
        total_clicks=url.click_count,
        period_clicks=sum(point.clicks for point in daily_series),
        last_accessed_at=url.last_accessed_at,
        daily_series=daily_series,
        recent_clicks=recent_clicks,
    )
