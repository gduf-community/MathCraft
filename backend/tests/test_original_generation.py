"""Integration regressions for source extraction, availability and approved delivery."""
import json
from unittest.mock import Mock

import pytest

from app.schemas.question import GenerateParams, Question, TypeCount
from app.services.question_delivery import review_with_refill
from app.services.question_review import ReviewStats
from app.services.rag import chat_flow, question_gen
from app.services.rag.original_source import extract_source_exercises, is_source_edit


def _block(index, text, *, page=None, paragraph=None, source="original"):
    return {
        "chunk_id": f"chunk-{index}", "chunk_index": index, "source": source,
        "document_id": "doc", "doc_name": "教材.pdf", "source_version": "src-1",
        "page": page, "paragraph": paragraph, "text": text,
    }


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
    with pytest.raises(question_gen.NeedConfirmError) as caught:
        question_gen.generate_questions(params, "教材.pdf")
    ordered.assert_called_once_with("bank", "doc", source="original")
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
    with pytest.raises(question_gen.NeedConfirmError) as caught:
        question_gen.generate_questions(params, "教材.pdf")
    assert caught.value.shortage is not None
    blank, single = caught.value.shortage.groups
    assert blank.available == 1
    assert blank.items[0].provenance.paragraph == 1
    assert single.available == 0
    assert single.reasons == {"原题选项缺失或顺序无法核对": 1, "缺少原文页码或章节段落": 1}


def test_variant_refill_requires_explicit_confirmation_and_only_fills_deficit(monkeypatch):
    first = Question(type="compute", stem="求 2+3。", classification="original")
    variant = Question(type="compute", stem="求 3+4。", classification="variant")
    params = GenerateParams(
        kb_id="bank", doc_id="doc", scope="加法", source_mode="original",
        types=[TypeCount(type="compute", count=2)],
    )
    generated = []

    def refill(pending, *_args):
        generated.append((pending.source_mode, pending.types[0].count))
        return [variant] if pending.variants_only else []

    def review(candidates, *_args):
        return candidates, ReviewStats()

    monkeypatch.setattr("app.services.question_delivery.MAX_REFILL_ROUNDS", 1)
    with pytest.raises(question_gen.NeedConfirmError):
        review_with_refill([first], params, 2, None, review, refill)
    assert generated == [("original", 1)]
    generated.clear()
    approved = params.model_copy(update={"original_shortage_choice": "fill_with_variants"})
    result, _, groups = review_with_refill([first], approved, 2, None, review, refill)
    assert [q.classification for q in result] == ["original", "variant"]
    assert generated == [("original", 1), ("variant_data", 1)]
    assert groups[0].missing == 0


def test_chat_shortage_reply_resumes_original_request_without_slot_extraction(monkeypatch):
    initial = {"scope": "第三章", "source_mode": "original", "difficulty": "中",
               "types": [{"type": "compute", "count": 2}], "original_shortage_pending": True}
    slots = Mock(side_effect=AssertionError("explicit confirmation needs no slot model"))
    generate = Mock(return_value=[Question(type="compute", stem="求 1+2。")])
    monkeypatch.setattr(chat_flow, "extract_slots", slots)
    monkeypatch.setattr(chat_flow, "generate_questions", generate)
    result = chat_flow.handle_chat("bank", "doc", "教材", "2", [], initial)
    assert result["done"]
    assert not result["slot_state"].get("original_shortage_pending")
    params = generate.call_args.args[0]
    assert params.original_shortage_choice == "fill_with_variants"
    assert params.source_mode == "original" and params.types[0].count == 2


def test_source_edit_ignores_question_number_and_formula_layout_but_keeps_option_order():
    ordered = [{"label": "A", "text": "$1$"}, {"label": "B", "text": "2"}]
    assert not is_source_edit("single", "求 $x$。", ordered, "single", "1. 求 $$x$$。", ordered)
    assert is_source_edit("single", "求 $x$。", ordered, "single", "求 $x$。", ordered[::-1])
    assert is_source_edit("single", "求 $x$。", ordered, "single", "求 $y$。", ordered)



@pytest.mark.parametrize("related, classification", [(True, "variant"), (False, "innovative")])
def test_generated_question_classification_requires_verified_source_relation(
    monkeypatch, related, classification,
):
    source, = extract_source_exercises([
        _block(0, "1. 求 $x+1=2$ 的解。", page=1),
    ], "", lambda: None, complete_document=True)
    tc = TypeCount(type="compute", count=1)
    params = GenerateParams(kb_id="bank", doc_id="doc", source_mode="variant_data", types=[tc])
    monkeypatch.setattr(question_gen.llm, "chat_stream", lambda *_args, **_kwargs: iter([
        json.dumps({"questions": [{
            "type": "compute", "stem": "求 $x+2=4$ 的解。", "classification": "original",
        }]}),
    ]))
    monkeypatch.setattr(question_gen.llm, "chat_json", lambda *_args, **_kwargs: {
        "is_variant": related,
    })
    question, = question_gen._gen_batch(
        tc, params, "教材.pdf", "", 1, [], False, None, [], "", variant_source=source,
    )
    assert question.classification == classification
    assert question.provenance == (source.item.provenance if related else None)
