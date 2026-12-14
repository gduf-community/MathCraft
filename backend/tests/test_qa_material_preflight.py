"""QA recall completes within one deadline and only retries a healthy miss."""

from ast import literal_eval
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from unittest.mock import Mock

import pytest
from agents import function_tool
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal
from app.errors import AppError
from app.models import ChatSession, Document, User
from app.models.bank import BankMember

from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import llm, material_retrieval, qa, retrieval, sdk_runtime, sdk_tools
from app.services.rag.skills import ChatContext
from app.services.rag.vectorstore import VectorStoreError
from test_generation_runs import resources as resources

_QUESTION = "过这点时曲线有多陡"
_REWRITE = "指定点的切线斜率与导数"


@function_tool
def search_material(query: str) -> str:
    """Search for additional textbook material."""
    pytest.fail(f"Unexpected SDK search: {query}")


@pytest.fixture
def scope(monkeypatch):
    pinned = material_retrieval.MaterialScope("bank", "doc", "original-v1", "simplified-v1")
    pin = Mock(return_value=pinned)
    monkeypatch.setattr(material_retrieval, "pin_material", pin)
    return pin


def run_qa(message=_QUESTION, **kwargs):
    return qa.answer_question(
        "bank", "doc", message, [], user_id="teacher", has_original=True,
        make_tools=lambda *_: [search_material], **kwargs,
    )


@pytest.fixture
def material_context(db, resources):
    publish_material(resources, "v1")
    return ChatContext(
        db=db, user=db.get_one(User, resources["owner"]),
        session=db.get_one(ChatSession, resources["session_id"]),
        doc_name="教材", message=_QUESTION, history=[], slot_state={},
        existing_stems=None, api_key=None, hyde_text=None, images=None,
        progress_cb=lambda *_: None, cancel_check=lambda: False,
        attachment_context="参考讲义", has_original=True,
    )


def publish_material(resources, version):
    with SessionLocal.begin() as db:
        doc = db.get_one(Document, resources["document_id"])
        doc.original_version = f"original-{version}"
        doc.simplified_version = f"simplified-{version}"


def run_scoped_qa(ctx, message=_QUESTION, **kwargs):
    return qa.answer_question(
        ctx.session.bank_id, ctx.session.document_id, message, [], user_id=ctx.user.id,
        has_original=ctx.has_original, make_tools=partial(sdk_tools.material_tools, ctx), **kwargs,
    )


def tool_outputs(sdk_model):
    last_call = sdk_model.calls[-1]
    assert isinstance(last_call.input, list)
    return [
        item["output"] for item in last_call.input
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    ]


def test_retry_prefetch_keeps_frozen_versions_after_republish(scope, monkeypatch, sdk_model):
    frozen = material_retrieval.MaterialScope("bank", "doc", "original-old", "simplified-old")
    search = Mock(return_value={
        "reranked": [{"text": "旧版本教材内容"}], "recall_incomplete": False,
    })
    monkeypatch.setattr(retrieval, "hybrid_retrieve", search)
    sdk_model.on_tool("answer_from_material", lambda _: {
        "related": True, "answer": "旧版本内容。", "coverage": "教材",
    })
    assert run_qa(pinned_scope=frozen) == "旧版本内容。"
    scope.assert_called_once_with("bank", "doc", user_id="teacher")
    assert search.call_args.kwargs["source_version"] == "simplified-old"


def test_sdk_material_uses_preflight_versions_after_republish(
    monkeypatch, sdk_model, resources, material_context,
):
    def hybrid(bank, query, *, document_id, source, source_version, cancel_check):
        return {"reranked": [{"text": f"教材 {source_version} 的检索片段"}],
                "recall_incomplete": False}

    monkeypatch.setattr(retrieval, "hybrid_retrieve", hybrid)

    def search(_):
        sdk_model.on_tool("answer_from_material", lambda _: {
            "related": True, "answer": "根据材料可知。", "coverage": "导数",
        })
        return {"query": _REWRITE, "source": "original"}

    def sources(call):
        assert "教材 simplified-v1 的检索片段" in call.input[-1]["content"]
        publish_material(resources, "v2")
        sdk_model.on_tool("search_material", search)
        return {}

    sdk_model.on_tool("document_sources", sources)
    assert run_scoped_qa(material_context) == "根据材料可知。"
    versions, hits = map(literal_eval, tool_outputs(sdk_model))
    assert versions == {"original_version": "original-v1", "simplified_version": "simplified-v1"}
    hit, = hits
    assert hit["version"] == "original-v1"
    assert hit["text"] == "教材 original-v1 的检索片段"


