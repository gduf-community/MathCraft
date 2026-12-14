"""附件从 HTTP 上传到回复、重试与删除的生命周期。"""
import base64
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pymupdf
import pytest
from docx import Document
from PIL import Image
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api import chat
from app.db import SessionLocal
from app.models import AuthSession, ChatAttachment, ChatMessage, ChatRequest, ChatSession, User
from app.models.base import new_id
from app.services import auth, chat_attachments
from app.services.rag import chat_attachment_context, llm, qa
from app.services.rag.llm import LLMError
from app.services.rag.question_gen import generate_questions
from test_generation_runs import resources as resources
from test_sdk_runtime_request import _completion, wire as wire


def _session_url(resources):
    return f"/api/chat/sessions/{resources['session_id']}"


def _send(client, headers, base, request_id, files, message="请解答资料中的数学问题", mode="qa"):
    return client.post(
        f"{base}/messages", headers=headers, files=files,
        data={"payload": json.dumps({
            "request_id": request_id, "message": message, "mode": mode,
        })},
    )


def _png(color="white"):
    data = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(data, format="PNG")
    return data.getvalue()


def _markup(name="参考.md", content=b"# Training notes\n\nPolynomial factors"):
    return ("files", (name, content, "text/markdown"))


def _intent(monkeypatch, mode):
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": mode, "confidence": "high", "reason": "测试意图",
    })


def _unbound(client, teacher, mode):
    response = client.post("/api/chat/sessions", headers=teacher, json={
        "source": "attachment", "mode": mode,
    })
    assert response.status_code == 201, response.text
    return _session_url(response.json())


def test_attachment_session_reuses_named_sources(client, teacher, resources, monkeypatch):
    _intent(monkeypatch, "qa")
    base = _unbound(client, teacher, "qa")
    seen = []

    def model(messages, **kwargs):
        seen.append(str(messages[-1]["content"]))
        return {"answer": "已读取", "related": True}

    monkeypatch.setattr(qa, "answer_with_sdk", model)
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *a, **kw: {})

    def ask(message):
        return client.post(f"{base}/messages", headers=teacher, json={
            "request_id": str(uuid4()), "mode": "qa", "message": message,
        })

    assert ask("解释导数").status_code == 422
    for name in ("甲", "乙"):
        files = [_markup(f"{name}.md", f"marker-{name}".encode()),
                 ("files", (f"{name}.png", _png(), "image/png"))]
        assert _send(client, teacher, base, str(uuid4()), files).is_success
    for message in ("根据甲.md和甲.png解释", "继续讲"):
        assert ask(message).json()["reply"] == "已读取"
        assert "marker-甲" in seen[-1] and "甲.png" in seen[-1]
        assert "marker-乙" not in seen[-1] and "乙.png" not in seen[-1]
    assert "没有读到" in ask("根据不存在.png解释").json()["reply"]
    assert len(seen) == 4
    for text in ("本轮只参考 A.md 答疑", "不要参考截图，根据文档回答"):
        files = [_markup("A.md"), ("files", ("B.png", _png(), "image/png"))]
        assert _send(client, teacher, base, str(uuid4()), files, message=text).is_success
        assert "Polynomial factors" in seen[-1] and "image_url" not in seen[-1]


def test_unbound_generation_saves_personal_questions(
    client, teacher, resources, monkeypatch, sdk_model,
):
    from app.models import GenerationBatch, Question
    from app.services.rag import question_gen

    monkeypatch.setattr(question_gen, "generate_questions", generate_questions)
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "compute", "count": 2, "difficulty": "中"}],
        "scope": "导数", "source_mode": "original",
    }})
    base = _unbound(client, teacher, "generate")
    response = _send(client, teacher, base, str(uuid4()), [_markup(
        "导数.md", "1. 求函数 $f(x)=x^2$ 的导数。\n2. 求函数 $g(x)=x^3$ 的导数。".encode(),
    )], message="从附件取两道导数计算原题，中等难度", mode="generate")
    assert response.status_code == 200, response.text
    assert len(response.json()["questions"]) == 2, response.text
    assert client.delete(base, headers=teacher).status_code == 204
    with SessionLocal() as db:
        rows = db.query(Question).join(GenerationBatch).filter(
            GenerationBatch.user_id == resources["owner"],
        ).all()
        assert len(rows) == 2
        assert all(q.bank_id is None and q.document_id is None for q in rows)


