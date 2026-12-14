"""Integration regressions for source extraction, availability and approved delivery."""
import json
from unittest.mock import Mock

import httpx
import pytest

from app.schemas.question import ExistingQuestion, GenerateParams, Question, TypeCount
from app.services import question_review
from app.services.question_delivery import review_with_refill
from app.services.question_review import ReviewStats, review_questions as real_review
from app.services.parsing.base import ParsedBlock
from app.services.rag import chat_flow, chunking, llm, question_gen, sdk_runtime
from app.services.rag.original_source import (
    attachment_exercises, extract_source_exercises, is_source_edit,
)
from app.services.rag.sdk_runtime import open_model
from app.services.run_events import AgentMetadataClient


def _block(index, text, *, page=None, paragraph=None, source="original"):
    return {
        "chunk_id": f"chunk-{index}", "chunk_index": index, "source": source,
        "document_id": "doc", "doc_name": "教材.pdf", "source_version": "src-1",
        "page": page, "paragraph": paragraph, "text": text,
    }


def _deliver(pool, params, review=None, *, preapproved_originals=None):
    return review_with_refill(
        pool, params, sum(item.count for item in params.types), None,
        review or (lambda questions, *_args: (questions, ReviewStats())),
        lambda pending, stems, progress, on_failure: question_gen.generate_questions(
            pending, "教材.pdf", existing_stems=stems,
        ),
        preapproved_originals=preapproved_originals,
    )


def test_published_mixed_chapter_separates_parent_and_knowledge(monkeypatch):
    title = "第一章 多项式"
    stem = "设 $f(x)=x+1$，求 $f(2)$。"
    definition = "数域的定义\n包含零和一且对四则运算封闭的复数集合称为数域，除数须非零。"
    block = _block(0, f"7. {stem}\n§ 1 数域\n{definition}", paragraph=1)
    block.update(chapter_body=True, chunk_type="question", section=title)
    chapter = {"id": "ch-1", "title": title}
    params = GenerateParams.model_validate({
        "kb_id": "bank", "doc_id": "doc", "scope": title, "target_chapter": chapter,
        "types": [{"type": "compute", "count": 1}], "original_version": "src-1",
        "source_mode": "original", "allowed_sources": ["original", "variant_data", "new"],
    })
    material = {"chapter_original_blocks_fn": lambda _: ([block], False),
                "chapter_retrieve_fn": lambda *_: [block]}
    original, = question_gen.generate_questions(params, "教材", **material)
    assert original.stem == stem
    batch = Mock(return_value=[])
    monkeypatch.setattr(question_gen, "_gen_batch", batch)
    monkeypatch.setattr(question_gen, "_plan_points", Mock(return_value=[]))
    params = params.model_copy(update={"source_mode": "variant_data",
                                       "types": [TypeCount(type="single", count=1)]})
    question_gen.generate_questions(params, "教材", allow_partial=True, **material)
    assert batch.call_args.args[1].source_mode == "new"
    assert [hit["text"] for hit in batch.call_args.args[8]] == [definition]
    assert "variant_source" not in batch.call_args.kwargs


@pytest.mark.parametrize(("text", "mode"), [
    ("？", "new"),
    ("第一章 如何求导？", "variant_data"),
    ("# 目录\n1. 如何求导？\n2. 如何求极限？", "variant_data"),
    ("目 录\n第一章 导数\n1. 如何求导？", "variant_data"),
])
def test_attachment_heading_and_punctuation_cannot_supply_variant_parent(monkeypatch, text, mode):
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *args, **kwargs: [])
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", lambda *args, **kwargs: [])
    params = GenerateParams(
        kb_id="bank", doc_id="doc", source_mode=mode, scope="导数", require_parent=True,
        types=[TypeCount(type="compute", count=1)],
    )
    with pytest.raises(question_gen.ParentRequired):
        question_gen.generate_questions(params, "教材.pdf", attachment_context=text)


