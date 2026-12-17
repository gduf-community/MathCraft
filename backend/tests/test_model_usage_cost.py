"""Verify attribution and estimated charges against provider usage snapshots."""

from decimal import Decimal
from types import SimpleNamespace

from app.models import ModelPrice, ModelUsage
from app.services.model_usage import record_usage, usage_user
from app.services.rag.llm import LlmRuntime


def test_cache_rate_snapshot_and_private_key_separation(client, db):
    """A later tariff edit cannot charge a personal credential or alter an old call."""
    runtime = LlmRuntime("fake", "https://invalid.example", "demo", "platform")
    price = ModelPrice(model="demo", input_price=2, output_price=8, cached_price=0)
    db.add(price)
    db.commit()
    token = usage_user.set("test-user")
    try:
        record_usage(runtime, SimpleNamespace(
            prompt_tokens=100, completion_tokens=25,
            prompt_tokens_details=SimpleNamespace(cached_tokens=40),
        ))
    finally:
        usage_user.reset(token)
    price.input_price = Decimal("10")
    db.commit()
    record_usage(LlmRuntime("fake", "", "demo", "personal"),
                 {"input_tokens": 100, "output_tokens": 25})
    record_usage(runtime, None, success=False)
    record_usage(runtime, {"input_tokens": 100, "output_tokens": 25})
    records = db.query(ModelUsage)
    billed = records.filter_by(user_id="test-user").one()
    assert billed.total_tokens == 125
    assert billed.input_price == 2
    assert billed.cost_cny == Decimal("0.00032")
    assert records.filter_by(source="personal").one().input_price is None
    assert records.filter_by(success=False).one().total_tokens is None
    assert records.filter(ModelUsage.cost_cny.is_(None)).count() == 3
