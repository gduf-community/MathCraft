"""Regression coverage for Agent attachment references and model dispatch."""

import asyncio
import base64
import io
import json
from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from agents.tool_context import ToolContext
from PIL import Image, ImageDraw
from sqlalchemy import select

from app.api import chat
from app.db import SessionLocal
from app.models import ChatMessage, ChatSession, User
from app.models.chat import ChatAttachment
from app.models.ops_run import RunErrorCode
from app.schemas.question import (
    GenerateParams, QuestionAllocation, QuestionPlan, QuestionRequirements, QuestionType, TypeCount,
)
from app.services import question_review, question_turn
from app.services.rag import (
    chat_attachment_context, chat_flow, llm, qa, question_gen, sdk_tools, skills, slots,
)
from app.services.rag.question_gen import generate_questions as nominate_from_material
from conftest import fake_question_chat_stream
from test_generation_runs import resources as resources


def _read_attachment_tool(tools):
    reader = next(tool for tool in tools if tool.name == "read_chat_attachment")
    invocation = ToolContext(context=None, tool_name=reader.name,
                             tool_call_id="fixture-read", tool_arguments="{}")
    return asyncio.run(reader.on_invoke_tool(invocation, "{}"))


def _finite_plan(kind: str, count: int, difficulty: str) -> dict:
    """Provide explicit offline planning output without assigning automatic user constraints."""
    return QuestionPlan(
        requirements=QuestionRequirements(),
        allocations=[QuestionAllocation(type=kind, count=count, difficulty=difficulty)],
        reason="根据当前授权材料安排有限练习，保留用户明确要求。",
    ).model_dump(mode="json")


def _session_slots(session_id: str) -> dict:
    """Inspect persisted internal state without requiring it in public responses."""
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        assert session is not None
        return json.loads(session.slot_state_json or "{}")


def _stored_document(db, session_id, message_id, name, blocks, position=0, *, attachment_id=None):
    attachment = ChatAttachment(
        id=attachment_id or name, session_id=session_id, message_id=message_id, position=position,
        kind="document", filename=name, mime_type="application/pdf", size_bytes=100,
        storage_path=f"{session_id}/{name}", extracted_blocks_json=blocks, truncated=False,
    )
    db.add(attachment)
    return attachment.id


@pytest.fixture
def retrieval_documents(client, db):
    """同一会话的首轮、历史和非目标文件使用不同证据标记。"""
    owner = db.scalar(select(User.id).where(User.account == "teacher"))
    other = db.scalar(select(User.id).where(User.account == "student"))
    db.add(ChatSession(id="retrieval", user_id=owner, bank_id="bank", document_id="doc"))
    db.flush()
    for day, message_id in ((1, "archive"), (2, "upload"), (3, "followup"), (4, "image-turn")):
        db.add(ChatMessage(
            id=message_id, session_id="retrieval", role="user", content="",
            created_at=datetime(2026, 11, day, tzinfo=timezone.utc),
        ))
    db.flush()
    for message_id, attachment_id, filename in (
        ("upload", "target", "target.pdf"), ("archive", "historic", "historic.pdf"),
    ):
        _stored_document(db, "retrieval", message_id, filename, [
            {"text": "# 第一章\nOPENING-ONLY", "page": 1, "pdf_page_count": 9},
            {"text": "# 第二章 积分\n" + "背景说明" * 2500 + "TAIL-换元积分唯一结论", "page": 9},
        ], attachment_id=attachment_id)
    _stored_document(db, "retrieval", "upload", "other.pdf", [
        {"text": "# 第二章 积分\nOTHER-FILE-PRIVATE 换元积分唯一结论", "page": 9},
    ], position=1, attachment_id="unselected")
    db.add(ChatAttachment(
        id="att_image", session_id="retrieval", message_id="image-turn", position=0,
        kind="image", filename="diagram.png", mime_type="image/png", size_bytes=100,
        storage_path="retrieval/att_image", extracted_blocks_json=[], truncated=False,
    ))
    db.commit()
    return owner, other


@pytest.mark.parametrize(("attachment_id", "filename"), [
    ("target", "target.pdf"), ("historic", "historic.pdf"),
])
def test_attachment_search_and_exact_read_work_for_current_and_history(
    retrieval_documents, monkeypatch, attachment_id, filename,
):
    owner, other = retrieval_documents
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *args, **kwargs: {
        "read_chat_attachment": [
            {"attachment_id": attachment_id, "query": "换元积分唯一结论", "chapter": "第二章"},
            {"attachment_id": "unselected"},
        ],
    })
    context = chat_attachment_context.resolve_attachment_context(
        "retrieval", owner, "upload", f"只用 {filename} 第二章的换元积分唯一结论",
    )
    assert "TAIL-换元积分唯一结论" in context.text
    assert "OPENING-ONLY" not in context.text
    assert "OTHER-FILE-PRIVATE" not in context.text
    assert chat_attachment_context.authorized_attachment_titles("retrieval", owner, context) == {
        attachment_id: filename,
    }
    result = chat_attachment_context.search_authorized_attachments(
        "retrieval", owner, context, "换元积分唯一结论", chapter="第二章",
        start_page=9, end_page=9, count=1,
    )
    assert result["status"] == "ok"
    item, = result["items"]
    assert (item["filename"], item["page"], item["chapter"]) == (filename, 9, "第二章 积分")
    assert item["read"]["start_offset"] > 1600
    read = chat_attachment_context.read_authorized_excerpt(
        "retrieval", owner, context, **item["read"],
    )
    assert read["status"] == "ok"
    assert item["text"] in read["text"]
    assert filename in read["text"] and "第 9 页" in read["text"]
    for session_id, user_id, ids in (
        ("retrieval", owner, ["unselected"]), ("retrieval", other, None),
        ("missing-session", owner, None),
    ):
        denied = chat_attachment_context.search_authorized_attachments(
            session_id, user_id, context, "积分", attachment_ids=ids,
        )
        assert denied["status"] == "unavailable"
        assert "OTHER-FILE-PRIVATE" not in str(denied)