@pytest.mark.parametrize("separation", ["\n", "\n[片段 2]\n"])
def test_attachment_objective_questions_accept_word_paragraphs(separation):
    text = ("[片段 1]\n1. 下列等式中正确的是（ ）。" + separation + "A. $1+1=2$\n"
            + ("[片段 3]\n" if separation != "\n" else "") + "B. $1+1=3$")
    question, = attachment_exercises(text)
    assert question.kind == "single"
    assert [(option.label, option.text) for option in question.options] == [
        ("A", "$1+1=2$"), ("B", "$1+1=3$"),
    ]
    judgment, = attachment_exercises("判断：1+1=2。")
    assert judgment.kind == "judge"


def test_attachment_resumes_after_directory_heading():
    text = "# 目录\n1. 如何求导？\n# 第一章 导数\n1. 求 $f(x)=x^2$ 的导数。"
    question, = attachment_exercises(text)
    assert (question.kind, question.stem) == ("compute", "求 $f(x)=x^2$ 的导数。")


def test_attachment_keeps_consecutive_word_choice_questions_separate():
    fragments = [
        "下列等式中正确的是（ ）。", "A. $1+1=2$", "B. $1+1=3$",
        "下列不等式中成立的是（ ）。", "A. $2>1$", "B. $2<1$",
    ]
    text = "\n".join(f"[片段 {i}]\n{part}" for i, part in enumerate(fragments, 1))
    first, second = attachment_exercises(text)
    assert (first.kind, first.stem) == ("single", fragments[0])
    assert [(option.label, option.text) for option in first.options] == [
        ("A", "$1+1=2$"), ("B", "$1+1=3$"),
    ]
    assert (second.kind, second.stem) == ("single", fragments[3])
    assert [(option.label, option.text) for option in second.options] == [
        ("A", "$2>1$"), ("B", "$2<1$"),
    ]


@pytest.mark.parametrize("text", [
    "请判断下列命题的正误：若 $x>1$，则 $x^2>1$。（ ）",
    "判断：下列等式成立：$1+1=2$。",
])
def test_attachment_classifies_judgments_containing_choice_cues(text):
    judgment, = attachment_exercises(text)
    assert judgment.kind == "judge"
    assert judgment.stem == text


def test_original_uses_ordered_source_preserves_options_and_reports_scoped_partials(monkeypatch):
    ordered = Mock(return_value=[
        _block(0, "# 第一章 极限\n## 1.1 选择题\n### 例题 1-1 求 $x+1=2$ 的解\nB. 2\nA. 1", page=2),
        _block(1, "A. 1\nC. 3\nD. 4\n解：本段不是题面", page=3),
        _block(2, "### 例题 1-2 如图所示，求面积。\nA. 1 B. 2", page=3),
        _block(3, "# 第二章 导数\n## 2.1 选择题\n1. 求导数。\nA. 2 B. 1", page=4),
    ])
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", ordered)
    model = Mock(side_effect=AssertionError("original extraction must use the source directly"))
    monkeypatch.setattr(question_gen.llm, "chat_stream", model)
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="第1章", source_mode="original",
        types=[TypeCount(type="single", count=2)],
    )
    candidates = question_gen.generate_questions(params, "教材.pdf")
    ordered.assert_called_once_with("bank", "doc", source="original")
    with pytest.raises(question_gen.NeedConfirmError) as caught:
        _deliver(candidates, params)
    shortage = caught.value.shortage
    assert shortage is not None
    group, = shortage.groups
    assert (group.requested, group.available) == (2, 1)
    assert [item.question_number for item in group.items] == ["1-1", "1-2"]
    assert group.items[1].reason == "图表无法随原题交付"

    approved = params.model_copy(update={"original_shortage_choice": "original_only"})
    question, = question_gen.generate_questions(approved, "教材.pdf")
    assert question.stem == "求 $x+1=2$ 的解"
    assert [(opt.label, opt.text) for opt in question.options] == [
        ("B", "2"), ("A", "1"), ("C", "3"), ("D", "4"),
    ]
    assert question.answer == question.analysis == ""
    assert question.classification == "original"
    assert question.provenance is not None
    assert question.provenance.chunk_ids == ["chunk-0", "chunk-1"]
    assert question.provenance.page == 2
    assert question.provenance.source_version == "src-1"
    model.assert_not_called()


