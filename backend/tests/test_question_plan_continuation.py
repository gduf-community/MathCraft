"""Chapter evidence and publication checkpoints survive only valid task continuations."""

import json
from dataclasses import replace
from threading import Event

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Bank, BankMember, Document, User
from app.models.chat import ChatSession
from app.models.question import Question as SavedQuestion
from app.schemas.question import (
    ChapterReference, ChapterSourceRequirement, GenerateParams, OriginalPartialItem, Question, QuestionAllocation,
    QuestionPlan, QuestionProvenance, QuestionRequirements, QuestionType, TypeCount,
    RequirementConstraint,
    TemporaryChapterRange,
)
from app.services import generation, question_planning, question_review, question_turn
from app.services.generation_cancellation import GenerationCanceled
from app.services.question_review import ReviewStats
from app.services.rag import chapter_material, chat_flow, llm, question_gen
from app.services.rag.chat_attachment_context import AttachmentContext, _Read
from app.services.rag.original_source import SourceExercise, original_candidate_id
from app.services.rag.skills import ChatContext
from sdk_model_support import question_strategy_state
from test_chat_modes import chat_context as chat_context


pytestmark = pytest.mark.usefixtures("client")


CHAPTER = ChapterReference(id="chapter-1", title="第一章 导数")


def _params(count=2, *, chapter=CHAPTER):
    plan = QuestionPlan(
        requirements=QuestionRequirements(scope="导数", chapters=[chapter] if chapter else []),
        allocations=[QuestionAllocation(
            target_chapter=chapter, type="compute", difficulty="中", count=count,
        )], reason="按考点分配有限题量", original_version="v1",
        catalog=[chapter] if chapter else [], catalog_complete=True,
    )
    return GenerateParams(
        kb_id="bank", doc_id="doc", scope="导数", source_mode="new", original_version="v1",
        types=[TypeCount(type="compute", count=count)], question_plan=plan, allow_knowledge_only=True,
    )


def _question(identifier="candidate-1", *, chapter=CHAPTER):
    return Question(
        id=identifier, type="compute", stem="求函数 $f(x)=3x$ 的导数。",
        answer="3", analysis="一次函数的导数为一次项系数。", knowledgePoint="导数",
        classification="innovative", source_mode="new", target_chapter=chapter,
    )


def _context(db, slots=None):
    user = db.get(User, "user")
    if user is None:
        user = User(id="user", account="continuation-teacher", password_hash="fake-unused-hash",
                    role="teacher", identity="教师", display_name="续跑教师")
        db.add(user)
        db.flush()
        db.add(Bank(id="bank", name="续跑题库", code="CONTINUATION", creator_id=user.id))
        db.flush()
        db.add_all([
            BankMember(id="continuation-member", bank_id="bank", user_id=user.id, role="creator"),
            Document(id="doc", bank_id="bank", name="教材.md", format="MD", size_bytes=1,
                     storage_path="synthetic-unused.md", status="ready", uploader_id=user.id,
                     original_version="v1"),
        ])
        db.commit()
    return ChatContext(
        db=db, user=user,
        session=ChatSession(id="session", bank_id="bank", document_id="doc"),
        doc_name="教材", message="继续补足", history=[], slot_state=slots or {},
        existing_stems=[], api_key=None, hyde_text=None, images=[],
        progress_cb=lambda *_: None, cancel_check=lambda: False,
    )


def _run(ctx, params, candidates=(), **kwargs):
    def execute(current):
        current.on_generate(params)
        return {"slot_state": dict(current.slot_state), "questions": list(candidates),
                "generation_directive": "固定命题要求"}

    return question_turn.prepare_question_turn(
        ctx, "generate", execute=execute, cancel_check=lambda: None,
        review_progress=lambda *_: None, keep_slots_on_failure=True, prior_shortage=None, **kwargs,
    )


