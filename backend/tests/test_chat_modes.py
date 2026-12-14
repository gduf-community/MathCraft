"""三模式及历史创新别名 HTTP 回归：图片续接、会话授权和确认绑定。"""
import base64
import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api import chat
from app.models import BankMember, ChatApproval, ChatRequest, Document, Paper, User
from app.models.chat import ChatSession
from app.models.base import new_id
from app.schemas.api import ChatMessageBody
from app.services import cache
from app.services.rag import data_agent, slots
from conftest import create_bank

PNG = "data:image/png;base64," + (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5ZkAAAAASUVORK5CYII="
)


@pytest.fixture
def chat_context(client, teacher, db):
    bank = create_bank(client, teacher)
    owner = db.query(User).filter_by(account="teacher").one()
    doc = Document(id=new_id("doc"), bank_id=bank["id"], name="隔离教材.md", format="MD",
                   size_bytes=1, storage_path="fake-document-unused.md", status="ready",
                   uploader_id=owner.id)
    db.add(doc)
    db.commit()
    client.put("/api/users/me/model-settings", headers=teacher,
               json={"deepseek_api_key": "fake-deepseek-for-chat-tests"})
    response = client.post("/api/chat/sessions", headers=teacher,
                           json={"bank_id": bank["id"], "document_id": doc.id})
    assert response.status_code == 201, response.text
    return bank, doc, response.json()["session_id"], owner


@pytest.mark.parametrize("message,images", [("", []), ("   \n", []), ("", [""]),
                                           ("", ["https://example.test/image.png"]),
                                           ("", ["data:image/png;base64,not base64!"]),
                                           ("", ["data:image/png;charset=utf-8,YQ=="]),
                                           ("", ["data:image/svg+xml;base64,YQ=="])])
def test_empty_or_invalid_image_messages_are_rejected(message, images):
    with pytest.raises(ValidationError):
        ChatMessageBody(message=message, images=images)


@pytest.mark.parametrize("mode", ["generate", "creative"])
def test_image_only_message_reaches_multimodal_extractor(
    client, teacher, chat_context, monkeypatch, mode,
):
    _, _, session_id, _ = chat_context
    clarification = "请明确图片涉及的知识范围。"
    extract = Mock(side_effect=[{}, {"clarification": clarification}])
    monkeypatch.setattr(slots, "chat_json", extract)
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": mode, "confidence": "high",
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "", "images": [PNG], "mode": mode})
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == mode
    assert response.json()["questions"] == []
    assert not response.json()["done"] and not response.json().get("error")
    assert clarification in response.json()["reply"]
    assert extract.call_count == 2
    content = extract.call_args.args[0][-1]["content"]
    assert {"type": "image_url", "image_url": {"url": PNG}} in content


def test_empty_message_is_rejected_before_model_calls(client, teacher, chat_context, monkeypatch):
    _, _, session_id, _ = chat_context
    detect = Mock()
    monkeypatch.setattr(chat, "detect_intent", detect)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": " \t", "images": []})
    assert response.status_code == 422
    detect.assert_not_called()


def test_image_limits():
    assert len(ChatMessageBody(message="", images=[PNG] * 4).images) == 4
    with pytest.raises(ValidationError):
        ChatMessageBody(message="", images=[PNG] * 5)
    oversized = "data:image/png;base64," + base64.b64encode(b"x" * (5 * 1024 * 1024 + 1)).decode()
    with pytest.raises(ValidationError):
        ChatMessageBody(message="", images=[oversized])
    assert ChatMessageBody(message="文字消息").message == "文字消息"


@pytest.mark.parametrize("mode,module,target",
                         [("generate", "chat_flow", "handle_chat"),
                          ("creative", "chat_flow", "handle_creative"),
                          ("qa", "qa", "answer_question"),
                          ("data", "data_workflow", "run_data_turn")])
def test_each_mode_dispatches_to_its_own_service(
    client, teacher, chat_context, monkeypatch, mode, module, target,
):
    _, _, session_id, _ = chat_context
    result = "假答疑" if mode == "qa" else {
        "reply": "假回复", "questions": [], "done": True, "slot_state": {},
    }
    service = Mock(return_value=result)
    monkeypatch.setattr(importlib.import_module(f"app.services.rag.{module}"), target, service)
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": mode, "confidence": "high",
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "当前模式测试", "mode": mode})
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == mode
    service.assert_called_once()