def test_source_location_and_missing_option_are_required(monkeypatch):
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *_args, **_kwargs: [
        _block(0, "# 填空题\n1. $x+1=2$，则 $x=$____", paragraph=1),
        _block(1, "# 选择题\n1. 求 $x=2$ 的平方。\nA. 4 C. 6", page=4),
        _block(2, "2. 求 $x=3$ 的平方。\nA. 9 B. 8"),
        _block(3, "3. 求 $x=4$ 的平方。\nA. 16 B. 20", page=5, source="simplified"),
    ])
    params = GenerateParams(
        kb_id="bank", doc_id="doc", source_mode="original",
        types=[TypeCount(type="blank", count=1), TypeCount(type="single", count=1)],
    )
    candidates = question_gen.generate_questions(params, "教材.pdf")
    with pytest.raises(question_gen.NeedConfirmError) as caught:
        _deliver(candidates, params)
    assert caught.value.shortage is not None
    blank, single = caught.value.shortage.groups
    assert blank.available == 1
    assert blank.items[0].provenance.paragraph == 1
    assert single.available == 0
    assert single.reasons == {"原题选项缺失或顺序无法核对": 1, "缺少原文页码或章节段落": 1}


def _answer_layout(lines: list[str], layout: str) -> list[dict]:
    if layout == "exam":
        chunks = chunking.chunk_blocks([ParsedBlock("\n".join(lines), {"page": 1})])
        assert [chunk.meta["chunk_type"] for chunk in chunks] == ["question"] * 5 + ["answer"]
        assert chunks[-1].text.endswith(lines[-1])
        blocks = [{**_block(i, chunk.text, page=1), **chunk.meta}
                  for i, chunk in enumerate(chunks)]
    elif layout == "ocr":
        blocks = [{**_block(i, line, page=1),
                   "chunk_type": "answer" if line.startswith("参考答案") else "question"}
                  for i, line in enumerate(lines)]
    elif layout == "legacy":
        start = next(i for i, line in enumerate(lines) if line.startswith("参考答案"))
        blocks = [_block(0, "\n".join(lines[:start]), page=1),
                  {**_block(1, "\n".join(lines[start:]), page=1), "chunk_type": "answer"}]
    else:
        blocks = [_block(0, "\n".join(lines), page=1)]
    return blocks


@pytest.mark.parametrize("layout", ["single", "ocr", "legacy", "exam"])
@pytest.mark.parametrize("answer", ["11。", "1.", "1、3、5", "2:3", "1、11"])
def test_inline_reference_answers_keep_following_questions_and_exclude_answer_key(
    layout: str, answer: str,
) -> None:
    stems = [f"计算整数 ${i}+10$ 的值。" for i in range(1, 6)]
    separator = "、" if answer == "1、11" else "."
    lines = [line for i, stem in enumerate(stems, 1)
             for line in (f"{i}{separator} {stem}", f"参考答案：{answer}")]
    lines.extend(["参考答案", "1. 计算答案区的内容。"])
    blocks = _answer_layout(lines, layout)
    found = extract_source_exercises(blocks, "", lambda: None, complete_document=True)
    assert [item.stem for item in found] == stems
    assert all(item.item.reason is None for item in found)


@pytest.mark.parametrize("layout", ["single", "ocr", "legacy", "exam"])
def test_multiline_numeric_answer_key_is_not_extracted_as_questions(layout: str) -> None:
    stems = [f"计算整数 ${i}+10$ 的值。" for i in range(1, 6)]
    lines = [f"{i}. {stem}" for i, stem in enumerate(stems, 1)]
    lines.extend(["参考答案：1、11", "2、12", "3、13", "4、14", "5、15"])
    found = extract_source_exercises(
        _answer_layout(lines, layout), "", lambda: None, complete_document=True,
    )
    assert [item.stem for item in found] == stems
    assert all(item.item.reason is None for item in found)


@pytest.mark.parametrize("key", ["参考答案：1. A 2. B", "参考答案：1、3 2、5", "参考答案：1:2 2:3"])
def test_numbered_answer_key_does_not_restart_question_extraction(key: str) -> None:
    stems = [f"计算整数 ${i}+10$ 的值。" for i in range(1, 6)]
    lines = [f"{i}. {stem}" for i, stem in enumerate(stems, 1)]
    lines.extend([key, "3. 计算答案区的内容。"])
    text = "\n".join(lines)
    chunks = chunking.chunk_blocks([ParsedBlock(text, {"page": 1})])
    assert [chunk.meta["chunk_type"] for chunk in chunks] == ["question"] * 5 + ["answer"]
    found = extract_source_exercises(
        [_block(0, text, page=1)], "", lambda: None, complete_document=True,
    )
    assert [item.stem for item in found] == stems


