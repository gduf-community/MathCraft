"""管理员用量接口的权限、聚合和价格快照验证。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import User
from app.models.model_usage import ModelUsage
from test_admin import admin_headers

ROOT = "/api/admin/usage"
START = datetime(2026, 12, 16, tzinfo=timezone.utc)
PRICE = {"model": "vendor/m", "input_price": "0.12345678", "output_price": 2}


@pytest.fixture
def admin(client, db):
    return admin_headers(client, db)


@pytest.fixture
def usage(client, db):
    teacher_id = db.scalar(select(User.id).where(User.account == "teacher"))
    db.add_all([
        ModelUsage(
            id="a", created_at=START, user_id=teacher_id, model="vendor/m",
            source="platform", scene="chat", success=True, input_tokens=10, cached_tokens=3,
            output_tokens=5, total_tokens=15, cost_cny=Decimal("0.00000000000003"),
            input_price=Decimal("1.25"),
        ),
        ModelUsage(
            id="b", created_at=START, user_id=teacher_id, model="vendor/m",
            source="personal", scene="chat", success=True, input_tokens=6, cached_tokens=0,
            output_tokens=1, total_tokens=7, cost_cny=Decimal("100"), input_price=Decimal("4"),
        ),
        ModelUsage(
            id="c", created_at=START + timedelta(days=1), model="other", source="deployment",
            scene="index", success=False,
        ),
    ])
    db.commit()
    return teacher_id


def test_only_admin_can_read_or_set_prices(client, teacher, student):
    for path in ("overview", "trends", "models", "users", "records", "prices"):
        url = f"{ROOT}/{path}"
        assert client.get(url).status_code == 401
        for headers in (teacher, student):
            assert client.get(url, headers=headers).status_code == 403
    for headers in (teacher, student):
        assert client.put(f"{ROOT}/prices", headers=headers, json=PRICE).status_code == 403


def test_summary_and_groups(client, admin, usage):
    def read(path):
        result = client.get(f"{ROOT}/{path}", headers=admin)
        assert result.status_code == 200, result.text
        return result.json()

    overview = read("overview")
    assert overview == {
        "calls": 3, "success_calls": 2, "failed_calls": 1, "unpriced_calls": 1,
        "unknown_token_calls": 1, "input_tokens": 16, "output_tokens": 6,
        "cached_tokens": 3, "total_tokens": 22, "cost_cny": "3E-14",
    }
    days = read("trends")
    assert [row["day"] for row in days] == ["2026-12-16", "2026-12-17"]
    assert days[1]["total_tokens"] is None and days[1]["cost_cny"] is None
    assert [(r["model"], r["calls"]) for r in read("models")] == [("vendor/m", 2), ("other", 1)]
    users = read("users")
    assert [(r["user_id"], r["account"]) for r in users] == [(usage, "teacher"), (None, None)]
    assert users[0]["cost_cny"] == days[0]["cost_cny"] == overview["cost_cny"]


def test_filters_pagination_and_personal_mask(client, admin, usage):
    params = {
        "from": "2026-12-16T08:00:00+08:00", "to": "2026-12-17T00:00:00Z",
        "limit": 1,
    }
    url = f"{ROOT}/records"
    page = client.get(url, headers=admin, params=params).json()
    assert page["total"] == 2
    personal, = page["items"]
    assert personal["id"] == "b"
    assert personal["cost_cny"] is None and personal["input_price"] is None
    second = client.get(url, headers=admin, params={**params, "offset": 1}).json()
    assert second["items"][0]["id"] == "a"
    for key, value, expected in (
        ("source", "personal", 1), ("model", "vendor/m", 2), ("user_id", usage, 2),
        ("scene", "index", 1), ("success", False, 1), ("user_id", "missing", 0),
    ):
        result = client.get(f"{ROOT}/overview", headers=admin, params={key: value}).json()
        assert result["calls"] == expected
        if key == "source":
            assert result["cost_cny"] is None and result["unpriced_calls"] == 0
    for invalid in ({"limit": 0}, {"source": "other"}, {**params, "to": params["from"]}):
        assert client.get(url, headers=admin, params=invalid).status_code == 422


def test_upsert_prices_preserves_history(client, admin, usage):
    url = f"{ROOT}/prices"
    first = client.put(url, headers=admin, json={**PRICE, "cached_price": 0})
    assert first.status_code == 200, first.text
    assert first.json()["input_price"] == "0.12345678"
    result = client.put(url, headers=admin, json={**PRICE, "input_price": 5})
    assert result.status_code == 200, result.text
    assert result.json()["cached_price"] is None
    for invalid in ({"model": " "}, {"input_price": -1}, {"cached_price": "0.000000001"}):
        assert client.put(url, headers=admin, json={**PRICE, **invalid}).status_code == 422
    assert client.get(url, headers=admin).json() == [result.json()]
    records = client.get(f"{ROOT}/records", headers=admin, params={"source": "platform"}).json()
    snapshot, = records["items"]
    assert Decimal(snapshot["input_price"]) == Decimal("1.25")
    assert Decimal(snapshot["cost_cny"]) == Decimal("3E-14")
