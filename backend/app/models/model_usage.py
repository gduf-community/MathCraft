"""Model pricing and immutable, content-free usage snapshots."""

from decimal import Decimal

from sqlalchemy import Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.base import CreatedAt, StrPK, UpdatedAt, new_id


class ModelPrice(Base):
    """CNY per million tokens for a model."""

    __tablename__ = "model_prices"

    model: Mapped[str] = mapped_column(String(160), primary_key=True)
    input_price: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    output_price: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    cached_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    updated_at: Mapped[UpdatedAt]


class ModelUsage(Base):
    """One actual invocation, including failed attempts with unknown usage."""

    __tablename__ = "model_usage"
    __table_args__ = (
        Index("ix_model_usage_created", "created_at"),
        Index("ix_model_usage_user_created", "user_id", "created_at"),
        Index("ix_model_usage_model_created", "model", "created_at"),
    )

    id: Mapped[StrPK] = mapped_column(default=lambda: new_id("mu"))
    created_at: Mapped[CreatedAt]
    user_id: Mapped[str | None] = mapped_column(String(40))
    source: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(160))
    scene: Mapped[str] = mapped_column(String(80))
    success: Mapped[bool]
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    cached_tokens: Mapped[int | None]
    total_tokens: Mapped[int | None]
    input_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    output_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    cached_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    cost_cny: Mapped[Decimal | None] = mapped_column(Numeric(30, 14))