def test_numbered_proof_keeps_subquestions_and_discards_solution():
    blocks = [
        _block(0, "# 第一章 数列\n## 1.1 证明题\n第1题 设 $a_n>0$。\n"
                  "（1）证明 $a_n$ 单调。\n（2）证明 $a_n$ 有界。", page=3),
        _block(1, "证明：以下是教材解答。\n（1）先取极限。\n"
                  "第2题\n证明：任意有限集合均为可数集。\n", page=4),
    ]
    first, second = extract_source_exercises(
        blocks, "第1章", lambda: None, complete_document=True,
    )
    assert first.stem.endswith("（1）证明 $a_n$ 单调。\n（2）证明 $a_n$ 有界。")
    assert second.stem == "证明：任意有限集合均为可数集。"
    assert all(item.item.reason is None for item in (first, second))


def test_choice_labels_inside_formulas_and_incomplete_option_math():
    blocks = [_block(0, "# 选择题\n1. 设 $x=1$，选择正确式子。\n"
                     r"A. $\text{B. }x=1$ B. $x=2$" "\n"
                     "2. 选择正确式子。\nA. $x=1$ " r"B. $\frac{1}{2$",
                     page=3)]
    first, second = extract_source_exercises(blocks, "", lambda: None, complete_document=True)
    assert [(option.label, option.text) for option in first.options] == [
        ("A", r"$\text{B. }x=1$"), ("B", "$x=2$"),
    ]
    assert first.item.reason is None
    assert second.item.reason == "题面公式不完整"


def test_confirm_reuses_only_approved_originals_from_same_scope(monkeypatch):
    ordered = Mock(return_value=[
        _block(0, "# 第一章 加法\n1. 计算 $1+2$。\n2. 计算 $3+4$。", page=2),
    ])
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", ordered)
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="第一章", source_mode="original",
        source_version="src-1", types=[TypeCount(type="compute", count=2)],
    )
    candidates = question_gen.generate_questions(params, "教材.pdf")
    ordered.assert_called_once_with("bank", "doc", source="original", source_version="src-1")

    def review(questions, *_args):
        first, rejected = questions
        return [first.model_copy(update={"answer": "3", "analysis": "两数之和为 3。"})], ReviewStats(
            rejections={(first.type, first.difficulty): {"难度不符": 1}},
            candidate_rejections={rejected.id: "难度不符"},
        )

    with pytest.raises(question_gen.NeedConfirmError) as caught:
        _deliver(candidates, params, review)
    approved, = caught.value.approved_questions
    group, = caught.value.shortage.groups
    assert group.available == 1
    assert {item.question_number: item.reason for item in group.items} == {"1": None, "2": "难度不符"}
    assert approved.id == candidates[0].id
    assert [q.id for q in question_gen.generate_questions(params, "教材.pdf")] == [
        q.id for q in candidates
    ]
    confirmed = params.model_copy(update={"original_shortage_choice": "original_only"})
    review_again = Mock(side_effect=AssertionError("approved originals should not be re-reviewed"))
    result, _, groups = _deliver([], confirmed, review_again, preapproved_originals=[approved])
    assert result == [approved] and groups[0].missing == 1
    for update in ({"scope": "第二章"}, {"kb_id": "other"}, {"source_version": "src-2"}):
        changed = confirmed.model_copy(update=update)
        result, _, groups = _deliver([], changed, review_again, preapproved_originals=[approved])
        assert result == [] and groups[0].missing == 2
    review_again.assert_not_called()


