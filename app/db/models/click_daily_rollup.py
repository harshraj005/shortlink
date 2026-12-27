from datetime import date

from sqlalchemy import BigInteger, Date, ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ClickDailyRollup(Base):
    """Per-URL daily UTC click totals preserved beyond raw click_events retention."""

    __tablename__ = "click_daily_rollups"
    __table_args__ = (Index("idx_click_daily_rollups_day", "day"),)

    url_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("urls.id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    click_count: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
