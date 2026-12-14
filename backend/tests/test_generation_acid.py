"""出题与对话的 SQL 权威、取消和事务边界回归。"""
import json
from types import SimpleNamespace

import pytest
from redis.exceptions import RedisError
from sqlalchemy import event

from app.api import chat
from app.db import SessionLocal
from app.errors import AppError
from app.models import ChatMessage, ChatSession, Document, GenerationBatch
from app.models import Question as QuestionRow
from app.models.base import new_id
from app.schemas.question import Question
from app.services import cache, generation, question_review
from app.services.rag import question_gen
from conftest import create_bank


def resources(client, teacher, db):
    """只建立 SQL ready 文档，所有模型与 Redis 均由公共夹具隔离。"""
    bank = create_bank(client, teacher)
    user_id = client.get("/api/auth/me", headers=teacher).json()["user"]["id"]
    doc = Document(
        id=new_id("doc"), bank_id=bank["id"], name="事务测试.md", format="MD",
        size_bytes=1, storage_path="fake-test-only.md", status="ready", uploader_id=user_id,
    )
    db.add(doc)
    db.commit()
    client.put("/api/users/me/model-settings", headers=teacher,
               json={"deepseek_api_key": "fake-acid-test-key"})
    body = {
        "bank_id": bank["id"], "document_id": doc.id,
        "types": [{"type": "single", "count": 1}], "difficulty": "中",
        "scope": "导数", "source_mode": "variant_data",
    }
    return user_id, body


def session_for(client, teacher, body):
    response = client.post("/api/chat/sessions", headers=teacher, json={
        "bank_id": body["bank_id"], "document_id": body["document_id"],
    })
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def test_canceled_chat_never_persists_turn(client, teacher, db, monkeypatch):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)

    def run(ctx):
        canceled = client.post(f"/api/chat/sessions/{session_id}/cancel", headers=teacher)
        assert canceled.status_code == 202
        return {"reply": "不应写入", "done": True, "slot_state": {"scope": "错误更新"}}

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": "generate", "confidence": "high",
    })
    monkeypatch.setattr(chat, "get_skill", lambda mode: SimpleNamespace(run=run))
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "出题"})
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.query(ChatMessage).filter_by(session_id=session_id).count() == 0
    assert db.query(GenerationBatch).count() == 0
    assert json.loads(db.get(ChatSession, session_id).slot_state_json or "{}") == {}


def one_question():
    return Question(type="single", score=5, difficulty="中", stem="导数事务测试题",
                    options=[{"label": "A", "text": "1"}, {"label": "B", "text": "2"}],
                    answer="A", analysis="测试解析", knowledgePoint="导数", classification="variant")


def fake_chat(monkeypatch, hook=None):
    def run(ctx):
        if hook:
            hook(ctx)
        state = {"scope": "导数", "difficulty": "中", "source_mode": "variant_data",
                 "types": [{"type": "single", "count": 1}]}
        params = generation.build_params_from_slots(
            state, ctx.session.bank_id, ctx.session.document_id,
        )
        ctx.on_generate(params)
        return {"reply": "", "done": False, "generation_ready": True,
                "generation_params": params, "slot_state": state, "questions": []}

    monkeypatch.setattr(question_gen, "generate_questions", lambda *a, **k: [one_question()])
    monkeypatch.setattr(question_review, "review_questions", lambda db, user, pool, *a, **k: (
        pool, question_review.ReviewStats(solved=len(pool)),
    ))

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": "generate", "confidence": "high",
    })
    monkeypatch.setattr(chat, "get_skill", lambda mode: SimpleNamespace(run=run))


def test_persist_batch_commit_false_defers_visibility_and_rollback(client, teacher, db):
    user_id, body = resources(client, teacher, db)
    params = generation.build_params_from_slots(body, body["bank_id"], body["document_id"])
    batch = generation.persist_batch(
        db, user_id, body["bank_id"], body["document_id"], "parametric", params, None,
        [one_question()], commit=False,
    )
    with SessionLocal() as other:
        assert other.get(GenerationBatch, batch.id) is None
    db.rollback()
    assert db.query(GenerationBatch).count() == db.query(QuestionRow).count() == 0


def test_chat_uses_sql_slots_mode_and_pending_even_with_stale_redis(client, teacher, db, monkeypatch):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    s = db.get(ChatSession, session_id)
    s.slot_state_json = json.dumps({"scope": "SQL范围"})
    s.mode = "qa"
    s.pending_message = "SQL待续内容"
    s.pending_images_json = "[]"
    db.commit()
    cache.get_redis().hset(chat._slot_key(session_id), mapping={
        "slot_state": json.dumps({"scope": "错误Redis范围"}), "mode": "data",
        "pending_message": "错误Redis请求",
    })
    seen = []

    def run(ctx):
        seen.append((ctx.message, ctx.slot_state))
        return {"reply": "完成", "done": True}

    monkeypatch.setattr(chat, "get_skill", lambda mode: SimpleNamespace(run=run))
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": "qa", "confidence": "high",
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "切换", "mode": "qa", "switch_only": True})
    assert response.status_code == 200, response.text
    assert seen == [("SQL待续内容", {"scope": "SQL范围"})]
    db.expire_all()
    assert db.get(ChatSession, session_id).pending_message is None
    assert db.get(ChatSession, session_id).mode == "qa"