@pytest.mark.parametrize("fault", [
    pytest.param(VectorStoreError("query", "test_error"), id="vector-error"),
    pytest.param(SQLAlchemyError("test SQL unavailable"), id="sql-error"),
    pytest.param({"reranked": [], "recall_incomplete": True}, id="incomplete-recall"),
])
def test_sdk_material_search_failure_can_answer_from_prefetched_material(
    monkeypatch, sdk_model, material_context, fault,
):
    search = Mock(side_effect=[
        {"reranked": [{"text": "此处导数为二"}], "recall_incomplete": False}, fault,
    ])
    monkeypatch.setattr(retrieval, "hybrid_retrieve", search)

    def answer(call):
        assert any("此处导数为二" in str(item.get("content", "")) for item in call.input)
        assert list(map(literal_eval, tool_outputs(sdk_model))) == [
            {"status": "temporarily_unavailable", "reason": "retrieval_error"},
        ]
        return {"related": True, "answer": "导数为二。", "coverage": "导数"}

    def search_material(_):
        sdk_model.on_tool("answer_from_material", answer)
        return {"query": _REWRITE, "source": "original"}

    sdk_model.on_tool("search_material", search_material)
    assert run_scoped_qa(material_context) == "导数为二。"


@pytest.mark.parametrize("resource", ["membership", "document"])
def test_sdk_material_revalidates_access_after_preflight(
    monkeypatch, sdk_model, resources, material_context, resource,
):
    search = Mock(return_value={"reranked": [{"text": "教材"}], "recall_incomplete": False})
    monkeypatch.setattr(retrieval, "hybrid_retrieve", search)

    def revoke_access(_):
        with SessionLocal.begin() as db:
            if resource == "membership":
                db.execute(update(BankMember).where(
                    BankMember.bank_id == resources["bank_id"],
                    BankMember.user_id == resources["owner"],
                ).values(status="quit"))
            else:
                db.get_one(Document, resources["document_id"]).status = "deleting"
        sdk_model.on_tool("answer_from_material", lambda _: {
            "related": True, "answer": "根据材料可知。", "coverage": "导数",
        })
        return {"query": _REWRITE, "source": "simplified"}

    sdk_model.on_tool("search_material", revoke_access)
    with pytest.raises(AppError) as caught:
        run_scoped_qa(material_context)
    assert (caught.value.code, caught.value.status_code) == (
        ("BANK_NOT_FOUND", 404) if resource == "membership" else ("DOCUMENT_NOT_READY", 400)
    )
    search.assert_called_once()
    assert len(sdk_model.calls) == 1


def test_attachment_only_sdk_uses_live_metadata_and_reads_attachment(
    monkeypatch, sdk_model, resources, material_context,
):
    search = Mock(side_effect=AssertionError("attachment-only QA must not retrieve material"))
    monkeypatch.setattr(retrieval, "hybrid_retrieve", search)

    def attachment(_):
        sdk_model.on_tool("answer_from_material", lambda _: {
            "related": True, "answer": "根据材料可知。", "coverage": "参考讲义",
        })
        return {}

    def sources(call):
        assert "search_material" not in call.tools
        publish_material(resources, "v2")
        sdk_model.on_tool("read_chat_attachment", attachment)
        return {}

    sdk_model.on_tool("document_sources", sources)
    assert run_scoped_qa(
        material_context, "  ", attachment_context=material_context.attachment_context,
    ) == "根据材料可知。"
    versions, text = tool_outputs(sdk_model)
    assert literal_eval(versions) == {
        "original_version": "original-v2", "simplified_version": "simplified-v2",
    }
    assert text == "参考讲义"
    search.assert_not_called()


