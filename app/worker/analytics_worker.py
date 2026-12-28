import asyncio
import logging
import signal
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import DatabaseUnavailableError, create_engine_from_url, create_session_factory
from app.services.analytics import CLICKS_STREAM_KEY, CLICKS_STREAM_MAXLEN

logger = logging.getLogger(__name__)

CLICKS_CONSUMER_GROUP = "analytics_workers"
DEFAULT_BATCH_SIZE = 2500
DEFAULT_BLOCK_MS = 2000
# 60s prevents stealing an active worker's 2,500-5,000 row batch during brief DB stalls.
DEFAULT_CLAIM_MIN_IDLE_MS = 60_000
DEFAULT_CLAIM_INTERVAL_SECONDS = 30.0
DEFAULT_LAG_WARN_THRESHOLD = 5000
DEFAULT_PENDING_WARN_THRESHOLD = 5000

_INSERT_CLICKS_SQL = text(
    """
    WITH inserted AS (
        INSERT INTO click_events (url_id, clicked_at, referrer, user_agent, ip_hash)
        SELECT t.url_id, t.clicked_at, t.referrer, t.user_agent, t.ip_hash
        FROM unnest(
            CAST(:url_ids AS bigint[]),
            CAST(:clicked_ats AS timestamptz[]),
            CAST(:referrers AS text[]),
            CAST(:user_agents AS text[]),
            CAST(:ip_hashes AS text[])
        ) AS t(url_id, clicked_at, referrer, user_agent, ip_hash)
        INNER JOIN urls u ON u.id = t.url_id
        RETURNING url_id, clicked_at
    )
    SELECT url_id, COUNT(*)::bigint AS cnt, MAX(clicked_at) AS max_ts
    FROM inserted
    GROUP BY url_id
    ORDER BY url_id
    """
)

# FOR NO KEY UPDATE avoids blocking FK KEY SHARE checks from concurrent workers' INSERTs,
# and ascending ORDER BY id guarantees deadlock-free lock acquisition across workers.
_LOCK_URLS_SQL = text(
    """
    SELECT id FROM urls
    WHERE id = ANY(CAST(:ids AS bigint[]))
    ORDER BY id
    FOR NO KEY UPDATE
    """
)

_UPDATE_URL_COUNTS_SQL = text(
    """
    UPDATE urls AS u
    SET click_count = u.click_count + v.cnt,
        last_accessed_at = GREATEST(COALESCE(u.last_accessed_at, v.max_ts), v.max_ts)
    FROM unnest(
        CAST(:ids AS bigint[]),
        CAST(:cnts AS bigint[]),
        CAST(:max_ts AS timestamptz[])
    ) AS v(id, cnt, max_ts)
    WHERE u.id = v.id
    """
)


@dataclass(slots=True, frozen=True)
class ParsedClickEvent:
    """Validated stream message ready for Postgres persistence."""

    entry_id: str
    url_id: int
    clicked_at: datetime
    referrer: str | None
    user_agent: str | None
    ip_hash: str | None


def _parse_stream_entry(entry_id: str, fields: dict[str, str]) -> ParsedClickEvent | None:
    try:
        url_id = int(fields["url_id"])
        clicked_at = datetime.fromisoformat(fields["clicked_at"])
        if clicked_at.tzinfo is None:
            clicked_at = clicked_at.replace(tzinfo=UTC)
        else:
            clicked_at = clicked_at.astimezone(UTC)
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("Dropping malformed click stream entry %s: %s", entry_id, type(exc).__name__)
        return None

    return ParsedClickEvent(
        entry_id=entry_id,
        url_id=url_id,
        clicked_at=clicked_at,
        referrer=fields.get("referrer") or None,
        user_agent=fields.get("user_agent") or None,
        ip_hash=fields.get("ip_hash") or None,
    )


def _is_nogroup_error(exc: BaseException) -> bool:
    return isinstance(exc, ResponseError) and "NOGROUP" in str(exc).upper()


