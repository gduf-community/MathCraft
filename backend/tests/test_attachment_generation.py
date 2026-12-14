"""Attachment-only nomination, review, chapter boundaries and shortage refill."""

import json
from unittest.mock import Mock

import pytest

from app.schemas.question import GenerateParams, Question
from app.services import question_review
from app.services.question_delivery import matches_reviewed_original, review_with_refill
from app.services.question_review import ReviewStats
from app.services.rag import question_gen
from app.services.rag.attachment_generation import (
    generation_attachment_context,
    generation_attachment_exercises,
)


def _context(text, *, identity="att-1", filename="习题.docx"):
    return json.dumps({"attachment_id": identity, "filename": filename}, ensure_ascii=False) + (
        "\n" + text
    )


def _params(mode="original", **overrides):
    return GenerateParams.model_validate({
        "kb_id": "", "doc_id": "", "source_mode": mode,
        "types": [{"type": "compute", "count": 1}], **overrides,
    })


@pytest.fixture(autouse=True)
def no_textbook(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("附件独立出题不得读取教材"))
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", forbidden)
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", forbidden)
    yield forbidden
    forbidden.assert_not_called()


@pytest.fixture
def draft(monkeypatch):
    generated = Mock(side_effect=lambda *args, **kwargs: [
        Question(type="compute", stem="计算 $3+8$。"),
    ])
    monkeypatch.setattr(question_gen, "_draft_questions", generated)
    monkeypatch.setattr(question_gen, "_plan_points", lambda *args, **kwargs: [])
    monkeypatch.setattr(question_gen, "is_source_variant", lambda *args: True)
    monkeypatch.setattr(question_review, "is_source_variant", lambda *args: True)
    return generated


@pytest.fixture
def solve(monkeypatch):
    def accept(question, *args, **kwargs):
        solved = question.model_copy(update={"answer": "11", "analysis": "逐项计算可得结果。"})
        return question_review._CandidateResult(solved)

    monkeypatch.setattr(question_review, "_simplified_review", accept)


def test_originals_have_stable_attachment_locations_and_no_model_calls(draft):
    context = _context("[片段 1 · 第 3 页]\n1. 计算 $1+2$。\n2. 计算 $2+3$。")
    params = _params(types=[{"type": "compute", "count": 3}])
    questions = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert len(questions) == 2
    assert questions.has_source and len(questions.source_ids) == 2
    assert questions[0].provenance.document_id == ""
    assert questions[0].provenance.document_name == "习题.docx"
    assert questions[0].provenance.page == 3
    assert questions[0].provenance.paragraph < questions[1].provenance.paragraph
    assert questions[0].provenance.source_version.startswith("attachment:")
    assert questions[0].provenance.chunk_ids[0].startswith("attachment:")
    again = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert [q.id for q in questions] == [q.id for q in again]
    draft.assert_not_called()


@pytest.mark.parametrize(("kind", "title", "body"), [
    ("single", "单选题", "下列等式正确的是（ ）。\nA. $1+1=2$\nB. $1+1=3$"),
    ("multiple", "多选题", "下列等式正确的是（ ）。\nA. $1+1=2$\nB. $2+2=4$"),
    ("blank", "填空题", "方程 $x+1=2$ 的解为____。"),
    ("judge", "判断题", "$1+1=2$。（ ）"),
    ("compute", "计算题", "计算 $1+2$。"),
    ("proof", "证明题", "证明：两个偶数的和为偶数。"),
    ("essay", "简答题", "说明加法交换律的含义。"),
])
def test_original_exercise_headings_preserve_type(kind, title, body):
    context = _context(f"# {title}\n1. {body}")
    params = _params(types=[{"type": kind, "count": 1}])
    question, = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert question.type == kind


@pytest.mark.parametrize("separator", ["\n[片段 2]\n", "\n[片段 2 · 第 2 页]\n"])
def test_original_choice_can_span_adjacent_fragments(separator):
    context = _context("[片段 1]\n1. 下列等式中正确的是（ ）。" + separator +
                       "A. $1+1=2$\nB. $1+1=3$")
    params = _params(types=[{"type": "single", "count": 1}])
    question, = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert [option.label for option in question.options] == ["A", "B"]


@pytest.mark.parametrize("tail", [
    "\n[片段 3]\nA. $1+1=2$\nB. $1+1=3$",
    "\n" + _context("A. $1+1=2$\nB. $1+1=3$", identity="att-2"),
    "\nA. $1+1=2$\nB. $1+1=3$\n[部分内容未展示]",
])
def test_original_never_stitches_missing_fragments_or_different_files(tail):
    context = _context("[片段 1]\n1. 下列等式中正确的是（ ）。" + tail)
    params = _params(types=[{"type": "single", "count": 1}])
    assert not question_gen.generate_questions(params, "附件", attachment_context=context)


