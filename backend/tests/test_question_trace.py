"""Contract tests for reserved, metadata-only question traces."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.evaluation import question_trace as qt
from app.services.generation_cancellation import GenerationCanceled


@pytest.fixture
def published(monkeypatch):
    rows = []
    monkeypatch.setattr(qt, "_submit", lambda *args: rows.append(args))
    return rows


def test_trace_tree_native_and_redaction(published):
    with qt.active_question_trace("trace-1", "user-1") as trace:
        with qt.trace_stage("planning", count=3, prompt="private", input_tokens=12) as details:
            details.update(result="waiting_input", candidate_id="q-0123456789",
                           answer="hidden", raw="private words")
            with qt.trace_stage("retrieval"):
                pass
        native = trace.native
        assert native.uuid == "trace-1"
        assert native.root_spans[0].children[0].name == "planning"
    trace_id, user_id, status, spans = published[-1]
    assert (trace_id, user_id, status) == ("trace-1", "user-1", "completed")
    assert [span["name"] for span in spans] == ["question_generation", "planning", "retrieval"]
    assert spans[1]["parent_id"] == spans[0]["id"]
    assert spans[2]["parent_id"] == spans[1]["id"]
    assert spans[1]["details"] == {"count": 3, "input_tokens": 12,
                                   "result": "waiting_input", "candidate_id": "q-0123456789"}
    assert all(span["duration_ms"] >= 0 for span in spans)


@pytest.mark.parametrize("exc,status", [(GenerationCanceled(), "cancelled"),
                                        (asyncio.CancelledError(), "cancelled"),
                                        (ValueError("private"), "failed")])
def test_exception_and_handled_outcome(published, exc, status):
    with pytest.raises(type(exc)):
        with qt.active_question_trace("t", "u"):
            with qt.trace_stage("run"):
                raise exc
    assert published[-1][2] == status
    assert published[-1][3][1]["status"] == status
    assert "private" not in str(published[-1])
    with qt.active_question_trace("t2", "u") as trace:
        trace.finish("failed")
        assert published[-1][2] == "running"
    assert published[-1][2] == "failed"


def test_async_context_isolation_and_limit(published, monkeypatch):
    monkeypatch.setattr(qt, "_MAX_SPANS", 3)

    async def run(identifier):
        with qt.active_question_trace(identifier, identifier):
            with qt.trace_stage("first"):
                await asyncio.sleep(0)
                with qt.trace_stage("dropped"):
                    await asyncio.sleep(0)
            with qt.trace_stage("delivery.commit"):
                pass

    async def main():
        await asyncio.gather(run("a"), run("b"))

    asyncio.run(main())
    completed = [row for row in published if row[2] == "completed"]
    assert {row[0] for row in completed} == {"a", "b"}
    assert all(len(row[3]) == 3 for row in completed)
    assert all(row[3][-1]["name"] == "delivery.commit" for row in completed)
    assert all(row[3][0]["details"]["truncated_spans"] == 1 for row in completed)
    assert completed[0][3][0]["id"] != completed[1][3][0]["id"]


def test_no_context_and_publisher_failure_do_not_affect_business(monkeypatch):
    monkeypatch.setattr(qt, "_submit", lambda *args: (_ for _ in ()).throw(RuntimeError()))
    with qt.trace_stage("no_context") as details:
        details["count"] = 1
    with qt.active_question_trace("t", "u"):
        with qt.trace_stage("run"):
            pass


def test_business_details_and_local_id_patterns():
    details = {
        "batch_id": "batch_0123456789abcdef", "question_id": "q_0123456789abcdef",
        "candidate_id": "q-src-" + "a" * 32, "delivery_status": "waiting_input",
        "delivery_reason": "model_error", "error_code": "MODEL_ERROR", "rerank": "applied",
        "input_tokens": 42, "output_tokens": 20, "prompt": "private",
    }
    assert qt._safe_details(details) == {key: value for key, value in details.items()
                                         if key != "prompt"}
    assert qt._safe_details({"batch_id": "batch_private", "question_id": "private"}) == {}


def test_publisher_does_not_block_caller(monkeypatch):
    entered, release = Event(), Event()

    def blocked(*args):
        entered.set()
        release.wait(3)

    import sys
    from types import ModuleType

    store = ModuleType("app.services.question_trace_store")
    store.publish_trace = blocked
    monkeypatch.setitem(sys.modules, store.__name__, store)
    try:
        with qt.active_question_trace("nonblocking", "u"):
            assert entered.wait(1)
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(lambda: 1).result(timeout=1) == 1
    finally:
        release.set()
