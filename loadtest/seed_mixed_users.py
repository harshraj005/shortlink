"""Seed isolated active benchmark users (lt_u0000..@shortlink.local) for k6 mixed_workload."""

import asyncio
import json
import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import get_settings
from app.core.security import create_access_token, hash_password
from app.db.models import User
from app.db.session import create_engine_from_url, create_session_factory

NUM_USERS = int(os.environ.get("LOADTEST_MIXED_USERS", "250"))
OUT_PATH = os.environ.get("MIXED_USERS_OUT", "/metrics/mixed_users.json")


async def seed_mixed_users() -> None:
    password = os.environ.get("LOADTEST_MIXED_PW", "")
    if not password:
        raise RuntimeError("LOADTEST_MIXED_PW must be set to seed mixed-workload users.")

    settings = get_settings()
    engine = create_engine_from_url(settings.DATABASE_URL, pool_size=2, max_overflow=2)
    session_factory = create_session_factory(engine)
    pw_hash = await hash_password(password)
    emails = [f"lt_u{i:04d}@loadtest.example.com" for i in range(NUM_USERS)]

    try:
        async with session_factory() as session, session.begin():
            rows = [
                {"email": email, "password_hash": pw_hash, "is_active": True} for email in emails
            ]
            stmt = (
                pg_insert(User)
                .values(rows)
                .on_conflict_do_update(
                    index_elements=["email"],
                    set_={"password_hash": pw_hash, "is_active": True},
                )
            )
            await session.execute(stmt)
            user_rows = (
                await session.execute(select(User.id, User.email).where(User.email.in_(emails)))
            ).all()

        payload = [
            {"email": str(row.email), "token": create_access_token(row.id, settings)}
            for row in user_rows
        ]
        out = Path(OUT_PATH)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload), encoding="utf-8")
        print(json.dumps({"seeded_mixed_users": len(payload), "out_path": str(out)}))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed_mixed_users())