@pytest.mark.parametrize("mode", ["variant_data", "variant_context", "new"])
def test_parent_modes_survive_serialization_and_review(mode, draft, solve):
    context = _context("[片段 1]\n1. 计算 $1+2$。")
    params = _params(mode, require_parent=True)
    question, = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert isinstance(question, question_gen.QuestionWithParent)
    assert question.classification == ("innovative" if mode == "new" else "variant")
    restored = Question.model_validate(question.model_dump())
    result = question_review._review_candidate(
        restored, params, None, None, attachment_context=context,
    )
    assert result.question is not None
    assert isinstance(result.question, question_gen.QuestionWithParent)
    assert result.question.provenance == question.provenance
    assert question_review._review_candidate(restored, params, None, None).question is None
    changed = context.replace("1+2", "5+9")
    assert question_review._review_candidate(
        restored, params, None, None, attachment_context=changed,
    ).question is None


@pytest.mark.parametrize("mode", ["new", "variant_data", "variant_context"])
def test_knowledge_fallback_keeps_attachment_and_never_uses_scope_alone(mode, draft, solve):
    context = _context("[片段 1]\n加法满足交换律，交换两个加数的位置，和不变。")
    params = _params(mode, allowed_sources=[mode, "new"], allow_knowledge_only=mode == "new")
    question, = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert question.source_mode == "new" and question.classification == "innovative"
    assert question.provenance is None
    assert "加法满足交换律" in str(draft.call_args)
    review_params = params.model_copy(update={"source_mode": "new", "allow_knowledge_only": True})
    assert question_review._review_candidate(
        question, review_params, None, None, attachment_context=context,
    ).question is not None
    with pytest.raises(ValueError, match="没有可用于"):
        question_gen.generate_questions(
            params.model_copy(update={"scope": "加法交换律"}), "附件", attachment_context="",
        )


def test_missing_parent_cannot_be_replaced_by_knowledge(draft):
    params = _params("variant_data", require_parent=True)
    with pytest.raises(question_gen.ParentRequired, match="附件"):
        question_gen.generate_questions(params, "附件", attachment_context="加法满足交换律。")
    draft.assert_not_called()


@pytest.mark.parametrize("mode", ["original", "variant_data", "variant_context", "new"])
def test_chapter_cropping_and_review_ignore_textbook_callbacks(mode, draft, solve):
    context = _context(
        "[片段 1]\n# 第一章 加法\n1. 计算 $1+2$。\n"
        "# 第二章 乘法\n1. 计算 $5\\times 9$。",
    )
    params = _params(mode, target_chapter={"id": "att-ch-1", "title": "第一章 加法"})
    forbidden = Mock(side_effect=AssertionError("不得调用教材章节回调"))
    question, = question_gen.generate_questions(
        params, "附件", attachment_context=context, retrieve_fn=forbidden,
        original_retrieve_fn=forbidden, chapter_retrieve_fn=forbidden,
        chapter_original_blocks_fn=forbidden,
    )
    assert question.target_chapter == params.target_chapter
    assert question.provenance.section == "第一章 加法"
    if mode != "original":
        assert "5\\times 9" not in str(draft.call_args)
    assert question_review._review_candidate(
        question, params, None, None, attachment_context=context,
        chapter_original_blocks_fn=forbidden,
    ).question is not None
    wrong = GenerateParams.model_validate({
        **params.model_dump(), "target_chapter": {"id": "other", "title": "第二章 乘法"},
    })
    assert not question_gen.chapter_evidence_matches(
        question, wrong, forbidden, attachment_context=context,
    )
    forbidden.assert_not_called()


def test_chapter_metadata_and_nested_headings_limit_knowledge(draft):
    context = _context("[片段 4 · 第 2 页 · 加法]\n## 定义\n加法满足交换律。\n"
                       "[片段 5 · 第 3 页 · 乘法]\n乘法满足交换律。")
    params = _params("new", allow_knowledge_only=True,
                     target_chapter={"id": "att-add", "title": "加法"})
    question, = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert question.target_chapter == params.target_chapter
    assert "加法满足交换律" in str(draft.call_args)
    assert "乘法满足交换律" not in str(draft.call_args)


def test_page_location_survives_heading_and_page_break():
    context = _context("[片段 1 · 第 3 页]\n# 第一章 加法\n1. 计算 $1+2$。\n"
                       "[片段 2 · 第 4 页]\n2. 计算 $2+3$。")
    params = _params(types=[{"type": "compute", "count": 2}],
                     target_chapter={"id": "chapter-1", "title": "第一章 加法"})
    questions = question_gen.generate_questions(params, "附件", attachment_context=context)
    assert [q.provenance.page for q in questions] == [3, 4]


def test_public_review_receives_attachment_evidence(db, solve):
    context = _context("[片段 1]\n1. 计算 $1+2$。")
    params = _params()
    questions = question_gen.generate_questions(params, "附件", attachment_context=context)
    accepted, stats = question_review.review_questions(
        db, "fake-user", questions, params, "附件", None,
        attachment_context=context, deduplicate=False,
    )
    assert len(accepted) == stats.solved == 1


@pytest.mark.parametrize("context", ["", "？", "# 第一章 加法", "# 目录\n第一章 加法",
                                     _context("[片段 1]\n[部分内容未展示]")])