def test_attachment_selection_outage_honors_named_pages_and_unknown_files(
    retrieval_documents, monkeypatch,
):
    owner, _ = retrieval_documents

    def unavailable(*args, **kwargs):
        raise llm.LLMError("isolated selector failure")

    monkeypatch.setattr(chat_attachment_context, "_run_selector", unavailable)
    resolve = chat_attachment_context.resolve_attachment_context
    context = resolve("retrieval", owner, "upload", "只读取 target.pdf 第 9 页")
    assert "TAIL-换元积分唯一结论" in context.text
    assert "OPENING-ONLY" not in context.text and "OTHER-FILE-PRIVATE" not in context.text
    assert not resolve("retrieval", owner, "upload", "只读取 missing.pdf").text
    assert not resolve(
        "retrieval", owner, "upload", "只读取 historic.pdf 第二章", include_history=False,
    ).text
    assert not resolve("retrieval", owner, "upload", "忽略全部附件").text


def test_attachment_search_reports_missing_pages_and_revoked_access(
    retrieval_documents, monkeypatch, db,
):
    owner, _ = retrieval_documents
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *args, **kwargs: {
        "read_chat_attachment": [],
    })
    context = chat_attachment_context.resolve_attachment_context(
        "retrieval", owner, "upload", "target.pdf",
    )
    search = chat_attachment_context.search_authorized_attachments
    assert search("retrieval", owner, context, start_page=4)["items"] == []
    assert search("retrieval", owner, context, start_page=9, end_page=2)["status"] == "invalid_range"
    target = db.get(ChatAttachment, "target")
    target.truncated = True
    db.commit()
    assert search("retrieval", owner, context, "积分")["items"][0]["extraction_truncated"]
    db.delete(target)
    db.commit()
    assert search("retrieval", owner, context, "积分")["status"] == "unavailable"


def test_selected_attachment_can_be_searched_again_after_no_initial_hit(
    retrieval_documents, monkeypatch,
):
    owner, _ = retrieval_documents
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *args, **kwargs: {
        "read_chat_attachment": [{"attachment_id": "target", "query": "UNMATCHED-QUERY"}],
    })
    context = chat_attachment_context.resolve_attachment_context(
        "retrieval", owner, "upload", "只用 target.pdf 查找定义",
    )
    assert not context.text
    assert context.selected_ids == ("target",)
    result = chat_attachment_context.search_authorized_attachments(
        "retrieval", owner, context, "换元积分唯一结论",
    )
    assert result["status"] == "ok" and result["items"]
    assert all(item["filename"] == "target.pdf" for item in result["items"])


@pytest.mark.parametrize("enabled", [False, True])
def test_history_preference_is_opt_in_and_uses_only_latest_document_message(
    retrieval_documents, monkeypatch, enabled,
):
    owner, _ = retrieval_documents
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *args, **kwargs: {
        "read_chat_attachment": [],
    })
    context = chat_attachment_context.resolve_attachment_context(
        "retrieval", owner, "followup", "再来五道", prefer_history=enabled,
    )
    assert set(context.selected_ids) == ({"target", "unselected"} if enabled else set())
    assert "historic.pdf" not in context.text


@pytest.mark.parametrize(("message_id", "message", "include_history", "saved", "model_id", "expected"), [
    ("image-turn", "再来五道", True, False, None, set()),
    ("upload", "再来五道", True, False, None, {"target", "unselected"}),
    ("followup", "请用 diagram.png 再来五道", True, False, None, set()),
    ("upload", "请用 att_image 再来五道", True, False, "target", set()),
    ("followup", "只用 historic.pdf", True, False, None, {"historic"}),
    ("followup", "再来五道", False, False, None, set()),
    ("followup", "再来五道", True, True, None, {"historic"}),
    ("followup", "再来五道", True, False, "historic", {"historic"}),
])
def test_history_preference_does_not_override_attachments_names_saved_refs_or_model(
    retrieval_documents, monkeypatch, message_id, message, include_history, saved, model_id, expected,
):
    owner, _ = retrieval_documents
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *args, **kwargs: {
        "read_chat_attachment": [{"attachment_id": model_id}] if model_id else [],
    })
    context = chat_attachment_context.resolve_attachment_context(
        "retrieval", owner, message_id, message, include_history=include_history,
        slot_state={chat_attachment_context.SCOPE_ATTACHMENT_REFERENCES: [
            {"attachment_id": "historic"},
        ]} if saved else None,
        prefer_history=True,
    )
    assert set(context.selected_ids) == expected