@pytest.mark.parametrize("outcome", ["success", "balance", "cancel"])
def test_mixed_book_parent_confirmation_during_review(db, monkeypatch, outcome: str) -> None:
    """Exercise real chapter extraction and missing-parent handling with an in-flight review."""
    other = ChapterReference(id="chapter-2", title="第二章 积分")
    chapters = [CHAPTER, other]
    plan = QuestionPlan(
        requirements=QuestionRequirements(
            scope="全书", total_count=2, all_chapters=True, require_parent=True,
            allowed_sources=["new", "original"],
            chapter_sources=[ChapterSourceRequirement(target_chapter=other, allowed_sources=["new"])],
        ),
        catalog=chapters, catalog_complete=True, original_version="v1",
        reason="每章一道计算题，必须依据母题",
        allocations=[QuestionAllocation(
            target_chapter=chapter, type="compute", difficulty="中", count=1,
        ) for chapter in chapters],
    )
    slots = {"question_plan": plan.model_dump(mode="json")}
    params, _ = question_planning.params_from_plan(slots, "bank", "doc")
    materials = {}
    for index, chapter in enumerate(chapters):
        block = {
            "chunk_id": f"{chapter.id}-source", "chunk_index": index, "source": "original",
            "document_id": "doc", "doc_name": "教材", "source_version": "v1",
            "page": index + 1, "source_boundary": True,
            "text": ("# 第一章 导数\n1. 求函数 $f(x)=3x$ 的导数。" if index == 0 else
                     "# 第二章 积分\n定积分可用于计算曲线与横轴所围区域的面积。"),
        }
        materials[chapter.id] = chapter_material.ChapterMaterial(
            chapter_material.Chapter(chapter.id, chapter.title, index, True, False),
            "doc", "v1", None, [block], [], (),
        )
    evidence = question_turn._ChapterEvidence(materials)
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: evidence)
    missing_parent = Event()
    generate = question_gen.generate_questions

    def observe_generation(*args, **kwargs):
        try:
            return generate(*args, **kwargs)
        except question_gen.ParentRequired:
            missing_parent.set()
            raise

    def review_reply(*args, **kwargs):
        assert missing_parent.wait(10)
        if outcome == "cancel":
            raise GenerationCanceled()
        if outcome == "balance":
            raise llm.LLMError(llm._BALANCE_ERROR)
        return {
            "passed": True, "status": "solved", "answer": "3", "options": [],
            "analysis": "一次函数的导数等于一次项系数，因此结果为3。", "evidence": "导数为3",
        }

    monkeypatch.setattr(question_gen, "generate_questions", observe_generation)
    monkeypatch.setattr(question_review, "_review_json", review_reply)
    ctx = _context(db, slots)
    if outcome == "cancel":
        with pytest.raises(GenerationCanceled):
            _run(ctx, params)
        return
    result = _run(ctx, params)
    assert missing_parent.is_set()
    assert result.delivery_reason == "parent_material_required"
    assert result.slots["parent_confirmation_pending"] is True
    assert other.title in result.reply and not result.questions
    saved = result.slots.get("pending_question_batch", {}).get("candidates", [])
    assert [item["question"]["stem"] for item in saved] == (
        ["求函数 $f(x)=3x$ 的导数。"] if outcome == "success" else []
    )


@pytest.mark.parametrize("outcome", ["waiting_input", "budget_exhausted", "parent", "partial"])
def test_interruption_preserves_parent_and_reallocated_plan(db, monkeypatch, outcome):
    params = _params()
    parent = SourceExercise(
        QuestionType.compute, "求函数 $f(x)=2x$ 的导数。", [],
        OriginalPartialItem(excerpt="母题"),
    )
    candidate = question_gen.QuestionWithParent.from_parent(_question(), parent)
    candidate.classification = "variant"
    candidate.source_mode = "variant_data"
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: question_turn._ChapterEvidence({}))

    def approve(*_args, **_kwargs):
        params.question_plan.allocations[0].count = 3
        params.question_plan.reason = "补足考点需要三道题"
        params.question_plan.requirements.allowed_sources = ["original", "variant_data"]
        if outcome == "parent":
            raise question_gen.ParentRequired(
                "导数", original_unavailable=False, approved_questions=[candidate],
            )
        return question_turn.QuestionTurnResult(
            [candidate], ReviewStats(delivery_status=outcome), [], 3,
        )

    monkeypatch.setattr(question_turn, "approve_candidates", approve)
    result = _run(_context(db), params)
    if outcome == "partial":
        assert result.questions == [candidate]
        assert result.delivery_status == "partial"
    else:
        assert result.questions == []
        saved = result.slots["pending_question_batch"]["candidates"][0]
        assert saved["parent"]["stem"] == parent.stem
        assert saved["question"]["target_chapter"] == CHAPTER.model_dump()
    assert result.slots["question_plan"]["allocations"][0]["count"] == 3
    assert result.slots["question_requirements"] == params.question_plan.requirements.model_dump(mode="json")
    assert result.slots["allowed_sources"] == ["original", "variant_data"]
    assert "source_mode" not in result.slots
    assert "3 道" in result.reply and "补足考点需要三道题" in result.reply