async def _ensure_clicks_group(redis_client: Redis) -> None:
    """Create the consumer group at ID 0 with MKSTREAM; BUSYGROUP means another worker won the race."""
    try:
        await redis_client.xgroup_create(
            CLICKS_STREAM_KEY,
            CLICKS_CONSUMER_GROUP,
            id="0",
            mkstream=True,
        )
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc).upper():
            raise


async def fetch_stream_health(
    redis_client: Redis,
    lag_warn_threshold: int = DEFAULT_LAG_WARN_THRESHOLD,
    pending_warn_threshold: int = DEFAULT_PENDING_WARN_THRESHOLD,
    *,
    recreate_on_nogroup: bool = False,
) -> dict[str, int | float | bool]:
    """Read stream length, pending count, consumer count, and consumer-group lag from Redis."""
    xlen = int(await redis_client.xlen(CLICKS_STREAM_KEY))
    pending_count = 0
    group_lag = 0
    consumers = 0
    for attempt in range(2):
        try:
            pending_info = await redis_client.xpending(CLICKS_STREAM_KEY, CLICKS_CONSUMER_GROUP)
            pending_count = int(pending_info["pending"])
            groups = await redis_client.xinfo_groups(CLICKS_STREAM_KEY)
            for group in groups:
                if group.get("name") == CLICKS_CONSUMER_GROUP:
                    group_lag = int(group.get("lag") or 0)
                    consumers = int(group.get("consumers") or 0)
                    break
            break
        except ResponseError as exc:
            if recreate_on_nogroup and attempt == 0 and _is_nogroup_error(exc):
                logger.warning(
                    "Click stream group missing (NOGROUP in XPENDING); recreating at ID 0 with MKSTREAM"
                )
                await _ensure_clicks_group(redis_client)
                xlen = int(await redis_client.xlen(CLICKS_STREAM_KEY))
                continue
            break

    lag_ratio = round(group_lag / CLICKS_STREAM_MAXLEN, 4) if CLICKS_STREAM_MAXLEN else 0.0
    trim_risk = group_lag > int(CLICKS_STREAM_MAXLEN * 0.5)
    # Warn on lag/pending only (not xlen), because MAXLEN ~ 1M retains acked entries.
    warn = group_lag > lag_warn_threshold or pending_count > pending_warn_threshold or trim_risk
    return {
        "xlen": xlen,
        "maxlen": CLICKS_STREAM_MAXLEN,
        "pending": pending_count,
        "lag": group_lag,
        "lag_ratio": lag_ratio,
        "consumers": consumers,
        "trim_risk": trim_risk,
        "warn": warn,
    }


