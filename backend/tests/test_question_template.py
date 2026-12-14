"""Acceptance checks for parent-bound, fixed-wording equation variants."""

import re
from dataclasses import replace

import pytest

from app.schemas.question import Difficulty, GenerateParams, Question, QuestionType, TypeCount
from app.services.question_template import verified_template
from app.services.rag import question_gen


def _generate(monkeypatch, kind, text, **changes):
    def no_model(*args, **kwargs):
        pytest.fail("a verified template must not call a model")

    monkeypatch.setattr(question_gen.sdk_runtime, "run_json_agent", no_model)
    block = {
        "document_id": "doc", "source": "original", "source_version": "v1",
        "chunk_id": "chunk-1", "page": 4, "section": "一元一次方程",
        "text": text, "source_boundary": True,
    }
    params = GenerateParams(
        kb_id="bank", doc_id="doc", original_version="v1", source_mode="variant_data",
        types=[TypeCount(type=kind, count=1)], difficulty=Difficulty.low,
    ).model_copy(update=changes)
    questions = question_gen.generate_questions(params, "代数", retrieve_fn=lambda _: [block])
    return questions[0]


_COMPUTE = "1. 解方程：$3x+2=14$。"
_SINGLE = "1. 方程$3x+2=14$的解是（）。\nA. $x=2$ B. $x=3$ C. $x=4$ D. $x=5$"


@pytest.mark.parametrize(("kind", "text"), [
    (QuestionType.compute, _COMPUTE), (QuestionType.single, _SINGLE),
])
def test_extracted_parent_produces_independently_solved_variant(monkeypatch, kind, text):
    monkeypatch.setattr(question_gen, "_draft_questions", lambda *a, **k: pytest.fail("AI draft"))
    question = _generate(monkeypatch, kind, text)
    assert verified_template(question.model_copy(deep=True))
    assert question.provenance.chunk_ids == ["chunk-1"]
    assert question.provenance.question_number == "1"
    assert question_gen.is_source_variant(question, question.parent, None, None)
    other = replace(question.parent, stem=question.parent.stem.replace("14", "17"))
    assert not question_gen.is_source_variant(question, other, None, None)
    right = int(re.search(r"3x\+2=(\d+)", question.stem)[1])
    assert right != 14
    roots = [n for n in range(2, 31) if 3 * n + 2 == right]
    assert len(roots) == 1
    answer = f"$x={roots[0]}$"
    if kind == QuestionType.single:
        assert [o.label for o in question.options if o.text == answer] == [question.answer]
    else:
        assert question.answer == answer
        assert not question.options
    assert not verified_template(Question.model_validate(question.model_dump()))


def test_final_content_and_parent_must_still_match(monkeypatch):
    monkeypatch.setattr(question_gen, "_draft_questions", lambda *a, **k: pytest.fail("AI draft"))
    question = _generate(monkeypatch, QuestionType.single, _SINGLE)
    assert verified_template(question)
    wrong_label = next(o.label for o in question.options if o.label != question.answer)
    for changes in (
        {"stem": question.stem + "再求它的倒数。"}, {"answer": wrong_label},
        {"analysis": question.analysis.replace("同时减去 $2$", "同时减去 $1$")},
        {"analysis": question.analysis.replace("因此选", "因此排除")},
        {"analysis": question.analysis + "另一个解是零。"},
        {"options": question.options[:-1]}, {"type": QuestionType.multiple},
        {"provenance": None}, {"difficulty": Difficulty.high}, {"source_mode": "new"},
        {"classification": "original"}, {"knowledgePoint": "二次方程"},
        {"stem": question.parent.stem},
    ):
        assert not verified_template(question.model_copy(update=changes)), changes
    for field, value in (("label", "B"), ("text", question.options[1].text),
                         ("text", "$x=99$"), ("text", question.options[0].text + " 或无解")):
        changed = question.model_copy(deep=True)
        setattr(changed.options[0], field, value)
        assert not verified_template(changed)
    changed = question.model_copy(deep=True)
    changed.parent.options[0].text = changed.parent.options[1].text
    assert not verified_template(changed)


@pytest.mark.parametrize(("text", "changes"), [
    (_COMPUTE + " 并求平方。", {}),
    (_COMPUTE.replace("14", "15"), {}),
    (_SINGLE.replace("C. $x=4$", "C. $x=7$"), {}),
    (_COMPUTE, {"difficulty": Difficulty.mid}),
    (_COMPUTE, {"constraints": ["用天平解释"]}),
])
def test_unmatched_request_reaches_model_draft(monkeypatch, text, changes):
    class DraftRequested(RuntimeError):
        pass

    def draft(*args, **kwargs):
        raise DraftRequested

    monkeypatch.setattr(question_gen, "_draft_questions", draft)
    kind = QuestionType.single if "A." in text else QuestionType.compute
    with pytest.raises(DraftRequested):
        _generate(monkeypatch, kind, text, **changes)
