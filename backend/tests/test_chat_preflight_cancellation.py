"""意图识别与闲聊在同一运行取消边界内，取消不会触发后续请求或降级回复。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from app.api import chat
from app.db import SessionLocal
from app.models import ChatMessage, ChatSession, GenerationBatch, OpsRun
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import intent, memory, sdk_runtime
from app.services.rag.sdk_runtime import open_model as real_open_model
from test_generation_runs import post_chat
from test_generation_runs import resources as resources


@pytest.mark.parametrize("stage", ["intent", "smalltalk"])
@pytest.mark.parametrize("timing", ["before", "during", "exception"])
def test_preflight_cancellation_reaches_model_and_bypasses_fallback(
    monkeypatch, sdk_model, stage, timing,
):
    canceled = Event()
    get_response = sdk_model.get_response

    def check():
        if canceled.is_set():
            raise GenerationCanceled()

    async def model(*args, **kwargs):
        response = await get_response(*args, **kwargs)
        if timing == "exception":
            raise GenerationCanceled()
        canceled.set()
        return response

    if timing == "before":
        canceled.set()
    monkeypatch.setattr(sdk_model, "get_response", model)
    with pytest.raises(GenerationCanceled):
        if stage == "intent":
            intent.detect_intent("随便聊聊吧", "generate", cancel_check=check)
        else:
            memory.answer_casually("generate", "合成文档", [], "你好", cancel_check=check)
    assert len(sdk_model.calls) == (0 if timing == "before" else 1)


def test_cancel_during_intent_does_not_start_smalltalk_or_persist_turn(
    client, teacher, resources, monkeypatch,
):
    def detect(*args, **kwargs):
        with SessionLocal.begin() as db:
            session = db.get(ChatSession, resources["session_id"])
            session.canceled_run_id = session.run_id
            session.run_status = "canceled"
        return {"intent": "smalltalk", "confidence": "high"}

    def forbidden(*args, **kwargs):
        pytest.fail("意图识别期间取消后不得开始闲聊模型请求")

    monkeypatch.setattr(chat, "detect_intent", detect)
    monkeypatch.setattr(chat, "answer_casually", forbidden)
    response = post_chat(client, teacher, resources, message="你好")
    assert response.status_code == 200, response.text
    assert response.json()["questions"] == []
    assert response.json()["batch_id"] is None
    assert response.json()["done"] is False
    with SessionLocal() as db:
        assert db.get(ChatSession, resources["session_id"]).run_status == "canceled"
        for model in (ChatMessage, GenerationBatch, OpsRun):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_cancel_hung_sdk_http_request_releases_chat_session(client, teacher, resources, monkeypatch):
    """上游一直等待时，暂停仍能中断 HTTP、结束本轮，并允许同会话继续。"""
    entered, release, interrupted = Event(), Event(), Event()
    request_id = str(uuid4())
    base = f"/api/chat/sessions/{resources['session_id']}"

    async def hang(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        entered.set()
        try:
            while not release.is_set():
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            interrupted.set()
            raise
        return httpx.Response(503)

    monkeypatch.setattr(chat, "detect_intent", intent.detect_intent)
    with monkeypatch.context() as model_patch, ThreadPoolExecutor(max_workers=1) as executor:
        model_patch.setattr(sdk_runtime, "open_model", real_open_model)
        model_patch.setattr(sdk_runtime, "AgentMetadataClient", lambda model: httpx.AsyncClient(
            transport=httpx.MockTransport(hang),
        ))
        pending = executor.submit(post_chat, client, teacher, resources,
                                  message="你好", request_id=request_id)
        try:
            assert entered.wait(90), "模型请求未到达假传输"
            canceled = client.post(f"{base}/cancel", headers=teacher,
                                   params={"request_id": request_id})
            assert canceled.status_code == 202, canceled.text
            assert interrupted.wait(5), "已提交取消，SDK 仍在等待模型 HTTP 响应"
            response = pending.result(timeout=15)
        finally:
            release.set()
    assert response.status_code == 200, response.text
    assert response.json()["reply"] == chat.chat_flow.PAUSED_REPLY
    assert client.get(f"{base}/requests/{request_id}", headers=teacher).json() == {
        "status": "canceled", "execution_finished": True, "batch_id": None, "result": None,
    }
    with SessionLocal() as db:
        assert db.query(ChatMessage).filter_by(session_id=resources["session_id"]).count() == 0
    next_turn = post_chat(client, teacher, resources, message="你好", request_id=str(uuid4()))
    assert next_turn.status_code == 200, next_turn.text
    assert next_turn.json()["reply"] == "你好。"