def test_mode_switch_continues_image_only_pending_request(client, teacher, chat_context, monkeypatch):
    _, _, session_id, _ = chat_context
    detected = Mock(return_value={"intent": "generate", "confidence": "high", "reason": "图片出题"})
    monkeypatch.setattr(chat, "detect_intent", detected)
    skill = Mock()
    skill.run.return_value = {"reply": "已收到图片", "done": True}
    monkeypatch.setattr(chat, "get_skill", lambda mode: skill)
    url = f"/api/chat/sessions/{session_id}/messages"
    response = client.post(url, headers=teacher, json={"message": "", "images": [PNG], "mode": "qa"})
    assert response.status_code == 200, response.text
    assert response.json()["kind"] == "mode_mismatch"
    skill.run.assert_not_called()
    response = client.post(url, headers=teacher, json={
        "message": "切换出题", "mode": "creative", "switch_only": True,
    })
    assert response.status_code == 200, response.text
    assert "接着处理" in response.json()["reply"]
    assert skill.run.call_args.args[0].images == [PNG]
    detected.assert_called_once()


def test_new_normal_message_discards_old_pending_delete(
    client, teacher, chat_context, monkeypatch,
):
    _, _, session_id, _ = chat_context
    detect = Mock(side_effect=[
        {"intent": "data", "confidence": "high", "reason": "删除试卷"},
        {"intent": "generate", "confidence": "high"},
        {"intent": "data", "confidence": "high"},
    ])
    monkeypatch.setattr(chat, "detect_intent", detect)
    monkeypatch.setattr(slots, "chat_json", Mock(return_value={
        "clarification": "请明确出题的知识范围。",
    }))
    data_service = Mock(return_value={"reply": "不应执行旧删除", "questions": [], "done": True})
    monkeypatch.setattr(data_agent, "execute_data_plan", data_service)
    endpoint = f"/api/chat/sessions/{session_id}/messages"
    first = client.post(endpoint, headers=teacher,
                        json={"message": "删除我的试卷", "images": [PNG]})
    assert first.json()["kind"] == "mode_mismatch"
    second = client.post(endpoint, headers=teacher, json={"message": "先出题"})
    assert second.status_code == 200, second.text
    assert "请明确出题的知识范围" in second.json()["reply"]
    assert not second.json().get("error")
    third = client.post(endpoint, headers=teacher,
                        json={"message": "切到数据管理", "mode": "data", "switch_only": True})
    assert third.status_code == 200, third.text
    assert "接着处理" not in third.json()["reply"]
    data_service.assert_not_called()
    state = cache.get_redis()
    assert state.hget(chat._slot_key(session_id), "pending_message") is None
    assert state.hget(chat._slot_key(session_id), "pending_images") is None


def test_history_restores_and_clears_pending_text_mode_switch(client, teacher, chat_context, monkeypatch):
    _, _, session_id, _ = chat_context
    skill = Mock()
    skill.run.return_value = {"reply": "接续原请求", "done": True}
    monkeypatch.setattr(chat, "get_skill", lambda mode: skill)
    base = f"/api/chat/sessions/{session_id}"
    message = "创作一道新颖的挑战题"
    sent = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "message": message, "mode": "qa",
    })
    assert sent.status_code == 200, sent.text
    assert sent.json()["kind"] == "mode_mismatch"
    assert client.get(base, headers=teacher).json()["pending_mode_switch"] == "generate"
    skill.run.assert_not_called()
    switched = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "message": "切换模式", "mode": "generate", "switch_only": True,
    })
    assert switched.status_code == 200, switched.text
    assert "接着处理" in switched.json()["reply"]
    assert skill.run.call_args.args[0].message == message
    assert client.get(base, headers=teacher).json()["pending_mode_switch"] is None


