"""附件从 HTTP 上传到回复、重试与删除的生命周期。"""
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pymupdf
import pytest
from docx import Document
from PIL import Image
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api import chat
from app.db import SessionLocal
from app.models import ChatAttachment, ChatMessage, ChatRequest
from app.models.base import new_id
from app.services import chat_attachments
from app.services.rag import llm, qa
from app.services.rag.llm import LLMError
from test_generation_runs import resources as resources


def _session_url(resources):
    return f"/api/chat/sessions/{resources['session_id']}"


def _send(client, headers, base, request_id, files, message="请解答资料中的数学问题", mode="qa"):
    return client.post(
        f"{base}/messages", headers=headers, files=files,
        data={"payload": json.dumps({
            "request_id": request_id, "message": message, "mode": mode,
        })},
    )


def _png():
    data = io.BytesIO()
    Image.new("RGB", (2, 2), "white").save(data, format="PNG")
    return data.getvalue()


def _markup(name="参考.md", content=b"# Training notes\n\nPolynomial factors"):
    return ("files", (name, content, "text/markdown"))


def _intent(monkeypatch, mode):
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": mode, "confidence": "high", "reason": "测试意图",
    })


def test_mixed_attachments_reach_same_model_and_download_unchanged(
    client, teacher, student, resources, monkeypatch,
):
    _intent(monkeypatch, "qa")
    seen = []

    def model(messages, **_kwargs):
        seen.append(messages[-1]["content"])
        return {"answer": "附件问答已完成", "related": True}

    monkeypatch.setattr(qa, "retrieve_for_generation", lambda *a, **kw: [])
    monkeypatch.setattr(qa, "answer_with_sdk", model)
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((60, 60), "Quadratic formula")
        pdf_data = pdf.tobytes()
    docx = Document()
    docx.add_paragraph("Factorization")
    docx.add_table(rows=1, cols=1).cell(0, 0).text = "Difference of squares"
    word = io.BytesIO()
    docx.save(word)
    image = _png()
    files = [
        ("files", ("参考.pdf", pdf_data, "application/pdf")),
        ("files", ("截图.png", image, "image/png")),
        ("files", ("笔记.docx", word.getvalue(), "application/octet-stream")),
        _markup(),
    ]
    base, request_id = _session_url(resources), str(uuid4())
    result = _send(client, teacher, base, request_id, files)
    assert result.status_code == 200, result.text
    reply = result.json()
    content, image_part = seen[0]
    for text in ("请解答资料中的数学问题", "Quadratic formula", "Factorization",
                 "Difference of squares", "# Training notes"):
        assert text in content["text"]
    assert image_part["image_url"].startswith("data:image/png;base64,")
    recorded = reply["user_message"]
    assert [item["filename"] for item in recorded["attachments"]] == [file[1][0] for file in files]
    assert _send(client, teacher, base, request_id, files).json() == reply
    assert len(seen) == 1
    history = client.get(base, headers=teacher).json()["messages"]
    assert len(history) == 2
    assert history[0] == recorded
    with SessionLocal() as db:
        session = db.get(chat.ChatSession, resources["session_id"])
        assert session
        create = client.post("/api/chat/sessions", headers=teacher, json={
            "bank_id": session.bank_id, "document_id": session.document_id,
        })
    assert create.status_code == 201, create.text
    other_id = create.json()["session_id"]
    for item, file in zip(recorded["attachments"], files, strict=True):
        download = client.get(item["download_url"], headers=teacher)
        assert download.status_code == 200, download.text
        assert download.content == file[1][1]
        assert download.headers["content-disposition"].startswith("attachment;")
        assert client.get(item["download_url"], headers=student).status_code == 404
        other_url = item["download_url"].replace(resources["session_id"], other_id)
        assert client.get(other_url, headers=teacher).status_code == 404
    originals = [chat_attachments.open_path(resources["session_id"], entry["id"])
                 for entry in recorded["attachments"]]
    assert client.delete(base, headers=teacher).status_code == 204
    assert not any(path.exists() for path in originals)
    with SessionLocal() as db:
        assert db.query(ChatAttachment).count() == 0


