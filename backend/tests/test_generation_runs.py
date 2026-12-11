"""对话出题路径的台账验收；模型、缓存与资料均为合成隔离数据。"""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api import chat
from app.db import SessionLocal
from app.models import Document, GenerationBatch, OpsRun, Question as SavedQuestion
from app.models.base import new_id
from app.models.ops_run import RunEntrypoint
from app.schemas.question import OriginalPartialItem, Question, QuestionType
from app.services import generation, question_review
from app.services.generation_lifecycle import GenerationRun, mark_active_unknown
from app.services.ops_runs import RunLedger
from app.services.rag import llm, question_gen, slots
from app.services.rag.original_source import SourceExercise
from conftest import create_bank, fake_question_chat_json
from sdk_model_support import question_strategy_state


@pytest.fixture
def resources(client, teacher, monkeypatch):
    bank = create_bank(client, teacher)
    owner = client.get("/api/auth/me", headers=teacher).json()["user"]["id"]
    with SessionLocal.begin() as db:
        doc = Document(id=new_id("doc"), bank_id=bank["id"], name="synthetic.md", format="MD",
                       size_bytes=1, storage_path="synthetic-unused.md", status="ready",
                       uploader_id=owner)
        db.add(doc)
    client.put("/api/users/me/model-settings", headers=teacher,
               json={"deepseek_api_key": "fake-key-for-isolated-run-tests"})
    session_id = client.post("/api/chat/sessions", headers=teacher, json={
        "bank_id": bank["id"], "document_id": doc.id,
    }).json()["session_id"]

    def fake_generate(*args, **kwargs):
        data = fake_question_chat_json([{"content": "必须严格为 single；数量：2"}])
        count = sum(item.count for item in args[0].types)
        parent = SourceExercise(
            kind=QuestionType.single, stem="选择函数 $f(x)=x^2$ 的导数。", options=[],
            item=OriginalPartialItem(excerpt="选择函数 $f(x)=x^2$ 的导数。"),
        )
        return [question_gen.QuestionWithParent.from_parent(Question.model_validate({
            **item, "classification": "variant", "source_mode": args[0].source_mode,
        }), parent) for item in data["questions"][:count]]

    monkeypatch.setattr(question_gen, "generate_questions", fake_generate)
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": "generate", "confidence": "high",
    })
    return dict(bank_id=bank["id"], document_id=doc.id, owner=owner, session_id=session_id)


def body(resources):
    return dict(bank_id=resources["bank_id"], document_id=resources["document_id"],
                types=[{"type": "single", "count": 2}], difficulty="中", scope="导数",
                source_mode="variant_data")


def records():
    with SessionLocal() as db:
        return db.scalars(select(OpsRun).order_by(OpsRun.accepted_at)).all()


def post_chat(client, teacher, resources, **extra):
    return client.post(f"/api/chat/sessions/{resources['session_id']}/messages", headers=teacher,
                       json={"message": "出两道导数选择题，改数据，中等难度", **extra})


@pytest.mark.parametrize("exception,code", [
    (llm.LLMError("synthetic-private-error"), "MODEL_ERROR"),
    pytest.param(None, "NEED_CONFIRM", id="exception1-NEED_CONFIRM"),
    (ValueError("synthetic-private-error"), "GENERATION_ERROR"),
    (RuntimeError("synthetic-private-error"), "EXECUTION_ERROR"),
])
def test_confirmed_execution_errors_use_safe_classification(
    client, teacher, resources, sdk_model, monkeypatch, exception, code,
):
    extra = {}
    if exception is None:
        monkeypatch.setattr(question_gen, "generate_questions",
                            lambda *a, **kw: question_gen.OriginalCandidates(has_source=True))
        sdk_model.on_tool("request_questions", lambda _: {"requirements": {
            "types": [{"type": "single", "count": 2, "difficulty": "中"}],
            "scope": "导数", "source_mode": "original",
        }})
        extra["message"] = "出两道中等导数单选题，只取教材原题"
    else:
        def reject(*args, **kwargs):
            raise exception

        monkeypatch.setattr(question_gen, "generate_questions", reject)
    with TestClient(client.app, raise_server_exceptions=False) as http:
        response = post_chat(http, teacher, resources, **extra)
    assert response.status_code == (500 if code == "EXECUTION_ERROR" else 200)
    assert "synthetic-private-error" not in response.text
    if code == "NEED_CONFIRM":
        group, = response.json()["original_shortage"]["groups"]
        assert (group["type"], group["requested"], group["available"]) == ("single", 2, 0)
    row, = records()
    assert row.status == "failed" and row.error_code == code
    assert row.delivered_count == 0 and row.batch_id is None
    assert row.started_at is not None and row.finished_at is not None