def test_latest_text_suggestion_owns_its_mode_and_input(client, teacher, chat_context, monkeypatch):
    _, _, session_id, _ = chat_context
    base = f"/api/chat/sessions/{session_id}"
    first_text, second_text = "解释这个定义", "统计我的收藏"
    directions = {first_text: "qa", second_text: "data"}
    monkeypatch.setattr(chat, "detect_intent", lambda text, *a, **kw: {
        "intent": directions[text], "confidence": "high",
    })
    skill = Mock()
    skill.run.return_value = {"reply": "已统计收藏", "done": True}
    get_skill = Mock(return_value=skill)
    monkeypatch.setattr(chat, "get_skill", get_skill)

    first = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "message": first_text, "mode": "generate",
    })
    second = client.post(f"{base}/messages", headers=teacher, json={
        "message": second_text, "mode": "generate",
    })
    assert first.json()["suggested_template"] == "qa"
    assert second.json()["suggested_template"] == "data"
    detail = client.get(base, headers=teacher).json()
    suggestion_id = second.json()["mode_suggestion_id"]
    assert detail["mode_suggestion_id"] == suggestion_id
    assert detail["pending_mode_switch"] == "data"

    old = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "switch_only": True, "mode": "qa",
        "mode_suggestion_id": first.json()["mode_suggestion_id"],
    })
    assert old.status_code == 409, old.text
    get_skill.assert_not_called()
    assert client.get(base, headers=teacher).json()["mode_suggestion_id"] == suggestion_id

    accept = {"request_id": str(uuid4()), "switch_only": True, "mode": "data",
              "mode_suggestion_id": suggestion_id}
    switched = client.post(f"{base}/messages", headers=teacher, json=accept)
    assert switched.status_code == 200, switched.text
    get_skill.assert_called_once_with("data")
    assert skill.run.call_args.args[0].message == second_text
    assert client.post(f"{base}/messages", headers=teacher, json=accept).json() == switched.json()
    assert skill.run.call_count == 1
    detail = client.get(base, headers=teacher).json()
    assert detail["mode_suggestion_id"] is None
    assert [m["text"] for m in detail["messages"] if m["role"] == "user"] == [first_text, second_text]


@pytest.mark.parametrize("use_retry", [False, True])
def test_suggestion_can_resume_only_once_after_a_canceled_attempt(
    client, teacher, chat_context, monkeypatch, use_retry,
):
    _, _, session_id, _ = chat_context
    base = f"/api/chat/sessions/{session_id}"
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "data", "confidence": "high",
    })
    proposed = client.post(f"{base}/messages", headers=teacher, json={"message": "统计我的收藏"})
    assert proposed.status_code == 200, proposed.text
    suggestion_id = proposed.json()["mode_suggestion_id"]
    entered, release = Event(), Event()
    calls = []

    def run(ctx):
        calls.append(ctx.message)
        if len(calls) == 1:
            entered.set()
            assert release.wait(15)
        return {"reply": "已统计收藏", "done": True}

    monkeypatch.setattr(chat, "get_skill", lambda mode: Mock(run=run))
    target = str(uuid4())
    accept = {"switch_only": True, "mode": "data", "mode_suggestion_id": suggestion_id}
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(client.post, f"{base}/messages", headers=teacher,
                                  json={**accept, "request_id": target})
        try:
            assert entered.wait(15)
            cancel = client.post(f"{base}/cancel", headers=teacher, params={"request_id": target})
            assert cancel.status_code == 202, cancel.text
        finally:
            release.set()
        assert pending.result(timeout=15).json()["reply"] == chat.chat_flow.PAUSED_REPLY
    detail = client.get(base, headers=teacher).json()
    assert detail["mode_suggestion_id"] == suggestion_id
    assert [r["request_id"] for r in detail["retryable_requests"]] == [target]

    continuation = {"retry_of": target} if use_retry else accept
    continued = client.post(f"{base}/messages", headers=teacher,
                            json={**continuation, "request_id": str(uuid4())})
    assert continued.status_code == 200, continued.text
    detail = client.get(base, headers=teacher).json()
    assert detail["mode_suggestion_id"] is None
    assert detail["retryable_requests"] == []
    stale_retry = client.post(f"{base}/messages", headers=teacher,
                              json={"request_id": str(uuid4()), "retry_of": target})
    assert stale_retry.status_code == 409, stale_retry.text
    assert "CHAT_RETRY_UNAVAILABLE" in stale_retry.text
    assert calls == ["统计我的收藏", "统计我的收藏"]