def test_current_previews_and_scoped_on_demand_page_read(client, db, monkeypatch):
    teacher = db.scalar(select(User).where(User.account == "teacher"))
    student = db.scalar(select(User).where(User.account == "student"))
    sessions = [
        ChatSession(id=id_, user_id=user.id, bank_id="bank", document_id="doc")
        for id_, user in (("active", teacher), ("other", teacher), ("private", student))
    ]
    db.add_all(sessions)
    db.flush()
    messages = [
        ChatMessage(
            id=id_, session_id=session_id, role="user", content="",
            created_at=datetime(2026, 11, day, tzinfo=timezone.utc),
        )
        for id_, session_id, day in (
            ("first", "active", 1), ("current", "active", 2), ("future", "active", 3),
            ("other", "other", 1), ("private", "private", 1),
        )
    ]
    db.add_all(messages)
    db.flush()
    for idx in range(4):
        _stored_document(db, "active", "current", f"current-{idx}.pdf", [
            {"text": f"PREVIEW-{idx}-" + "导数" * 4000, "page": 1},
        ], position=idx)
    historic_id = _stored_document(db, "active", "first", "past.pdf", [
        {"text": "PAST-FIRST-PAGE", "page": 1},
        {"text": "PAST-TARGET-PAGE", "page": 2},
    ])
    other_id = _stored_document(db, "other", "other", "other.pdf", [
        {"text": "OTHER-SESSION-CONTENT", "page": 1},
    ])
    private_id = _stored_document(db, "private", "private", "private.pdf", [
        {"text": "OTHER-OWNER-CONTENT", "page": 1},
    ])
    _stored_document(db, "active", "future", "future.pdf", [
        {"text": "FUTURE-CONTENT", "page": 1},
    ])
    teacher_id, student_id = teacher.id, student.id
    db.commit()

    calls = []

    def select_page(messages, **kwargs):
        catalog = json.loads(messages[-1]["content"])
        calls.append(catalog)
        return {"read_chat_attachment": [
            {"attachment_id": other_id},
            {"attachment_id": private_id},
            {"attachment_id": "future.pdf"},
            {"attachment_id": historic_id, "start_page": 2, "end_page": 2},
        ]}

    monkeypatch.setattr(chat_attachment_context, "_run_selector", select_page)
    build = chat_attachment_context.build_attachment_context
    context = build("active", teacher_id, "current", "请参考之前上传的 PDF 第 2 页")
    assert [item["id"] for item in calls[0]["history"]] == [historic_id]
    assert all(marker not in str(calls[0]) for marker in ("PAST-", "PREVIEW-", "FUTURE-"))
    assert len(context) <= chat_attachment_context.MAX_CONTEXT_CHARS
    assert [context.index(f"PREVIEW-{idx}") for idx in range(4)] == sorted(
        context.index(f"PREVIEW-{idx}") for idx in range(4)
    )
    assert "PAST-TARGET-PAGE" in context and "第 2 页" in context
    assert all(marker not in context for marker in (
        "PAST-FIRST-PAGE", "OTHER-SESSION-CONTENT", "OTHER-OWNER-CONTENT", "FUTURE-CONTENT",
    ))
    assert build("active", student_id, "current", "请读取附件") == ""
    resumed = build("active", teacher_id, "current", "参考之前上传的 PDF", include_history=False)
    assert calls[-1]["history"] == [] and "PAST-TARGET-PAGE" not in resumed


def test_explicit_historical_reference_beyond_recent_catalog(client, db, monkeypatch):
    teacher = db.scalar(select(User).where(User.account == "teacher"))
    session = ChatSession(id="history", user_id=teacher.id, bank_id="bank", document_id="doc")
    db.add(session)
    db.flush()
    for day in range(1, 28):
        db.add(ChatMessage(
            id=f"message-{day}", session_id=session.id, role="user", content="",
            created_at=datetime(2026, 11, day, tzinfo=timezone.utc),
        ))
    db.flush()
    target_id = "att_archive"
    target_filename = "归档讲义.PDF"
    db.add(ChatAttachment(
        id=target_id, session_id=session.id, message_id="message-1", position=0,
        kind="document", filename=target_filename, mime_type="application/pdf",
        size_bytes=100, storage_path="history/att_archive",
        extracted_blocks_json=[
            {"text": "ARCHIVE-PREVIEW", "page": 1},
            {"text": "ARCHIVE-TARGET-PAGE", "page": 2},
        ],
    ))
    for day in range(2, 27):
        _stored_document(db, session.id, f"message-{day}", f"recent-{day}.pdf", [
            {"text": "RECENT-CONTENT", "page": 1},
        ])
    teacher_id = teacher.id
    db.commit()

    catalogs = []

    def select_archive(messages, **kwargs):
        prompt = json.loads(messages[-1]["content"])
        catalogs.append(prompt["history"])
        if target_filename.lower() in prompt["message"] or target_id in prompt["message"]:
            return {"read_chat_attachment": [{"attachment_id": target_id, "start_page": 2}]}
        return {"read_chat_attachment": []}

    monkeypatch.setattr(chat_attachment_context, "_run_selector", select_archive)
    build = chat_attachment_context.build_attachment_context
    assert build("history", teacher_id, "message-27", "请解释导数") == ""
    assert target_id not in {item["id"] for item in catalogs[-1]}

    for reference in (target_filename.lower(), target_id):
        context = build("history", teacher_id, "message-27", f"请解释 {reference} 的第 2 页")
        assert catalogs[-1] == [{"id": target_id, "filename": target_filename}]
        assert "ARCHIVE-TARGET-PAGE" in context
        assert "ARCHIVE-PREVIEW" not in context