@pytest.mark.parametrize("frozen_only", [False, True])
def test_legacy_requirements_reach_planner_without_resubmission(db, frozen_only):
    requirements = {
        "chapters": ["第一章"], "minimum_per_chapter": 5,
        "required_types": ["compute", "proof"], "maximum_original_percent": 30,
    }
    frozen = {"requirements": requirements, "allocations": [{"count": 99}],
              "original_version": "old-v1"}
    slots = {"scope": "教材", "chapter_difficulty": "高", "pending_question_batch": {}}
    if not frozen_only:
        slots["chapter_requirements"] = requirements
    migrated = question_turn.migrate_legacy_question_state(slots, frozen)
    assert migrated["chapter_requirements"] == requirements
    assert migrated["chapter_difficulty"] == "高"
    assert "question_plan" not in migrated and "question_requirements" not in migrated
    assert "pending_question_batch" not in migrated
    assert "pending_question_batch" in slots
    seen = []

    def execute(current):
        seen.append(current.slot_state)
        return {"slot_state": current.slot_state, "reply": "请确认目录中同名章节的范围。"}

    result = question_turn.prepare_question_turn(
        _context(db, migrated), "generate", execute=execute, cancel_check=lambda: None,
        review_progress=lambda *_: None, keep_slots_on_failure=True, prior_shortage=None,
    )
    assert seen[0]["chapter_requirements"] == requirements
    assert result.slots["chapter_requirements"] == requirements
    assert result.slots["legacy_chapter_plan"]["allocations"] == [{"count": 99}]
    assert "重新发送" not in result.reply


def test_continuation_reply_counts_published_and_new_questions(db, monkeypatch):
    params = _params()
    published, fresh = _question("published"), _question("fresh")
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: question_turn._ChapterEvidence({}))
    monkeypatch.setattr(question_turn, "approve_candidates", lambda *_a, **_kw:
                        question_turn.QuestionTurnResult([], ReviewStats(delivery_status="waiting_input"), [], 2))
    first = _run(_context(db), params)
    question_turn.record_published_questions(first.slots, [published])
    monkeypatch.setattr(question_turn, "load_published_questions", lambda *_a, **_kw: [published])
    monkeypatch.setattr(question_turn, "approve_candidates", lambda *_a, **_kw:
                        question_turn.QuestionTurnResult([fresh], ReviewStats(delivery_status="complete"), [], 2))
    result = _run(_context(db, first.slots), params)
    assert result.delivery_status == "complete"
    assert result.questions == [fresh]
    assert "本轮新增 1 道，累计 2 道" in result.reply
    assert "共 2 道（请求 2 道，缺额 0 道）" in result.reply
    assert result.chapter_delivery.chapters[0].complete