class AnalyticsWorker:
    """Consumes click events from Redis Streams in batches and persists them to Postgres."""

    def __init__(
        self,
        redis_client: Redis,
        session_factory: async_sessionmaker[AsyncSession],
        consumer_name: str | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        block_ms: int = DEFAULT_BLOCK_MS,
        claim_min_idle_ms: int = DEFAULT_CLAIM_MIN_IDLE_MS,
        claim_interval_seconds: float = DEFAULT_CLAIM_INTERVAL_SECONDS,
        lag_warn_threshold: int = DEFAULT_LAG_WARN_THRESHOLD,
        pending_warn_threshold: int = DEFAULT_PENDING_WARN_THRESHOLD,
    ) -> None:
        self._redis = redis_client
        self._session_factory = session_factory
        self._consumer_name = consumer_name or socket.gethostname()
        self._batch_size = batch_size
        self._block_ms = block_ms
        self._claim_min_idle_ms = claim_min_idle_ms
        self._claim_interval_seconds = claim_interval_seconds
        self._lag_warn_threshold = lag_warn_threshold
        self._pending_warn_threshold = pending_warn_threshold
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        """Signal the worker loop to exit cleanly after the current batch."""
        self._stop_event.set()

    async def ensure_group(self) -> None:
        """Create the Redis consumer group at ID 0 with MKSTREAM (BUSYGROUP is success)."""
        await _ensure_clicks_group(self._redis)

    async def check_stream_health(self) -> dict[str, int | float | bool]:
        """Log a warning if Redis stream lag, pending count, or size approaches thresholds."""
        health = await fetch_stream_health(
            self._redis,
            lag_warn_threshold=self._lag_warn_threshold,
            pending_warn_threshold=self._pending_warn_threshold,
            recreate_on_nogroup=True,
        )
        if health["trim_risk"]:
            logger.warning(
                "Click stream lag exceeded 50%% of MAXLEN (%d/%d): risk of trimming unprocessed "
                "events (pending=%d consumers=%d)",
                health["lag"],
                health["maxlen"],
                health["pending"],
                health["consumers"],
            )
        elif health["warn"]:
            logger.warning(
                "Click stream threshold exceeded: lag=%d pending=%d consumers=%d",
                health["lag"],
                health["pending"],
                health["consumers"],
            )
        return health

    async def _persist_and_ack(self, raw_entries: list[tuple[str, dict[str, str]]]) -> int:
        if not raw_entries:
            return 0

        parsed_events: list[ParsedClickEvent] = []
        ack_ids: list[str] = []
        for entry_id, fields in raw_entries:
            ack_ids.append(entry_id)
            parsed = _parse_stream_entry(entry_id, fields)
            if parsed is not None:
                parsed_events.append(parsed)

        persisted_count = 0
        if parsed_events:
            url_ids = [event.url_id for event in parsed_events]
            clicked_ats = [event.clicked_at for event in parsed_events]
            referrers = [event.referrer for event in parsed_events]
            user_agents = [event.user_agent for event in parsed_events]
            ip_hashes = [event.ip_hash for event in parsed_events]

            async with self._session_factory() as session, session.begin():
                agg_rows = (
                    await session.execute(
                        _INSERT_CLICKS_SQL,
                        {
                            "url_ids": url_ids,
                            "clicked_ats": clicked_ats,
                            "referrers": referrers,
                            "user_agents": user_agents,
                            "ip_hashes": ip_hashes,
                        },
                    )
                ).all()

                if agg_rows:
                    sorted_ids = [int(row.url_id) for row in agg_rows]
                    sorted_cnts = [int(row.cnt) for row in agg_rows]
                    sorted_max_ts = [row.max_ts for row in agg_rows]

                    await session.execute(_LOCK_URLS_SQL, {"ids": sorted_ids})
                    await session.execute(
                        _UPDATE_URL_COUNTS_SQL,
                        {
                            "ids": sorted_ids,
                            "cnts": sorted_cnts,
                            "max_ts": sorted_max_ts,
                        },
                    )
                    persisted_count = sum(sorted_cnts)

        # Commit-then-XACK ordering guarantees at-least-once delivery.
        await self._redis.xack(CLICKS_STREAM_KEY, CLICKS_CONSUMER_GROUP, *ack_ids)
        return persisted_count

    async def _read_group(self, stream_id: str, block_ms: int | None) -> tuple[int, int]:
        response = await self._redis.xreadgroup(
            groupname=CLICKS_CONSUMER_GROUP,
            consumername=self._consumer_name,
            streams={CLICKS_STREAM_KEY: stream_id},
            count=self._batch_size,
            block=block_ms,
        )
        if not response:
            return 0, 0
        entries: list[tuple[str, dict[str, str]]] = []
        for _stream_name, stream_entries in response:
            entries.extend(stream_entries)
        persisted = await self._persist_and_ack(entries)
        return len(entries), persisted

    async def reclaim_pending(self) -> int:
        """Recover and process idle pending entries from dead or restarted consumers."""
        total_processed = 0
        # First drain any entries already assigned to this consumer.
        while True:
            try:
                fetched, persisted = await self._read_group(stream_id="0", block_ms=None)
            except ResponseError as exc:
                if _is_nogroup_error(exc):
                    logger.warning(
                        "Click stream group missing (NOGROUP in XREADGROUP); "
                        "recreating at ID 0 with MKSTREAM"
                    )
                    await self.ensure_group()
                    return total_processed
                raise
            total_processed += persisted
            if fetched == 0:
                break

        # Reclaim idle pending entries from dead/other consumers via XAUTOCLAIM.
        start_id = "0-0"
        while True:
            try:
                result = await self._redis.xautoclaim(
                    CLICKS_STREAM_KEY,
                    CLICKS_CONSUMER_GROUP,
                    self._consumer_name,
                    min_idle_time=self._claim_min_idle_ms,
                    start_id=start_id,
                    count=self._batch_size,
                )
            except ResponseError as exc:
                if _is_nogroup_error(exc):
                    logger.warning(
                        "Click stream group missing (NOGROUP in XAUTOCLAIM); "
                        "recreating at ID 0 with MKSTREAM"
                    )
                    await self.ensure_group()
                    return total_processed
                raise
            next_start_id, claimed_entries = result[0], result[1]
            if not claimed_entries:
                break
            total_processed += await self._persist_and_ack(claimed_entries)
            if next_start_id == "0-0":
                break
            start_id = next_start_id

        return total_processed

    async def process_once(self) -> int:
        """Ensure group, recover pending entries, and flush available new click events."""
        await self.ensure_group()
        processed = await self.reclaim_pending()
        while True:
            fetched, persisted = await self._read_group(stream_id=">", block_ms=None)
            processed += persisted
            if fetched < self._batch_size:
                break
        return processed

    async def run(self) -> None:
        """Run the continuous consumer loop until stop is requested."""
        await self.ensure_group()
        await self.reclaim_pending()
        await self.check_stream_health()
        last_claim_check = time.monotonic()
        consecutive_nogroup = 0

        while not self._stop_event.is_set():
            try:
                if time.monotonic() - last_claim_check >= self._claim_interval_seconds:
                    await self.reclaim_pending()
                    await self.check_stream_health()
                    last_claim_check = time.monotonic()

                await self._read_group(stream_id=">", block_ms=self._block_ms)
                consecutive_nogroup = 0
            except ResponseError as exc:
                if _is_nogroup_error(exc):
                    consecutive_nogroup += 1
                    logger.warning(
                        "Click stream group missing (NOGROUP in XREADGROUP); "
                        "recreating at ID 0 with MKSTREAM"
                    )
                    await self.ensure_group()
                    if consecutive_nogroup > 1:
                        await asyncio.sleep(0.1)
                    continue
                logger.warning("Analytics worker error: %s", type(exc).__name__)
                await asyncio.sleep(1.0)
            except (
                RedisError,
                SQLAlchemyError,
                DatabaseUnavailableError,
                OSError,
                TimeoutError,
            ) as exc:
                logger.warning("Analytics worker error: %s", type(exc).__name__)
                await asyncio.sleep(1.0)