def test_text_generation_model_failure_can_retry_original_message(
    client, teacher, resources, monkeypatch,
):
    failed_id, retry_id = str(uuid4()), str(uuid4())
    generate = question_gen.generate_questions

    def reject(*args, **kwargs):
        raise llm.LLMError("synthetic-private-error")

    monkeypatch.setattr(question_gen, "generate_questions", reject)
    failed = post_chat(client, teacher, resources, request_id=failed_id)
    assert failed.status_code == 200
    failure = failed.json()
    assert failure["error"]["code"] == "MODEL_ERROR"
    assert failure["batch_id"] is None
    assert "synthetic-private-error" not in failed.text
    base = f"/api/chat/sessions/{resources['session_id']}"
    receipt = client.get(f"{base}/requests/{failed_id}", headers=teacher).json()
    assert receipt["status"] == "failed"
    retryable, = client.get(base, headers=teacher).json()["retryable_requests"]
    original_id = failure["user_message"]["id"]
    assert retryable["user_message_id"] == original_id
    assert retryable["request_id"] == failed_id

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    retried = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": retry_id, "retry_of": failed_id,
    })
    assert retried.status_code == 200
    assert retried.json()["batch_id"]
    detail = client.get(base, headers=teacher).json()
    assert detail["retryable_requests"] == []
    assert [message["id"] for message in detail["messages"] if message["role"] == "user"] == [
        original_id,
    ]


def test_zero_review_result_returns_rejections_to_strategy_and_exhausts_budget(
    client, teacher, resources, sdk_model, monkeypatch,
):
    from collections import Counter

    def reject(_db, _user, candidates, *_args, **_kwargs):
        stats = question_review.ReviewStats()
        for question in candidates:
            key = (question.type, question.difficulty)
            stats.rejections.setdefault(key, Counter())["题设不足"] += 1
        return [], stats

    monkeypatch.setattr(question_review, "review_questions", reject)
    response = post_chat(client, teacher, resources)
    assert response.status_code == 200
    result = response.json()
    assert not result["done"] and result["questions"] == [] and result["batch_id"] is None
    assert "预算" in result["reply"]
    assert result["delivery_status"] == "budget_exhausted"
    feedback = [question_strategy_state(call) for call in sdk_model.calls
                if "question_strategy_step" in call.tools]
    assert feedback[0]["approved"] == [] and feedback[0]["missing"] == 2
    exhausted = feedback[-1]
    assert exhausted["approved"] == [] and exhausted["missing"] == 2
    group, = exhausted["groups"]
    assert group["remaining_generations"] == 0
    assert group["rejections"]["题设不足"] > 0
    row, = records()
    assert row.requested_count == 2 and row.delivered_count == 0
    assert row.status == "failed" and row.error_code == "GENERATION_ERROR"


@pytest.mark.parametrize("stage,expected", [
    ("before_commit", "failed"), ("commit_error", "unknown"), ("ack_lost", "completed"),
])
def test_batch_transaction_rollback_and_uncertain_commit(
    client, teacher, resources, monkeypatch, stage, expected,
):
    original_complete = GenerationRun.complete_in_transaction
    original_commit = Session.commit

    def prepare(self, db, batch_id):
        original_complete(self, db, batch_id)
        if stage == "before_commit":
            raise SQLAlchemyError("synthetic flush failure")
        db.info["synthetic_commit_failure"] = True

    def commit(db):
        if db.info.pop("synthetic_commit_failure", False):
            if stage == "ack_lost":
                original_commit(db)
            raise SQLAlchemyError("synthetic commit failure")
        return original_commit(db)

    monkeypatch.setattr(GenerationRun, "complete_in_transaction", prepare)
    monkeypatch.setattr(Session, "commit", commit)
    response = post_chat(client, teacher, resources)
    assert response.status_code == 503
    row, = records()
    assert row.status == expected
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(GenerationBatch)) == (
            1 if stage == "ack_lost" else 0
        )
        assert db.scalar(select(func.count()).select_from(SavedQuestion)) == (
            2 if stage == "ack_lost" else 0
        )
    if expected == "unknown":
        assert row.finished_at is None and row.delivered_count is None


def test_chat_reply_write_failure_rolls_back_batch_and_ledger(client, teacher, resources):
    from app.models import ChatMessage

    def reject_assistant(_mapper, _connection, target):
        if target.role == "assistant":
            raise SQLAlchemyError("synthetic reply failure")

    event.listen(ChatMessage, "before_insert", reject_assistant)
    try:
        assert post_chat(client, teacher, resources).status_code == 503
    finally:
        event.remove(ChatMessage, "before_insert", reject_assistant)
    row, = records()
    assert row.status == "failed" and row.error_code == "PERSISTENCE_ERROR"
    assert row.delivered_count == 0 and row.batch_id is None
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(GenerationBatch)) == 0
        assert db.scalar(select(func.count()).select_from(SavedQuestion)) == 0
        assert db.scalar(select(func.count()).select_from(ChatMessage)) == 0