def test_variant_refill_requires_explicit_confirmation_and_only_fills_deficit(monkeypatch):
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *a, **kw: [
        _block(0, "# 加法\n1. 求 $2+3$。", page=1),
    ])
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="加法", source_mode="original",
        original_version="src-1", types=[TypeCount(type="compute", count=2)],
    )
    originals = question_gen.generate_questions(params, "教材.pdf")
    first, = originals
    first.answer, first.analysis = "5", "两数相加得 5。"
    variant = first.model_copy(update={"stem": "求 $3+4$。", "classification": "variant",
                                       "id": "variant", "answer": "7", "analysis": "两数相加得 7。"})
    generated = []

    def refill(pending, *_args):
        generated.append((pending.source_mode, pending.types[0].count))
        return [variant] if pending.variants_only else []

    def review(candidates, *_args):
        return candidates, ReviewStats()

    monkeypatch.setattr("app.services.question_delivery.MAX_REFILL_ROUNDS", 1)
    with pytest.raises(question_gen.NeedConfirmError) as caught:
        review_with_refill(originals, params, 2, None, review, refill)
    assert generated == [("original", 1)]
    generated.clear()
    approved = params.model_copy(update={"original_shortage_choice": "fill_with_variants"})
    result, _, groups = review_with_refill(
        [], approved, 2, None, review, refill,
        preapproved_originals=caught.value.approved_questions,
    )
    assert [q.classification for q in result] == ["original", "variant"]
    assert generated == [("variant_data", 1)]
    assert groups[0].missing == 0


def test_chat_shortage_choice_restores_original_params_without_retrieval(monkeypatch):
    initial = {"scope": "第三章", "source_mode": "original", "difficulty": "中",
               "types": [{"type": "compute", "count": 2}], "original_shortage_pending": True}
    slots = Mock(side_effect=AssertionError("explicit confirmation needs no slot model"))
    begin = Mock()
    monkeypatch.setattr(chat_flow, "extract_slots", slots)
    result = chat_flow.handle_chat(
        "bank", "doc", "教材", "", [], initial, shortage_choice="fill_with_variants", on_generate=begin,
    )
    assert result["generation_ready"] and result["questions"] == []
    assert not result["slot_state"].get("original_shortage_pending")
    params = begin.call_args.args[0]
    assert params.original_shortage_choice == "fill_with_variants"
    assert params.source_mode == "original" and params.types[0].count == 2


def test_source_edit_ignores_question_number_and_formula_layout_but_keeps_option_order():
    ordered = [{"label": "A", "text": "$1$"}, {"label": "B", "text": "2"}]
    assert not is_source_edit("single", "求 $x$。", ordered, "single", "1. 求 $$x$$。", ordered)
    assert is_source_edit("single", "求 $x$。", ordered, "single", "求 $x$。", ordered[::-1])
    assert is_source_edit("single", "求 $x$。", ordered, "single", "求 $y$。", ordered)