def test_chapter_source_reallocation_partial_publication_counts_on_next_turn(
    client, teacher, chat_context, db, sdk_model, monkeypatch,
):
    bank, doc, session_id, owner = chat_context
    other = ChapterReference(id="chapter-2", title="第二章 积分")
    plan = QuestionPlan(
        requirements=QuestionRequirements(scope="教材", total_count=2, chapter_sources=[
            ChapterSourceRequirement(target_chapter=CHAPTER, allowed_sources=["original"]),
            ChapterSourceRequirement(target_chapter=other, allowed_sources=["new"]),
        ]),
        allocations=[QuestionAllocation(
            target_chapter=CHAPTER, type="compute", difficulty="中", count=2,
        )], reason="先安排第一章", original_version="v1", catalog=[CHAPTER, other],
    )
    slots = {"question_plan": plan.model_dump(mode="json")}
    params, _ = question_planning.params_from_plan(slots, bank["id"], doc.id)
    assert params.source_mode == "original" and params.allowed_sources == ["original"]
    parent = SourceExercise(
        QuestionType.compute, "计算定积分 $\\int_0^1 x\\,dx$。", [], OriginalPartialItem(
            excerpt="第二章母题", provenance=QuestionProvenance(
                source_role="original", document_id=doc.id, source_version="v1",
                chunk_ids=["chapter-2-source"], page=2,
            ),
        ),
    )
    materials = {}
    for index, reference in enumerate((CHAPTER, other)):
        chapter = chapter_material.Chapter(reference.id, reference.title, index, True, False)
        materials[reference.id] = chapter_material.ChapterMaterial(
            chapter, doc.id, "v1", None,
            [{"chunk_id": f"{reference.id}-source", "text": reference.title}], [], (),
        )
    evidence = question_turn._ChapterEvidence(materials)
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: evidence)
    monkeypatch.setattr(question_gen, "_read_exercises", lambda *_a, **_kw: (True, [parent]))
    generated, reviewed = [], []
    turn, reallocated = 0, False

    def reallocate(_call):
        nonlocal reallocated
        reallocated = True
        return {"allocations": [{
            "target_chapter": other.model_dump(), "type": "compute", "difficulty": "中", "count": 2,
        }]}

    def decide(call):
        state = question_strategy_state(call)
        if not state["missing"] or turn == 0 and state["approved"]:
            return {"decision": {"action": "deliver"}}
        group = state["groups"][0]
        return {"decision": {
            "action": "generate", "chapter_id": group["chapter_id"], "kind": group["type"],
            "difficulty": group["difficulty"], "count": 1, "source_mode": "new",
        }}

    sdk_model.on_tool("question_plan_reallocate", reallocate)
    sdk_model.on_tool("question_strategy_step", decide)
    respond = sdk_model.get_response

    async def select_action(system_instructions, input, model_settings, tools, **kwargs):
        name = "question_plan_reallocate" if not reallocated else "question_strategy_step"
        return await respond(system_instructions, input, model_settings,
                             [tool for tool in tools if tool.name == name], **kwargs)

    monkeypatch.setattr(sdk_model, "get_response", select_action)
    sdk_model.on_reply("duplicate_index", lambda _: '{"verdict":"distinct","duplicate_index":null}')

    def generate(pending, *_args, **_kwargs):
        generated.append((turn, pending.target_chapter, pending.types[0].count))
        assert pending.target_chapter == other and pending.source_mode == "new"
        candidate = _question(f"partial-{turn}", chapter=other).model_copy(update={
            "stem": f"计算定积分 $\\int_0^1 x^{17 + turn}\\,dx$。",
            "provenance": parent.item.provenance,
        })
        return [question_gen.QuestionWithParent.from_parent(candidate, parent)]

    def review(_db, _user, pool, *_args, **_kwargs):
        reviewed.extend(question.id for question in pool)
        return pool, ReviewStats()

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    monkeypatch.setattr(question_review, "review_questions", review)
    session = ChatSession(id=session_id, bank_id=bank["id"], document_id=doc.id)
    ctx = replace(_context(db, slots), user=owner, session=session)
    db.commit()

    def run(current, pending):
        def execute(active):
            active.on_generate(pending)
            return {"slot_state": dict(active.slot_state), "questions": [],
                    "generation_directive": chat_flow.creative_directive(pending, active.slot_state)}

        return question_turn.prepare_question_turn(
            current, "generate", execute=execute, cancel_check=lambda: None,
            review_progress=lambda *_: None, keep_slots_on_failure=True, prior_shortage=None,
        )

    first_directive = chat_flow.creative_directive(params, slots)
    partial = run(ctx, params)
    assert partial.delivery_status == "partial" and len(partial.questions) == 1
    assert params.source_mode == "new" and params.allowed_sources == ["new"]
    generation.persist_batch(db, owner.id, bank["id"], doc.id, "chat", params, None,
                             partial.questions, commit=False)
    question_turn.record_published_questions(partial.slots, partial.questions)
    db.get(ChatSession, session_id).slot_state_json = json.dumps(partial.slots)
    db.commit()
    with SessionLocal() as reader:
        saved_slots = json.loads(reader.get(ChatSession, session_id).slot_state_json)
    resumed, _ = question_planning.params_from_plan(saved_slots, bank["id"], doc.id)
    assert first_directive != chat_flow.creative_directive(resumed, saved_slots)
    assert resumed.source_mode == "new" and resumed.allowed_sources == ["new"]
    turn = 1
    complete = run(replace(ctx, slot_state=saved_slots), resumed)
    assert complete.delivery_status == "complete" and len(complete.questions) == 1
    assert generated == [(0, other, 1), (1, other, 1)]
    assert reviewed == ["partial-0", "partial-1"]
    assert complete.chapter_delivery.chapters[0].delivered == 2
    assert "本轮新增 1 道，累计 2 道" in complete.reply
    generation.persist_batch(db, owner.id, bank["id"], doc.id, "chat", resumed, None,
                             complete.questions)
    assert len(db.scalars(select(SavedQuestion)).all()) == 2


