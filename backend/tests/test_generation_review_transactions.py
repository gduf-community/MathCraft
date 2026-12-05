"""审核连接释放和取消目标运行的确定性并发回归。"""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import sessionmaker

from app.api import chat
from app.db import Base, SessionLocal
from app.models import Bank, ChatSession, Document, DocumentChunk, User
from app.models.base import new_id
from app.schemas.question import GenerateParams, Question, TypeCount
from app.services import generation, question_dedup, question_review
from app.services.rag import embeddings, llm
from app.services.rag.prompts import HYDE_SYSTEM
from app.services.question_review import _review_json as real_review_json
from app.services.question_review import review_questions as real_review
from conftest import create_bank
from test_generation_acid import resources, session_for
from test_question_review import _review_json


def review_params():
    return GenerateParams(kb_id="fake-bank", doc_id="fake-doc", difficulty="中",
                          types=[TypeCount(type="single", count=1)])


def review_question():
    return Question(type="single", score=5, difficulty="中", stem="审核连接释放测试题",
                    options=[], answer="A", analysis="测试解析")


def stub_review_models(monkeypatch):
    monkeypatch.setattr(
        question_review, "_drop_duplicates", lambda questions, corpus, **kwargs: (questions, []),
    )
    monkeypatch.setattr(question_review, "_check_candidate", lambda *a, **k: None)


def test_fifteen_reviews_leave_pool_connections_for_progress(tmp_path, monkeypatch):
    """全部审核完成语料查询后，同时另开进度 Session，不能耗尽 15 个连接。"""
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'review-pool.db').as_posix()}",
        connect_args={"check_same_thread": False}, pool_size=15, max_overflow=0,
        pool_timeout=0.3,
    )
    factory = sessionmaker(bind=engine, autoflush=False)
    Base.metadata.create_all(engine)
    ready = Barrier(15)
    stub_review_models(monkeypatch)

    def run(_):
        with factory() as review_db:
            def progress(percent, stage):
                if percent == 78:
                    ready.wait(timeout=10)
                with factory() as progress_db:
                    assert progress_db.scalar(select(1)) == 1

            result, _stats = real_review(
                review_db, "fake-owner", [review_question()], review_params(), "fake.md",
                "fake-review-key", progress=progress,
            )
            return len(result)

    try:
        with ThreadPoolExecutor(max_workers=15) as pool:
            assert list(pool.map(run, range(15))) == [1] * 15
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("deduplicate", [True, False], ids=["internal", "shared"])
@pytest.mark.parametrize("change", ["new", "dirty", "deleted", "flushed"])
def test_review_refuses_business_transaction_without_rolling_it_back(
    client, teacher, db, monkeypatch, change, deduplicate,
):
    bank = create_bank(client, teacher)
    row = db.get(Bank, bank["id"])
    if change == "new":
        row = Bank(id=new_id("bank"), name="待提交记录", code=new_id("TEST"),
                   creator_id=row.creator_id)
        db.add(row)
    elif change == "deleted":
        db.delete(row)
    else:
        row.name = "待提交更新"
        if change == "flushed":
            db.flush()
    row_id = row.id
    check_candidate = Mock()
    monkeypatch.setattr(question_review, "_check_candidate", check_candidate)
    with pytest.raises(InvalidRequestError, match="transaction"):
        real_review(db, "fake-owner", [review_question()], review_params(), "fake.md",
                    "fake-key", deduplicate=deduplicate)
    check_candidate.assert_not_called()
    assert db.in_transaction()
    db.commit()
    with SessionLocal() as other:
        persisted = other.get(Bank, row_id)
        if change == "deleted":
            assert persisted is None
        else:
            assert persisted.name == ("待提交记录" if change == "new" else "待提交更新")


def test_old_cancel_does_not_cancel_run_started_after_its_read(
    client, teacher, db, monkeypatch,
):
    user_id, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    old_run = chat._begin_run(db, session_id, user_id).run_id
    successor = []
    with SessionLocal() as cancel_db:
        user = cancel_db.get(User, user_id)
        original_rollback = cancel_db.rollback

        def finish_a_and_start_b():
            original_rollback()
            with SessionLocal() as other:
                other.get(ChatSession, session_id).run_status = "done"
                other.commit()
                successor.append(chat._begin_run(other, session_id, user_id).run_id)

        monkeypatch.setattr(cancel_db, "rollback", finish_a_and_start_b)
        assert chat.cancel_generation(session_id, user=user, db=cancel_db) == {"canceled": True}
    with SessionLocal() as other:
        session = other.get(ChatSession, session_id)
        assert successor and successor[0] != old_run
        assert session.run_id == successor[0]
        assert session.run_status == "running"
        assert session.canceled_run_id != successor[0]