def test_mixed_attachments_reach_same_model_and_download_unchanged(
    client, teacher, student, resources, monkeypatch,
):
    _intent(monkeypatch, "qa")
    seen = []

    def model(messages, **_kwargs):
        seen.append(messages[-1]["content"])
        return {"answer": "附件问答已完成", "related": True}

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
    content, label, image_part = seen[0]
    assert "截图.png" in label["text"]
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


def test_generation_first_request_receives_current_documents_and_image(
    client, teacher, resources, monkeypatch, sdk_model,
):
    _intent(monkeypatch, "generate")
    clarification = "请明确本轮资料涉及的出题知识范围。"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "clarification": clarification,
    }})
    files = [_markup("条件.md", b"scope-token-19"), _markup("补充.md", b"quota-token-31"),
             ("files", ("题图.png", _png(), "image/png"))]
    response = _send(client, teacher, _session_url(resources), str(uuid4()), files,
                     message="", mode="generate")
    assert response.status_code == 200, response.text
    assert not response.json().get("error")
    assert clarification in response.json()["reply"]
    first = next(call for call in sdk_model.calls if "request_questions" in call.tools)
    content = first.input[-1]["content"]
    prompt = next(part["text"] for part in content if part["type"] == "input_text")
    assert all(token in prompt for token in ("条件.md", "scope-token-19", "补充.md", "quota-token-31"))
    image, = [part for part in content if part["type"] == "input_image"]
    assert image["image_url"].startswith("data:image/png;base64,")


@pytest.mark.parametrize("mode", ["generate", "qa"])
def test_labeled_images_and_partial_pdf_reach_first_model_and_retry(
    client, teacher, resources, monkeypatch, wire, mode,
):
    _intent(monkeypatch, mode)
    monkeypatch.setattr(llm.settings, "deepseek_base_url", "https://model.example.test/v1")
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *a, **kw: {})
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        qa.material_retrieval.MaterialHits(None, []), None,
    ))
    with SessionLocal.begin() as db:
        session = db.get(chat.ChatSession, resources["session_id"])
        session.mode = mode
        if mode == "generate":
            session.slot_state_json = json.dumps({"image_exercise": "old-stem-marker",
                                                 "screenshot_scope": "old-message"})
    red, blue = _png("red"), _png("blue")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((60, 60), "first-page-marker")
        page = pdf.new_page()
        page.insert_image(page.rect, stream=red)
        document = pdf.tobytes()
    attempts = []
    feedback = []

    def respond(_request, body):
        feedback.extend(message["content"] for message in body["messages"]
                        if message["role"] == "tool")
        names = [tool["function"]["name"] for tool in body["tools"]]
        tool = "request_questions" if mode == "generate" else "answer_from_material"
        assert tool in names
        attempts.append(body["messages"][-1]["content"])
        if len(attempts) == 1:
            return httpx.Response(503, json={"error": {"message": "temporary fixture outage"}})
        args = {"requirements": {
            "clarification": "请明确本轮图片和 PDF 涉及的出题知识范围。",
        }} if mode == "generate" else {
            "related": True, "answer": "已按本轮图片和第一页回答。", "coverage": "",
        }
        return _completion(body["model"], tool=(tool, args))

    wire(respond)
    files = [("files", ("左图.png", red, "image/png")),
             ("files", ("混合.pdf", document, "application/pdf")),
             ("files", ("右图.png", blue, "image/png"))]
    base, request_id = _session_url(resources), str(uuid4())
    first = _send(client, teacher, base, request_id, files,
                  message="不要参考上一张截图，请按本轮上传的图片和混合.pdf处理", mode=mode)
    assert first.status_code == 200 and first.json().get("error"), first.text
    retry = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "retry_of": request_id,
    })
    assert not any("validation_errors" in output for output in feedback), feedback
    assert retry.status_code == 200 and not retry.json().get("error"), retry.text
    if mode == "generate":
        assert retry.json().get("question_plan") is None
        assert "请明确本轮图片和 PDF 涉及的出题知识范围" in retry.json()["reply"]
        assert retry.json()["questions"] == [] and not retry.json()["done"]
    assert retry.json()["user_message"] == first.json()["user_message"]
    initial, resumed = attempts
    if mode == "generate":
        def planning_prompt(part):
            context = json.loads(part["text"])
            # Each planner issues fresh handles for the same authorized sources on replay.
            handles = [source.pop("reference_id") for source in context["source_index"]]
            assert handles and all(isinstance(handle, str) and handle for handle in handles)
            assert len(handles) == len(set(handles))
            return {**part, "text": context}

        assert planning_prompt(initial[0]) == planning_prompt(resumed[0])
        assert initial[1:] == resumed[1:]
    else:
        assert initial == resumed
    prompt, left_label, left_image, right_label, right_image = initial
    assert all(token in prompt["text"] for token in (
        "混合.pdf", "first-page-marker", "共 2 页，第 2 页没有已提取的文字",
    ))
    assert "old-stem-marker" not in prompt["text"]
    for label, image, name, original in (
        (left_label, left_image, "左图.png", red), (right_label, right_image, "右图.png", blue),
    ):
        assert label["type"] == "text" and name in label["text"]
        assert image["type"] == "image_url"
        assert base64.b64decode(image["image_url"]["url"].split(",", 1)[1]) == original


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