def test_parse_failure_is_replayable_without_committing_a_partial_message(
    client, teacher, resources, monkeypatch,
):
    _intent(monkeypatch, "qa")
    base, request_id = _session_url(resources), str(uuid4())
    good, bad = _markup(), _markup("空文档.md", b"  \n")
    result = _send(client, teacher, base, request_id, [good, bad])
    assert result.status_code == 422, result.text
    assert "空文档.md" in result.json()["detail"]["message"]
    state = client.get(f"{base}/requests/{request_id}", headers=teacher).json()
    assert state["status"] == "failed"
    assert "user_message" not in state
    assert state["error"]["code"] == result.json()["detail"]["code"]
    assert _send(client, teacher, base, request_id, [good]).json() == result.json()
    assert client.get(base, headers=teacher).json()["messages"] == []


def test_model_error_retries_the_stored_user_message(
    client, teacher, resources, monkeypatch,
):
    _intent(monkeypatch, "qa")
    monkeypatch.setattr(qa, "retrieve_for_generation", lambda *a, **kw: [])
    attempts = []

    def model(messages, **_kwargs):
        attempts.append(messages[-1]["content"])
        if len(attempts) == 2:
            raise LLMError("model unavailable")
        return {"answer": "已按附件内容回答", "related": True}

    monkeypatch.setattr(qa, "answer_with_sdk", model)
    monkeypatch.setattr(llm, "chat_json", lambda *a, **kw: {})
    base, failed, retry = _session_url(resources), str(uuid4()), str(uuid4())
    earlier = _send(client, teacher, base, str(uuid4()), [
        _markup("讲义.md", b"Prior source on derivatives"),
    ])
    assert earlier.status_code == 200, earlier.text
    first = _send(client, teacher, base, failed, [_markup()], message="请结合讲义.md 解释参考资料")
    assert first.status_code == 200, first.text
    saved = first.json()["user_message"]
    assert first.json()["error"]
    state = client.get(f"{base}/requests/{failed}", headers=teacher).json()
    assert state["status"] == "failed" and state["user_message"] == saved
    retryable, = client.get(base, headers=teacher).json()["retryable_requests"]
    assert retryable["user_message_id"] == saved["id"]
    assert retryable["request_id"] == failed
    retry_payload = {"request_id": retry, "retry_of": failed}
    resumed = client.post(f"{base}/messages", headers=teacher, json=retry_payload)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["user_message"] == saved
    assert client.post(f"{base}/messages", headers=teacher, json=retry_payload).json() == resumed.json()
    assert client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "retry_of": failed,
    }).status_code == 409
    assert len(attempts) == 3 and attempts[1] == attempts[2]
    assert "Prior source on derivatives" in attempts[2]
    restored = client.get(base, headers=teacher).json()
    assert len(restored["messages"]) == 4
    assert restored["retryable_requests"] == []


def test_attachment_retry_uses_slots_frozen_before_later_turns(
    client, teacher, resources, monkeypatch,
):
    _intent(monkeypatch, "generate")
    base = _session_url(resources)
    states = []
    original = {"types": [{"type": "single", "count": 3}]}
    newer = {"types": [{"type": "judge", "count": 5}]}

    def run(ctx):
        states.append(ctx.slot_state)
        assert all("后来一轮" not in str(entry) for entry in ctx.history)
        if len(states) == 1:
            raise LLMError("test failure before publishing")
        return {"reply": "已处理", "done": True}

    with SessionLocal() as db:
        session = db.get(chat.ChatSession, resources["session_id"])
        assert session
        session.slot_state_json = json.dumps(original)
        db.commit()
    monkeypatch.setattr(chat, "get_skill", lambda _: SimpleNamespace(run=run))
    initial = str(uuid4())
    first = _send(client, teacher, base, initial, [_markup()], mode="generate")
    assert first.status_code == 200 and first.json().get("error")
    with SessionLocal() as db:
        session = db.get(chat.ChatSession, resources["session_id"])
        assert session
        source = db.get(ChatRequest, (session.id, initial))
        assert source is not None and source.execution_finished_at is not None
        session.last_message_at = source.execution_finished_at + timedelta(seconds=1)
        db.add(ChatMessage(
            id=new_id("msg"), session_id=session.id, role="user",
            content="后来一轮的新要求", created_at=session.last_message_at,
        ))
        session.mode = "data"
        session.pending_message = "后来一轮的待处理消息"
        session.slot_state_json = json.dumps(newer)
        db.commit()

    retried = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "retry_of": initial,
    })
    assert retried.status_code == 200, retried.text
    assert states == [original, original]
    assert retried.json()["user_message"] == first.json()["user_message"]
    assert retried.json()["slot_state"] == newer
    with SessionLocal() as db:
        session = db.get(chat.ChatSession, resources["session_id"])
        assert session and session.mode == "data"
        assert session.pending_message == "后来一轮的待处理消息"