async def run_worker() -> None:
    """Entrypoint wiring settings, DB engine, and Redis client for the worker process."""
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    engine = create_engine_from_url(
        settings.DATABASE_URL,
        pool_size=settings.WORKER_DB_POOL_SIZE,
        max_overflow=settings.WORKER_DB_MAX_OVERFLOW,
    )
    session_factory = create_session_factory(engine)
    redis_client = Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        max_connections=settings.WORKER_REDIS_MAX_CONNECTIONS,
    )

    worker = AnalyticsWorker(
        redis_client=redis_client,
        session_factory=session_factory,
        consumer_name=settings.WORKER_CONSUMER_NAME or None,
        batch_size=settings.WORKER_BATCH_SIZE,
        claim_min_idle_ms=settings.WORKER_CLAIM_MIN_IDLE_MS,
        claim_interval_seconds=settings.WORKER_CLAIM_INTERVAL_SECONDS,
        lag_warn_threshold=settings.STREAM_LAG_WARN_THRESHOLD,
        pending_warn_threshold=settings.STREAM_PENDING_WARN_THRESHOLD,
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, worker.request_stop)

    logger.info("Starting analytics worker (consumer=%s)", worker._consumer_name)
    try:
        await worker.run()
    finally:
        await redis_client.aclose()
        await engine.dispose()
        logger.info("Analytics worker stopped")


if __name__ == "__main__":
    asyncio.run(run_worker())