@pytest.mark.parametrize("rewrite_hits", [True, False])
def test_rewrite_reuses_source_versions_and_closes_sdk_search(
    monkeypatch, sdk_model, scope, rewrite_hits,
):
    requests = []

    def hybrid(bank, query, *, document_id, source, source_version, cancel_check):
        requests.append((bank, document_id, query, source, source_version))
        hits = [{"text": "导数等于切线斜率。"}] if (
            rewrite_hits and query == _REWRITE and source == "original"
        ) else []
        return {"reranked": hits, "recall_incomplete": False}

    def rewrite(name, instructions, input_items, api_key, **kwargs):
        assert name == "qa_query_rewrite"
        assert input_items == _QUESTION
        assert kwargs["retries"] == kwargs["budget_escalations"] == 0
        scope.return_value = material_retrieval.MaterialScope(
            "bank", "doc", "original-v2", "simplified-v2",
        )
        return {"query": _REWRITE}

    monkeypatch.setattr(retrieval, "hybrid_retrieve", hybrid)
    model = Mock(side_effect=rewrite)
    monkeypatch.setattr(sdk_runtime, "run_json_agent", model)
    image = "data:image/png;base64,Zml4dHVyZQ=="
    attachments = {} if rewrite_hits else {"attachment_context": "参考讲义", "images": [image]}
    assert run_qa(**attachments) == "根据材料可知。"
    assert requests == [
        ("bank", "doc", query, source, f"{source}-v1")
        for query in (_QUESTION, _REWRITE) for source in ("simplified", "original")
    ]
    scope.assert_called_once_with("bank", "doc", user_id="teacher")
    model.assert_called_once()
    call, = sdk_model.calls
    assert set(call.tools) == {"answer_from_material"}
    content = call.input[-1]["content"]
    if rewrite_hits:
        assert "导数等于切线斜率。" in content and _QUESTION in content
    else:
        assert "参考讲义" in content[0]["text"] and _QUESTION in content[0]["text"]
        assert content[1]["image_url"] == image


@pytest.mark.parametrize("query", [_QUESTION, " 过这点时曲线有多陡  ", "词" * 241, "", "导数\n斜率"])
def test_unchanged_or_invalid_rewrite_does_not_recall_again(monkeypatch, sdk_model, scope, query):
    search = Mock(return_value={"reranked": [], "recall_incomplete": False})
    rewrite = Mock(return_value={"query": query})
    monkeypatch.setattr(retrieval, "hybrid_retrieve", search)
    monkeypatch.setattr(sdk_runtime, "run_json_agent", rewrite)
    assert "没有检索到" in run_qa()
    assert [call.args[1] for call in search.call_args_list] == [_QUESTION, _QUESTION]
    rewrite.assert_called_once()
    assert not sdk_model.calls


@pytest.mark.parametrize("has_attachment", [False, True])
def test_rewrite_model_error_preserves_healthy_miss(monkeypatch, sdk_model, scope, has_attachment):
    search = Mock(return_value={"reranked": [], "recall_incomplete": False})
    rewrite = Mock(side_effect=llm.LLMError("test rewrite model unavailable"))
    monkeypatch.setattr(retrieval, "hybrid_retrieve", search)
    monkeypatch.setattr(sdk_runtime, "run_json_agent", rewrite)
    if has_attachment:
        assert run_qa(attachment_context="参考讲义") == "根据材料可知。"
        call, = sdk_model.calls
        assert set(call.tools) == {"answer_from_material"}
        assert "参考讲义" in call.input[-1]["content"]
    else:
        assert "没有检索到" in run_qa()
        assert not sdk_model.calls
    assert [call.args[1] for call in search.call_args_list] == [_QUESTION, _QUESTION]
    rewrite.assert_called_once()


@pytest.mark.parametrize("channel", ["dense", "sparse"])
def test_failed_recall_neither_falls_back_nor_rewrites(client, monkeypatch, sdk_model, scope, channel):
    dense = Mock(return_value=[])
    sparse = Mock(return_value=[])
    if channel == "dense":
        dense.side_effect = retrieval.embeddings.EmbeddingError("test embedding unavailable")
    else:
        sparse.side_effect = RuntimeError("test FTS unavailable")
    monkeypatch.setattr(retrieval.embeddings, "embed_one", Mock(return_value=[0.5]))
    if channel == "dense":
        monkeypatch.setattr(retrieval.embeddings, "embed_one", dense)
    monkeypatch.setattr(retrieval, "dense_search", Mock(return_value=[]))
    monkeypatch.setattr(retrieval.fts, "search", sparse)
    rewrite = Mock(side_effect=AssertionError("unexpected rewrite"))
    monkeypatch.setattr(sdk_runtime, "run_json_agent", rewrite)
    assert "检索暂时不可用" in run_qa()
    sparse.assert_called_once()
    rewrite.assert_not_called()
    assert not sdk_model.calls


