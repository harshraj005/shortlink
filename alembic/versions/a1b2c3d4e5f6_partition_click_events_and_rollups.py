"""partition_click_events_and_rollups

Revision ID: a1b2c3d4e5f6
Revises: 6d34c7d743a9
Create Date: 2026-12-28 02:20:00.000000

Converts click_events into a monthly RANGE-partitioned table (PK = id, clicked_at)
while preserving all existing rows and sequence state:
  1. Rename existing click_events (plus PK, FK, index, sequence) to *_legacy.
  2. Create new partitioned click_events, default partition, and monthly UTC partitions
     covering all months present in existing data plus [current_month - 1 .. current_month + 3].
  3. Copy all existing rows into the new partitioned table, sync sequence, and drop legacy table.
  4. Create click_daily_rollups for long-term daily totals beyond raw retention.
  5. Set fillfactor = 80 on urls for HOT updates on click_count / last_accessed_at.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "6d34c7d743a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) + delta
    return total // 12, (total % 12) + 1


def _partition_name(year: int, month: int) -> str:
    return f"click_events_{year:04d}_{month:02d}"


def _create_month_partition(year: int, month: int) -> None:
    next_year, next_month = _shift_month(year, month, 1)
    start_iso = f"{year:04d}-{month:02d}-01T00:00:00+00:00"
    end_iso = f"{next_year:04d}-{next_month:02d}-01T00:00:00+00:00"
    name = _partition_name(year, month)
    op.execute(
        f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF click_events "
        f"FOR VALUES FROM ('{start_iso}') TO ('{end_iso}')"
    )


def upgrade() -> None:
    conn = op.get_bind()

    # Collect every month already present in existing click_events rows so copy never hits default.
    months: set[tuple[int, int]] = set()
    existing_months = conn.execute(
        sa.text(
            "SELECT DISTINCT date_trunc('month', clicked_at AT TIME ZONE 'UTC')::date "
            "FROM click_events"
        )
    ).scalars()
    for month_date in existing_months:
        if isinstance(month_date, date):
            months.add((month_date.year, month_date.month))

    now = datetime.now(UTC)
    for delta in range(-1, 4):
        months.add(_shift_month(now.year, now.month, delta))

    # 1. Rename existing table and dependent objects to *_legacy so canonical names stay intact.
    op.execute("ALTER TABLE click_events RENAME TO click_events_legacy")
    op.execute("ALTER INDEX idx_clicks_url_time RENAME TO idx_clicks_url_time_legacy")
    op.execute(
        "ALTER TABLE click_events_legacy "
        "RENAME CONSTRAINT pk_click_events TO pk_click_events_legacy"
    )
    op.execute(
        "ALTER TABLE click_events_legacy "
        "RENAME CONSTRAINT fk_click_events_url_id_urls TO fk_click_events_legacy_url_id_urls"
    )
    op.execute("ALTER SEQUENCE click_events_id_seq RENAME TO click_events_legacy_id_seq")

    # 2. Create partitioned click_events table (PK must include partition key clicked_at).
    op.execute(
        """
        CREATE TABLE click_events (
            id          BIGSERIAL NOT NULL,
            url_id      BIGINT NOT NULL,
            clicked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            referrer    TEXT,
            user_agent  TEXT,
            ip_hash     TEXT,
            CONSTRAINT pk_click_events PRIMARY KEY (id, clicked_at),
            CONSTRAINT fk_click_events_url_id_urls FOREIGN KEY (url_id) REFERENCES urls (id)
        ) PARTITION BY RANGE (clicked_at)
        """
    )
    op.execute("CREATE INDEX idx_clicks_url_time ON click_events (url_id, clicked_at DESC)")
    op.execute("CREATE TABLE click_events_default PARTITION OF click_events DEFAULT")
    for year, month in sorted(months):
        _create_month_partition(year, month)

    # 3. Copy existing rows preserving id, advance sequence, then drop legacy table.
    op.execute(
        """
        INSERT INTO click_events (id, url_id, clicked_at, referrer, user_agent, ip_hash)
        SELECT id, url_id, clicked_at, referrer, user_agent, ip_hash
        FROM click_events_legacy
        """
    )
    op.execute(
        """
        SELECT setval(
            'click_events_id_seq',
            COALESCE((SELECT MAX(id) FROM click_events), 1),
            (SELECT MAX(id) IS NOT NULL FROM click_events)
        )
        """
    )
    op.execute("DROP TABLE click_events_legacy")

    # 4. Daily rollup table for long-term per-URL totals beyond raw retention.
    op.create_table(
        "click_daily_rollups",
        sa.Column("url_id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("click_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(
            ["url_id"],
            ["urls.id"],
            name=op.f("fk_click_daily_rollups_url_id_urls"),
        ),
        sa.PrimaryKeyConstraint("url_id", "day", name=op.f("pk_click_daily_rollups")),
    )
    op.create_index("idx_click_daily_rollups_day", "click_daily_rollups", ["day"], unique=False)

    # 5. Reserve free space on urls heap pages for HOT updates on click_count / last_accessed_at.
    op.execute("ALTER TABLE urls SET (fillfactor = 80)")


def downgrade() -> None:
    op.execute("ALTER TABLE urls RESET (fillfactor)")
    op.drop_index("idx_click_daily_rollups_day", table_name="click_daily_rollups")
    op.drop_table("click_daily_rollups")

    op.execute("ALTER TABLE click_events RENAME TO click_events_part")
    op.execute("ALTER INDEX idx_clicks_url_time RENAME TO idx_clicks_url_time_part")
    op.execute(
        "ALTER TABLE click_events_part RENAME CONSTRAINT pk_click_events TO pk_click_events_part"
    )
    op.execute(
        "ALTER TABLE click_events_part "
        "RENAME CONSTRAINT fk_click_events_url_id_urls TO fk_click_events_part_url_id_urls"
    )
    op.execute("ALTER SEQUENCE click_events_id_seq RENAME TO click_events_part_id_seq")

    op.execute(
        """
        CREATE TABLE click_events (
            id          BIGSERIAL NOT NULL,
            url_id      BIGINT NOT NULL,
            clicked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            referrer    TEXT,
            user_agent  TEXT,
            ip_hash     TEXT,
            CONSTRAINT pk_click_events PRIMARY KEY (id),
            CONSTRAINT fk_click_events_url_id_urls FOREIGN KEY (url_id) REFERENCES urls (id)
        )
        """
    )
    op.execute("CREATE INDEX idx_clicks_url_time ON click_events (url_id, clicked_at DESC)")
    op.execute(
        """
        INSERT INTO click_events (id, url_id, clicked_at, referrer, user_agent, ip_hash)
        SELECT id, url_id, clicked_at, referrer, user_agent, ip_hash
        FROM click_events_part
        """
    )
    op.execute(
        """
        SELECT setval(
            'click_events_id_seq',
            COALESCE((SELECT MAX(id) FROM click_events), 1),
            (SELECT MAX(id) IS NOT NULL FROM click_events)
        )
        """
    )
    op.execute("DROP TABLE click_events_part CASCADE")