@pytest.mark.parametrize("change", [
    "source", "chapter-source", "constraint", "version", "material", "image-note", "knowledge-only",
])
def test_plan_content_signature_keeps_real_requirements_and_material_conditions(db, change):
    params = _params()
    ctx, slots, material = _context(db), {}, "原材料"
    first = question_turn._content_signature(ctx, params, slots, "初始派生指令", material)
    if change == "source":
        params.question_plan.requirements.allowed_sources = ["original"]
    elif change == "chapter-source":
        params.question_plan.requirements.chapter_sources = [
            ChapterSourceRequirement(target_chapter=CHAPTER, allowed_sources=["original"]),
        ]
    elif change == "constraint":
        params.question_plan.requirements.constraints = [RequirementConstraint(id="proof", text="两种解法")]
    elif change == "version":
        params.question_plan.original_version = params.original_version = "v2"
    elif change == "material":
        material = "新材料"
    elif change == "image-note":
        slots["image_note"] = "使用图片中的证明题型"
    else:
        params.allow_knowledge_only = False
    assert first != question_turn._content_signature(ctx, params, slots, "初始派生指令", material)


@pytest.mark.parametrize("change", ["source", "allowed-sources", "directive"])
def test_nonplan_content_signature_retains_legacy_source_and_directive_semantics(db, change):
    params = _params().model_copy(update={"question_plan": None})
    ctx, directive = _context(db), "命题指令"
    first = question_turn._content_signature(ctx, params, {}, directive, "")
    if change == "source":
        params.source_mode = "original"
    elif change == "allowed-sources":
        params.allowed_sources = ["original", "new"]
    else:
        directive = "变更命题指令"
    assert first != question_turn._content_signature(ctx, params, {}, directive, "")


def test_temporary_range_change_invalidates_same_version_content_checkpoint(db):
    params = _params()
    chapter_range = TemporaryChapterRange(
        bank_id="bank", document_id="doc", original_version="v1", title=CHAPTER.title,
        start_paragraph=1, end_paragraph=3, start_anchor="第一章", end_anchor="章末正文",
        basis="正文标题和章末段落",
    )
    params.question_plan.temporary_chapters = [chapter_range]
    ctx = _context(db)
    before = question_turn._content_signature(ctx, params, {}, "", "")
    params.question_plan.temporary_chapters = [chapter_range.model_copy(update={"end_paragraph": 2})]
    assert before != question_turn._content_signature(ctx, params, {}, "", "")


@pytest.mark.parametrize("change", ["count", "constraint", "new-task", "completed"])
def test_only_active_unchanged_requirements_reuse_approvals(db, monkeypatch, change):
    params = _params()
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: question_turn._ChapterEvidence({}))
    candidate = _question()
    calls = []

    def approve(_db, _user, candidates, _params, **kwargs):
        calls.append((list(candidates), kwargs["preapproved_questions"]))
        return question_turn.QuestionTurnResult(
            [candidate], ReviewStats(delivery_status="waiting_input"), [], 2,
        )

    monkeypatch.setattr(question_turn, "approve_candidates", approve)
    first = _run(_context(db), params)
    next_params = params.model_copy(deep=True)
    if change == "count":
        next_params.question_plan.allocations[0].count = 3
    elif change == "constraint":
        next_params.question_plan.requirements.constraints = [
            RequirementConstraint(id="proof", text="使用不同方法"),
        ]
    elif change == "completed":
        first.slots["question_progress"]["active"] = False
    _run(_context(db, first.slots), next_params,
         **({"continue_task": False} if change == "new-task" else {}))
    candidates, approved = calls[-1]
    assert [q.id for q in approved] == ([candidate.id] if change == "count" else [])
    assert [q.id for q in candidates] == ([candidate.id] if change == "constraint" else [])


