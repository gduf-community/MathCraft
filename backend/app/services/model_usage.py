"""Record provider-reported token counts without request or response bodies."""

import logging
from collections.abc import Mapping
from contextvars import ContextVar
from decimal import Decimal
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal
from app.models.model_usage import ModelPrice, ModelUsage

usage_user: ContextVar[str | None] = ContextVar("usage_user", default=None)
_logger = logging.getLogger(__name__)


class ModelIdentity(Protocol):
    """Only the non-secret attributes needed for attribution."""

    @property
    def model(self) -> str: ...

    @property
    def source(self) -> str: ...


def _field(data: object, name: str) -> object:
    if isinstance(data, Mapping):
        return data.get(name)
    return getattr(data, name, None)


def _count(data: object, *keys: str) -> int | None:
    for key in keys:
        value = _field(data, key)
        if type(value) is int and 0 <= value <= 2**31 - 1:
            return value
    return None


def _price_row(row: ModelUsage, price: ModelPrice) -> None:
    row.input_price = price.input_price
    row.output_price = price.output_price
    row.cached_price = price.cached_price
    if row.input_tokens is None or row.output_tokens is None:
        return
    if price.cached_price is not None and row.cached_tokens is None and row.input_tokens:
        return
    cached = row.cached_tokens or 0
    rate = price.cached_price if price.cached_price is not None else price.input_price
    row.cost_cny = (
        (row.input_tokens - cached) * price.input_price
        + cached * rate
        + row.output_tokens * price.output_price
    ) / Decimal(1_000_000)


def record_usage(
    runtime: ModelIdentity,
    usage: object,
    *,
    success: bool = True,
    scene: str = "chat",
    user_id: str | None = None,
) -> None:
    """Persist an isolated usage snapshot without retrying a completed model request."""
    incoming = _count(usage, "prompt_tokens", "input_tokens")
    outgoing = _count(usage, "completion_tokens", "output_tokens")
    total = _count(usage, "total_tokens")
    if total is None and incoming is not None and outgoing is not None:
        total = incoming + outgoing
    cached = _count(usage, "prompt_cache_hit_tokens")
    for key in ("prompt_tokens_details", "input_tokens_details"):
        if cached is None:
            cached = _count(_field(usage, key), "cached_tokens")
    if cached is not None and incoming is not None and cached > incoming:
        cached = None
    row = ModelUsage(
        user_id=user_id or usage_user.get(), model=runtime.model, source=runtime.source,
        scene=scene, success=success, input_tokens=incoming, output_tokens=outgoing,
        total_tokens=total, cached_tokens=cached,
    )
    try:
        with SessionLocal.begin() as db:
            if row.source != "personal":
                price = db.get(ModelPrice, row.model)
                if price is not None:
                    _price_row(row, price)
            db.add(row)
    except SQLAlchemyError as exc:
        _logger.warning("Model usage write failed (%s)", type(exc).__name__)
