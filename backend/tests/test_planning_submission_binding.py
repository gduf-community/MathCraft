"""Atomic chapter declarations, canonical requirement edits and frozen continuations."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.schemas.question import QuestionRequest, TemporaryChapterRange
from app.services.question_planning import (
    bind_planning_submission, finalize_plan, merge_requirements, prepare_planning_context,
)
from app.services.rag import chapter_material, material_retrieval


def _facts():
    return {"bank_id": "b", "document_id": "d", "original_version": "v1",
            "simplified_version": "s1", "catalog_loaded": True, "catalog_complete": False,
            "catalog": [{"id": "ch_a", "title": "第一章 多项式"}], "temporary_chapters": []}


def _declaration():
    return {"local_id": "local_1", "title": "第二章 行列式", "start_paragraph": 10,
            "end_paragraph": 20, "start_anchor": "首段", "end_anchor": "末段", "basis": "章界"}


def _catalog(refs):
    return chapter_material.ChapterCatalog(tuple(
        chapter_material.Chapter(ref["id"], ref["title"], i, True, False)
        for i, ref in enumerate(refs, 1)
    ), ("目录不完整",))


def _submission():
    ref = {"id": "local_1", "title": "第二章 行列式"}
    constraints = {"chapters": [ref], "quotas": [{"target_chapter": ref, "minimum": 1}],
                   "chapter_sources": [{"target_chapter": ref, "maximum_original_percent": 30}]}
    return {
        "chapter_proposals": [_declaration()],
        "question_plan": {"requirements": constraints, "catalog": [ref], "reason": "章节练习",
                          "allocations": [{"target_chapter": ref, "type": "compute",
                                           "difficulty": "中", "count": 1}]},
        "requirement_updates": [{"requirements": constraints}],
    }


def test_submission_resolves_edits_before_merge_and_preserves_frozen_range(monkeypatch):
    facts = _facts()
    initial = deepcopy(facts)

    def snapshot(scope, check=None, *, temporary_chapters):
        assert (scope.bank_id, scope.document_id, scope.original_version) == ("b", "d", "v1")
        return _catalog([*initial["catalog"], *(r.reference.model_dump()
                                               for r in temporary_chapters)]), {}

    monkeypatch.setattr(chapter_material, "load_snapshot", snapshot)
    source = QuestionRequest.model_validate(_submission())
    request, context = bind_planning_submission(source, facts, lambda: None)
    payload = request.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    assert facts == initial and "chapter_proposals" not in payload
    assert source.question_plan.allocations[0].target_chapter.id == "local_1"
    temp = TemporaryChapterRange.model_validate(context["temporary_chapters"][0])
    canonical = merge_requirements({}, payload)
    assert canonical.chapters == [temp.reference]
    assert canonical.quotas[0].target_chapter == canonical.chapter_sources[0].target_chapter
    assert canonical.chapter_sources[0].target_chapter == temp.reference
    state = {"question_requirements": canonical.model_dump(mode="json")}
    plan = finalize_plan(state, request.question_plan, context)
    assert plan.allocations[0].target_chapter == temp.reference
    assert plan.temporary_chapters == [temp] and not plan.catalog_complete
    continued, next_context = bind_planning_submission(
        QuestionRequest(task_action="continue", question_plan=plan), context, lambda: None,
    )
    assert continued.question_plan == plan and next_context == context


@pytest.mark.parametrize("defect", ["shadow", "duplicate", "bad_anchor", "dangling_quota"])
def test_invalid_submission_does_not_publish_partial_bindings(monkeypatch, defect):
    facts, raw = _facts(), _submission()
    original = deepcopy(facts)
    if defect == "shadow":
        raw["chapter_proposals"][0]["title"] = "第一章 多项式"
    elif defect == "duplicate":
        raw["chapter_proposals"].append(dict(raw["chapter_proposals"][0]))
    elif defect == "dangling_quota":
        raw["requirement_updates"][0]["requirements"]["quotas"][0]["target_chapter"] = {
            "id": "local_missing", "title": "第三章",
        }

    def snapshot(scope, check, *, temporary_chapters):
        assert defect not in {"shadow", "duplicate"}
        if defect == "bad_anchor":
            raise ValueError("起止锚点与固定原文不匹配")
        return _catalog([*facts["catalog"], temporary_chapters[0].reference.model_dump()]), {}

    monkeypatch.setattr(chapter_material, "load_snapshot", snapshot)
    request = QuestionRequest.model_validate(raw)
    before = request.model_dump()
    with pytest.raises(ValueError):
        bind_planning_submission(request, facts, lambda: None)
    assert facts == original and request.model_dump() == before


def test_pdf_declaration_survives_binding_and_uses_server_page_identity():
    correction = {"reference_id": "viewed-page", "original_text": "x2",
                  "corrected_text": "x²", "reason": "上标"}
    request = QuestionRequest.model_validate({"pdf_corrections": [correction]})
    resolved, _ = bind_planning_submission(request, _facts(), lambda: None)
    assert resolved.model_dump(exclude_unset=True) == {"pdf_corrections": [correction]}
    with pytest.raises(ValueError):
        QuestionRequest.model_validate({"pdf_corrections": [{**correction, "start_page": 8}]})


@pytest.mark.parametrize("binding", ["catalog_only", "official", "temporary"])
def test_continuation_versions_after_material_is_republished(monkeypatch, binding):
    facts = _facts()
    old = {"requirements": {"scope": "多项式"}, "catalog": facts["catalog"],
           "original_version": "v1", "simplified_version": "s1", "reason": "一次练习",
           "allocations": [{"type": "compute", "count": 1, "difficulty": "中"}]}
    ranges = []
    if binding == "temporary":
        declaration = _declaration()
        declaration.pop("local_id")
        chapter = TemporaryChapterRange(bank_id="b", document_id="d", original_version="v1",
                                       **declaration)
        ranges.append(chapter)
        old["temporary_chapters"] = [chapter.model_dump()]
        old["catalog"] = [*old["catalog"], chapter.reference.model_dump()]
    if binding != "catalog_only":
        ref = old["catalog"][-1]
        old["requirements"]["chapters"] = [ref]
        old["allocations"][0]["target_chapter"] = ref
    ctx = SimpleNamespace(session=SimpleNamespace(bank_id="b", document_id="d"),
                          slot_state={"question_plan": old}, message="继续",
                          user=SimpleNamespace(id="u"), check_access=lambda: None,
                          cancel_check=lambda: False)
    monkeypatch.setattr(material_retrieval, "pin_material", lambda *a, **kw:
                        material_retrieval.MaterialScope("b", "d", "v2", "s2"))
    expected = ("v2", "s2") if binding == "catalog_only" else ("v1", "s1")

    def snapshot(scope, check, *, temporary_chapters=()):
        assert (scope.original_version, scope.simplified_version) == expected
        assert list(temporary_chapters) == ranges
        return _catalog(old["catalog"]), {}

    monkeypatch.setattr(chapter_material, "load_snapshot", snapshot)
    context = prepare_planning_context(ctx, force_catalog=True)
    assert (context["original_version"], context["simplified_version"]) == expected