@pytest.mark.parametrize("stage", ["upload", "extraction", "after_save"])
@pytest.mark.parametrize("kind", ["all", "logout", "expired"])
def test_revocation_during_attachment_turn_stops_late_writes(
    client, teacher, resources, monkeypatch, tmp_path, stage, kind,
):
    monkeypatch.setattr(chat_attachments.settings, "chat_attachment_dir", str(tmp_path))
    session_id, request_id = resources["session_id"], str(uuid4())

    extracted = []
    sid = auth.decode_access(teacher["Authorization"].split()[1])["sid"]

    def revoke():
        with SessionLocal.begin() as db:
            if kind != "all":
                login = db.get(AuthSession, sid)
                if kind == "logout":
                    login.status = "revoked"
                else:
                    login.expires_at = auth.now()
                return
            owner = db.get(User, resources["owner"])
            auth.revoke_all(db, owner, owner.auth_version)

    if stage == "upload":
        parse = chat.MultiPartParser.parse

        async def revoked_parse(parser):
            form = await parse(parser)
            await chat.run_in_threadpool(revoke)
            return form

        monkeypatch.setattr(chat.MultiPartParser, "parse", revoked_parse)
    elif stage == "extraction":
        extract = chat_attachments._extract_document

        def revoked_extract(*args, **kwargs):
            extracted.append(args[2])
            revoke()
            return extract(*args, **kwargs)

        monkeypatch.setattr(chat_attachments, "_extract_document", revoked_extract)
    else:
        restore = chat._saved_attachment_input

        def revoked_restore(db, *args, **kwargs):
            revoke()
            db.expire_all()
            return restore(db, *args, **kwargs)

        monkeypatch.setattr(chat, "_saved_attachment_input", revoked_restore)

    files = [_markup(), _markup("second.md")] if stage == "extraction" else [_markup()]
    response = _send(client, teacher, _session_url(resources), request_id, files)
    if stage == "extraction":
        assert extracted == ["参考.md"]
    assert response.status_code == 401, response.text
    assert response.json()["detail"]["code"] == "SESSION_REVOKED"
    saved = stage == "after_save"
    with SessionLocal() as db:
        assert db.get(ChatSession, session_id).run_status != "running"
        request = db.get(ChatRequest, (session_id, request_id))
        if stage == "upload":
            assert request is None
        else:
            assert request.status == "failed" and request.execution_finished_at is not None
        assert [row.role for row in db.query(ChatMessage)] == (["user"] if saved else [])
        assert db.query(ChatAttachment).count() == int(saved)
    assert any(path.is_file() for path in tmp_path.rglob("*")) == saved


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
