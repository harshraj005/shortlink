"""Remove isolated load-test data from Postgres and Redis."""

import asyncio
import json

from redis.asyncio import Redis
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.db.models import ClickEvent, Url, User
from app.db.session import create_engine_from_url, create_session_factory
from loadtest.seed import CODE_PREFIX, LOADTEST_EMAIL


async def cleanup() -> None:
    settings = get_settings()
    engine = create_engine_from_url(settings.DATABASE_URL, pool_size=2, max_overflow=2)
    session_factory = create_session_factory(engine)
    redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)

    deleted_clicks = 0
    deleted_urls = 0
    deleted_keys = 0
    try:
        async with session_factory() as session, session.begin():
            owner_id = await session.scalar(select(User.id).where(User.email == LOADTEST_EMAIL))
            if owner_id is not None:
                url_ids = list(
                    (await session.execute(select(Url.id).where(Url.user_id == owner_id))).scalars()
                )
                if url_ids:
                    res = await session.execute(
                        delete(ClickEvent).where(ClickEvent.url_id.in_(url_ids))
                    )
                    deleted_clicks = int(res.rowcount or 0)
                res_urls = await session.execute(delete(Url).where(Url.user_id == owner_id))
                deleted_urls = int(res_urls.rowcount or 0)
                await session.execute(delete(User).where(User.id == owner_id))

            # Also clean synthetic mixed-workload users (lt_u*@loadtest.example.com / .local).
            mixed_owner_ids = list(
                (
                    await session.execute(
                        select(User.id).where(
                            User.email.like("lt_u%@loadtest.example.com")
                            | User.email.like("lt_u%@shortlink.local")
                        )
                    )
                ).scalars()
            )
            if mixed_owner_ids:
                mixed_url_ids = list(
                    (
                        await session.execute(
                            select(Url.id).where(Url.user_id.in_(mixed_owner_ids))
                        )
                    ).scalars()
                )
                if mixed_url_ids:
                    res = await session.execute(
                        delete(ClickEvent).where(ClickEvent.url_id.in_(mixed_url_ids))
                    )
                    deleted_clicks += int(res.rowcount or 0)
                    res_m = await session.execute(
                        delete(Url).where(Url.user_id.in_(mixed_owner_ids))
                    )
                    deleted_urls += int(res_m.rowcount or 0)
                await session.execute(delete(User).where(User.id.in_(mixed_owner_ids)))

            # Also clean any legacy unowned lt0000..lt1999 rows from earlier runs.
            legacy_ids = list(
                (
                    await session.execute(
                        select(Url.id).where(Url.user_id.is_(None), Url.code.like("lt%"))
                    )
                ).scalars()
            )
            legacy_ids_filtered = [uid for uid in legacy_ids]
            if legacy_ids_filtered:
                res = await session.execute(
                    delete(ClickEvent).where(ClickEvent.url_id.in_(legacy_ids_filtered))
                )
                deleted_clicks += int(res.rowcount or 0)
                res_l = await session.execute(delete(Url).where(Url.id.in_(legacy_ids_filtered)))
                deleted_urls += int(res_l.rowcount or 0)

        for pattern in (f"url:{CODE_PREFIX}*", "url:lt[0-9]*", "miss:lt*"):
            cursor = 0
            while True:
                cursor, keys = await redis_client.scan(cursor=cursor, match=pattern, count=500)
                if keys:
                    deleted_keys += int(await redis_client.delete(*keys))
                if cursor == 0:
                    break

        print(
            json.dumps(
                {
                    "deleted_clicks": deleted_clicks,
                    "deleted_urls": deleted_urls,
                    "deleted_redis_keys": deleted_keys,
                }
            )
        )
    finally:
        await redis_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(cleanup())