@pytest.mark.parametrize("phase", ["generation", "review"])
def test_pause_request_is_not_terminal_until_executor_acknowledges(
    client, teacher, resources, monkeypatch, phase,
):
    def request_pause():
        response = client.post(f"/api/chat/sessions/{resources['session_id']}/cancel",
                               headers=teacher)
        assert response.status_code == 202
        assert records()[0].status == "running"

    if phase == "generation":
        original = question_gen.generate_questions

        def generate(*args, **kwargs):
            request_pause()
            return original(*args, **kwargs)

        monkeypatch.setattr(question_gen, "generate_questions", generate)
    else:
        def review(db, user_id, questions, *args, **kwargs):
            request_pause()
            kwargs["progress"](80, "synthetic review")
            return questions, question_review.ReviewStats()

        monkeypatch.setattr(question_review, "review_questions", review)
    response = post_chat(client, teacher, resources)
    assert response.status_code == 200
    assert "暂停" in response.json()["reply"]
    assert response.json()["questions"] == [] and response.json()["batch_id"] is None
    row, = records()
    assert row.status == "canceled" and row.error_code == "USER_CANCELED"


def test_overlapping_turn_is_rejected_after_ownership_check(
    client, teacher, student, resources,
):
    with SessionLocal() as db:
        chat._begin_run(db, resources["session_id"], resources["owner"])
    response = post_chat(client, teacher, resources)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "CHAT_BUSY"
    assert post_chat(client, student, resources).status_code == 404
    assert records() == []
    assert client.post(
        f"/api/chat/sessions/{resources['session_id']}/cancel", headers=teacher,
    ).status_code == 202
    assert post_chat(client, teacher, resources).status_code == 200


@pytest.mark.parametrize("kind", ["missing", "switch", "qa", "data", "mismatch"])
def test_non_generation_messages_never_create_runs(client, teacher, resources, monkeypatch, kind):
    extra = {}
    if kind == "missing":
        extra = {"message": "请出题"}
        monkeypatch.setattr(slots, "chat_json", lambda *a, **k: {
            "clarification": "请明确出题的知识范围。",
        })
    elif kind == "switch":
        extra = dict(mode="creative", switch_only=True)
    elif kind in {"qa", "data"}:
        from app.services.rag.skills import ChatSkill

        monkeypatch.setattr(chat, "get_skill", lambda mode: ChatSkill(
            mode, mode, lambda ctx: {"reply": "synthetic reply", "done": True},
        ))
        extra = dict(mode=kind)
        monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
            "intent": kind, "confidence": "high",
        })
    else:
        monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
            "intent": "qa", "confidence": "high",
        })
    response = post_chat(client, teacher, resources, **extra)
    assert response.status_code == 200, response.text
    if kind == "missing":
        result = response.json()
        assert "请明确出题的知识范围" in result["reply"]
        assert not result["done"] and result["questions"] == [] and not result.get("error")
    if kind == "mismatch":
        result = response.json()
        assert result["kind"] == "mode_mismatch"
        assert result["suggested_template"] == "qa"
    assert records() == []


@pytest.mark.parametrize("mode", ["generate", "creative"])
def test_same_session_multiple_actual_generations_have_distinct_runs(
    client, teacher, resources, monkeypatch, mode,
):
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": mode, "confidence": "high",
    })
    for _ in range(2):
        assert post_chat(client, teacher, resources, mode=mode).status_code == 200
    rows = records()
    assert len(rows) == 2 and rows[0].run_id != rows[1].run_id
    assert all(row.status == "completed" and row.session_id == resources["session_id"]
               for row in rows)
    assert all(row.requested_count == row.delivered_count == 2 for row in rows)
    assert rows[0].batch_id != rows[1].batch_id


def test_interrupt_and_shutdown_only_mark_current_process_runs(resources):
    params = generation.build_params_from_slots(
        body(resources), resources["bank_id"], resources["document_id"],
    )
    run = GenerationRun(RunEntrypoint.CONVERSATION, resources["owner"],
                        resources["bank_id"], resources["document_id"],
                        session_id=resources["session_id"])
    with pytest.raises(KeyboardInterrupt), run.observe():
        run.begin(params)
        raise KeyboardInterrupt
    interrupted = records()[0]
    assert interrupted.status == "unknown" and interrupted.error_code == "EXECUTION_INTERRUPTED"
    pending = GenerationRun(RunEntrypoint.CONVERSATION, resources["owner"],
                            resources["bank_id"], resources["document_id"],
                            session_id=resources["session_id"])
    pending.accept(params)
    historical_id = RunLedger().accept(
        entrypoint=RunEntrypoint.PARAMETERIZED, owner_user_id=resources["owner"],
        bank_id=resources["bank_id"], document_id=resources["document_id"], requested_count=2,
    )
    mark_active_unknown()
    with SessionLocal() as db:
        assert db.get(OpsRun, pending.run_id).status == "unknown"
        assert db.get(OpsRun, historical_id).status == "accepted"