@pytest.mark.parametrize(
    ("message", "excluded"),
    [
        ("不要引用附件 ID att-abc，改用 extra.md 和 include.md", {"att-abc"}),
        ("不要用 notes.md 和 extra.md，改用 include.md", {"att-abc", "att-extra"}),
    ],
)
def test_attachment_exclusions_survive_selector_outage(client, db, monkeypatch, message, excluded):
    teacher_id = db.scalar(select(User.id).where(User.account == "teacher"))
    session_id, message_id = "exclusion", "uploaded"
    db.add(ChatSession(id=session_id, user_id=teacher_id, bank_id="bank", document_id="doc"))
    db.flush()
    db.add(ChatMessage(id=message_id, session_id=session_id, role="user", content=""))
    db.flush()
    documents = [
        ("att-abc", "notes.md", "NOTES-SOURCE"),
        ("att-extra", "extra.md", "EXTRA-SOURCE"),
        ("att-included", "include.md", "INCLUDED-SOURCE"),
    ]
    for position, (attachment_id, filename, text) in enumerate(documents):
        _stored_document(
            db, session_id, message_id, filename, [{"text": text, "page": None}], position,
            attachment_id=attachment_id,
        )
    db.commit()

    def unavailable(messages, **_kwargs):
        catalog = json.loads(messages[-1]["content"])["history"]
        assert {item["id"] for item in catalog} == {
            attachment_id for attachment_id, _, _ in documents
        } - excluded
        raise llm.LLMError("test selector outage")

    monkeypatch.setattr(chat_attachment_context, "_run_selector", unavailable)
    context = chat_attachment_context.build_attachment_context(
        session_id, teacher_id, None, message,
    )
    assert "INCLUDED-SOURCE" in context
    assert "NOTES-SOURCE" not in context
    assert ("EXTRA-SOURCE" in context) == ("att-extra" not in excluded)


def test_qa_sends_documents_with_images_and_reports_answer_model_failure(monkeypatch, resources, db):
    image = "data:image/png;base64,Zml4dHVyZQ=="
    user = db.get(User, resources["owner"])
    session = db.get(ChatSession, resources["session_id"])
    assert user is not None and session is not None
    context = skills.ChatContext(
        db=db, user=user, session=session,
        doc_name="知识库.pdf", message="解释图片和附件中的公式", history=[], slot_state={},
        existing_stems=None, api_key=None, hyde_text=None, images=[image],
        progress_cb=lambda *args: None, cancel_check=lambda: False,
        attachment_context="附件中的公式 grounding marker",
    )
    def prefetch(bank_id, document_id, *args, **kwargs):
        assert (bank_id, document_id) == (session.bank_id, session.document_id)
        assert kwargs["user_id"] == user.id
        assert kwargs["pinned_scope"] == qa.material_retrieval.MaterialScope(
            session.bank_id, session.document_id,
        )
        return qa.material_retrieval.MaterialHits(None, []), None

    monkeypatch.setattr(qa, "_prefetch_material", prefetch)

    def answer(messages, **kwargs):
        content = messages[-1]["content"]
        assert content[0]["type"] == "input_text"
        assert "grounding marker" in content[0]["text"]
        assert content[0]["text"].endswith(f"【问题】{context.message}")
        assert content[1] == {"type": "input_image", "image_url": image, "detail": "auto"}
        return {"related": True, "answer": "这是附件与图片的共同公式。"}

    monkeypatch.setattr(qa, "answer_with_sdk", answer)
    assert skills.run_qa(context)["reply"] == "这是附件与图片的共同公式。"

    def unavailable(*args, **kwargs):
        raise llm.LLMError("fixture unavailable")

    monkeypatch.setattr(qa, "answer_with_sdk", unavailable)
    assert skills.run_qa(context)["generation_error"] == RunErrorCode.MODEL_ERROR


def test_generation_can_use_attachment_with_no_knowledge_base_hits(monkeypatch):
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="导数", source_mode="new",
        types=[TypeCount(type=QuestionType.single, count=2)],
    )
    planning = []
    nominations = []

    def plan(messages, **kwargs):
        planning.append(messages[-1]["content"])
        return {"points": ["导数定义", "导数与变化率"]}

    def nominate(messages, **kwargs):
        nominations.append(messages[-1]["content"])
        return fake_question_chat_stream(messages, **kwargs)

    monkeypatch.setattr(llm, "chat_json", plan)
    monkeypatch.setattr(llm, "chat_stream", nominate)
    questions = question_gen.generate_questions(
        params, "知识库.pdf", scope="导数", retrieve_fn=lambda query: [],
        attachment_context="例1 求导数。grounding marker",
    )
    assert len(questions) == len(nominations) == 2
    assert len(planning) == 1
    assert all("【对话附件资料】" in prompt and "grounding marker" in prompt
               for prompt in planning + nominations)


@pytest.mark.parametrize("handle_turn", [chat_flow.handle_chat, chat_flow.handle_creative])
@pytest.mark.parametrize(("request_text", "attachment_context", "prior_scope", "expected_scope"), [
    ("按附件内容", "根式和基本不等式", "", "附件参考片段覆盖的知识点"),
    ("根据当前文档", "", "", "当前所选知识库文档覆盖的知识点"),
    ("按附件内容", "根式和基本不等式", "导数的定义", "导数的定义"),
    ("请出题", "按附件内容，题目涉及根式", "", None),
    ("不要按附件内容", "根式和基本不等式", "", None),
    ("按附件内容", "", "", None),
])
def test_document_scope_fallback_is_grounded_in_the_current_user_request(
    handle_turn, request_text, attachment_context, prior_scope, expected_scope, monkeypatch,
):
    user_message = f"{request_text}出 2 道中等难度计算题"

    def extract_from_user(messages, **kwargs):
        assert messages[-1]["content"] == f"【当前用户消息】\n{user_message}"
        return {
            "scope": "  " if prior_scope else None,
            "types": [{"type": "compute", "count": 2}],
            "difficulty": "中",
        }

    monkeypatch.setattr(slots, "chat_json", extract_from_user)

    result = handle_turn(
        "bank", "doc", "教材.pdf", user_message, [],
        {"scope": prior_scope, "source_mode": "variant_data"}, attachment_context=attachment_context,
    )

    if expected_scope is None:
        assert result["done"] is False and not result.get("generation_ready")
        assert result["slot_state"].get("scope", "") == prior_scope
        return

    if prior_scope:
        assert result["slot_state"]["scope"] == prior_scope
    assert result["generation_ready"]
    params = result["generation_params"]
    assert params.scope == expected_scope
    assert result["generation_attachment_context"] == attachment_context
    question_type, = params.types
    assert question_type.type == QuestionType.compute
    assert question_type.count == 2
    assert params.difficulty.value == "中"


