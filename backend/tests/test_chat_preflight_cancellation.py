"""聊天模型与教材检索在同一运行取消边界内。"""

import asyncio
from ast import literal_eval
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Event
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from app.api import chat
from app.db import SessionLocal
from app.models import ChatMessage, ChatSession, Document, GenerationBatch, OpsRun
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import (
    chat_flow, intent, material_retrieval, memory, qa, retrieval, sdk_runtime, sdk_tools,
)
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


@pytest.mark.parametrize("timing", ["before", "during", "exception"])
def test_missing_slots_propagate_cancellation_through_sdk(monkeypatch, sdk_model, timing):
    canceled = Event()
    interrupted = Event()
    get_response = sdk_model.get_response

    async def respond(*args, **kwargs):
        response = await get_response(*args, **kwargs)
        if timing == "exception":
            raise GenerationCanceled()
        canceled.set()
        try:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=2)
        except asyncio.CancelledError:
            interrupted.set()
            raise
        except TimeoutError:
            pass
        return response

    if timing == "before":
        canceled.set()
    monkeypatch.setattr(sdk_model, "get_response", respond)
    with pytest.raises(GenerationCanceled):
        chat_flow.handle_chat(
            "bank", "doc", "教材", "出几道题", [], {}, api_key="fake-key",
            extracted_slots={}, cancel_check=canceled.is_set,
        )
    assert len(sdk_model.calls) == (0 if timing == "before" else 1)
    assert interrupted.is_set() == (timing == "during")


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


@pytest.mark.parametrize(("mode", "scenario"), [
    ("generate", "search-pause"), ("qa", "search-pause"), ("qa", "search-timeout"),
    ("qa", "slot-pause"), ("qa", "slot-timeout"), ("qa", "slot-release"),
])
def test_sdk_material_search_wait_and_cancellation(
    client, teacher, resources, sdk_model, monkeypatch, mode, scenario,
):
    """覆盖耗尽检索槽、向量请求阻塞及已有材料可继续答疑。"""
    awaiting_slot, entered, release, worker_finished, dense_started = (Event() for _ in range(5))
    starts_full = scenario.startswith("slot-")
    pause = scenario.endswith("-pause")
    request_id = str(uuid4())
    base = f"/api/chat/sessions/{resources['session_id']}"
    with SessionLocal.begin() as db:
        db.get(Document, resources["document_id"]).original_version = "test-material-v1"

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": mode, "confidence": "high",
    })
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        material_retrieval.MaterialHits("test-material-v1", [
            {"doc_name": "合成教材", "section": "导数", "text": "切线斜率等于导数。"},
        ]), material_retrieval.MaterialScope(
            resources["bank_id"], resources["document_id"], original_version="test-material-v1",
        ),
    ))
    sdk_model.on_tool("search_material", lambda _: {"query": "导数", "source": "original"})
    if scenario.endswith("-timeout"):
        monkeypatch.setattr(sdk_tools, "_MATERIAL_SEARCH_TIMEOUT", 1.0)
    if starts_full:
        slots = BoundedSemaphore(1)
        slots.acquire()
        acquire = slots.acquire

        def observe_acquire(blocking=True, timeout=None):
            acquired = acquire(blocking=blocking, timeout=timeout)
            if not acquired:
                awaiting_slot.set()
            return acquired

        monkeypatch.setattr(slots, "acquire", observe_acquire)
        monkeypatch.setattr(material_retrieval, "_search_slots", slots)

    get_response = sdk_model.get_response

    async def respond(*args, **kwargs):
        if sdk_model.calls:
            sdk_model.on_tool("answer_from_material", lambda _: {
                "related": True, "answer": "切线斜率等于导数。", "coverage": "导数",
            })
        return await get_response(*args, **kwargs)

    monkeypatch.setattr(sdk_model, "get_response", respond)

    def stalled_embedding(query):
        assert query == "导数"
        entered.set()
        assert release.wait(20), "测试未释放挂起的向量请求"
        return [0.5]

    def dense_search(*args, **kwargs):
        dense_started.set()
        return []

    retrieve = retrieval.hybrid_retrieve

    def observe_retrieval(*args, **kwargs):
        try:
            return retrieve(*args, **kwargs)
        finally:
            worker_finished.set()

    monkeypatch.setattr(retrieval.embeddings, "embed_one", stalled_embedding)
    monkeypatch.setattr(retrieval, "dense_search", dense_search)
    monkeypatch.setattr(retrieval, "hybrid_retrieve", observe_retrieval)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(post_chat, client, teacher, resources, mode=mode,
                                  request_id=request_id)
        try:
            trigger = awaiting_slot if starts_full else entered
            assert trigger.wait(12), "SDK 工具未进入预期检索阶段"
            if starts_full:
                assert not entered.is_set() and not pending.done()
            if scenario == "slot-release":
                release.set()
                slots.release()
            if pause:
                canceled = client.post(f"{base}/cancel", headers=teacher,
                                       params={"request_id": request_id})
                assert canceled.status_code == 202, canceled.text
            response = pending.result(timeout=5)
            assert response.status_code == 200, response.text
            if pause:
                assert len(sdk_model.calls) == 1
                assert response.json()["reply"] == chat.chat_flow.PAUSED_REPLY
                status = client.get(f"{base}/requests/{request_id}", headers=teacher)
                assert status.json() == {
                    "status": "canceled", "execution_finished": True,
                    "batch_id": None, "result": None,
                }
                with SessionLocal() as db:
                    assert db.query(ChatMessage).filter_by(
                        session_id=resources["session_id"],
                    ).count() == 0
            else:
                assert len(sdk_model.calls) == 2
                followup_input = sdk_model.calls[1].input
                assert isinstance(followup_input, list)
                output, = (
                    item["output"] for item in followup_input
                    if isinstance(item, dict) and item.get("type") == "function_call_output"
                )
                expected = [] if scenario == "slot-release" else {
                    "status": "temporarily_unavailable", "reason": "timeout",
                }
                assert literal_eval(output) == expected
                assert response.json()["reply"] == "切线斜率等于导数。"

            monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
                "intent": "smalltalk", "confidence": "high",
            })
            next_turn = post_chat(client, teacher, resources, mode=mode, message="你好",
                                  request_id=str(uuid4()))
            assert next_turn.status_code == 200, next_turn.text
            assert next_turn.json()["reply"] == "你好。"
        finally:
            release.set()
            if entered.is_set():
                assert worker_finished.wait(5), "检索线程未结束"
    assert entered.is_set() == (not starts_full or scenario == "slot-release")
    assert dense_started.is_set() == (scenario == "slot-release")