def test_unbound_qa_uses_only_authorized_attachment_tools(sdk_model, scope):
    excerpt = "导数讲义.pdf 第 3 页：导数表示切线斜率。"
    cited = "导数表示该点的切线斜率（导数讲义.pdf，第 3 页）。"

    @function_tool
    def document_sources() -> dict:
        """读取教材版本。"""
        pytest.fail("仅附件答疑不应读取教材版本")

    @function_tool
    def read_chat_attachment() -> str:
        """读取已授权的附件。"""
        return excerpt

    def read_excerpt(call):
        assert set(call.tools) == {"read_chat_attachment", "answer_from_material"}
        assert excerpt in call.input[-1]["content"]
        assert _QUESTION in call.input[-1]["content"]
        sdk_model.on_tool("answer_from_material", lambda _: {
            "related": True, "answer": cited, "coverage": "",
        })
        return {}

    sdk_model.on_tool("read_chat_attachment", read_excerpt)
    answer = qa.answer_question(
        "", "", _QUESTION, [], attachment_context=excerpt,
        make_tools=lambda *_: [document_sources, search_material, read_chat_attachment],
    )
    assert answer == cited
    assert tool_outputs(sdk_model) == [excerpt]
    scope.assert_not_called()


def test_unbound_image_qa_reports_actual_coverage(sdk_model, scope):
    sdk_model.on_tool("answer_from_material", lambda _: {
        "related": False, "answer": "不应返回的推测", "coverage": "三角函数图像",
    })
    image = "data:image/png;base64,AQID"
    answer = qa.answer_question(
        "", "", _QUESTION, [], images=[image], image_filenames=("函数图.png",),
    )
    scope.assert_not_called()
    call, = sdk_model.calls
    parts = call.input[-1]["content"]
    assert any("函数图.png" in part.get("text", "") for part in parts)
    assert any(part.get("image_url") == image for part in parts)
    assert "当前附件" in answer and "三角函数图像" in answer
    assert "不应返回的推测" not in answer


def test_unbound_qa_without_readable_content_requests_attachment(sdk_model, scope):
    answer = qa.answer_question("", "", _QUESTION, [], attachment_context="  ")
    assert "上传" in answer and "附件" in answer and "知识库" not in answer
    scope.assert_not_called()
    assert not sdk_model.calls


def test_attachment_only_skips_prefetch_and_rewrite(monkeypatch, sdk_model, scope):
    rewrite = Mock(side_effect=AssertionError("unexpected rewrite"))
    monkeypatch.setattr(sdk_runtime, "run_json_agent", rewrite)
    assert run_qa("  ", attachment_context="参考讲义") == "根据材料可知。"
    scope.assert_not_called()
    rewrite.assert_not_called()
    call, = sdk_model.calls
    assert set(call.tools) == {"answer_from_material"}
    assert "参考讲义" in call.input[-1]["content"]


@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
def test_stalled_rewrite_stops_the_turn_before_retry(
    monkeypatch, sdk_model, scope, interruption,
):
    starts, release, stopped, canceled = (Event() for _ in range(4))
    search = Mock(return_value={"reranked": [], "recall_incomplete": False})
    monkeypatch.setattr(retrieval, "hybrid_retrieve", search)
    if interruption == "timeout":
        monkeypatch.setattr(qa, "_PREFETCH_TIMEOUT_SECONDS", 0.5)

    def rewrite(*args, cancel_check, **kwargs):
        starts.set()
        try:
            assert release.wait(10)
            cancel_check()
            pytest.fail("expired worker continued")
        finally:
            stopped.set()

    def check():
        if canceled.is_set():
            raise GenerationCanceled()

    monkeypatch.setattr(sdk_runtime, "run_json_agent", rewrite)
    with ThreadPoolExecutor(max_workers=1) as executor:
        turn = executor.submit(run_qa, cancel_check=check)
        try:
            assert starts.wait(4)
            if interruption == "cancel":
                canceled.set()
                with pytest.raises(GenerationCanceled):
                    turn.result(timeout=3)
            else:
                assert "检索暂时不可用" in turn.result(timeout=3)
        finally:
            release.set()
        assert stopped.wait(3)
    assert [call.args[1] for call in search.call_args_list] == [_QUESTION, _QUESTION]
    assert not sdk_model.calls
