import os
import subprocess

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ClickEvent, Url, User
from app.db.session import create_engine_from_url
from tests.conftest import ensure_test_database_exists


def _run_alembic(args: list[str], database_url: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    subprocess.run(["alembic", *args], env=env, check=True)


async def test_alembic_upgrade_and_downgrade(test_database_url: str) -> None:
    """Verify alembic upgrade head and downgrade base manage all tables, indexes, and citext."""
    await ensure_test_database_exists(test_database_url)

    _run_alembic(["upgrade", "head"], test_database_url)
    _run_alembic(["downgrade", "base"], test_database_url)

    engine = create_engine_from_url(test_database_url)
    try:
        async with engine.connect() as conn:
            tables_after_down = (
                (
                    await conn.execute(
                        text(
                            "SELECT tablename FROM pg_tables "
                            "WHERE schemaname = 'public' AND tablename IN ('users', 'urls', 'click_events')"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert tables_after_down == []
    finally:
        await engine.dispose()

    _run_alembic(["upgrade", "head"], test_database_url)

    engine = create_engine_from_url(test_database_url)
    try:
        async with engine.connect() as conn:
            tables = set(
                (
                    await conn.execute(
                        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                    )
                )
                .scalars()
                .all()
            )
            assert {"users", "urls", "click_events"}.issubset(tables)

            indexes = set(
                (
                    await conn.execute(
                        text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
                    )
                )
                .scalars()
                .all()
            )
            assert {
                "idx_urls_user_created",
                "idx_urls_expires",
                "idx_clicks_url_time",
            }.issubset(indexes)

            citext_installed = await conn.scalar(
                text("SELECT 1 FROM pg_extension WHERE extname = 'citext'")
            )
            assert citext_installed == 1
    finally:
        await engine.dispose()


async def test_create_user_url_and_click_event(db_session: AsyncSession) -> None:
    """Insert User, Url, and ClickEvent and verify schema defaults."""
    user = User(email="Creator@Example.com", password_hash="hashed-pw")
    db_session.add(user)
    await db_session.flush()

    url = Url(code="Ab3xK9q", long_url="https://example.com/path", user_id=user.id)
    db_session.add(url)
    await db_session.flush()

    click = ClickEvent(url_id=url.id, referrer="https://ref.example", ip_hash="salted-hash")
    db_session.add(click)
    await db_session.commit()

    await db_session.refresh(user)
    await db_session.refresh(url)
    await db_session.refresh(click)

    assert user.id is not None
    assert user.is_active is True
    assert user.created_at.tzinfo is not None
    assert url.status == "active"
    assert url.is_custom is False
    assert url.click_count == 0
    assert url.created_at.tzinfo is not None
    assert click.url_id == url.id
    assert click.clicked_at.tzinfo is not None


async def test_duplicate_url_code_raises_integrity_error(db_session: AsyncSession) -> None:
    """Inserting two URLs with the same code violates the unique constraint."""
    db_session.add(Url(code="dup1234", long_url="https://example.com/one"))
    await db_session.commit()

    db_session.add(Url(code="dup1234", long_url="https://example.com/two"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_duplicate_email_case_insensitive_raises_integrity_error(
    db_session: AsyncSession,
) -> None:
    """User email uses CITEXT so case variants collide on uniqueness."""
    db_session.add(User(email="Alice@Example.com", password_hash="hash1"))
    await db_session.commit()

    db_session.add(User(email="alice@example.com", password_hash="hash2"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_invalid_url_status_violates_check_constraint(db_session: AsyncSession) -> None:
    """Inserting an invalid Url status fails the status CHECK constraint."""
    db_session.add(Url(code="badstat", long_url="https://example.com", status="archived"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