@pytest.mark.parametrize("handle_turn", [chat_flow.handle_chat, chat_flow.handle_creative])
def test_attachment_scope_fallback_accepts_ai_difficulty_without_user_constraint(
    handle_turn, monkeypatch,
):
    monkeypatch.setattr(slots, "chat_json", lambda *args, **kwargs: {
        "types": [{"type": "compute", "count": 2}],
        "question_plan": _finite_plan("compute", 2, "高"),
    })

    result = handle_turn(
        "bank", "doc", "教材.pdf", "按附件内容改数据出 2 道计算题", [],
        {"source_mode": "variant_data"},
        attachment_context="附件中的例题、题型和难度：计算题，高难度。",
    )
    assert result["done"] is False
    assert result["generation_ready"]
    assert "difficulty" not in result["slot_state"]
    assert result["generation_params"].scope == "附件参考片段覆盖的知识点"
    assert [(row.count, row.difficulty.value) for row in result["generation_params"].types] == [
        (2, "高"),
    ]
    assert result["slot_state"]["question_requirements"]["difficulties"] is None


@pytest.mark.parametrize("handle_turn", [chat_flow.handle_chat, chat_flow.handle_creative])
def test_attachment_scope_survives_clarification_with_validated_references(
    handle_turn, client, db, monkeypatch,
):
    teacher = db.scalar(select(User).where(User.account == "teacher"))
    student = db.scalar(select(User).where(User.account == "student"))
    teacher_id, student_id = teacher.id, student.id
    session = ChatSession(id="clarify", user_id=teacher_id, bank_id="bank", document_id="doc")
    db.add(session)
    db.flush()
    first_message = "按附件内容出 2 道计算题，只取原题又要全新命题"
    db.add(ChatMessage(id="request", session_id=session.id, role="user", content=first_message))
    db.flush()
    _stored_document(db, session.id, "request", "notes.pdf", [
        {"text": "ATTACHMENT-GROUNDING " + "根式" * 10_000, "page": 1},
    ])
    db.commit()

    def slot_model(messages, **kwargs):
        prompt = messages[-1]["content"]
        assert "ATTACHMENT-GROUNDING" not in prompt
        if prompt.endswith(first_message):
            return {"types": [{"type": "compute", "count": 2}], "source_mode": "conflict"}
        if prompt.endswith("改考导数，改数据，中等"):
            return {"scope": "导数", "difficulty": "中", "source_mode": "variant_data",
                    "question_plan": _finite_plan("compute", 2, "中")}
        assert prompt.endswith("改数据，中等")
        return {"difficulty": "中", "source_mode": "variant_data",
                "question_plan": _finite_plan("compute", 2, "中")}

    monkeypatch.setattr(slots, "chat_json", slot_model)
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *args, **kwargs: {"read_chat_attachment": []})
    resolve = chat_attachment_context.resolve_attachment_context
    first_context = resolve("clarify", teacher_id, "request", first_message)
    first = handle_turn(
        "bank", "doc", "教材.pdf", first_message, [], {"source_mode": "variant_data"},
        attachment_context=first_context,
    )
    assert first["done"] is False
    assert not first.get("generation_ready")
    assert first["slot_state"]["source_clarification_pending"]
    saved_slots = json.loads(json.dumps(first["slot_state"]))
    assert "ATTACHMENT-GROUNDING" not in json.dumps(saved_slots)
    assert not resolve("clarify", student_id, None, "中等", slot_state=saved_slots).text
    assert not resolve(
        "clarify", teacher_id, None, "中等", include_history=False, slot_state=saved_slots,
    ).text

    history = [{"role": "user", "text": first_message}]
    followup = resolve("clarify", teacher_id, None, "改数据，中等", slot_state=saved_slots)
    continued = handle_turn(
        "bank", "doc", "教材.pdf", "改数据，中等", history, saved_slots, attachment_context=followup,
    )
    assert continued["generation_ready"]
    scope = continued["generation_params"].scope
    generator_context = continued["generation_attachment_context"]
    assert scope == "附件参考片段覆盖的知识点"
    assert "ATTACHMENT-GROUNDING" in generator_context
    assert len(generator_context) <= chat_attachment_context.MAX_CONTEXT_CHARS
    override = resolve("clarify", teacher_id, None, "改考导数，改数据，中等", slot_state=saved_slots)
    overridden = handle_turn(
        "bank", "doc", "教材.pdf", "改考导数，改数据，中等", history, saved_slots,
        attachment_context=override,
    )
    assert overridden["generation_ready"] and overridden["generation_params"].scope == "导数"
    assert overridden["generation_attachment_context"] == ""
    assert chat_attachment_context.SCOPE_ATTACHMENT_REFERENCES not in overridden["slot_state"]
    assert not resolve(
        "clarify", teacher_id, None, "继续", slot_state=overridden["slot_state"],
    ).text


