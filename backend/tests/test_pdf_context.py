"""PDF tool evidence survives handoffs without authorizing arbitrary source edits."""

import json
from threading import Event
from uuid import uuid4

import pytest
from agents import ModelResponse, ToolOutputImage, Usage
from agents.tool_context import ToolContext
from openai.types.responses import ResponseFunctionToolCall

from app.models import ChatRequest, Document
from app.services.rag import pdf_context, pdf_pages, qa
from app.services.rag import retrieval
from app.services.rag.material_retrieval import MaterialHits, MaterialScope
from test_chat_modes import PNG, chat_context as chat_context


@pytest.fixture
def pdf_turn(client, teacher, chat_context, db):
    bank, document, session_id, owner = chat_context
    document.format = "PDF"
    document.original_version = "original-v1"
    db.commit()
    scope = MaterialScope(bank["id"], document.id, "original-v1")
    return scope, owner.id, session_id


def _hit(scope):
    return {"chunk_id": "chunk-test", "document_id": scope.document_id,
            "source": "original", "source_version": scope.original_version,
            "page": 13, "text": "求 x2 的导数"}


def _result(scope):
    return {"status": "ok", "document_id": scope.document_id,
            "original_version": scope.original_version, "pdf_sha256": "a" * 64,
            "start_page": 13, "page_count": 1, "images": [PNG],
            "original_text": "求 x2 的导数", "original_chunk_ids": ["chunk-test"]}


async def _invoke(tool, **args):
    arguments = json.dumps(args)
    context = ToolContext(context=None, tool_name=tool.name,
                          tool_call_id="pdf-test-call", tool_arguments=arguments)
    return await tool.on_invoke_tool(context, arguments)