@pytest.mark.parametrize("related", [True, False])
def test_generated_question_classification_requires_verified_source_relation(
    monkeypatch, related,
):
    source, = extract_source_exercises([
        _block(0, "1. 求 $x+1=2$ 的解。", page=1),
    ], "", lambda: None, complete_document=True)
    tc = TypeCount(type="compute", count=1)
    params = GenerateParams(kb_id="bank", doc_id="doc", source_mode="variant_data", types=[tc])
    requests = []

    def complete(request):
        body = json.loads(request.content)
        requests.append(body)
        if body.get("response_format") == {"type": "json_object"}:
            content = json.dumps({"is_variant": related})
        else:
            content = json.dumps({"questions": [{
                "type": "compute", "stem": "求 $x+2=4$ 的解。", "classification": "original",
            }]})
        return httpx.Response(200, json={
            "id": "fixture-variant", "object": "chat.completion", "created": 1,
            "model": "fixture-model", "choices": [{
                "index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }],
        })

    transport = httpx.MockTransport(complete)
    monkeypatch.setattr(sdk_runtime, "open_model", open_model)
    monkeypatch.setattr(llm, "_thinking_off_cache", {})
    monkeypatch.setattr(sdk_runtime, "AgentMetadataClient", lambda model: AgentMetadataClient(
        model, transport=transport,
    ))
    key = llm.ResolvedApiKey(llm.LlmRuntime(
        "fixture-personal-key", "https://fixture.invalid/v1", "fixture-model", "personal",
    ))
    questions = question_gen._gen_batch(
        tc, params, "教材.pdf", "", 1, [], False, key, [], "", variant_source=source,
    )
    _, verification = requests
    assert verification["response_format"] == {"type": "json_object"}
    payload = json.loads(verification["messages"][-1]["content"])
    assert payload["original"]["stem"] == source.stem
    assert payload["candidate"]["stem"] == "求 $x+2=4$ 的解。"
    if related:
        question, = questions
        assert question.classification == "variant"
        assert question.provenance == source.item.provenance
    else:
        assert questions == []


def test_variant_choice_options_survive_review_and_repair_rechecks_source(monkeypatch):
    source, = extract_source_exercises([
        _block(0, "# 单选题\n1. 选择正确等式。\nA. $1+1=2$ B. $1+1=3$", page=1),
    ], "", lambda: None, complete_document=True)
    tc = TypeCount(type="single", count=1)
    params = GenerateParams(
        kb_id="bank", doc_id="doc", source_mode="variant_data", types=[tc],
    )
    monkeypatch.setattr(question_gen.llm, "chat_stream", lambda *_args, **_kwargs: iter([
        json.dumps({"questions": [{
            "type": "single", "stem": source.stem,
            "options": [{"label": "A", "text": "$2+2=4$"}, {"label": "B", "text": "$2+2=6$"}],
        }]}),
    ]))
    verdict = Mock(return_value={"is_variant": True})
    monkeypatch.setattr(question_gen.llm, "chat_json", verdict)
    candidate, = question_gen._gen_batch(
        tc, params, "教材.pdf", "", 1, [], False, None, [], "", variant_source=source,
    )
    comparison = json.loads(verdict.call_args.args[0][-1]["content"])
    assert comparison["candidate"]["options"][0]["text"] == "$2+2=4$"
    assert candidate.options[0].text == "$2+2=4$"

    monkeypatch.setattr(
        question_review, "_check_candidate",
        Mock(side_effect=[question_review._Finding("解析不成立", "需要修订"), None]),
    )
    repaired = candidate.model_copy(update={"stem": "改考其他知识点。"})
    monkeypatch.setattr(question_review, "_repair", Mock(return_value=repaired))
    verdict.return_value = {"is_variant": False}
    result = question_review._review_candidate(candidate, params, None, None)
    assert result.question is None


@pytest.mark.parametrize("parent_source", ["original", "simplified", None])
@pytest.mark.parametrize("mode", ["variant_data", "variant_context"])
def test_variant_retrieves_pinned_original_and_simplified_versions(monkeypatch, parent_source, mode):
    original = [_block(0, "1. 计算 $1+2$。", page=2)] if parent_source == "original" else []
    summary = _block(0, "1. 计算 $4+5$。", source="simplified") | {"source_version": "summary-1"}
    materials = {
        "original": original,
        "simplified": [summary if parent_source else summary | {"source_version": "stale"}],
    }
    ordered = Mock(side_effect=lambda *_args, source, **_kw: materials[source])
    simplified = Mock(return_value=[{"text": "加法规则"}])
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", ordered)
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", simplified)
    monkeypatch.setattr(question_gen, "_plan_points", lambda *args, **kwargs: [])
    monkeypatch.setattr(question_gen.llm, "chat_stream", lambda *_a, **_kw: iter([json.dumps({
        "questions": [{"type": "compute", "stem": "计算 $2+3$。"}],
    })]))
    monkeypatch.setattr(question_gen, "is_source_variant", lambda *_a: True)
    monkeypatch.setattr(question_review, "is_source_variant", lambda *_a: True)
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="全文", source_mode=mode,
        allowed_sources=["variant_data", "variant_context", "new"],
        source_version="summary-1", original_version="src-1", simplified_version="summary-1",
        types=[TypeCount(type="compute", count=1)],
    )

    question, = question_gen.generate_questions(params, "教材.pdf")

    assert ordered.call_args_list[0].kwargs == {"source": "original", "source_version": "src-1"}
    assert simplified.call_args.kwargs == {"source": "simplified", "source_version": "summary-1"}
    if parent_source != "original":
        assert ordered.call_args_list[1].kwargs == {
            "source": "simplified", "source_version": "summary-1",
        }
    if parent_source:
        assert question.classification == "variant" and question.source_mode == mode
        assert question.provenance.source_role == parent_source
        assert question.provenance.chunk_ids == ["chunk-0"]
        assert question.provenance.page == (2 if parent_source == "original" else None)
    else:
        assert (question.source_mode, question.classification, question.provenance) == (
            "new", "innovative", None,
        )
    reviewed = question.model_copy(deep=True)
    review_params = params.model_copy(update={"source_mode": question.source_mode})
    assert question_review._review_source_classification(
        question, reviewed, review_params, None, None,
    ) is None
    assert reviewed.classification == question.classification
    assert reviewed.provenance == question.provenance


def test_knowledge_only_nomination_uses_knowledge_without_a_mother_question(monkeypatch):
    textbook_stem = "计算特殊教材算式 $313+617$。"
    attachment_stem = "计算特殊附件算式 $712+388$。"
    shared_exam = _block(
        1, "# 一、计算题\n1. 设 $x=313$，给出 $x^2$ 的值。", page=2, source="simplified",
    )
    ordered = Mock(return_value=[
        _block(0, "1. " + textbook_stem, page=2), shared_exam | {"source": "original"},
    ])
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", ordered)
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", Mock(return_value=[
        {"text": "1. 加法结合律允许改变分组。"},
        {"text": "1. " + textbook_stem},
        shared_exam | {"chunk_type": "general"},
        {"text": "325+731", "source": "simplified", "chunk_type": "question"},
        {"text": "最终结果为 1056。", "source": "simplified", "chunk_type": "answer"},
    ]))
    plan = Mock(return_value={"points": ["结合律", "交换律"]})
    monkeypatch.setattr(question_gen.llm, "chat_json", plan)
    suffixes = iter(["加法结合律的适用条件", "自然数加法的交换律"])
    stream = Mock(side_effect=lambda *_args, **_kwargs: iter([json.dumps({"questions": [
        {"type": "single", "stem": f"怎么理解{next(suffixes)}？"},
    ]})]))
    monkeypatch.setattr(question_gen.llm, "chat_stream", stream)
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="加法", source_mode="new", allow_knowledge_only=True,
        original_version="src-1", source_version="summary-1", simplified_version="summary-1",
        types=[TypeCount(type="single", count=2)],
    )

    questions = question_gen.generate_questions(params, "教材.pdf", attachment_context=attachment_stem)

    ordered.assert_not_called()
    for call in [plan.call_args, *stream.call_args_list]:
        prompt = str(call.args[0])
        assert "加法结合律允许改变分组" in prompt
        for material in ("特殊教材算式", "特殊附件算式", "x=313", "325+731", "1056"):
            assert material not in prompt
    assert len(questions) == 2
    assert all(q.classification == "innovative" and q.provenance is None for q in questions)