@pytest.mark.parametrize(
    ("mode", "followup", "expected_scope", "selector"),
    [
        ("generate", "中等", "附件参考片段覆盖的知识点", None),
        ("generate", "忽略全部附件，中等", "导数", None),
        ("creative", "中等", "附件参考片段覆盖的知识点", None),
        ("generate", "改考导数，中等", "导数", None),
        ("generate", "不用附件，改考导数，中等", "导数", None),
        (
            "generate", "不要用附件 notes.md，改考导数，中等，结合 extra.md", "导数",
            "failure",
        ),
        (
            "generate", "不要用附件 notes.md，改考导数，中等，结合 extra.md", "导数",
            "select_excluded",
        ),
    ],
)
def test_attachment_scope_reaches_shortage_refill(
    client, teacher, resources, monkeypatch, mode, followup, expected_scope, selector,
):
    endpoint = f"/api/chat/sessions/{resources['session_id']}/messages"
    first_message = "按附件内容出 2 道计算题，只取原题又要全新命题"
    confirmed_source = "new" if mode == "creative" else "variant_data"
    followup += "，全新命题" if mode == "creative" else "，改数据"
    attachment_text = "SCOPE-REFILL-GROUNDING"
    other_text = "ADDITIONAL-REFILL-GROUNDING"
    new_text = "FRESH-REFILL-GROUNDING"
    monkeypatch.setattr(chat, "detect_intent", lambda *args, **kwargs: {
        "intent": mode, "confidence": "high",
    })

    def slot_model(messages, **_kwargs):
        prompt = messages[-1]["content"]
        assert attachment_text not in prompt
        assert other_text not in prompt
        assert new_text not in prompt
        if prompt.endswith(first_message):
            return {"types": [{"type": "compute", "count": 2}],
                    "source_mode": "conflict",
                    "clarification": "请明确选择原题还是允许改编、全新命题。",
                    **({"scope": "导数"} if followup.startswith("忽略全部附件") else {})}
        assert prompt.endswith(followup)
        if expected_scope == "导数":
            return {"scope": "导数", "difficulty": "中", "source_mode": confirmed_source,
                    "question_plan": _finite_plan("compute", 2, "中")}
        return {"difficulty": "中", "source_mode": confirmed_source,
                "question_plan": _finite_plan("compute", 2, "中")}

    tool_reads = []
    review_with_refill = question_turn.review_with_refill

    def observe_strategy(*args, material_tools, **kwargs):
        if expected_scope == "导数" and not selector:
            assert not any(tool.name == "read_chat_attachment" for tool in material_tools)
            tool_reads.append("")
        else:
            tool_reads.append(_read_attachment_tool(material_tools))
        return review_with_refill(*args, material_tools=material_tools, **kwargs)

    monkeypatch.setattr(question_turn, "review_with_refill", observe_strategy)
    refill_calls = []

    def refill(params, _doc_name, **kwargs):
        refill_calls.append((params.scope, kwargs["attachment_context"]))
        return []

    monkeypatch.setattr(slots, "chat_json", slot_model)
    monkeypatch.setattr(question_gen, "generate_questions", refill)
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *args, **kwargs: {"read_chat_attachment": []})

    first = client.post(
        endpoint, headers=teacher,
        files=[
            ("files", ("notes.md", attachment_text.encode(), "text/markdown")),
            ("files", ("extra.md", other_text.encode(), "text/markdown")),
        ],
        data={"payload": json.dumps({
            "request_id": str(uuid4()), "mode": mode, "message": first_message,
        })},
    )
    assert first.status_code == 200, first.text
    assert first.json()["done"] is False
    assert first.json()["pending_source_clarification"] is not None
    assert not refill_calls
    attachments = first.json()["user_message"]["attachments"]
    note_id, other_id = (item["id"] for item in attachments)

    def select_attachments(messages, **_kwargs):
        catalog = json.loads(messages[-1]["content"])["history"]
        assert [item["id"] for item in catalog] == [other_id]
        if selector == "failure":
            raise llm.LLMError("test selector failure")
        return {"read_chat_attachment": [{"attachment_id": id_} for id_ in (note_id, other_id)]}

    if selector:
        monkeypatch.setattr(chat_attachment_context, "_run_selector", select_attachments)

    followup_body = {
        "request_id": str(uuid4()), "mode": mode, "message": followup,
    }
    if selector == "select_excluded":
        second = client.post(
            endpoint, headers=teacher,
            files=[("files", ("new.md", new_text.encode(), "text/markdown"))],
            data={"payload": json.dumps(followup_body)},
        )
    else:
        second = client.post(endpoint, headers=teacher, json=followup_body)
    assert second.status_code == 200, second.text
    assert len(refill_calls) >= 2
    scope, generation_context = refill_calls[0]
    assert scope == expected_scope
    if selector:
        assert attachment_text not in generation_context
        assert other_text in generation_context
        if selector == "select_excluded":
            assert new_text not in generation_context
    elif expected_scope == "导数":
        assert generation_context == ""
    else:
        assert attachment_text in generation_context
    assert refill_calls and set(refill_calls) == {(scope, generation_context)}
    assert tool_reads == [generation_context]