def test_planner_new_task_action_clears_restoration_even_with_identical_requirements(db, monkeypatch):
    params = _params()
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: question_turn._ChapterEvidence({}))
    candidate = _question()
    calls = []

    def approve(_db, _user, candidates, _params, **kwargs):
        calls.append((candidates, kwargs["preapproved_questions"], kwargs["published_questions"]))
        return question_turn.QuestionTurnResult(
            [candidate], ReviewStats(delivery_status="waiting_input"), [], 2,
        )

    monkeypatch.setattr(question_turn, "approve_candidates", approve)
    first = _run(_context(db), params)
    question_turn.record_published_questions(first.slots, [_question("published")])
    monkeypatch.setattr(question_turn, "load_published_questions",
                        lambda *_a, **_kw: pytest.fail("new task must not restore old publications"))

    def execute(current):
        current.on_generate(params)
        cleaned = {key: value for key, value in current.slot_state.items()
                   if key not in {"question_progress", "pending_question_batch"}}
        return {"task_action": "new", "slot_state": cleaned, "questions": [],
                "generation_directive": "固定命题要求"}

    result = question_turn.prepare_question_turn(
        _context(db, first.slots), "generate", execute=execute, cancel_check=lambda: None,
        review_progress=lambda *_: None, keep_slots_on_failure=True, prior_shortage=None,
    )
    assert calls[-1] == ([], [], [])
    assert result.slots["question_progress"]["published_question_ids"] == []


def test_substantive_change_never_relabels_old_published_evidence_for_next_turn(db, monkeypatch):
    params = _params()
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: question_turn._ChapterEvidence({}))

    def approve(*_a, **_kw):
        return question_turn.QuestionTurnResult([], ReviewStats(delivery_status="waiting_input"), [], 2)

    monkeypatch.setattr(question_turn, "approve_candidates", approve)
    first = _run(_context(db), params)
    question_turn.record_published_questions(first.slots, [_question("published")])
    params.question_plan.requirements.constraints = [RequirementConstraint(id="new", text="增加证明")]
    changed = _run(_context(db, first.slots), params)
    assert changed.slots["question_progress"]["published_questions"] == []
    assert changed.slots["question_progress"]["published_question_ids"] == ["published"]
    seen = []

    def load(_db, _user, _params, progress, **_kw):
        seen.extend(progress.published_questions)
        return []

    monkeypatch.setattr(question_turn, "load_published_questions", load)
    _run(_context(db, changed.slots), params)
    assert seen == []


@pytest.mark.parametrize("status,cap", [("complete", False), ("partial", True)])
def test_final_gate_withholds_invalid_actual_delivery(db, monkeypatch, status, cap):
    params = _params()
    candidate = _question()
    if cap:
        params.question_plan.requirements.maximum_original_count = 0
        candidate.classification = "original"
        candidate.source_mode = "original"
    monkeypatch.setattr(question_turn._ChapterEvidence, "load", lambda *_: question_turn._ChapterEvidence({}))
    monkeypatch.setattr(question_turn, "approve_candidates", lambda *_a, **_kw:
                        question_turn.QuestionTurnResult([candidate], ReviewStats(delivery_status=status), [], 2))
    result = _run(_context(db), params)
    assert result.questions == [] and not result.done
    assert result.delivery_status == "waiting_input"
    assert result.delivery_reason == "actual_requirements_unmet"
    assert result.slots["pending_question_batch"]["candidates"]


@pytest.mark.parametrize("change", ["none", "edit", "delete", "owner"])
def test_published_original_uses_owned_current_database_row_after_id_assignment(
    client, teacher, chat_context, db, change,
):
    bank, doc, _session, owner = chat_context
    params = _params(chapter=None).model_copy(update={"kb_id": bank["id"], "doc_id": doc.id})
    provenance = QuestionProvenance(
        source_role="original", document_id=doc.id, source_version="v1",
        chunk_ids=["chunk-1"], question_number="1", page=1,
    )
    question = _question(chapter=None).model_copy(update={
        "source_mode": "original", "classification": "original", "provenance": provenance,
    })
    question.id = original_candidate_id(
        params.kb_id, params.scope, question.type, question.stem, question.options, provenance,
    )
    reviewed_id = question.id
    generation.persist_batch(db, owner.id, bank["id"], doc.id, "chat", params, None, [question])
    assert question.id != reviewed_id
    slots = {"question_progress": question_turn.QuestionProgress(bank_id=bank["id"]).model_dump()}
    question_turn.record_published_questions(slots, [question])
    progress = question_turn.QuestionProgress.model_validate(slots["question_progress"])
    assert progress.published_questions[0].reviewed_original_id == reviewed_id
    row = db.get(SavedQuestion, question.id)
    if change == "edit":
        row.stem = "已被用户修改的题目"
    elif change == "delete":
        db.delete(row)
    elif change == "owner":
        row.created_by = db.query(User).filter(User.account == "student").one().id
    db.commit()
    restored = question_turn.load_published_questions(
        db, owner.id, params, progress, same_attachment_material=False,
    )
    assert [q.id for q in restored] == ([question.id] if change == "none" else [])
    assert progress.published_questions[0].question.id == question.id


