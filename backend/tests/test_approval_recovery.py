"""确认入口提交边界、回执重放和旧 Redis 快照兼容。"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import BankMember, ChatApproval, ChatMessage, ChatRequest, ChatSession, Paper
from app.models.base import as_utc, utcnow
from test_chat_merge_acid import _approval
from test_generation_runs import resources as resources


@pytest.mark.parametrize("accepted", [True, False])
def test_history_restores_original_receipt_after_session_mode_changes(
    client, teacher, resources, monkeypatch, sdk_model, accepted,
):
    confirm_id = _approval(client, teacher, resources, monkeypatch, sdk_model, "update")
    base = f"/api/chat/sessions/{resources['session_id']}"
    pending = client.get(f"{base}/confirm/{confirm_id}", headers=teacher)
    assert pending.status_code == 200, pending.text
    assert pending.json()["accepted"] is None and pending.json()["done"] is False
    decided = client.post(f"{base}/confirm", headers=teacher,
                          json={"confirm_id": confirm_id, "accepted": accepted})
    assert decided.status_code == 200, decided.text
    with SessionLocal.begin() as db:
        db.get(ChatSession, resources["session_id"]).mode = "qa"
        approval = db.get(ChatApproval, confirm_id)
        approval.expires_at = utcnow() - timedelta(seconds=1)
    history = client.get(base, headers=teacher)
    assert history.status_code == 200, history.text
    messages = history.json()["messages"]
    receipt_messages = [m for m in messages if m.get("data_receipt")]
    assert len(receipt_messages) == 1
    message = receipt_messages[0]
    assert message["role"] == "assistant" and message["mode"] == "data"
    receipt = message["data_receipt"]
    assert receipt["confirm_id"] == confirm_id
    assert receipt["session_id"] == resources["session_id"]
    assert receipt["task_id"] == decided.json()["task_id"]
    assert receipt["targets"] == decided.json()["targets"]
    assert receipt["reply"] == message["text"] == decided.json()["reply"]
    assert receipt["accepted"] is accepted and receipt["done"] is True
    assert messages[1]["mode"] == "data" and not messages[1].get("data_receipt")
    reread = client.get(f"{base}/confirm/{confirm_id}", headers=teacher)
    assert reread.status_code == 200 and reread.json()["task_id"] == receipt["task_id"]
    assert reread.json()["accepted"] is accepted
    assert client.post(f"{base}/confirm", headers=teacher,
                       json={"confirm_id": confirm_id, "accepted": not accepted}).json() == decided.json()
    assert client.get(base, headers=teacher).json()["messages"] == messages


def test_committed_decision_survives_lost_response(
    client, teacher, resources, monkeypatch, sdk_model,
):
    confirm_id = _approval(client, teacher, resources, monkeypatch, sdk_model, "update")
    url = f"/api/chat/sessions/{resources['session_id']}/confirm"
    original = Session.commit

    def lose_ack(db):
        first_decision = any(isinstance(row, ChatMessage) for row in db.new)
        original(db)
        if first_decision:
            raise SQLAlchemyError("模拟提交后丢失响应")

    monkeypatch.setattr(Session, "commit", lose_ack)
    body = {"accepted": True, "confirm_id": confirm_id}
    assert client.post(url, headers=teacher, json=body).status_code == 503
    with SessionLocal.begin() as db:
        approval = db.get(ChatApproval, confirm_id)
        assert approval.status == "accepted"
        approval.expires_at = utcnow() - timedelta(minutes=1)
        stored = approval.receipt
    from app.services import rag_settings
    monkeypatch.setattr(rag_settings, "assert_mutations_allowed",
                        lambda db: pytest.fail("重读回执不应申请业务写权限"))
    replay = client.post(url, headers=teacher, json={**body, "accepted": False})
    assert replay.status_code == 200
    receipt = replay.json()
    assert receipt["reply"] == stored and receipt["accepted"] is True and receipt["done"] is True
    assert receipt["confirm_id"] == confirm_id and receipt["session_id"] == resources["session_id"]
    assert receipt["task_id"] and receipt["targets"][0]["new_name"] == "审批新名"
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ChatMessage)) == 4
        assert db.get(Paper, "synthetic-approval-paper").name == "审批新名"


def test_concurrent_opposite_decisions_have_one_receipt(
    client, teacher, resources, monkeypatch, sdk_model,
):
    confirm_id = _approval(client, teacher, resources, monkeypatch, sdk_model, "update")
    base = f"/api/chat/sessions/{resources['session_id']}"
    preview = client.get(base, headers=teacher).json()["pending_confirmation"]
    assert preview["samples"] and preview["new_name"] == "审批新名"
    barrier = Barrier(2)

    def post(accepted):
        barrier.wait(timeout=10)
        response = client.post(f"{base}/confirm", headers=teacher,
                               json={"confirm_id": confirm_id, "accepted": accepted})
        assert response.status_code == 200, response.text
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        yes, no = pool.map(post, [True, False])
    assert yes == no
    with SessionLocal() as db:
        approval = db.get(ChatApproval, confirm_id)
        assert yes["reply"] == approval.receipt
        assert yes["accepted"] == (approval.status == "accepted")
        assert db.get(Paper, "synthetic-approval-paper").name == (
            "审批新名" if approval.status == "accepted" else "审批原名"
        )
        assert db.scalar(select(func.count()).select_from(ChatMessage)) == 4
    assert client.get(base, headers=teacher).json()["pending_confirmation"] is None


def test_legacy_preview_survives_later_query_and_uses_remaining_ttl_and_permissions(
    client, teacher, resources, monkeypatch, sdk_model, isolated_redis,
):
    request_id = str(uuid4())
    confirm_id = _approval(
        client, teacher, resources, monkeypatch, sdk_model, "update", request_id=request_id,
    )
    base = f"/api/chat/sessions/{resources['session_id']}"
    key = f"chat:confirm:{confirm_id}"
    with SessionLocal.begin() as db:
        approval = db.get(ChatApproval, confirm_id)
        payload = {**approval.operation, "session_id": approval.session_id, "user_id": approval.user_id}
        db.delete(approval)
    body = {"accepted": False, "confirm_id": confirm_id}
    isolated_redis.set(key, json.dumps({**payload, "target_ids": []}), ex=60)
    assert client.get(base, headers=teacher).json()["pending_confirmation"] is None
    assert client.post(f"{base}/confirm", headers=teacher, json=body).status_code == 400
    deadline = utcnow() + timedelta(seconds=61)
    isolated_redis.set(key, json.dumps(payload), ex=60)
    sdk_model.on_tool("query_data", lambda _: {
        "queries": [{"entity": "papers", "aggregate": "count", "selection": {}}],
    })
    query = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "mode": "data", "message": "查询我的试卷数量",
    })
    assert query.status_code == 200, query.text
    assert "共 1 条记录" in query.json()["reply"] and query.json()["confirm"] is None
    pending = client.get(base, headers=teacher).json()["pending_confirmation"]
    assert pending["id"] == confirm_id and pending["new_name"] == "审批新名"
    result = client.post(f"{base}/confirm", headers=teacher, json=body)
    assert result.status_code == 200, result.text
    isolated_redis.delete(key)
    assert client.get(f"{base}/requests/{request_id}", headers=teacher).json()["result"]["confirm"] is None
    assert client.post(f"{base}/confirm", headers=teacher, json={**body, "accepted": True}).json() == result.json()
    with SessionLocal.begin() as db:
        approval = db.get(ChatApproval, confirm_id)
        assert utcnow() < as_utc(approval.expires_at) <= deadline
        assert approval.status == "rejected"
        assert db.get(Paper, "synthetic-approval-paper").name == "审批原名"
        assert db.get(ChatRequest, (resources["session_id"], request_id)).status == "done"
        db.query(BankMember).filter_by(bank_id=resources["bank_id"], user_id=resources["owner"]).delete()
    replay = client.post(f"{base}/confirm", headers=teacher, json=body)
    assert replay.status_code == 200 and replay.json() == result.json()


@pytest.mark.parametrize("ttl,overrides", [
    (None, {}), (30, {"sealed_at": "2000-01-01T00:00:00Z"}), (30, {"target_ids": ["p"] * 201}),
    (30, {"session_id": "other-session"}), (30, {"user_id": "other-user"}),
])
def test_legacy_invalid_or_foreign_snapshot_cannot_mutate(client, teacher, resources, isolated_redis, ttl, overrides):
    payload = {"session_id": resources["session_id"], "user_id": resources["owner"],
               "action": "delete", "entity": "papers", "target_ids": ["p"], **overrides}
    isolated_redis.set("chat:confirm:legacy", json.dumps(payload), ex=ttl)
    result = client.post(f"/api/chat/sessions/{resources['session_id']}/confirm", headers=teacher,
                         json={"confirm_id": "legacy", "accepted": True})
    assert result.status_code == (403 if {"session_id", "user_id"} & overrides.keys() else 400)
    with SessionLocal() as db:
        assert db.get(ChatApproval, "legacy") is None
        assert db.scalar(select(func.count()).select_from(ChatMessage)) == 0