def _publish_parent(db, body):
    doc = db.get(Document, body["document_id"])
    doc.original_version = "source-v1"
    text = "# 导数\n## 单选题\n1. 水池每分钟匀速注水 3 升，问水量对时间的导数是多少？\nA. 1 B. 2 C. 3 D. 4"
    chunk = DocumentChunk(
        id=new_id("chunk"), document_id=doc.id, bank_id=doc.bank_id, source_version="source-v1",
        has_original=True, has_simplified=False, chunk_index=0, paragraph=1,
        text=text, tokens="导数", char_count=len(text),
    )
    db.add(chunk)
    db.commit()
    return chunk.id


def test_chat_generation_releases_review_transaction_before_models(
    client, teacher, db, monkeypatch, sdk_model,
):
    _, body = resources(client, teacher, db)
    chunk_id = _publish_parent(db, body)
    session_id = session_for(client, teacher, body)
    options = [{"label": label, "text": text} for label, text in zip("ABCD", ("6", "12", "18", "24"))]
    body["existing_questions"] = [{"type": "single", "stem": "比较两个数的大小。", "options": options}]

    validate = Mock(wraps=generation.validate_resources)
    corpus = Mock(wraps=question_dedup._load_corpus)
    monkeypatch.setattr(generation, "validate_resources", validate)
    monkeypatch.setattr(question_dedup, "_load_corpus", corpus)
    monkeypatch.setattr(question_review, "review_questions", real_review)
    observations = []

    def observe(stage):
        # 记录真实请求、任务和审核使用的 Session；在请求结束后断言，避免异常被模型降级捕获。
        sessions = {call.args[0] for call in validate.call_args_list + corpus.call_args_list}
        released = bool(sessions) and all(not session.in_transaction() for session in sessions)
        observations.append((stage, released))

    def requirements(_):
        observe("sdk")
        fields = ("scope", "types", "difficulty", "source_mode")
        return {"requirements": {field: body[field] for field in fields}}

    def generate(messages, **kwargs):
        observe("generate")
        assert "匀速注水 3 升" in messages[-1]["content"]
        question = {"type": "single", "options": options,
                    "stem": "水池每分钟匀速注水 18 升，问水量对时间的导数是多少？"}
        yield json.dumps({"questions": [question]})

    def model_json(messages, **kwargs):
        system = messages[0]["content"]
        if "is_variant" in system:
            observe("variant")
            return {"is_variant": True}
        if "数学解题专家" in system:
            observe("solve")
            return {"status": "solved", "answer": "18", "evidence": "匀速注水的变化率为 18。"}
        if "数学阅卷讲评老师" in system:
            observe("explain")
            return {"analysis": "水量随时间均匀增加，每分钟增加 18 升，故导数为 18。", "conclusion": "18"}
        if "duplicate_index" in system:
            observe("dedup")
            return {"verdict": "distinct"}
        pytest.fail(f"未预期的模型请求：{system[:40]}")

    def model_text(messages, **kwargs):
        if "独立数学审题人" in messages[0]["content"]:
            observe("judge")
            return _review_json({**dict.fromkeys(question_review._SCORE_KEYS, 2), "unique": 5})
        assert messages[0]["content"] == HYDE_SYSTEM
        observe("hyde")
        return "导数描述水量的瞬时变化率。"

    shadow_result = {"tier": "低", "evidence": "匀速注水的变化率可直接从题面读取。"}
    default_review_json = question_review._review_json

    def review_json(messages: list[dict], *args, **kwargs) -> dict:
        if messages and messages[0]["content"] == question_review.BLIND_DIFFICULTY_PROMPT:
            return real_review_json(messages, *args, **kwargs)
        return default_review_json(messages, *args, **kwargs)

    def blind_review(_) -> str:
        observe("shadow_judge")
        return json.dumps(shadow_result, ensure_ascii=False)

    def embed(texts):
        observe("embed")
        return [[1.0] for _ in texts]

    sdk_model.on_tool("request_questions", requirements)
    sdk_model.on_reply(question_review.BLIND_DIFFICULTY_PROMPT, blind_review)
    monkeypatch.setattr(question_review, "_review_json", review_json)
    monkeypatch.setattr(llm, "chat_stream", generate)
    monkeypatch.setattr(llm, "chat_json", model_json)
    monkeypatch.setattr(llm, "chat_text", model_text)
    monkeypatch.setattr(embeddings, "embed_texts", embed)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher, json={
        "message": "按导数母题改数据，出一道中等单选题", "mode": "generate",
        "existing_questions": body["existing_questions"],
    })
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["done"] and payload["batch_id"], payload
    assert len(payload["questions"]) == 1, payload
    question, = payload["questions"]
    assert question["classification"] == "variant" and question["answer"] == "C"
    assert question["provenance"]["chunk_ids"] == [chunk_id]
    assert question["difficultyReview"]["shadow"] == {"version": "blind-v1", **shadow_result}
    corpus.assert_called_once()
    expected = {
        "generate", "variant", "solve", "explain", "judge", "embed", "dedup", "sdk", "shadow_judge",
    }
    assert expected <= {stage for stage, _ in observations}
    assert [stage for stage, released in observations if not released] == []