def test_legacy_pending_text_uses_the_verified_original_suggestion(
    client, teacher, chat_context, db, monkeypatch,
):
    _, _, session_id, _ = chat_context
    base = f"/api/chat/sessions/{session_id}"
    original_id = str(uuid4())
    message = "统计我的收藏"
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "data", "confidence": "high",
    })
    proposed = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": original_id, "message": message,
    })
    assert proposed.status_code == 200, proposed.text
    original_message_id = proposed.json()["user_message"]["id"]
    session = db.get(ChatSession, session_id)
    session.slot_state_json = "{}"
    session.pending_message = message
    receipt = db.get(ChatRequest, (session_id, original_id))
    result = json.loads(receipt.result_json)
    result.pop("mode_suggestion_id")
    result.pop("user_message")
    receipt.result_json = json.dumps(result)
    receipt.user_message_id = None
    db.commit()

    detail = client.get(base, headers=teacher).json()
    assert detail["pending_mode_switch"] == "data"
    suggestion_id = detail["mode_suggestion_id"]
    assert suggestion_id
    assert client.get(base, headers=teacher).json()["mode_suggestion_id"] == suggestion_id
    skill = Mock()
    skill.run.return_value = {"reply": "已统计收藏", "done": True}
    monkeypatch.setattr(chat, "get_skill", lambda mode: skill)
    continued = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "switch_only": True, "mode": "data",
        "mode_suggestion_id": suggestion_id,
    })
    assert continued.status_code == 200, continued.text
    assert continued.json()["user_message"]["id"] == original_message_id
    assert skill.run.call_args.args[0].message == message
    assert client.get(base, headers=teacher).json()["pending_mode_switch"] is None


@pytest.mark.parametrize("mode", ["generate", "creative"])
def test_normal_source_override_cannot_replace_text_requirements(
    client, teacher, chat_context, sdk_model, monkeypatch, mode, db,
):
    """旧客户端的普通来源字段被忽略，正文抽取的来源、范围和配额仍完整保留。"""
    _, _, session_id, _ = chat_context
    quota = {"type": "compute", "count": 2, "difficulty": "中"}
    message = "第二章，两道中等导数计算题，换背景"
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": mode, "confidence": "high",
    })
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [quota], "scope": "第二章导数", "source_mode": "variant_context",
    }})
    sdk_model.on_tool("question_strategy_step", lambda _: {"decision": {
        "action": "clarify", "question": "请提供用于换背景的母题。",
    }})
    base = f"/api/chat/sessions/{session_id}"
    response = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "message": message, "mode": mode,
        "source_mode": "original",
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["pending_source_clarification"] is None
    assert result["slot_state"]["source_mode"] == "variant_context"
    assert result["slot_state"]["scope"] == "第二章导数"
    assert result["slot_state"]["types"] == [quota]
    assert not result["done"] and result["batch_id"] is None and result["questions"] == []
    assert "请提供用于换背景的母题。" in result["reply"]
    assert "章界" in result["reply"]
    stored = json.loads(db.get(ChatSession, session_id).slot_state_json)
    assert stored["_planning_context"]["requested_chapter_numbers"] == [2]
    history = client.get(base, headers=teacher)
    assert history.status_code == 200, history.text
    assert [item["text"] for item in history.json()["messages"] if item["role"] == "user"] == [
        message,
    ]


def test_legacy_source_card_can_continue_without_replaying_requirement_extraction(
    client, teacher, chat_context, sdk_model, monkeypatch,
):
    _, _, session_id, _ = chat_context
    base = f"/api/chat/sessions/{session_id}"
    message = "两道中等导数计算题，只取教材原题且全部换背景"
    quota = {"type": "compute", "count": 2, "difficulty": "中"}
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "generate", "confidence": "high",
    })
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [quota], "scope": "导数", "source_mode": "conflict",
    }})
    original = {"mode": "generate", "message": message}
    first = client.post(f"{base}/messages", headers=teacher, json=original)
    assert first.status_code == 200, first.text
    clarification = first.json()["pending_source_clarification"]
    assert client.get(base, headers=teacher).json()["pending_source_clarification"] == clarification
    repeated = client.post(f"{base}/messages", headers=teacher, json={"message": message})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["pending_source_clarification"] == clarification
    assert not repeated.json()["done"]
    empty = client.post(f"{base}/messages", headers=teacher, json={"source_mode": "original"})
    assert empty.status_code == 422, empty.text

    before = len(sdk_model.calls)
    choose = {"request_id": str(uuid4()), "source_clarification_id": clarification["id"],
              "source_mode": "original"}
    selected = client.post(f"{base}/messages", headers=teacher, json=choose)
    assert selected.status_code == 200, selected.text
    continuation = sdk_model.calls[before:]
    assert continuation
    assert all("request_questions" not in call.tools for call in continuation)
    assert any("question_strategy_step" in call.tools for call in continuation)
    assert selected.json()["pending_source_clarification"] is None
    assert selected.json()["slot_state"]["types"] == [quota]
    assert selected.json()["user_message"]["text"] == "取教材原题"
    assert client.post(f"{base}/messages", headers=teacher, json=choose).json() == selected.json()
    stale = client.post(f"{base}/messages", headers=teacher, json={
        **choose, "request_id": str(uuid4()),
    })
    assert stale.status_code == 409, stale.text