@pytest.mark.parametrize("source", ["original", "simplified"])
def test_shared_chunk_id_does_not_authorize_parent_from_another_chapter(source):
    params = _params().model_copy(update={
        "target_chapter": CHAPTER, "scope": CHAPTER.title, "simplified_version": "summary",
    })
    block = {
        "source": source, "document_id": "doc", "chunk_id": "shared", "chunk_index": 1,
        "source_version": "v1" if source == "original" else "summary",
        "page": 1 if source == "original" else None, "source_boundary": True,
        "text": "1. 求函数 $f(x)=2x$ 的导数。",
    }
    def blocks(_params):
        return [block], False

    _, (valid,) = question_gen._read_exercises(
        params, CHAPTER.title, None, None, source=source, chapter_original_blocks_fn=blocks,
    )
    provenance = valid.item.provenance
    assert provenance.source_role == source
    wrong = replace(valid, stem="求定积分 $\\int_0^1 x dx$。")
    question = _question().model_copy(update={"classification": "variant", "provenance": provenance})
    assert question_gen.chapter_evidence_matches(question, params, blocks, parent=valid)
    assert not question_gen.chapter_evidence_matches(question, params, blocks, parent=wrong)
    assert not question_gen.chapter_evidence_matches(
        question.model_copy(update={"target_chapter": None}), params, blocks, parent=valid,
    )


@pytest.mark.parametrize("change", ["attachment-id", "read-location", "text"])
def test_attachment_identity_and_location_are_part_of_content_signature(db, change):
    ctx = replace(_context(db), attachment_context=AttachmentContext(
        text="相同附件内容", fresh_reads=(_Read(attachment_id="first", start_block=1),),
    ))
    params = _params()
    first = question_turn._content_signature(ctx, params, {}, "", ctx.attachment_context.text)
    new_read = _Read(attachment_id="second" if change == "attachment-id" else "first",
                     start_block=2 if change == "read-location" else 1)
    new_text = "已修改附件内容" if change == "text" else "相同附件内容"
    current = replace(ctx, attachment_context=AttachmentContext(
        text=new_text, carried_reads=(new_read,),
    ))
    assert first != question_turn._content_signature(current, params, {}, "", new_text)
    unchanged = replace(ctx, attachment_context=AttachmentContext(
        text="相同附件内容", carried_reads=ctx.attachment_context.fresh_reads,
    ))
    assert first == question_turn._content_signature(unchanged, params, {}, "", "相同附件内容")


def test_chapter_attachment_returns_only_mapped_material_or_blocks(monkeypatch):
    params = _params().model_copy(update={"target_chapter": CHAPTER})
    parent = SourceExercise(QuestionType.compute, "求函数 $f(x)=2x$ 的导数。", [],
                            OriginalPartialItem(excerpt="本章母题"))
    unrelated = replace(parent, stem="求定积分 $\\int_0^1 x dx$。")
    monkeypatch.setattr(question_gen, "_read_exercises", lambda *_a, **_kw: (True, [parent]))
    monkeypatch.setattr(question_gen, "attachment_exercises", lambda _: [parent, unrelated])
    assert question_gen.verified_chapter_attachment(params, "附件", lambda _: ([], False)) == parent.stem
    monkeypatch.setattr(question_gen, "attachment_exercises", lambda _: [unrelated])
    with pytest.raises(question_gen.ParentRequired, match="无法核验"):
        question_gen.verified_chapter_attachment(params, "附件", lambda _: ([], False))


