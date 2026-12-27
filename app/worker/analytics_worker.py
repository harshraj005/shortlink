import asyncio
import logging
import signal
import socket
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.models import ClickEvent, Url
from app.db.session import DatabaseUnavailableError, create_engine_from_url, create_session_factory
from app.services.analytics import CLICKS_STREAM_KEY

logger = logging.getLogger(__name__)

CLICKS_CONSUMER_GROUP = "analytics_workers"
DEFAULT_BATCH_SIZE = 500
DEFAULT_BLOCK_MS = 2000
DEFAULT_CLAIM_MIN_IDLE_MS = 5000
DEFAULT_CLAIM_INTERVAL_SECONDS = 10.0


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
    ) -> None:
        self._redis = redis_client
        self._session_factory = session_factory
        self._consumer_name = consumer_name or socket.gethostname()
        self._batch_size = batch_size
        self._block_ms = block_ms
        self._claim_min_idle_ms = claim_min_idle_ms
        self._claim_interval_seconds = claim_interval_seconds
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        """Signal the worker loop to exit cleanly after the current batch."""
        self._stop_event.set()

    async def ensure_group(self) -> None:
        """Create the Redis consumer group and stream if they do not exist."""
        try:
            await self._redis.xgroup_create(
                CLICKS_STREAM_KEY,
                CLICKS_CONSUMER_GROUP,
                id="0",
                mkstream=True,
            )
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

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
            url_ids = {event.url_id for event in parsed_events}
            async with self._session_factory() as session, session.begin():
                existing_ids = set(
                    (await session.execute(select(Url.id).where(Url.id.in_(url_ids)))).scalars()
                )

                valid_events = [event for event in parsed_events if event.url_id in existing_ids]
                if valid_events:
                    click_rows = [
                        {
                            "url_id": event.url_id,
                            "clicked_at": event.clicked_at,
                            "referrer": event.referrer,
                            "user_agent": event.user_agent,
                            "ip_hash": event.ip_hash,
                        }
                        for event in valid_events
                    ]
                    await session.execute(insert(ClickEvent), click_rows)

                    counts: dict[int, int] = defaultdict(int)
                    latest_ts: dict[int, datetime] = {}
                    for event in valid_events:
                        counts[event.url_id] += 1
                        prev = latest_ts.get(event.url_id)
                        if prev is None or event.clicked_at > prev:
                            latest_ts[event.url_id] = event.clicked_at

                    for url_id, count in counts.items():
                        max_ts = latest_ts[url_id]
                        await session.execute(
                            update(Url)
                            .where(Url.id == url_id)
                            .values(
                                click_count=Url.click_count + count,
                                last_accessed_at=func.greatest(
                                    func.coalesce(Url.last_accessed_at, max_ts),
                                    max_ts,
                                ),
                            )
                        )
                    persisted_count = len(valid_events)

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
            fetched, persisted = await self._read_group(stream_id="0", block_ms=None)
            total_processed += persisted
            if fetched == 0:
                break

        # Reclaim idle pending entries from dead/other consumers via XAUTOCLAIM.
        start_id = "0-0"
        while True:
            result = await self._redis.xautoclaim(
                CLICKS_STREAM_KEY,
                CLICKS_CONSUMER_GROUP,
                self._consumer_name,
                min_idle_time=self._claim_min_idle_ms,
                start_id=start_id,
                count=self._batch_size,
            )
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
        last_claim_check = time.monotonic()

        while not self._stop_event.is_set():
            try:
                if time.monotonic() - last_claim_check >= self._claim_interval_seconds:
                    await self.reclaim_pending()
                    last_claim_check = time.monotonic()

                await self._read_group(stream_id=">", block_ms=self._block_ms)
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

    worker = AnalyticsWorker(redis_client=redis_client, session_factory=session_factory)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, worker.request_stop)

    logger.info("Starting analytics worker")
    try:
        await worker.run()
    finally:
        await redis_client.aclose()
        await engine.dispose()
        logger.info("Analytics worker stopped")


if __name__ == "__main__":
    asyncio.run(run_worker())
