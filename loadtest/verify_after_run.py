"""Check Redis cache stats, wait for worker stream drain, and compare DB click_count."""

import asyncio
import json
import sys
import time

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine_from_url, create_session_factory
from app.services.analytics import CLICKS_STREAM_KEY
from app.worker.analytics_worker import CLICKS_CONSUMER_GROUP


async def verify(
    baseline_clicks: int,
    baseline_hits: int,
    baseline_misses: int,
    expected_302: int,
) -> None:
    settings = get_settings()
    engine = create_engine_from_url(settings.DATABASE_URL, pool_size=2, max_overflow=2)
    session_factory = create_session_factory(engine)
    redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)

    try:
        info_after = await redis_client.info("stats")
        mem_after = await redis_client.info("memory")
        hits_delta = int(info_after.get("keyspace_hits", 0)) - baseline_hits
        misses_delta = int(info_after.get("keyspace_misses", 0)) - baseline_misses
        total_lookups = hits_delta + misses_delta
        hit_ratio = (hits_delta / total_lookups) if total_lookups > 0 else 0.0

        drain_start = time.monotonic()
        pending_count = -1
        xlen = await redis_client.xlen(CLICKS_STREAM_KEY)
        group_lag = -1
        while time.monotonic() - drain_start < 60:
            try:
                pending = await redis_client.xpending(CLICKS_STREAM_KEY, CLICKS_CONSUMER_GROUP)
                pending_count = int(pending["pending"])
                groups = await redis_client.xinfo_groups(CLICKS_STREAM_KEY)
                for group in groups:
                    if group.get("name") == CLICKS_CONSUMER_GROUP:
                        group_lag = int(group.get("lag") or 0)
            except RedisError:
                pending_count = -1
                group_lag = -1
            if pending_count == 0 and group_lag == 0:
                break
            await asyncio.sleep(0.5)

        drain_seconds = max(0.001, time.monotonic() - drain_start)
        async with session_factory() as session:
            final_clicks = int(
                await session.scalar(
                    text("SELECT COALESCE(SUM(click_count), 0) FROM urls WHERE code LIKE 'lt_%'")
                )
                or 0
            )
            pg_conns = int(
                await session.scalar(
                    text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()")
                )
                or 0
            )
            new_clicks = final_clicks - baseline_clicks

        print(
            json.dumps(
                {
                    "expected_302": expected_302,
                    "db_click_delta": new_clicks,
                    "match": new_clicks == expected_302,
                    "pending_after_drain": pending_count,
                    "group_lag_after_drain": group_lag,
                    "stream_xlen": xlen,
                    "drain_seconds": round(drain_seconds, 2),
                    "keyspace_hits_delta": hits_delta,
                    "keyspace_misses_delta": misses_delta,
                    "cache_hit_ratio": round(hit_ratio, 4),
                    "used_memory_human": mem_after.get("used_memory_human"),
                    "pg_active_connections": pg_conns,
                },
                indent=2,
            )
        )
    finally:
        await redis_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print(
            "Usage: python loadtest/verify_after_run.py "
            "<baseline_clicks> <baseline_hits> <baseline_misses> <expected_302>"
        )
        sys.exit(2)
    asyncio.run(
        verify(
            int(sys.argv[1]),
            int(sys.argv[2]),
            int(sys.argv[3]),
            int(sys.argv[4]),
        )
    )
