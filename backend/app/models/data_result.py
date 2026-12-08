"""已发布的查询快照及已展示的记录序号。"""
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.base import StrPK


class DataResult(Base):
    """Immutable ordered result of one query, owned by its original task."""

    __tablename__ = "data_results"
    __table_args__ = (Index("ix_data_results_recent", "session_id", "user_id", "presented_at"),)

    id: Mapped[StrPK]
    session_id: Mapped[str] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    task_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    presented_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reply_order: Mapped[int] = mapped_column()
    last_shown_positions: Mapped[list[int]] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSON)


class DataResultPosition(Base):
    """Cumulative positions shown in committed turns; page reads merge by primary key."""

    __tablename__ = "data_result_positions"

    result_id: Mapped[str] = mapped_column(
        ForeignKey("data_results.id", ondelete="CASCADE"), primary_key=True,
    )
    position: Mapped[int] = mapped_column(primary_key=True)