@pytest.mark.asyncio
async def test_correction_binds_exact_viewed_range_not_latest_read(pdf_turn, monkeypatch):
    scope, owner, _ = pdf_turn

    def read(scope, ref, start, count, **kwargs):
        return {**_result(scope), "start_page": start, "page_count": count, "images": [PNG] * count}

    monkeypatch.setattr(pdf_pages, "read_pdf_pages", read)
    with pdf_context.use_material(scope, owner, None) as state:
        read_tool, correct = pdf_context.tools_for(state)
        pdf_context.reference(_hit(scope))
        for start, count in [(13, 2), (14, 1)]:
            await _invoke(read_tool, reference_id="chunk-test", start_page=start, page_count=count)
        proposal = {"reference_id": "chunk-test", "original_text": "x2",
                    "corrected_text": "x²", "reason": "上标"}
        for start, count in [(12, 1), (13, 1)]:
            rejected = await _invoke(correct, **proposal, start_page=start, page_count=count)
            assert rejected["reason"] == "page_not_viewed"
        result = await _invoke(correct, **proposal, start_page=13, page_count=2)
        assert result["status"] == "proposed"
        assert [(row.start_page, row.corrected_text) for row in state.evidence] == [
            (13, "x²"), (14, ""),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("via_tool", [True, False])
async def test_legacy_correction_requires_unique_viewed_range(pdf_turn, monkeypatch, via_tool):
    scope, owner, _ = pdf_turn

    def read(scope, ref, start, count, **kwargs):
        return {**_result(scope), "start_page": start, "page_count": count, "images": [PNG] * count}

    monkeypatch.setattr(pdf_pages, "read_pdf_pages", read)
    saved = []
    with pdf_context.use_material(scope, owner, None, on_change=saved.append) as state:
        read_tool, correct = pdf_context.tools_for(state)
        pdf_context.reference(_hit(scope))

        async def propose(**coordinates):
            proposal = {"reference_id": "chunk-test", "original_text": "x2",
                        "corrected_text": "x²", "reason": "上标", **coordinates}
            if via_tool:
                result = await _invoke(correct, **proposal)
                if result["status"] == "unavailable":
                    return result["reason"]
                return result["start_page"], result["page_count"]
            try:
                return pdf_context.apply_corrections(state, [proposal], expected_scope=scope)[0]
            except ValueError as exc:
                return str(exc)

        assert await propose() == "page_not_viewed"
        await _invoke(read_tool, reference_id="chunk-test", start_page=13, page_count=2)
        assert await propose() == (13, 2)
        assert saved[-1][0]["corrected_text"] == "x²"
        assert await propose(page_count=1) == "page_not_viewed"
        await _invoke(read_tool, reference_id="chunk-test", start_page=14)
        assert await propose() == "ambiguous_page_range"
        assert await propose(page_count=1) == "ambiguous_page_range"
        assert await propose(start_page=13) == (13, 2)
        await _invoke(read_tool, reference_id="chunk-test", start_page=13)
        before = state.snapshot()
        writes = len(saved)
        assert await propose(start_page=13) == "ambiguous_page_range"
        assert state.snapshot() == before and len(saved) == writes
        assert await propose(start_page=13, page_count=1) == (13, 1)
        assert saved[-1][-1]["corrected_text"] == "x²"


@pytest.mark.asyncio
async def test_eviction_requires_exact_range_even_after_restore(pdf_turn, monkeypatch):
    scope, owner, _ = pdf_turn

    def read(scope, ref, start, count, **kwargs):
        return {**_result(scope), "start_page": start}

    monkeypatch.setattr(pdf_pages, "read_pdf_pages", read)
    proposal = {"reference_id": "chunk-test", "original_text": "x2",
                "corrected_text": "x²", "reason": "上标"}
    saved = []
    with pdf_context.use_material(scope, owner, None, on_change=saved.append) as state:
        read_tool, correct = pdf_context.tools_for(state)
        pdf_context.reference(_hit(scope))
        await _invoke(read_tool, reference_id="chunk-test", start_page=13)
        for i in range(15):
            ref = f"other-{i}"
            pdf_context.reference({**_hit(scope), "chunk_id": ref})
            await _invoke(read_tool, reference_id=ref, start_page=13)
        assert (await _invoke(correct, **proposal))["start_page"] == 13
        await _invoke(read_tool, reference_id="chunk-test", start_page=14)
        assert [row.start_page for row in state.evidence if row.reference_id == "chunk-test"] == [14]
        assert (await _invoke(correct, **proposal))["reason"] == "ambiguous_page_range"
        assert (await _invoke(correct, **proposal, start_page=14, page_count=1))[
            "status"] == "proposed"
        assert saved[-1] == state.snapshot()

    legacy = [{k: v for k, v in row.items() if k != "history_truncated"} for row in saved[-1]]
    for checkpoint in (saved[-1], legacy):
        with pdf_context.use_material(scope, owner, None, saved=checkpoint) as state:
            read_tool, correct = pdf_context.tools_for(state)
            await _invoke(read_tool, reference_id="chunk-test", start_page=14)
            for coords in ({}, {"start_page": 14}):
                with pytest.raises(ValueError, match="ambiguous_page_range"):
                    pdf_context.apply_corrections(state, [{**proposal, **coords}], expected_scope=scope)
            assert (await _invoke(correct, **proposal))["reason"] == "ambiguous_page_range"
            assert (await _invoke(correct, **proposal, start_page=14, page_count=1))[
                "status"] == "proposed"
            pdf_context.reset_evidence()
            pdf_context.reference(_hit(scope))
            await _invoke(read_tool, reference_id="chunk-test", start_page=13)
            assert (await _invoke(correct, **proposal))["start_page"] == 13


@pytest.mark.asyncio
async def test_partial_replay_does_not_make_reference_unique(pdf_turn, monkeypatch):
    scope, owner, _ = pdf_turn
    saved = [{**_result(scope), "reference_id": "chunk-test", "start_page": page}
             for page in (13, 14)]
    monkeypatch.setattr(pdf_pages, "read_pdf_pages", lambda *a, **k: _result(scope))
    with pdf_context.use_material(scope, owner, None, saved=saved) as state:
        read_tool, correct = pdf_context.tools_for(state)
        await _invoke(read_tool, reference_id="chunk-test", start_page=13)
        result = await _invoke(correct, reference_id="chunk-test", original_text="x2",
                               corrected_text="x²", reason="上标")
        assert result["reason"] == "ambiguous_page_range"


@pytest.mark.asyncio
async def test_page_tools_require_read_reference_and_preserve_handoff_evidence(pdf_turn, monkeypatch):
    scope, owner, _ = pdf_turn
    calls = []
    saved = []

    def read(*args, **kwargs):
        calls.append(args)
        return _result(scope)

    monkeypatch.setattr(pdf_pages, "read_pdf_pages", read)
    with pdf_context.use_material(scope, owner, None, on_change=saved.append) as state:
        read_tool, correction_tool = pdf_context.tools_for(state)
        denied = await _invoke(read_tool, reference_id="not-read", start_page=13)
        assert "reference_not_read" in denied[0].text and not calls
        pdf_context.reference(_hit(scope))
        result = await _invoke(read_tool, reference_id="chunk-test", start_page=13)
        assert isinstance(result[1], ToolOutputImage) and result[1].image_url == PNG
        denied = await _invoke(correction_tool, reference_id="chunk-test", start_page=13,
                               original_text="伪造原文",
                               corrected_text="随意替换", reason="不成立的依据")
        assert denied["reason"] == "original_text_mismatch"
        result = await _invoke(correction_tool, reference_id="chunk-test", start_page=13,
                               original_text="x2",
                               corrected_text="x^2", reason="原页中 2 为上标")
        assert result["status"] == "proposed"
        instructions, messages, tools = pdf_context.prepare_agent(
            "question_review", "独立审核", [{"role": "user", "content": "审核候选题"}], [],
        )
        assert "不能凭提议自动认定" in instructions
        parts = messages[0]["content"]
        assert any(part.get("image_url") == PNG for part in parts)
        assert any("x^2" in part.get("text", "") for part in parts)
        assert {tool.name for tool in tools} == {
            "read_original_pdf_pages", "record_pdf_correction",
        }
    assert saved[-1][0]["correction_original"] == "x2"
    assert "data:image" not in json.dumps(saved)
    assert pdf_context.prepare_agent("question_review", "审核", "题目", []) == ("审核", "题目", [])


@pytest.mark.asyncio
async def test_neighbor_receipt_drops_legacy_text_and_correction(pdf_turn, monkeypatch):
    scope, owner, _ = pdf_turn
    saved = {**_result(scope), "reference_id": "chunk-test", "correction_original": "x2",
             "corrected_text": "x^2", "reason": "旧修正"}
    neighbor = {**_result(scope), "original_text": "", "original_chunk_ids": []}
    monkeypatch.setattr(pdf_pages, "read_pdf_pages", lambda *a, **k: neighbor.copy())
    with pdf_context.use_material(scope, owner, None, saved=[saved]) as state:
        _, messages, _ = pdf_context.prepare_agent("question_draft", "命题", "题目", [])
        assert PNG in str(messages) and "求 x2" not in str(messages) and "x^2" not in str(messages)
        assert not state.evidence[0].original_chunk_ids
        read_tool, correct = pdf_context.tools_for(state)
        for replay in (True, False):
            if not replay:
                await _invoke(read_tool, reference_id="chunk-test", start_page=13)
            denied = await _invoke(correct, reference_id="chunk-test", start_page=13,
                                   original_text="x2", corrected_text="x^2", reason="上标")
            assert denied["reason"] == "original_text_mismatch"


def test_retry_revalidates_pdf_identity_before_replaying_pages(pdf_turn, monkeypatch):
    scope, owner, _ = pdf_turn
    evidence = pdf_context.PdfEvidence(
        reference_id="chunk-test", document_id=scope.document_id,
        original_version=scope.original_version, pdf_sha256="a" * 64,
        start_page=13, page_count=1,
    )
    result = _result(scope)
    result["pdf_sha256"] = "b" * 64
    monkeypatch.setattr(pdf_pages, "read_pdf_pages", lambda *args, **kwargs: result)
    with pdf_context.use_material(scope, owner, None, saved=[evidence.model_dump()]):
        _, messages, _ = pdf_context.prepare_agent("question_draft", "命题", "题目", [])
        assert messages == "题目"


def test_simplified_read_evidence_follows_canonical_original_into_review(pdf_turn, monkeypatch):
    from app.schemas.question import QuestionProvenance

    scope, owner, _ = pdf_turn
    evidence = pdf_context.PdfEvidence(
        reference_id="simplified-chunk", document_id=scope.document_id,
        original_version=scope.original_version, original_chunk_ids=["chunk-test"],
        pdf_sha256="a" * 64, start_page=13, page_count=1,
        original_text="x2", correction_original="x2", corrected_text="x^2", reason="核对上标",
    )
    monkeypatch.setattr(pdf_pages, "read_pdf_pages", lambda *args, **kwargs: _result(scope))
    monkeypatch.setattr(retrieval, "_fetch_chunks", lambda *args, **kwargs: {
        "chunk-test": _hit(scope),
    })
    with pdf_context.use_material(scope, owner, None, saved=[evidence.model_dump()]):
        pdf_context.focus_question(QuestionProvenance(
            source_role="original", document_id=scope.document_id,
            source_version=scope.original_version, chunk_ids=["chunk-test"], page=13,
        ))
        _, messages, _ = pdf_context.prepare_agent("question_review", "审核", "候选", [])
        assert any(part.get("image_url") == PNG for part in messages[0]["content"])
        assert "x^2" in str(messages[0]["content"])


def test_failed_request_restores_its_evidence_even_when_previous_task_was_closed(
    pdf_turn, db, monkeypatch,
):
    from app.models import User
    from app.models.chat import ChatSession
    from app.services import question_turn
    from app.services.rag.skills import ChatContext

    scope, owner, session_id = pdf_turn
    saved = pdf_context.PdfEvidence(
        reference_id="chunk-test", document_id=scope.document_id,
        original_version=scope.original_version, pdf_sha256="a" * 64,
        start_page=13, page_count=1,
    ).model_dump()
    ctx = ChatContext(
        db=db, user=db.get(User, owner), session=db.get(ChatSession, session_id),
        doc_name="教材", message="重试", history=[],
        slot_state={"question_progress": {"active": False}}, existing_stems=None,
        api_key=None, hyde_text=None, images=None, progress_cb=lambda *args: None,
        cancel_check=lambda: False, pdf_evidence=[saved], restoring_pdf_evidence=True,
    )
    monkeypatch.setattr(pdf_pages, "read_pdf_pages", lambda *args, **kwargs: _result(scope))

    def prepare(*args, **kwargs):
        _, messages, _ = pdf_context.prepare_agent("question_draft", "命题", "候选", [])
        assert any(part.get("image_url") == PNG for part in messages[0]["content"])
        return question_turn.PreparedQuestionTurn("", {}, False)

    monkeypatch.setattr(question_turn, "_prepare_question_turn", prepare)
    prepared = question_turn.prepare_question_turn(
        ctx, "generate", execute=lambda _: {}, cancel_check=lambda: None,
        review_progress=lambda *args: None, keep_slots_on_failure=False, prior_shortage=None,
    )
    assert prepared.slots["_pdf_evidence"][0]["reference_id"] == "chunk-test"


def test_page_replay_has_deadline_even_when_renderer_has_not_returned(pdf_turn, monkeypatch):
    scope, owner, _ = pdf_turn
    saved = pdf_context.PdfEvidence(
        reference_id="chunk-test", document_id=scope.document_id,
        original_version=scope.original_version, pdf_sha256="a" * 64,
        start_page=13, page_count=1,
    ).model_dump()
    entered, release, finished = Event(), Event(), Event()
    bounded = pdf_context.run_bounded_sync

    def slow(*args, **kwargs):
        entered.set()
        try:
            release.wait(2)
            return _result(scope)
        finally:
            finished.set()

    monkeypatch.setattr(pdf_pages, "read_pdf_pages", slow)
    monkeypatch.setattr(pdf_context, "run_bounded_sync", lambda operation, **kwargs: bounded(
        operation, timeout=0.1, cancel_check=kwargs["cancel_check"],
    ))
    try:
        with pdf_context.use_material(scope, owner, None, saved=[saved]):
            _, messages, _ = pdf_context.prepare_agent("question_review", "审核", "题目", [])
            assert entered.is_set() and not finished.is_set()
            assert "重放超时" in str(messages)
    finally:
        release.set()
        assert finished.wait(2)


def test_non_pdf_and_unrelated_agents_do_not_receive_page_tools(pdf_turn, db):
    scope, owner, _ = pdf_turn
    with pdf_context.use_material(scope, owner, None):
        assert pdf_context.prepare_agent("question_dedup", "查重", "题目", []) == ("查重", "题目", [])
        for planner in ("generate", "creative"):
            _, _, tools = pdf_context.prepare_agent(planner, "规划", "题目", [])
            assert tools == []
    document = db.get(Document, scope.document_id)
    document.format = "MD"
    db.commit()
    with pdf_context.use_material(scope, owner, None):
        assert pdf_context.prepare_agent("question_draft", "命题", "题目", []) == ("命题", "题目", [])


def test_qa_page_read_and_correction_are_saved_in_internal_request_checkpoint(
    pdf_turn, client, teacher, db, sdk_model, monkeypatch,
):
    scope, _, session_id = pdf_turn
    monkeypatch.setattr(qa, "_prefetch_material", lambda *args, **kwargs: (
        MaterialHits(scope.original_version, [_hit(scope)]), scope,
    ))
    monkeypatch.setattr(pdf_pages, "read_pdf_pages", lambda *args, **kwargs: _result(scope))
    steps = iter([
        ("read_original_pdf_pages", {"reference_id": "chunk-test", "start_page": 13}),
        ("record_pdf_correction", {"reference_id": "chunk-test", "start_page": 13,
                                   "original_text": "x2",
                                   "corrected_text": "x^2", "reason": "原页中 2 是上标"}),
        ("answer_from_material", {"related": True, "answer": "按原页核对，是 x²。", "coverage": ""}),
    ])
    tool_outputs = []
    model_tools = []
    get_response = sdk_model.get_response

    async def respond(**kwargs):
        offered = {tool.name for tool in kwargs["tools"]}
        model_tools.append(offered)
        if "answer_from_material" not in offered:
            return await get_response(**kwargs)
        tool_outputs.extend(item for item in kwargs["input"]
                            if item.get("type") == "function_call_output")
        name, arguments = next(steps)
        assert name in offered
        return ModelResponse(output=[ResponseFunctionToolCall(
            type="function_call", call_id=name, name=name,
            arguments=json.dumps(arguments, ensure_ascii=False),
        )], usage=Usage(requests=1), response_id=None)

    monkeypatch.setattr(sdk_model, "get_response", respond)
    result = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                         json={"message": "核对材料中的公式", "mode": "qa",
                               "request_id": str(uuid4())})
    assert result.status_code == 200 and result.json()["done"], result.text
    assert model_tools[0] == {"record_intent"}, model_tools
    assert sdk_model.calls[0].tools == ("record_intent",)
    assert {item["call_id"] for item in tool_outputs} == {
        "read_original_pdf_pages", "record_pdf_correction",
    }, tool_outputs
    read_receipt = next(item for item in tool_outputs
                        if item["call_id"] == "read_original_pdf_pages")
    assert json.loads(read_receipt["output"])["status"] == "ok"
    db.expire_all()
    request = db.query(ChatRequest).filter_by(session_id=session_id).one()
    assert request.input_json is not None, tool_outputs
    checkpoint = json.loads(request.input_json)
    assert checkpoint["pdf_evidence"][0]["corrected_text"] == "x^2"
    assert "data:image" not in request.input_json
    assert "pdf_evidence" not in result.json() and "_pdf_evidence" not in result.json()["slot_state"]
