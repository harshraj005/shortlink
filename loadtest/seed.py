"""Seed isolated load-test links (owned by loadtest@shortlink.local) and warm Redis."""

import asyncio
import json
import os
import secrets
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import get_settings
from app.core.security import hash_password
from app.db.models import Url, User
from app.db.session import create_engine_from_url, create_session_factory
from app.services.cache import MAX_CACHE_TTL_SECONDS, url_key

NUM_CODES = int(os.environ.get("LOADTEST_NUM_CODES", "2000"))
CODE_PREFIX = "lt_"
LOADTEST_EMAIL = "loadtest@shortlink.local"


def code_for_index(idx: int) -> str:
    return f"{CODE_PREFIX}{idx:04d}"


async def seed() -> None:
    settings = get_settings()
    engine = create_engine_from_url(settings.DATABASE_URL, pool_size=4, max_overflow=4)
    session_factory = create_session_factory(engine)
    redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)

    try:
        unusable_pw = await hash_password(secrets.token_urlsafe(32))
        async with session_factory() as session, session.begin():
            user_stmt = (
                pg_insert(User)
                .values(email=LOADTEST_EMAIL, password_hash=unusable_pw, is_active=False)
                .on_conflict_do_nothing(index_elements=["email"])
            )
            await session.execute(user_stmt)
            owner_id = await session.scalar(select(User.id).where(User.email == LOADTEST_EMAIL))

            rows = [
                {
                    "code": code_for_index(i),
                    "long_url": f"https://example.com/loadtest/{i}",
                    "user_id": owner_id,
                    "is_custom": True,
                    "status": "active",
                    "click_count": 0,
                }
                for i in range(NUM_CODES)
            ]
            stmt = pg_insert(Url).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=["code"],
                set_={"status": "active", "expires_at": None, "user_id": owner_id},
            )
            await session.execute(stmt)

            id_rows = (
                await session.execute(
                    select(Url.id, Url.code, Url.long_url, Url.status).where(
                        Url.user_id == owner_id,
                        Url.code.like(f"{CODE_PREFIX}%"),
                    )
                )
            ).all()

        pipe = redis_client.pipeline(transaction=False)
        for row in id_rows:
            payload = json.dumps(
                {
                    "id": row.id,
                    "long_url": row.long_url,
                    "status": row.status,
                    "expires_at": None,
                }
            )
            pipe.set(url_key(row.code), payload, ex=MAX_CACHE_TTL_SECONDS)
        await pipe.execute()

        async with session_factory() as session:
            total_clicks = await session.scalar(
                text("SELECT COALESCE(SUM(click_count), 0) FROM urls WHERE user_id = :uid"),
                {"uid": owner_id},
            )

        info = await redis_client.info("stats")
        mem = await redis_client.info("memory")
        print(
            json.dumps(
                {
                    "owner": LOADTEST_EMAIL,
                    "seeded_codes": NUM_CODES,
                    "warmed_keys": len(id_rows),
                    "baseline_click_sum": int(total_clicks or 0),
                    "baseline_keyspace_hits": int(info.get("keyspace_hits", 0)),
                    "baseline_keyspace_misses": int(info.get("keyspace_misses", 0)),
                    "used_memory_human": mem.get("used_memory_human"),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        )
    finally:
        await redis_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())