def test_unusable_material_does_not_generate(context, draft):
    assert not question_gen.generate_questions(_params(), "附件", attachment_context=context)
    with pytest.raises(ValueError):
        question_gen.generate_questions(
            _params("new", allow_knowledge_only=True), "附件", attachment_context=context,
        )
    draft.assert_not_called()


def test_forged_original_and_stale_preapproval_are_rejected(solve):
    context = _context("[片段 1]\n1. 计算 $1+2$。")
    params = _params()
    question, = question_gen.generate_questions(params, "附件", attachment_context=context)
    solved = question.model_copy(update={"answer": "3", "analysis": "相加得3。"})
    assert matches_reviewed_original(solved, params, attachment_context=context)
    assert not matches_reviewed_original(solved, params, attachment_context=context + "\n另一份正文。")
    forged = question.model_copy(update={"stem": "计算 $8+9$。"})
    assert question_review._review_candidate(
        forged, params, None, None, attachment_context=context,
    ).question is None


@pytest.mark.parametrize("chapter", [None, {"id": "att-1-ch-1", "title": "第一章 加法"}])
def test_original_shortage_refills_from_attachment_parent(draft, solve, chapter):
    context = _context("[片段 1]\n# 第一章 加法\n1. 计算 $1+2$。")
    params = _params(types=[{"type": "compute", "count": 2}],
                     original_shortage_choice="fill_with_variants", target_chapter=chapter,
                     scope=chapter["title"] if chapter else "")
    pool = question_gen.generate_questions(params, "附件", attachment_context=context)
    generated_modes = []

    def generate(pending, stems, progress, on_failure):
        generated_modes.append((pending.source_mode, pending.variants_only))
        return question_gen.generate_questions(
            pending, "附件", existing_stems=stems, attachment_context=context,
            allow_partial=True, on_failure=on_failure,
        )

    def review(candidates, pending, stems):
        accepted = []
        for candidate in candidates:
            result = question_review._review_candidate(
                candidate, pending, None, None, attachment_context=context,
            )
            if result.question:
                accepted.append(result.question)
        return accepted, ReviewStats(solved=len(accepted))

    questions, _, _ = review_with_refill(
        pool, params, 2, [], review, generate, attachment_context=context,
    )
    assert len(questions) == 2
    assert {q.classification for q in questions} == {"original", "variant"}
    assert ("variant_data", True) in generated_modes


@pytest.mark.parametrize("mode", ["variant_data", "variant_context", "new"])
@pytest.mark.parametrize("chapter", [None, {"id": "att-1-ch-1", "title": "第一章 加法"}])
def test_rejected_candidate_gets_new_attachment_candidate(mode, chapter, draft, solve):
    context = _context("# 第一章 加法\n1. 计算 $1+2$。\n加法满足交换律。")
    params = _params(mode, target_chapter=chapter, require_parent=mode != "new",
                     allow_knowledge_only=mode == "new")
    draft.side_effect = [
        [Question(type="compute", stem="计算 $2+4$。")],
        [Question(type="compute", stem="计算 $3+8$。")],
    ]
    pool = question_gen.generate_questions(params, "附件", attachment_context=context)
    rejected_id = pool[0].id

    def review(candidates, pending, stems):
        if candidates[0].id == rejected_id:
            return [], ReviewStats(candidate_rejections={rejected_id: "题面缺陷"})
        accepted = []
        for candidate in candidates:
            result = question_review._review_candidate(
                candidate, pending, None, None, attachment_context=context,
            )
            if result.question:
                accepted.append(result.question)
        return accepted, ReviewStats(solved=len(accepted))

    def generate(pending, stems, progress, on_failure):
        return question_gen.generate_questions(
            pending, "附件", existing_stems=stems, attachment_context=context,
            allow_partial=True, on_failure=on_failure,
        )

    questions, _, _ = review_with_refill(
        pool, params, 1, [], review, generate, attachment_context=context,
    )
    question, = questions
    assert question.id != rejected_id and question.stem == "计算 $3+8$。"
    assert question.target_chapter == params.target_chapter


def test_missing_chapter_and_partial_binding_fail_without_textbook(draft):
    context = _context("# 第一章 加法\n1. 计算 $1+2$。")
    params = _params("new", allow_knowledge_only=True,
                     target_chapter={"id": "ch-2", "title": "第二章 乘法"})
    assert not generation_attachment_context(params, context)
    assert generation_attachment_exercises(params, context) == []
    with pytest.raises(ValueError, match="对应章节"):
        question_gen.generate_questions(params, "附件", attachment_context=context)
    with pytest.raises(ValueError, match="成对"):
        question_gen.generate_questions(_params(kb_id="bank"), "附件", attachment_context=context)
    draft.assert_not_called()


def test_plain_chapter_after_directory():
    context = _context("目录\n第一章 导数……3\n第一章 导数\n1. 计算 $1+2$。")
    exercises = generation_attachment_exercises(_params(), context)
    assert len(exercises) == 1 and "1+2" in exercises[0].stem
