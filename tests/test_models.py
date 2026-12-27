import logging
import os
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ClickEvent, Url, User
from app.db.session import create_engine_from_url, create_session_factory
from app.worker.manage_partitions import (
    drop_expired_partitions,
    ensure_future_partitions,
    month_bounds_utc,
    partition_name,
    rollup_completed_days,
    shift_month,
)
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
            assert {"users", "urls", "click_events", "click_daily_rollups"}.issubset(tables)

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
                "idx_click_daily_rollups_day",
            }.issubset(indexes)

            relkind = await conn.scalar(
                text("SELECT relkind::text FROM pg_class WHERE relname = 'click_events'")
            )
            assert relkind == "p"

            urls_relopts = await conn.scalar(
                text("SELECT reloptions FROM pg_class WHERE relname = 'urls'")
            )
            assert urls_relopts is not None and "fillfactor=80" in urls_relopts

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


async def test_manage_partitions_missed_month_and_verified_rollup_drop(
    migrated_test_db: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Default rows trigger warning + atomic move; rollups skip <2d and verify before drop."""
    engine = create_engine_from_url(migrated_test_db)
    session_factory = create_session_factory(engine)
    try:
        now = datetime.now(UTC)
        missed_y, missed_m = shift_month(now.year, now.month, 6)
        missed_start, _missed_end = month_bounds_utc(missed_y, missed_m)
        missed_ts = missed_start + timedelta(days=2)

        old_y, old_m = shift_month(now.year, now.month, -5)
        old_start, old_end = month_bounds_utc(old_y, old_m)
        old_name = partition_name(old_y, old_m)
        old_ts_1 = old_start + timedelta(days=1)
        old_ts_2 = old_start + timedelta(days=2)

        recent_ts = now - timedelta(hours=6)

        async with session_factory() as session, session.begin():
            url = Url(code="parttst", long_url="https://example.com/partition")
            session.add(url)
            await session.flush()
            url_id = url.id

            # Create an expired partition (> 90 days old) and populate raw clicks.
            await session.execute(
                text(
                    f"CREATE TABLE IF NOT EXISTS {old_name} PARTITION OF click_events "
                    f"FOR VALUES FROM ('{old_start.isoformat()}') TO ('{old_end.isoformat()}')"
                )
            )
            session.add_all(
                [
                    ClickEvent(url_id=url_id, clicked_at=missed_ts, ip_hash="m1"),
                    ClickEvent(url_id=url_id, clicked_at=old_ts_1, ip_hash="o1"),
                    ClickEvent(url_id=url_id, clicked_at=old_ts_2, ip_hash="o2"),
                    ClickEvent(url_id=url_id, clicked_at=recent_ts, ip_hash="r1"),
                ]
            )

        async with session_factory() as session:
            default_before = await session.scalar(text("SELECT COUNT(*) FROM click_events_default"))
            assert default_before == 1
            await session.rollback()

            with caplog.at_level(logging.WARNING):
                ensured = await ensure_future_partitions(
                    session=session, now_utc=now, months_ahead=3
                )

            assert ensured["default_rows_before"] == 1
            assert ensured["moved_from_default"] == 1
            assert partition_name(missed_y, missed_m) in ensured["created_partitions"]
            assert "click_events_default contains 1 rows" in caplog.text

            default_after = await session.scalar(text("SELECT COUNT(*) FROM click_events_default"))
            moved_count = await session.scalar(
                text(f"SELECT COUNT(*) FROM {partition_name(missed_y, missed_m)}")
            )
            assert default_after == 0
            assert moved_count == 1
            await session.rollback()

            # Rollup skips days < 2 days old and is idempotent across repeated runs.
            await rollup_completed_days(session=session, now_utc=now, min_age_days=2)
            await rollup_completed_days(session=session, now_utc=now, min_age_days=2)
            recent_rollup = await session.scalar(
                text("SELECT COUNT(*) FROM click_daily_rollups WHERE day = :d"),
                {"d": recent_ts.date()},
            )
            old_rollup_sum = await session.scalar(
                text(
                    "SELECT COALESCE(SUM(click_count), 0) FROM click_daily_rollups "
                    "WHERE url_id = :uid AND day >= :s AND day < :e"
                ),
                {"uid": url_id, "s": old_start.date(), "e": old_end.date()},
            )
            assert recent_rollup == 0
            assert old_rollup_sum == 2
            await session.rollback()

            # Simulate a rollup mismatch (orphan extra rollup row in the expired month):
            # drop_expired_partitions must raise RuntimeError and refuse to drop the partition.
            async with session.begin():
                await session.execute(
                    text(
                        "INSERT INTO click_daily_rollups (url_id, day, click_count) "
                        "VALUES (:uid, :d, 99)"
                    ),
                    {"uid": url_id, "d": old_start.date() + timedelta(days=10)},
                )
            with pytest.raises(RuntimeError, match="Refusing to drop"):
                await drop_expired_partitions(
                    session=session, retention_days=90, now_utc=now, min_age_days=2
                )
            assert (
                await session.scalar(
                    text("SELECT 1 FROM pg_class WHERE relname = :n"), {"n": old_name}
                )
                == 1
            )
            await session.rollback()
            async with session.begin():
                await session.execute(
                    text("DELETE FROM click_daily_rollups WHERE url_id = :uid AND day = :d"),
                    {"uid": url_id, "d": old_start.date() + timedelta(days=10)},
                )

            dropped = await drop_expired_partitions(
                session=session, retention_days=90, now_utc=now, min_age_days=2
            )
            assert old_name in dropped

            still_exists = await session.scalar(
                text("SELECT 1 FROM pg_class WHERE relname = :n"), {"n": old_name}
            )
            assert still_exists is None
            await session.rollback()

            # Cleanup test rows so later tests stay isolated.
            async with session.begin():
                await session.execute(
                    text("DELETE FROM click_daily_rollups WHERE url_id = :uid"), {"uid": url_id}
                )
                await session.execute(
                    text("DELETE FROM click_events WHERE url_id = :uid"), {"uid": url_id}
                )
                await session.execute(text("DELETE FROM urls WHERE id = :uid"), {"uid": url_id})
                await session.execute(
                    text(f"DROP TABLE IF EXISTS {partition_name(missed_y, missed_m)}")
                )
    finally:
        await engine.dispose()


async def test_fresh_database_gets_partitions_without_manual_steps(test_database_url: str) -> None:
    """Fresh DB upgrade + startup manage_partitions creates default and next 3 monthly tables."""
    from sqlalchemy.engine import make_url

    from app.worker.manage_partitions import run_maintenance

    parsed = make_url(test_database_url)
    fresh_db_name = "shortlink_fresh_part_test"
    admin_url = parsed.set(database="postgres")
    fresh_url = parsed.set(database=fresh_db_name).render_as_string(hide_password=False)

    admin_engine = create_engine_from_url(admin_url.render_as_string(hide_password=False))
    try:
        async with admin_engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text(f"DROP DATABASE IF EXISTS {fresh_db_name}"))
            await conn.execute(text(f"CREATE DATABASE {fresh_db_name}"))

        _run_alembic(["upgrade", "head"], fresh_url)
        await run_maintenance(
            months_ahead=3, retention_days=90, dry_run=False, database_url=fresh_url
        )

        fresh_engine = create_engine_from_url(fresh_url)
        try:
            async with fresh_engine.connect() as conn:
                children = set(
                    (
                        await conn.execute(
                            text(
                                "SELECT child.relname FROM pg_inherits "
                                "JOIN pg_class parent ON pg_inherits.inhparent = parent.oid "
                                "JOIN pg_class child ON pg_inherits.inhrelid = child.oid "
                                "WHERE parent.relname = 'click_events'"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
        finally:
            await fresh_engine.dispose()

        now = datetime.now(UTC)
        assert "click_events_default" in children
        for delta in range(4):
            y, m = shift_month(now.year, now.month, delta)
            assert partition_name(y, m) in children
    finally:
        async with admin_engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    f"WHERE datname = '{fresh_db_name}' AND pid <> pg_backend_pid()"
                )
            )
            await conn.execute(text(f"DROP DATABASE IF EXISTS {fresh_db_name}"))
        await admin_engine.dispose()


async def test_invalid_url_status_violates_check_constraint(db_session: AsyncSession) -> None:
    """Inserting an invalid Url status fails the status CHECK constraint."""
    db_session.add(Url(code="badstat", long_url="https://example.com", status="archived"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