def test_original_shortage_cannot_use_attachment_as_a_locatable_parent(monkeypatch):
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", Mock(return_value=[
        _block(0, "1. 计算 $1+2$。", page=2),
    ]))
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", Mock(return_value=[]))
    nominate = Mock(return_value=[Question(type="single", stem="附件变式")])
    monkeypatch.setattr(question_gen, "_gen_batch", nominate)
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="加法", source_mode="original",
        original_shortage_choice="fill_with_variants", original_version="src-1",
        types=[TypeCount(type="single", count=1)],
    )
    result, _, groups = review_with_refill(
        [], params, 1, None, lambda questions, *_args: (questions, ReviewStats()),
        lambda pending, stems, progress, on_failure: question_gen.generate_questions(
            pending, "教材.pdf", existing_stems=stems,
            attachment_context="下列等式正确的是？\nA. $1+1=2$\nB. $1+1=3$",
        ),
        preapproved_originals=[],
    )

    assert result == []
    nominate.assert_not_called()
    group, = groups
    assert (group.delivered, group.missing) == (0, 1)


@pytest.mark.parametrize("sentence_end", ["。", "."])
def test_repaired_innovation_cannot_become_its_textbook_question(monkeypatch, db, sentence_end):
    blocks = [_block(0, "# 单选题\n1. 选择正确等式。\nA. $1+1=2$ B. $1+1=3$", page=1)]
    source, = extract_source_exercises(blocks, "", lambda: None, complete_document=True)
    tc = TypeCount(type="single", count=1)
    params = GenerateParams(kb_id="bank", doc_id="doc", source_mode="new", types=[tc],
                            constraints=["单选题2个选项"])
    monkeypatch.setattr(question_gen.llm, "chat_stream", Mock(return_value=iter([json.dumps({
        "questions": [{"type": "single", "stem": "下列哪个结论成立？"}],
    })])))
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", Mock(return_value=blocks))
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", Mock(return_value=[]))
    candidate, = question_gen.generate_questions(params, "教材.pdf")
    assert candidate.provenance == source.item.provenance
    repaired = candidate.model_copy(update={
        "stem": source.stem.removesuffix("。") + sentence_end, "options": source.options,
        "answer": "A", "analysis": "1+1=2，因此选择A。",
    })
    repair = Mock(return_value=repaired)
    judgments = []

    def model_json(messages, **kwargs):
        system = messages[0]["content"]
        if system.startswith("你是数学审题人"):
            judgments.append(json.loads(messages[-1]["content"])["stem"])
            return {"passed": False, "evidence": "所指结论不明确，请修正题干。"}
        if system.startswith("独立求解学生看到的最终数学题"):
            return {"status": "solved", "answer": "A", "analysis": repaired.analysis,
                    "evidence": "1+1等于2，不等于3。"}
        if system.startswith("你负责数学题终稿检查修复"):
            return {"passed": True, "evidence": "题干与答案解析一致。"}
        pytest.fail(f"未预期的审核请求：{system[:40]}")

    monkeypatch.setattr(question_review, "_repair", repair)
    monkeypatch.setattr(question_review.llm, "chat_json", model_json)
    reviewed, stats = real_review(
        db, "teacher", [candidate], params, "教材.pdf", None, deduplicate=False,
    )
    assert reviewed == []
    assert stats.candidate_rejections[candidate.id] == "创新题与母题相同"
    repair.assert_called_once()
    assert judgments == [candidate.stem]