def test_exact_parent_consent_skips_extraction_but_keeps_generation_strategy(
    client, teacher, chat_context, db, sdk_model, monkeypatch,
):
    from app.services.rag import chat_flow, question_gen

    _, _, session_id, _ = chat_context
    url = f"/api/chat/sessions/{session_id}/messages"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "compute", "count": 2, "difficulty": "中"}],
        "scope": "导数", "source_mode": "variant_context",
    }})
    captured = []
    directives = []

    def generate(params, *args, **kwargs):
        directives.append(kwargs["directive"])
        captured.append(params)
        if not params.allow_knowledge_only:
            raise question_gen.ParentRequired("导数", original_unavailable=False)
        return []

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    first = client.post(url, headers=teacher, json={"message": "换背景出两道中等导数计算题"})
    assert first.status_code == 200, first.text
    assert first.json()["slot_state"]["parent_confirmation_pending"]
    session = db.get(ChatSession, session_id)
    session.slot_state_json = json.dumps({**first.json()["slot_state"], "image_note": "之前截图的构型"})
    db.commit()
    intent = Mock(side_effect=AssertionError("确认不需要意图分类"))
    monkeypatch.setattr(chat, "detect_intent", intent)
    before = len(sdk_model.calls)
    confirmed = client.post(url, headers=teacher, json={"message": "同意只按知识点创新。"})
    assert confirmed.status_code == 200, confirmed.text
    continuation = sdk_model.calls[before:]
    assert any("question_strategy_step" in call.tools for call in continuation)
    assert all("request_questions" not in call.tools for call in continuation)
    intent.assert_not_called()
    assert len(captured) >= 2 and all(params.allow_knowledge_only for params in captured[1:])
    assert captured[1].source_mode == "new" and captured[1].scope == "导数"
    assert captured[1].types == captured[0].types
    assert all(directive == chat_flow.CREATIVE_SYSTEM_EXTRA for directive in directives[1:])


@pytest.mark.parametrize("stored,selected", [("creative", "generate"), ("generate", "creative"),
                                             ("creative", None)])
def test_generation_alias_continues_saved_slots(client, teacher, chat_context, db, monkeypatch,
                                                stored, selected):
    _, _, session_id, _ = chat_context
    session = db.get(ChatSession, session_id)
    session.mode = stored
    session.slot_state_json = json.dumps({"scope": "定积分"})
    db.commit()
    base = f"/api/chat/sessions/{session_id}"
    if selected:
        switched = client.post(f"{base}/messages", headers=teacher, json={
            "mode": selected, "message": "切到出题", "switch_only": True,
        })
        assert switched.status_code == 200, switched.text
        assert not switched.json()["mode_changed"]
    skill = Mock()
    skill.run.return_value = {"reply": "已接续", "done": True}
    dispatch = Mock(return_value=skill)
    monkeypatch.setattr(chat, "get_skill", dispatch)
    sent = client.post(f"{base}/messages", headers=teacher, json={"message": "创新题再出一套"})
    assert sent.status_code == 200, sent.text
    assert sent.json()["kind"] == "reply" and not sent.json()["mode_changed"]
    dispatch.assert_called_once_with(selected or stored)
    assert skill.run.call_args.args[0].slot_state["scope"] == "定积分"