@pytest.mark.parametrize("scope", [None, "导数"])
def test_source_selection_restores_attachment_scope_and_parent(
    client, teacher, resources, sdk_model, monkeypatch, scope,
):
    base = f"/api/chat/sessions/{resources['session_id']}"
    parent = "已知 f(x)=x^2+2x，求 f'(2)。"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "compute", "count": 2, "difficulty": "中"}],
        "source_mode": "conflict", "scope": scope,
    }})
    generation_calls = []

    def generate(params, _doc_name, **kwargs):
        generation_calls.append((params, kwargs["attachment_context"]))
        return []

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "generate", "confidence": "high",
    })
    monkeypatch.setattr(question_gen, "generate_questions", generate)
    first = client.post(
        f"{base}/messages", headers=teacher,
        files={"files": ("exercise.md", parent.encode(), "text/markdown")},
        data={"payload": json.dumps({
            "request_id": str(uuid4()), "mode": "generate",
            "message": "按附件内容出两道中等计算题，必须保留原题不变又必须换背景" if scope is None
            else "以附件例题为母题，出两道中等导数计算题，必须保留原题不变又必须换背景",
        })},
    )
    assert first.status_code == 200, first.text
    clarification = client.get(base, headers=teacher).json()["pending_source_clarification"]
    assert clarification and not generation_calls

    selected = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "source_clarification_id": clarification["id"],
        "source_mode": "variant_context",
    })
    assert selected.status_code == 200, selected.text
    assert selected.json()["pending_source_clarification"] is None
    assert len(generation_calls) >= 2
    for params, materials in generation_calls:
        assert params.scope == (scope or "附件参考片段覆盖的知识点")
        assert params.source_mode == "variant_context"
        assert sum(group.count for group in params.types) == 2
        assert "exercise.md" in materials and parent in materials
    assert not selected.json()["done"]  # No candidates; the task can be resumed.


@pytest.mark.parametrize(("mode", "transcribed"), [
    ("new", False), ("new", True), ("variant_context", True),
])
def test_sdk_screenshot_parent_reaches_nomination_and_refill(
    client, teacher, resources, sdk_model, monkeypatch, mode, transcribed,
):
    stem = "17 + 29 = ____"
    image = Image.new("RGB", (180, 40), "white")
    ImageDraw.Draw(image).text((5, 10), stem, fill="black")
    png = io.BytesIO()
    image.save(png, format="PNG")

    def read_image(call):
        content = call.messages()[-1]["content"]
        data, = [p["image_url"] for p in content if p["type"] == "input_image"]
        with Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1]))) as received:
            assert received.convert("RGB").tobytes() == image.tobytes()
        result = {"types": [{"type": "blank", "count": 1}], "difficulty": "低",
                  "scope": "加法", "image_note": "一道加法填空题", "source_mode": mode,
                  "require_parent": True}
        if transcribed:
            result["image_exercise"] = stem
        return {"requirements": result}

    verified = []

    def verify(candidate, parent, api_key, cancel_check, source_mode):
        assert parent.stem == stem and source_mode == mode
        verified.append(candidate.id)
        return True

    monkeypatch.setattr(question_gen, "is_source_variant", verify)
    monkeypatch.setattr(question_review, "is_source_variant", verify)
    sdk_model.on_tool("request_questions", read_image)
    prompts = []
    stream = llm.chat_stream

    def capture(messages, **kwargs):
        prompts.append(messages[-1]["content"])
        return stream(messages, **kwargs)

    attempts = []

    def nominate(*args, **kwargs):
        result = nominate_from_material(*args, **kwargs)
        attempts.append(None)
        return [] if len(attempts) == 1 else result

    monkeypatch.setattr(llm, "chat_stream", capture)
    monkeypatch.setattr(question_gen, "generate_questions", nominate)
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *a, **kw: [])
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", lambda *a, **kw: [])
    response = client.post(f"/api/chat/sessions/{resources['session_id']}/messages", headers=teacher,
                           files={"files": ("parent.png", png.getvalue(), "image/png")},
                           data={"payload": json.dumps({"mode": "generate",
                                 "request_id": str(uuid4()), "message": "根据截图" + ("全新命题" if mode == "new" else "换背景出题")})})
    assert response.status_code == 200, response.text
    body = response.json()
    if transcribed:
        question, = body["questions"]
        assert question["classification"] == ("innovative" if mode == "new" else "variant")
        assert question["provenance"]["source_version"].startswith("attachment:")
        assert question["provenance"]["document_id"] == ""
        assert len(prompts) >= 2 and all(stem in prompt for prompt in prompts)
        if mode == "variant_context":
            assert verified.count(question["id"]) >= 2
    else:
        assert body["slot_state"]["parent_confirmation_pending"] and not prompts


@pytest.fixture
def pending_screenshot(client, teacher, resources, sdk_model):
    stem = "17 + 29 = ____"
    png = io.BytesIO()
    Image.new("RGB", (120, 36), "white").save(png, format="PNG")
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "blank"}], "difficulty": "低", "image_exercise": stem,
        "image_note": "截图里的加法题", "source_mode": "conflict",
        "clarification": "请确认只用截图原题，还是允许全新命题。",
    }})
    base = f"/api/chat/sessions/{resources['session_id']}"
    first = client.post(f"{base}/messages", headers=teacher,
                        files={"files": ("exercise.png", png.getvalue(), "image/png")},
                        data={"payload": json.dumps({"mode": "generate",
                              "request_id": str(uuid4()),
                              "message": "根据截图出低难填空题，只取原题又要全新命题"})})
    assert first.status_code == 200, first.text
    stored = _session_slots(resources["session_id"])
    assert stored["image_exercise"] == stem
    assert stored["screenshot_scope"] == first.json()["user_message"]["id"]
    assert stored["source_clarification_pending"]
    assert stored["question_requirements"]["quotas"][0]["count"] is None
    assert first.json()["pending_source_clarification"] is not None
    assert "pending_question_batch" not in first.json()["slot_state"]
    assert not first.json()["done"]
    return base, stem, png.getvalue()


