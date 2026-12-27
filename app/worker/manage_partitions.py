"""Create future monthly click_events partitions, roll up old days, and drop expired ones."""

import argparse
import asyncio
import json
import logging
import re
import signal
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import create_engine_from_url, create_session_factory

logger = logging.getLogger(__name__)

_PARTITION_NAME_RE = re.compile(r"^click_events_(\d{4})_(\d{2})$")
ROLLUP_MIN_AGE_DAYS = 2


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Return (year, month) shifted by delta calendar months."""
    total = (year * 12 + (month - 1)) + delta
    return total // 12, (total % 12) + 1


def partition_name(year: int, month: int) -> str:
    """Return canonical monthly partition table name for click_events."""
    return f"click_events_{year:04d}_{month:02d}"


def month_bounds_utc(year: int, month: int) -> tuple[datetime, datetime]:
    """Return [start, end) UTC timestamps for a calendar month."""
    next_year, next_month = shift_month(year, month, 1)
    start = datetime(year, month, 1, tzinfo=UTC)
    end = datetime(next_year, next_month, 1, tzinfo=UTC)
    return start, end


async def _list_monthly_partitions(session: AsyncSession) -> list[tuple[str, int, int]]:
    rows = (
        await session.execute(
            text(
                """
                SELECT child.relname
                FROM pg_inherits
                JOIN pg_class parent ON pg_inherits.inhparent = parent.oid
                JOIN pg_class child ON pg_inherits.inhrelid = child.oid
                WHERE parent.relname = 'click_events'
                ORDER BY child.relname
                """
            )
        )
    ).scalars()
    result: list[tuple[str, int, int]] = []
    for name in rows:
        match = _PARTITION_NAME_RE.match(name)
        if match:
            result.append((name, int(match.group(1)), int(match.group(2))))
    return result


async def _create_partition_moving_default_rows(
    session: AsyncSession,
    year: int,
    month: int,
    dry_run: bool = False,
) -> int:
    """Create click_events_YYYY_MM, moving any overlapping rows from default in one tx."""
    name = partition_name(year, month)
    start_ts, end_ts = month_bounds_utc(year, month)

    async with session.begin():
        exists = await session.scalar(
            text("SELECT 1 FROM pg_class WHERE relname = :name AND relkind = 'r'"),
            {"name": name},
        )
        if exists:
            return 0

        overlap_count = int(
            await session.scalar(
                text(
                    "SELECT COUNT(*) FROM click_events_default "
                    "WHERE clicked_at >= :start_ts AND clicked_at < :end_ts"
                ),
                {"start_ts": start_ts, "end_ts": end_ts},
            )
            or 0
        )
        if dry_run:
            return overlap_count

        if overlap_count > 0:
            # Move overlapping rows out of DEFAULT into a temp table before creating the
            # overlapping partition, then reinsert them atomically inside the same transaction.
            await session.execute(
                text("CREATE TEMP TABLE _moved_clicks (LIKE click_events) ON COMMIT DROP")
            )
            await session.execute(
                text(
                    """
                    WITH moved AS (
                        DELETE FROM click_events_default
                        WHERE clicked_at >= :start_ts AND clicked_at < :end_ts
                        RETURNING id, url_id, clicked_at, referrer, user_agent, ip_hash
                    )
                    INSERT INTO _moved_clicks (id, url_id, clicked_at, referrer, user_agent, ip_hash)
                    SELECT id, url_id, clicked_at, referrer, user_agent, ip_hash
                    FROM moved
                    """
                ),
                {"start_ts": start_ts, "end_ts": end_ts},
            )

        await session.execute(
            text(
                f"CREATE TABLE {name} PARTITION OF click_events "
                f"FOR VALUES FROM ('{start_ts.isoformat()}') TO ('{end_ts.isoformat()}')"
            )
        )

        if overlap_count > 0:
            await session.execute(
                text(
                    """
                    INSERT INTO click_events (id, url_id, clicked_at, referrer, user_agent, ip_hash)
                    SELECT id, url_id, clicked_at, referrer, user_agent, ip_hash
                    FROM _moved_clicks
                    """
                )
            )
            logger.warning(
                "Moved %d rows from click_events_default into new partition %s",
                overlap_count,
                name,
            )

    return overlap_count


async def ensure_future_partitions(
    session: AsyncSession,
    now_utc: datetime | None = None,
    months_ahead: int = 3,
    dry_run: bool = False,
) -> dict[str, object]:
    """Warn if click_events_default has rows, move overlapping rows, and create future months."""
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)

    default_rows = int(await session.scalar(text("SELECT COUNT(*) FROM click_events_default")) or 0)
    default_months: list[tuple[int, int]] = []
    if default_rows > 0:
        logger.warning(
            "click_events_default contains %d rows from unpartitioned months",
            default_rows,
        )
        month_dates = (
            await session.execute(
                text(
                    "SELECT DISTINCT date_trunc('month', clicked_at AT TIME ZONE 'UTC')::date "
                    "FROM click_events_default ORDER BY 1"
                )
            )
        ).scalars()
        default_months = [(md.year, md.month) for md in month_dates]
    await session.rollback()

    target_months: set[tuple[int, int]] = set(default_months)
    for delta in range(months_ahead + 1):
        target_months.add(shift_month(now.year, now.month, delta))

    existing = {name for name, _y, _m in await _list_monthly_partitions(session)}
    await session.rollback()

    created: list[str] = []
    moved_rows = 0
    for year, month in sorted(target_months):
        name = partition_name(year, month)
        if name in existing:
            continue
        moved_rows += await _create_partition_moving_default_rows(
            session=session,
            year=year,
            month=month,
            dry_run=dry_run,
        )
        created.append(name)

    return {
        "default_rows_before": default_rows,
        "created_partitions": created,
        "moved_from_default": moved_rows,
    }


async def rollup_completed_days(
    session: AsyncSession,
    now_utc: datetime | None = None,
    min_age_days: int = ROLLUP_MIN_AGE_DAYS,
    dry_run: bool = False,
) -> int:
    """Idempotently upsert click_daily_rollups for all UTC days strictly older than min_age_days."""
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    cutoff_day = now.date() - timedelta(days=min_age_days)
    cutoff_ts = datetime.combine(cutoff_day, time.min, tzinfo=UTC)

    async with session.begin():
        raw_count = int(
            await session.scalar(
                text("SELECT COUNT(*) FROM click_events WHERE clicked_at < :cutoff_ts"),
                {"cutoff_ts": cutoff_ts},
            )
            or 0
        )
        if dry_run:
            return raw_count

        await session.execute(
            text(
                """
                INSERT INTO click_daily_rollups (url_id, day, click_count)
                SELECT
                    url_id,
                    (clicked_at AT TIME ZONE 'UTC')::date AS day,
                    COUNT(*)::bigint AS click_count
                FROM click_events
                WHERE clicked_at < :cutoff_ts
                GROUP BY url_id, day
                ON CONFLICT (url_id, day) DO UPDATE
                SET click_count = EXCLUDED.click_count
                """
            ),
            {"cutoff_ts": cutoff_ts},
        )
    return raw_count


async def drop_expired_partitions(
    session: AsyncSession,
    retention_days: int,
    now_utc: datetime | None = None,
    min_age_days: int = ROLLUP_MIN_AGE_DAYS,
    dry_run: bool = False,
) -> list[str]:
    """Roll up and verify expired monthly partitions before dropping them."""
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    retention_cutoff = now - timedelta(days=retention_days)
    rollup_cutoff = datetime.combine(
        now.date() - timedelta(days=min_age_days), time.min, tzinfo=UTC
    )

    partitions = await _list_monthly_partitions(session)
    await session.rollback()

    dropped: list[str] = []
    for name, year, month in partitions:
        start_ts, end_ts = month_bounds_utc(year, month)
        if end_ts > retention_cutoff or end_ts > rollup_cutoff:
            continue

        async with session.begin():
            raw_count = int(await session.scalar(text(f"SELECT COUNT(*) FROM {name}")) or 0)
            if not dry_run:
                await session.execute(
                    text(
                        f"""
                        INSERT INTO click_daily_rollups (url_id, day, click_count)
                        SELECT
                            url_id,
                            (clicked_at AT TIME ZONE 'UTC')::date AS day,
                            COUNT(*)::bigint AS click_count
                        FROM {name}
                        GROUP BY url_id, day
                        ON CONFLICT (url_id, day) DO UPDATE
                        SET click_count = EXCLUDED.click_count
                        """
                    )
                )
                rollup_sum = int(
                    await session.scalar(
                        text(
                            "SELECT COALESCE(SUM(click_count), 0) "
                            "FROM click_daily_rollups "
                            "WHERE day >= :start_day AND day < :end_day"
                        ),
                        {"start_day": start_ts.date(), "end_day": end_ts.date()},
                    )
                    or 0
                )
                if rollup_sum != raw_count:
                    raise RuntimeError(
                        f"Refusing to drop {name}: rollup sum {rollup_sum} != raw count {raw_count}"
                    )
                await session.execute(text(f"DROP TABLE {name}"))

        dropped.append(name)

    return dropped


async def run_maintenance(
    months_ahead: int,
    retention_days: int,
    dry_run: bool,
    database_url: str | None = None,
) -> dict[str, object]:
    """Run partition creation (with default drain), daily rollup, and verified expiry drops."""
    settings = get_settings()
    engine = create_engine_from_url(
        database_url or settings.DATABASE_URL, pool_size=1, max_overflow=1
    )
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            ensured = await ensure_future_partitions(
                session=session,
                months_ahead=months_ahead,
                dry_run=dry_run,
            )
            rolled_up_raw = await rollup_completed_days(
                session=session,
                min_age_days=ROLLUP_MIN_AGE_DAYS,
                dry_run=dry_run,
            )
            dropped = await drop_expired_partitions(
                session=session,
                retention_days=retention_days,
                min_age_days=ROLLUP_MIN_AGE_DAYS,
                dry_run=dry_run,
            )
        result: dict[str, object] = {
            **ensured,
            "rolled_up_raw_events": rolled_up_raw,
            "dropped_partitions": dropped,
            "dry_run": dry_run,
        }
        logger.info("Partition maintenance run complete: %s", json.dumps(result))
        return result
    finally:
        await engine.dispose()


async def run_scheduled(
    months_ahead: int,
    retention_days: int,
    dry_run: bool,
    interval_seconds: float,
) -> None:
    """Run partition maintenance once immediately, then repeat every interval_seconds."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    while not stop_event.is_set():
        try:
            await run_maintenance(
                months_ahead=months_ahead,
                retention_days=retention_days,
                dry_run=dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Partition maintenance run failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue


def main() -> None:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)

    parser = argparse.ArgumentParser(description="Manage monthly click_events partitions.")
    parser.add_argument("--months-ahead", type=int, default=3)
    parser.add_argument("--retention-days", type=int, default=settings.CLICK_EVENT_RETENTION_DAYS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=0.0,
        help="If > 0, run once at startup and repeat every N seconds (e.g. 86400 for daily).",
    )
    args = parser.parse_args()

    if args.interval_seconds > 0:
        asyncio.run(
            run_scheduled(
                months_ahead=args.months_ahead,
                retention_days=args.retention_days,
                dry_run=args.dry_run,
                interval_seconds=args.interval_seconds,
            )
        )
        return

    result = asyncio.run(
        run_maintenance(
            months_ahead=args.months_ahead,
            retention_days=args.retention_days,
            dry_run=args.dry_run,
        )
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