@pytest.mark.parametrize("failed_continuation", [False, True])
def test_mode_switch_reuses_original_attachments_after_reopening_history(
    client, teacher, resources, monkeypatch, failed_continuation,
):
    _intent(monkeypatch, "qa")
    monkeypatch.setattr(qa, "retrieve_for_generation", lambda *a, **kw: [])
    seen = []

    def model(messages, **_kwargs):
        seen.append(messages[-1]["content"])
        if failed_continuation and len(seen) == 1:
            raise LLMError("continuation temporarily unavailable")
        return {"answer": "读取原始附件后完成答疑", "related": True}

    monkeypatch.setattr(qa, "answer_with_sdk", model)
    base, request_id, switch_id = _session_url(resources), str(uuid4()), str(uuid4())
    first = _send(client, teacher, base, request_id, [_markup()], mode="generate")
    assert first.status_code == 200, first.text
    assert first.json()["kind"] == "mode_mismatch" and not seen
    saved = first.json()["user_message"]
    reopened = client.get(base, headers=teacher).json()
    assert reopened["messages"][0] == saved
    assert reopened["pending_mode_switch"] == "qa"
    switch_body = {"request_id": switch_id, "mode": "qa", "switch_only": True, "message": "切换"}
    switched = client.post(f"{base}/messages", headers=teacher, json=switch_body)
    assert switched.status_code == 200, switched.text
    assert switched.json()["user_message"] == saved
    assert client.post(f"{base}/messages", headers=teacher, json=switch_body).json() == switched.json()
    if failed_continuation:
        assert switched.json()["error"]
        retryable, = client.get(base, headers=teacher).json()["retryable_requests"]
        assert (retryable["user_message_id"], retryable["request_id"]) == (saved["id"], switch_id)
        retried = client.post(f"{base}/messages", headers=teacher, json={
            "request_id": str(uuid4()), "retry_of": switch_id,
        })
        assert retried.status_code == 200, retried.text
        assert retried.json()["user_message"] == saved
        assert len(seen) == 2 and seen[0] == seen[1]
    else:
        assert len(seen) == 1
    assert "# Training notes" in seen[0]
    reopened = client.get(base, headers=teacher).json()
    assert reopened["pending_mode_switch"] is None
    assert [message["role"] for message in reopened["messages"]] == [
        "user", "assistant", "assistant",
    ]


def test_delete_during_extraction_prevents_late_writeback(
    client, teacher, resources, monkeypatch,
):
    base, request_id = _session_url(resources), str(uuid4())
    entered, release = Event(), Event()
    parse = chat_attachments._extract_document

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(15)
        return parse(*args, **kwargs)

    monkeypatch.setattr(chat_attachments, "_extract_document", delayed)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(_send, client, teacher, base, request_id, [_markup()])
        try:
            assert entered.wait(15)
            assert client.delete(base, headers=teacher).status_code == 204
        finally:
            release.set()
        assert pending.result(timeout=15).json()["reply"] == chat.chat_flow.PAUSED_REPLY
    with SessionLocal() as db:
        assert db.query(ChatMessage).count() == 0
        assert db.query(ChatAttachment).count() == 0
        assert db.query(ChatRequest).count() == 0


def test_promoted_files_are_removed_when_database_commit_fails(
    client, teacher, resources, monkeypatch, tmp_path,
):
    monkeypatch.setattr(chat_attachments.settings, "chat_attachment_dir", str(tmp_path))
    commit = Session.commit

    def rejected(self):
        if any(isinstance(row, ChatAttachment) for row in self.new):
            raise SQLAlchemyError("test rollback after file promotion")
        return commit(self)

    monkeypatch.setattr(Session, "commit", rejected)
    base = _session_url(resources)
    result = _send(client, teacher, base, str(uuid4()), [_markup()])
    assert result.status_code == 503, result.text
    assert client.get(base, headers=teacher).json()["messages"] == []
    assert not any(path.is_file() for path in tmp_path.rglob("*"))