def test_cancel_old_run_then_start_new_does_not_revive_old_run(client, teacher, db, monkeypatch):
    user_id, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    old = chat._begin_run(db, session_id, user_id)
    old_run = old.run_id
    assert client.post(f"/api/chat/sessions/{session_id}/cancel", headers=teacher).status_code == 202
    new = chat._begin_run(db, session_id, user_id)
    assert new.run_id != old_run
    assert new.canceled_run_id == old_run
    assert chat._is_canceled(session_id, old_run)
    assert not chat._is_canceled(session_id, new.run_id)
    chat._end_failed_run(session_id, old_run)
    db.expire_all()
    assert db.get(ChatSession, session_id).run_status == "running"
    with pytest.raises(AppError) as caught:
        chat._begin_run(db, session_id, user_id)
    assert caught.value.code == "CHAT_BUSY"


def test_review_has_no_pending_writes_and_cancel_prevents_entire_turn(
    client, teacher, db, monkeypatch,
):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    fake_chat(monkeypatch)
    reviewed = []

    def review(review_db, user_id, questions, *args, **kwargs):
        reviewed.extend(questions)
        assert not review_db.new and not review_db.dirty
        assert client.post(f"/api/chat/sessions/{session_id}/cancel", headers=teacher).status_code == 202
        return questions, question_review.ReviewStats()

    monkeypatch.setattr(question_review, "review_questions", review)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "出题"})
    assert response.status_code == 200, response.text
    assert response.json()["questions"] == []
    assert len(reviewed) == 1
    db.expire_all()
    assert db.query(ChatMessage).count() == db.query(GenerationBatch).count() == 0


def test_chat_commit_failure_rolls_back_batch_messages_and_slots(client, teacher, db, monkeypatch):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    fake_chat(monkeypatch)

    def reject_assistant(mapper, connection, target):
        if target.role == "assistant":
            assert connection.execute(GenerationBatch.__table__.select()).first() is not None
            raise RuntimeError("fake-assistant-write-failure")

    event.listen(ChatMessage, "before_insert", reject_assistant)
    try:
        with pytest.raises(RuntimeError, match="fake-assistant-write-failure"):
            client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                        json={"message": "出题"})
    finally:
        event.remove(ChatMessage, "before_insert", reject_assistant)
    db.expire_all()
    assert db.query(ChatMessage).count() == db.query(GenerationBatch).count() == 0
    assert db.query(QuestionRow).count() == 0
    assert json.loads(db.get(ChatSession, session_id).slot_state_json) == {}
    assert db.get(ChatSession, session_id).run_status == "failed"


def test_canceled_old_response_cannot_overwrite_new_completed_turn(client, teacher, db, monkeypatch):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    endpoint = f"/api/chat/sessions/{session_id}/messages"
    seen_runs = []

    def supersede(ctx):
        with SessionLocal() as other:
            seen_runs.append(other.get(ChatSession, session_id).run_id)
        if len(seen_runs) == 1:
            assert client.post(f"/api/chat/sessions/{session_id}/cancel", headers=teacher).status_code == 202
            newer = client.post(endpoint, headers=teacher, json={"message": "新一轮"})
            assert newer.status_code == 409
            assert newer.json()["detail"]["code"] == "CHAT_BUSY"

    fake_chat(monkeypatch, supersede)
    older = client.post(endpoint, headers=teacher, json={"message": "被取消的旧一轮"})
    assert older.status_code == 200 and older.json()["batch_id"] is None
    assert older.json()["questions"] == []
    newer = client.post(endpoint, headers=teacher, json={"message": "新一轮"})
    assert newer.status_code == 200 and newer.json()["batch_id"]
    db.expire_all()
    assert db.query(GenerationBatch).count() == db.query(QuestionRow).count() == 1
    messages = db.query(ChatMessage).filter_by(session_id=session_id).all()
    assert len(messages) == 2 and messages[0].content == "新一轮"
    session = db.get(ChatSession, session_id)
    assert session.run_id == seen_runs[1] and session.canceled_run_id == seen_runs[0]
    assert session.run_status == "done"


def test_successful_chat_results_remain_readable_with_sql_state(client, teacher, db, monkeypatch):
    user_id, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    fake_chat(monkeypatch)

    def unavailable():
        raise RedisError("fake-redis-unavailable")

    monkeypatch.setattr(cache, "get_redis", unavailable)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "出题"})
    assert response.status_code == 200, response.text
    assert response.json()["delivery_status"] == "complete"
    batch_id = response.json()["batch_id"]
    assert len(response.json()["questions"]) == 1
    db.expire_all()
    assert db.query(GenerationBatch).filter_by(id=batch_id, user_id=user_id).count() == 1
    assert db.query(QuestionRow).filter_by(batch_id=batch_id).count() == 1
    assert db.query(ChatMessage).filter_by(session_id=session_id).count() == 2
    assert db.get(ChatSession, session_id).run_status == "done"
    assert json.loads(db.get(ChatSession, session_id).slot_state_json)["scope"] == "导数"


def test_chat_final_write_rejects_deleted_document(client, teacher, db, monkeypatch):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)

    def remove(*args):
        with SessionLocal() as other:
            other.delete(other.get(Document, body["document_id"]))
            other.commit()

    fake_chat(monkeypatch, remove)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "出题"})
    assert response.status_code == 404, response.text
    db.expire_all()
    assert db.query(GenerationBatch).count() == db.query(ChatMessage).count() == 0