def _data_preview(client, headers, session_id, sdk_model):
    sdk_model.on_tool("preview_data_change", lambda _: {
        "operation": "remove_record", "selection": {}, "new_name": None,
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=headers,
                           json={"message": "删除我的试卷", "mode": "data",
                                 "request_id": str(uuid4())})
    assert response.status_code == 200, response.text
    confirm = response.json()["confirm"]
    assert confirm is not None, response.text
    return confirm["id"]


def test_confirmation_is_bound_to_original_session(
    client, teacher, chat_context, db, sdk_model,
):
    bank, doc, session_id, owner = chat_context
    paper_id = new_id("p")
    db.add(Paper(id=paper_id, owner_id=owner.id, name="待确认试卷", closed=True))
    db.commit()
    confirm_id = _data_preview(client, teacher, session_id, sdk_model)
    other = client.post("/api/chat/sessions", headers=teacher,
                        json={"bank_id": bank["id"], "document_id": doc.id}).json()["session_id"]
    body = {"confirm_id": confirm_id, "accepted": True}
    original_url = f"/api/chat/sessions/{session_id}"
    other_url = f"/api/chat/sessions/{other}"
    assert client.get(original_url, headers=teacher).json()["pending_confirmation"]["id"] == confirm_id
    assert client.get(other_url, headers=teacher).json()["pending_confirmation"] is None
    denied = client.post(f"/api/chat/sessions/{other}/confirm", headers=teacher, json=body)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "CONFIRM_FORBIDDEN"
    assert not db.get(Paper, paper_id).deleted
    accepted = client.post(f"/api/chat/sessions/{session_id}/confirm", headers=teacher, json=body)
    assert accepted.status_code == 200, accepted.text
    assert client.get(original_url, headers=teacher).json()["pending_confirmation"] is None
    db.expire_all()
    assert db.get(Paper, paper_id).deleted


@pytest.mark.parametrize("invalidated", ["membership", "document"])
def test_old_data_session_recovers_after_material_access_is_lost(
    invalidated,
    client, teacher, student, chat_context, db, sdk_model,
):
    bank, doc, _, _ = chat_context
    assert client.post(f"/api/banks/{bank['id']}/members", headers=teacher,
                       json={"account": "student", "role": "readonly"}).status_code == 201
    client.put("/api/users/me/model-settings", headers=student,
               json={"deepseek_api_key": "fake-student-model-key"})
    owner = db.query(User).filter_by(account="student").one()
    paper_id = new_id("p")
    db.add(Paper(id=paper_id, owner_id=owner.id, name="学生试卷", closed=True))
    db.commit()
    session_id = client.post("/api/chat/sessions", headers=student,
                             json={"bank_id": bank["id"], "document_id": doc.id}).json()["session_id"]
    confirm_id = _data_preview(client, student, session_id, sdk_model)
    if invalidated == "membership":
        db.query(BankMember).filter_by(bank_id=bank["id"], user_id=owner.id).delete()
    else:
        doc.status = "failed"
    db.commit()
    base = f"/api/chat/sessions/{session_id}"
    items = client.get("/api/chat/sessions", headers=student).json()["items"]
    assert any(row["session_id"] == session_id and row["mode"] == "data" for row in items)
    detail = client.get(base, headers=student).json()
    assert detail["mode"] == "data" and detail["messages"][0]["text"] == "删除我的试卷"
    assert detail["pending_confirmation"]["id"] == confirm_id
    sdk_model.on_tool("query_data", lambda _: {
        "queries": [{"entity": "papers", "aggregate": "count", "selection": {}}],
    })
    query = client.post(f"{base}/messages", headers=student, json={"message": "查询我的试卷数量"})
    assert query.status_code == 200 and "共 1 条记录" in query.json()["reply"], query.text
    approved = client.post(f"{base}/confirm", headers=student,
                           json={"confirm_id": confirm_id, "accepted": True})
    assert approved.status_code == 200, approved.text
    db.expire_all()
    assert db.get(ChatApproval, confirm_id).status == "accepted"
    assert db.get(Paper, paper_id).deleted


@pytest.fixture
def data_session(client, teacher):
    client.put("/api/users/me/model-settings", headers=teacher,
               json={"deepseek_api_key": "fake-data-chat-key"})
    created = client.post("/api/chat/sessions", headers=teacher, json={"mode": "data"})
    assert created.status_code == 201, created.text
    session = created.json()
    assert session["bank_id"] is None and session["document_id"] is None
    return session["session_id"]


@pytest.mark.parametrize("body", [
    {}, {"mode": "qa"}, {"mode": "generate"}, {"mode": "creative"},
    {"mode": "data", "bank_id": "bank"}, {"mode": "data", "document_id": "doc"},
])
def test_chat_rejects_missing_or_partial_material_binding(client, teacher, body):
    response = client.post("/api/chat/sessions", headers=teacher, json=body)
    assert response.status_code == 422, response.text


def test_data_session_query_and_approval_recovery(
    client, teacher, student, db, data_session, sdk_model,
):
    base = f"/api/chat/sessions/{data_session}"
    users = {user.account: user.id for user in db.query(User).all()}
    own = Paper(id=new_id("p"), owner_id=users["teacher"], name="教师月考卷", closed=True)
    other = Paper(id=new_id("p"), owner_id=users["student"], name="学生周测卷", closed=True)
    db.add_all([own, other])
    db.commit()
    sdk_model.on_tool("query_data", lambda _: {"queries": [{"entity": "papers", "selection": {}}]})
    request_id = str(uuid4())
    body = {"message": "列出我的试卷", "request_id": request_id}
    query = client.post(f"{base}/messages", headers=teacher, json=body)
    assert query.status_code == 200, query.text
    reply = query.json()["reply"]
    assert own.name in reply and other.name not in reply
    request_url = f"{base}/requests/{request_id}"
    recovered = client.get(request_url, headers=teacher).json()
    assert recovered["status"] == "done" and recovered["result"]["reply"] == reply
    assert client.post(f"{base}/messages", headers=teacher, json=body).json()["reply"] == reply
    assert client.get(f"{base}/progress", headers=teacher).json()["active"] is False
    summary, = client.get("/api/chat/sessions", headers=teacher).json()["items"]
    assert summary["session_id"] == data_session and summary["document_name"] is None
    detail = client.get(base, headers=teacher).json()
    for row in (summary, detail):
        assert row["mode"] == "data" and row["bank_id"] is None and row["document_id"] is None
    assert [m["text"] for m in detail["messages"]] == [body["message"], reply]

    confirm_id = _data_preview(client, teacher, data_session, sdk_model)
    receipt_url = f"{base}/confirm/{confirm_id}"
    decision = {"confirm_id": confirm_id, "accepted": True}
    assert client.get("/api/chat/sessions", headers=student).json()["items"] == []
    for url in (base, request_url, receipt_url, f"{base}/progress"):
        assert client.get(url, headers=student).status_code == 404
    assert client.post(f"{base}/messages", headers=student, json=body).status_code == 404
    assert client.post(f"{base}/confirm", headers=student, json=decision).status_code == 404
    assert client.get(base, headers=teacher).json()["pending_confirmation"]["id"] == confirm_id
    assert client.get(receipt_url, headers=teacher).json()["status"] == "pending"
    db.expire_all()
    assert not own.deleted and not other.deleted
    approved = client.post(f"{base}/confirm", headers=teacher, json=decision)
    assert approved.status_code == 200, approved.text
    db.expire_all()
    assert own.deleted and not other.deleted
    receipt = client.get(receipt_url, headers=teacher).json()
    assert receipt["status"] == "accepted" and receipt["task_id"] == approved.json()["task_id"]
    history = client.get(base, headers=teacher).json()
    assert history["pending_confirmation"] is None
    assert history["messages"][-1]["data_receipt"]["confirm_id"] == confirm_id


@pytest.mark.parametrize("mode, message", [("qa", "解释课本中的导数"), ("generate", "出两道单选题")])
@pytest.mark.parametrize("switch_only", [True, False])
def test_data_session_requires_material_before_switch_or_execution(
    client, teacher, data_session, sdk_model, mode, message, switch_only,
):
    base = f"/api/chat/sessions/{data_session}"
    response = client.post(f"{base}/messages", headers=teacher, json={
        "mode": mode, "message": message, "switch_only": switch_only,
    })
    assert response.status_code in (400, 409, 422), response.text
    assert not sdk_model.calls
    detail = client.get(base, headers=teacher).json()
    assert detail["mode"] == "data" and not detail["messages"]