def test_strategy_revision_to_mother_is_rechecked_even_without_review_repair(monkeypatch, db):
    blocks = [_block(0, "# 单选题\n1. 选择正确等式。\nA. $1+1=2$ B. $1+1=3$", page=1)]
    source, = extract_source_exercises(blocks, "", lambda: None, complete_document=True)
    params = GenerateParams(
        kb_id="bank", doc_id="doc", source_mode="new",
        types=[TypeCount(type="single", count=1)],
    )
    monkeypatch.setattr(question_gen.llm, "chat_stream", Mock(return_value=iter([json.dumps({
        "questions": [{"type": "single", "stem": "下列哪个结论成立？"}],
    })])))
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", Mock(return_value=blocks))
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", Mock(return_value=[]))
    candidate, = question_gen.generate_questions(params, "教材.pdf")
    revised = candidate.model_copy(deep=True, update={
        "stem": source.stem, "options": source.options, "classification": "variant",
    })
    monkeypatch.setattr(question_review, "_check_candidate", Mock(return_value=None))
    reviewed, stats = real_review(
        db, "teacher", [revised], params.model_copy(update={"source_mode": "variant_data"}),
        "教材.pdf", None, deduplicate=False,
    )
    assert reviewed == []
    assert stats.candidate_rejections[candidate.id] == "变式与原题相同"


def test_chat_excludes_existing_preview_when_first_selecting_original_candidates(monkeypatch):
    first = "求 $x+1=2$ 的解。"
    second = "求 $x+2=4$ 的解。"
    options = [{"label": "A", "text": "1"}, {"label": "B", "text": "2"}]
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *_args, **_kwargs: [
        _block(0, f"# 第一章\n## 选择题\n1. {first}\nA. 1 B. 2\n2. {second}\nA. 1 B. 2", page=2),
    ])
    begin = Mock()
    result = chat_flow.handle_chat(
        "bank", "doc", "教材.pdf", "取一道原题", [],
        {"scope": "第1章", "difficulty": "中", "types": [{"type": "single", "count": 1}]},
        extracted_slots={"source_mode": "original"}, on_generate=begin,
        existing_questions=[ExistingQuestion.model_validate({
            "type": "single", "stem": first, "options": options,
        })],
    )
    assert result["generation_ready"] and result["questions"] == []
    delivered, _, _ = _deliver([], begin.call_args.args[0])
    assert [question.stem for question in delivered] == [second]