def test_full_repair_preserves_server_chapter_and_parent(monkeypatch):
    parent = SourceExercise(QuestionType.compute, "求函数 $f(x)=2x$ 的导数。", [],
                            OriginalPartialItem(excerpt="母题"))
    question = question_gen.QuestionWithParent.from_parent(_question(), parent)
    malicious = _question("wrong").model_copy(update={
        "target_chapter": ChapterReference(id="wrong", title="其他章"), "source_mode": "original",
    })
    monkeypatch.setattr(question_review, "_request_validated_output", lambda *_a, **_kw: malicious)
    fixed = question_review._repair(
        question, question_review._Finding("题面缺陷", "补齐条件"), question.difficulty, None,
    )
    assert isinstance(fixed, question_gen.QuestionWithParent)
    assert fixed.parent == parent
    assert (fixed.id, fixed.target_chapter, fixed.source_mode) == (
        question.id, question.target_chapter, question.source_mode,
    )


def test_chapter_report_counts_previous_publications_without_cross_chapter_credit():
    params = _params()
    other = ChapterReference(id="chapter-2", title="第二章 积分")
    params.question_plan.allocations.append(QuestionAllocation(
        target_chapter=other, type="compute", difficulty="中", count=1,
    ))
    report = question_turn._chapter_delivery(params, [_question("published"), _question("new")], [])
    first, second = report.chapters
    assert (first.requested, first.delivered, first.complete) == (2, 2, True)
    assert (second.requested, second.delivered, second.complete) == (1, 0, False)
    assert second.missing_types == [QuestionType.compute]


def test_snapshot_loaded_once_and_unknown_chapters_rejected(monkeypatch):
    params = _params()
    catalog_chapter = chapter_material.Chapter(CHAPTER.id, CHAPTER.title, 0, True, False)
    material = chapter_material.ChapterMaterial(
        catalog_chapter, "doc", "v1", None, [{"chunk_id": "one", "text": "正文"}], [], (),
    )
    calls = []

    def snapshot(*_args):
        calls.append(True)
        return chapter_material.ChapterCatalog((catalog_chapter,), ()), {CHAPTER.id: material}

    monkeypatch.setattr(chapter_material, "load_snapshot", snapshot)
    evidence = question_turn._ChapterEvidence.load(params, lambda: None)
    round_params = params.model_copy(update={"target_chapter": CHAPTER})
    assert evidence.exercise_blocks(round_params)[0] == [
        *material.original_blocks, *material.simplified_blocks,
    ]
    assert len(calls) == 1
    with pytest.raises(ValueError, match="目标章节"):
        evidence.exercise_blocks(round_params.model_copy(update={
            "target_chapter": ChapterReference(id="unknown", title="未知章"),
        }))


def test_approval_binds_generation_and_review_to_the_same_cropped_snapshot(db, monkeypatch):
    params = _params()
    cropped = [{"chunk_id": "shared", "text": "仅本章的裁剪正文"}]
    chapter = chapter_material.Chapter(CHAPTER.id, CHAPTER.title, 0, True, False)
    evidence = question_turn._ChapterEvidence({CHAPTER.id: chapter_material.ChapterMaterial(
        chapter, "doc", "v1", None, cropped, [], (),
    )})
    scoped = params.model_copy(update={"target_chapter": CHAPTER, "scope": CHAPTER.title})
    observed = []
    monkeypatch.setattr(question_turn, "QuestionDeduper", lambda *_a: object())

    def review(_db, _user, _pool, round_params, *_a, **kwargs):
        observed.append(("review", kwargs["chapter_original_blocks_fn"](round_params)))
        return [], ReviewStats()

    def generate(round_params, *_a, **kwargs):
        observed.append(("generate", kwargs["chapter_original_blocks_fn"](round_params)))
        assert kwargs["chapter_retrieve_fn"] is not None
        return []

    def deliver(_candidates, _params, _requested, _stems, review_fn, refill_fn, **_kwargs):
        review_fn([], scoped, [])
        refill_fn(scoped, [], lambda *_: None, lambda *_: None)
        return [], ReviewStats(), []

    monkeypatch.setattr(question_review, "review_questions", review)
    monkeypatch.setattr(question_gen, "generate_questions", generate)
    monkeypatch.setattr(question_turn, "review_with_refill", deliver)
    question_turn.approve_candidates(
        db, "user", [], params, doc_name="教材", api_key=None, existing_stems=[], directive="",
        attachment_context="", difficulty_note="", mixed_difficulty=False,
        cancel_check=lambda: None, progress=lambda *_: None, review_progress=lambda *_: None,
        initial_events=generation.GenerationEvents(), chapter_evidence=evidence, ctx=_context(db),
    )
    assert observed == [("review", (cropped, False)), ("generate", (cropped, False))]