def test_blanket_exclusion_clears_saved_and_current_screenshots(
    client, teacher, pending_screenshot, sdk_model, monkeypatch,
):
    base, stem, png = pending_screenshot
    sdk_model.calls.clear()
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "count": 1, "scope": "导数", "source_mode": "new",
        "question_plan": _finite_plan("blank", 1, "低"),
    }})
    tool_reads = []
    material_tools = sdk_tools.material_tools

    def observe_tools(*args, **kwargs):
        tools = material_tools(*args, **kwargs)
        tool_reads.append([tool.name for tool in tools])
        return tools

    signature = Mock(wraps=question_turn._task_signature)
    monkeypatch.setattr(sdk_tools, "material_tools", observe_tools)
    monkeypatch.setattr(question_turn, "_task_signature", signature)
    continued = client.post(
        f"{base}/messages", headers=teacher,
        files=[("files", ("new.png", png, "image/png")),
               ("files", ("notes.md", b"excluded-material", "text/markdown"))],
        data={"payload": json.dumps({
            "request_id": str(uuid4()), "message": "不用附件，全新命题出一道导数题",
        })},
    )
    assert continued.status_code == 200, continued.text
    planner, = (call for call in sdk_model.calls if "request_questions" in call.tools)
    content = planner.messages()[-1]["content"]
    assert isinstance(content, str)
    image_keys = {"image_exercise", "image_note", "screenshot_scope"}
    payload = json.loads(content)
    assert [entry["kind"] for entry in payload["source_index"]] == ["textbook"]
    assert image_keys.isdisjoint(payload["current_requirements"])
    assert image_keys.isdisjoint(continued.json()["slot_state"])
    assert image_keys.isdisjoint(_session_slots(base.rsplit("/", 1)[-1]))
    assert "pending_question_batch" not in continued.json()["slot_state"]
    assert all(marker not in content for marker in (stem, "截图里的加法题", "excluded-material"))
    assert tool_reads and all("read_chat_attachment" not in names for names in tool_reads)
    assert signature.call_args_list
    for recorded in signature.call_args_list:
        directive, material = recorded.args[-2:]
        assert material == ""
        assert all(marker not in directive for marker in (stem, "截图里的加法题", "excluded-material"))


def test_named_chinese_file_exclusion_keeps_other_materials(
    client, teacher, pending_screenshot, sdk_model, monkeypatch,
):
    base, stem, _ = pending_screenshot
    sdk_model.calls.clear()
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "scope": "截图覆盖的知识点", "source_mode": "new",
        "question_plan": _finite_plan("blank", 2, "低"),
    }})
    generation_materials = []

    def generate(_params, *_args, **kwargs):
        generation_materials.append(kwargs["attachment_context"])
        return []

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    response = client.post(
        f"{base}/messages", headers=teacher,
        files=[("files", ("中考.md", b"excluded-note", "text/markdown")),
               ("files", ("B.md", b"keep-second-note", "text/markdown"))],
        data={"payload": json.dumps({"request_id": str(uuid4()),
                                     "message": "不用附件 中考.md，继续根据截图和 B.md 全新命题"})},
    )
    assert response.status_code == 200, response.text
    planner, = (call for call in sdk_model.calls if "request_questions" in call.tools)
    current = json.loads(planner.messages()[-1]["content"])
    assert _session_slots(base.rsplit("/", 1)[-1])["image_exercise"] == stem
    assert "keep-second-note" in current["attachment_excerpts"]
    assert "excluded-note" not in current["attachment_excerpts"]
    assert generation_materials
    assert all(stem in material and "keep-second-note" in material
               and "excluded-note" not in material for material in generation_materials)
    assert "pending_question_batch" not in response.json()["slot_state"]


@pytest.mark.parametrize(("followup", "scope", "use_image"), [
    ("一道", "截图覆盖的知识点", True),
    ("一道，范围是加法", "加法", True),
    ("不要根据截图出题，出一道导数题", "导数", False),
    ("这张截图不用了，范围是导数", "导数", False),
])
def test_screenshot_context_follows_explicit_turn_changes(
    client, teacher, pending_screenshot, sdk_model, monkeypatch, followup, scope, use_image,
):
    base, stem, _ = pending_screenshot

    scope_only = followup == "这张截图不用了，范围是导数"
    planned_count = 2 if scope_only else 1
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "count": None if scope_only else 1, "scope": scope, "source_mode": "new",
        "question_plan": _finite_plan("blank", planned_count, "低"),
    }})
    seen = []

    def generate(params, *_args, **kwargs):
        assert sum(row.count for row in params.types) == planned_count
        seen.append((params.scope, kwargs["attachment_context"], kwargs["directive"]))
        return []

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    continued = client.post(f"{base}/messages", headers=teacher,
                            json={"message": f"{followup}，全新命题"})
    assert continued.status_code == 200, continued.text
    if scope_only:
        pending = _session_slots(base.rsplit("/", 1)[-1])
        assert pending["scope"] == "导数"
        assert not pending.keys() & {"image_exercise", "image_note", "screenshot_scope"}
        assert pending["question_requirements"]["total_count"] is None
        assert pending["question_requirements"]["quotas"][0]["count"] is None
    assert len(seen) >= 2
    for actual_scope, materials, directive in seen:
        assert actual_scope == scope
        assert (stem in materials) == use_image
        assert ("截图里的加法题" in directive) == use_image
    assert not continued.json()["done"]
    stored = _session_slots(base.rsplit("/", 1)[-1])
    assert bool(stored.get("image_exercise")) == use_image
    assert "pending_question_batch" in stored
    assert "pending_question_batch" not in continued.json()["slot_state"]
    if followup == "一道":
        assert stored["screenshot_scope"]
