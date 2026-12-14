"""Isolated validation of explicit requirements and finite planning contracts."""

import pytest
from pydantic import ValidationError
from types import SimpleNamespace

from app.schemas.question import (
    ChapterReference, ChapterSourceRequirement, Difficulty, DifficultyWeight, Question,
    QuestionAllocation, QuestionPlan, QuestionRequirements, QuestionRequirementsPatch, QuestionType,
    RequirementConstraint, RequirementQuota,
)
from app.services.question_planning import (
    finalize_plan, largest_remainder, merge_requirements, migrate_legacy_requirements, params_from_plan,
    prepare_planning_context, prepare_planning_state, requirements_from_state,
    requirement_conflicts, validate_actual, validate_plan,
)


def _chapter(index: int) -> ChapterReference:
    return ChapterReference(id=f"chapter-{index}", title=f"第{index}章")


def test_planning_retry_uses_page_evidence_versions_before_plan_exists(monkeypatch):
    import json
    from app.models import ChatSession, User
    from app.services import question_planning
    from app.services.rag import chapter_material, material_retrieval, pdf_context, sdk_tools
    from app.services.rag.skills import ChatContext

    latest = material_retrieval.MaterialScope("bank", "doc", "original-v2", "simplified-v2")
    frozen = material_retrieval.MaterialScope("bank", "doc", "original-v1", "simplified-v1")
    saved = pdf_context.PdfEvidence(
        reference_id="chunk", document_id="doc", original_version="original-v1",
        simplified_version="simplified-v1", pdf_sha256="a" * 64, start_page=13, page_count=1,
    ).model_dump()
    ctx = ChatContext(
        db=None, user=User(id="user"), session=ChatSession(bank_id="bank", document_id="doc"),
        doc_name="教材", message="重试", history=[], slot_state={}, existing_stems=[],
        api_key=None, hyde_text=None, images=None, progress_cb=lambda *a: None,
        cancel_check=lambda: False, restoring_pdf_evidence=True, pdf_evidence=[saved],
    )
    monkeypatch.setattr(material_retrieval, "pin_material", lambda *a, **kw: latest)

    def facts(context, *, pinned_scope, **kwargs):
        assert pinned_scope == frozen
        return {"original_version": pinned_scope.original_version,
                "simplified_version": pinned_scope.simplified_version}

    hint = {"title": "第二章 积分", "first_linked_paragraph": 13, "last_linked_paragraph": 21}

    def reading_hints(scope, known_titles):
        assert scope == frozen and known_titles == set()
        return [hint]

    def run(mode, instructions, items, key, tools, **kwargs):
        payload = json.loads(items[-1]["content"])
        assert payload["planning_material"]["original_version"] == "original-v1"
        assert payload["planning_material"]["simplified_reading_hints"] == [hint]
        return {"clarification": "继续确认范围"}

    monkeypatch.setattr(question_planning, "prepare_planning_context", facts)
    monkeypatch.setattr(chapter_material, "chapter_reading_hints", reading_hints)
    monkeypatch.setattr(sdk_tools.sdk_runtime, "run_agent", run)
    assert sdk_tools.plan_turn(ctx, "generate") == {"clarification": "继续确认范围"}


def _plan(*, counts: tuple[int, ...] = (5, 5), **changes) -> QuestionPlan:
    chapters = [_chapter(index + 1) for index in range(len(counts))]
    requirements = QuestionRequirements(
        all_chapters=True, minimum_per_chapter=5,
        allowed_sources=["original", "variant_data", "new"],
        chapter_sources=[ChapterSourceRequirement(
            target_chapter=chapter, maximum_original_percent=30,
        ) for chapter in chapters],
    )
    data = {
        "requirements": requirements, "catalog": chapters, "catalog_complete": True,
        "original_version": "original-v1", "simplified_version": "simplified-v1",
        "allocations": [QuestionAllocation(target_chapter=chapter, type="compute",
                                           difficulty="中", count=count)
                        for chapter, count in zip(chapters, counts)],
        "reason": "每章覆盖核心计算方法，题量由章节范围决定。",
    }
    data.update(changes)
    return QuestionPlan.model_validate(data)


def _questions(plan: QuestionPlan, *, originals: int = 0) -> list[Question]:
    questions = []
    for allocation in plan.allocations:
        for index in range(allocation.count):
            questions.append(Question(
                type=allocation.type, difficulty=allocation.difficulty,
                target_chapter=allocation.target_chapter, stem=f"{len(questions)}题",
                source_mode="original" if index < originals else "variant_data",
                classification="original" if index < originals else "variant",
            ))
    return questions


def test_largest_remainder_preserves_total_and_stable_ties():
    assert largest_remainder(7, [2, 3, 5]) == [1, 2, 4]
    assert largest_remainder(2, [1, 1, 1]) == [1, 1, 0]
    assert largest_remainder(5, [1, 1, 1]) == [2, 2, 1]
    with pytest.raises(ValueError):
        largest_remainder(3, [0, 0])


@pytest.mark.parametrize("complete,version", [(False, "v1"), (True, None)])
def test_all_chapter_plan_requires_complete_catalog_and_fixed_version(complete, version):
    with pytest.raises(ValueError, match="完整教材目录"):
        validate_plan(_plan(catalog_complete=complete, original_version=version))


def test_plan_cannot_drop_a_chapter_or_invent_chapter_identity():
    plan = _plan()
    plan.allocations = plan.allocations[:1]
    with pytest.raises(ValueError, match="每章最低题量"):
        validate_plan(plan)
    plan = _plan()
    plan.allocations[0].target_chapter = ChapterReference(id="chapter-1", title="伪造标题")
    with pytest.raises(ValueError, match="固定版本目录"):
        validate_plan(plan)


def test_explicit_source_permissions_and_each_chapter_original_cap_apply_to_actuals():
    plan = _plan()
    assert validate_actual(plan, _questions(plan, originals=1)) == []
    errors = validate_actual(plan, _questions(plan, originals=2))
    assert any("第1章原题比例超过 30%" in error for error in errors)
    assert any("第2章原题比例超过 30%" in error for error in errors)
    questions = _questions(plan)
    questions[0].source_mode = "variant_context"
    assert any("实际取材不符合明确授权" in error for error in validate_actual(plan, questions))


def test_original_ratio_uses_actual_delivered_denominator():
    plan = _plan()
    questions = _questions(plan, originals=1)
    questions = [q for q in questions if q.target_chapter != _chapter(1)][:]
    questions.extend(_questions(plan, originals=1)[:2])
    assert any("第1章原题比例超过" in error for error in validate_actual(plan, questions))


def test_global_and_chapter_source_limits_are_independent():
    plan = _plan()
    plan.requirements.maximum_original_count = 1
    errors = validate_actual(plan, _questions(plan, originals=1))
    assert any("全局原题数量超过 1" in error for error in errors)
    assert not any("第1章原题比例" in error for error in errors)


def test_whole_batch_required_types_do_not_require_every_type_in_every_chapter():
    plan = _plan(counts=(1, 3))
    plan.requirements.minimum_per_chapter = 1
    plan.requirements.detailed_analysis = True
    plan.requirements.constraints = [RequirementConstraint(id="layout", text="公式用 LaTeX 排版")]
    kinds = ["single", "blank", "compute", "proof"]
    plan.requirements.quotas = [RequirementQuota(type=kind, minimum=1) for kind in kinds]
    plan.allocations = [
        QuestionAllocation(target_chapter=_chapter(1), type="single", difficulty="中", count=1),
        QuestionAllocation(target_chapter=_chapter(2), type="blank", difficulty="中", count=1),
        QuestionAllocation(target_chapter=_chapter(2), type="compute", difficulty="中", count=1),
        QuestionAllocation(target_chapter=_chapter(2), type="proof", difficulty="中", count=1),
    ]
    params, _ = params_from_plan({"question_plan": plan.model_dump(mode="json")}, "bank", "doc")
    assert params.question_plan == plan and params.detailed_analysis
    assert params.constraints == ["公式用 LaTeX 排版"]
    plan.allocations.pop()
    with pytest.raises(ValueError, match="最低配额"):
        validate_plan(plan)


def test_eight_new_choices_preserve_six_required_pairs_and_two_free_difficulties():
    chapters = [_chapter(n) for n in (2, 3, 4)]
    choices = [QuestionType.single, QuestionType.multiple]
    req = QuestionRequirements(
        chapters=chapters, total_count=8, allowed_types=choices, allowed_sources=["new"],
        quotas=[RequirementQuota(type=kind, difficulty=level, minimum=1)
                for level in Difficulty for kind in choices],
    )
    allocations = [
        QuestionAllocation(target_chapter=chapter, type=kind, difficulty=level, count=count)
        for chapter, level, counts in zip(chapters, Difficulty, [(2, 1), (1, 2), (1, 1)])
        for kind, count in zip(choices, counts)
    ]
    plan = finalize_plan({"question_requirements": req.model_dump(mode="json")},
                         QuestionPlan(requirements=req, reason="两道自选难度分给低档单选和中档多选。",
                                      allocations=allocations),
                         {"catalog": [chapter.model_dump() for chapter in chapters],
                          "catalog_complete": True, "original_version": "v1"})
    assert plan.total_count == 8 and plan.requirements == req
    plan.allocations[-1].type = QuestionType.single
    with pytest.raises(ValueError, match="最低配额"):
        validate_plan(plan)


@pytest.mark.parametrize("structured", [True, False])
def test_append_adds_only_to_the_matching_quota(structured):
    row = {"type": "single", "difficulty": "高", "count": 2}
    scoped = {**row, "target_chapter": _chapter(1).model_dump()}
    state = {"question_requirements": {"quotas": [{**row, "count": 3}, scoped, row]}}
    delta = {**row, "count": 1}
    edit = {"requirement_updates": [
        {"action": "append", "requirements": {"quotas": [delta]}},
    ]} if structured else {"types_action": "append", "types": [delta]}
    result = merge_requirements(state, edit)
    assert result.quotas == [RequirementQuota(**{**row, "count": 6}), RequirementQuota(**scoped)]
    assert not requirement_conflicts(result, [_chapter(1)])


def test_repeated_chapter_does_not_double_the_minimum():
    chapter = _chapter(1)
    req = QuestionRequirements(chapters=[chapter, chapter], minimum_per_chapter=2, total_count=2)
    assert not requirement_conflicts(req, [chapter])
    result = merge_requirements({"question_requirements": req.model_dump()}, {
        "requirement_updates": [{"action": "append", "requirements": {
            "chapters": [chapter.model_dump()],
        }}],
    })
    assert result.chapters == [chapter]


def test_strict_sdk_nullable_patch_does_not_clear_unmentioned_hard_requirements():
    requirements = QuestionRequirements(
        scope="极限", total_count=10, allowed_sources=["variant_data"],
        maximum_original_percent=0, detailed_analysis=True,
        constraints=[RequirementConstraint(id="stable-1", text="不得重复出题")],
    )
    # A strict SDK call includes every nullable field, including nulls for untouched values.
    patch = QuestionRequirementsPatch(total_count=12).model_dump(mode="json")
    result = merge_requirements({"question_requirements": requirements.model_dump(mode="json")}, {
        "requirement_updates": [{"action": "set", "requirements": patch}],
    })
    assert result.total_count == 12
    assert result.allowed_sources == ["variant_data"]
    assert result.maximum_original_percent == 0 and result.detailed_analysis
    assert result.constraints == requirements.constraints and result.scope == "极限"


def test_free_text_replacement_append_and_removal_keep_stable_ids():
    state = {"question_requirements": QuestionRequirements(scope="导数", constraints=[
        RequirementConstraint(id="no-repeat", text="题目不重复"),
        RequirementConstraint(id="style", text="详细解析"),
    ]).model_dump(mode="json")}
    result = merge_requirements(state, {"requirement_updates": [
        {"action": "replace", "requirements": {"constraints": [
            {"id": "style", "text": "解析包含两种解法"},
        ]}},
        {"action": "append", "requirements": {"constraints": [{"text": "不得超纲"}]}},
        {"action": "remove", "constraint_ids": ["no-repeat"]},
    ]})
    assert len(result.constraints) == 2
    assert result.constraints[0] == RequirementConstraint(id="style", text="解析包含两种解法")
    assert result.constraints[1].id and result.constraints[1].text == "不得超纲"


def test_remove_source_cap_is_explicit_and_does_not_clear_other_cap():
    requirements = QuestionRequirements(scope="导数", maximum_original_percent=30,
                                        maximum_original_count=2)
    state = {"question_requirements": requirements.model_dump(mode="json")}
    assert merge_requirements(state, {}).maximum_original_count == 2
    result = merge_requirements(state, {"requirement_updates": [{
        "action": "remove", "requirements": {"maximum_original_percent": 0},
    }]})
    assert result.maximum_original_percent is None and result.maximum_original_count == 2


def test_legacy_explicit_slots_are_preserved_without_inventing_quotas():
    requirements = requirements_from_state({
        "types": [{"type": "proof", "count": 3, "difficulty": "高"}],
        "scope": "中值定理", "allowed_sources": ["new"], "maximum_original_count": 0,
        "constraints": ["不得重复"],
    })
    assert requirements.total_count is None and requirements.difficulties is None
    assert requirements.quotas == [RequirementQuota(type="proof", count=3, difficulty="高")]
    assert requirements.allowed_sources == ["new"] and requirements.maximum_original_count == 0
    assert requirements.constraints[0].id
    plan = finalize_plan({"question_requirements": requirements.model_dump(mode="json")})
    assert plan.total_count == 3


def test_new_partial_requirements_require_ai_plan_instead_of_hidden_defaults():
    with pytest.raises(ValueError, match="有限计划"):
        finalize_plan({"question_requirements": {"scope": "极限"}})


def test_ai_plan_cannot_weaken_canonical_user_requirements():
    plan = _plan()
    canonical = plan.requirements.model_copy(update={"total_count": 12})
    with pytest.raises(ValueError, match="总题量应为 12"):
        finalize_plan({"question_requirements": canonical.model_dump(mode="json")}, plan)


def test_ai_allocations_never_become_explicit_requirements_and_versions_survive_params():
    plan = _plan()
    state = {"question_requirements": plan.requirements.model_dump(mode="json"),
             "question_plan": plan.model_dump(mode="json")}
    unchanged = merge_requirements(state, {})
    assert unchanged.total_count is None and unchanged.quotas == []
    params, scope = params_from_plan(state, "bank-1", "doc-1")
    assert scope == "全部章节" and params.question_plan == plan
    assert params.original_version == "original-v1" and params.simplified_version == "simplified-v1"
    assert sum(row.count for row in params.types) == 10


def test_proportions_validate_exact_integer_largest_remainders():
    requirements = QuestionRequirements(
        scope="导数", total_count=7, difficulty_weights=[
            DifficultyWeight(difficulty="低", weight=2),
            DifficultyWeight(difficulty="中", weight=3),
            DifficultyWeight(difficulty="高", weight=5),
        ],
    )
    plan = QuestionPlan(requirements=requirements, reason="按用户比例安排。", allocations=[
        QuestionAllocation(type="compute", difficulty=level, count=count)
        for level, count in zip(Difficulty, [1, 2, 4])
    ])
    assert validate_plan(plan) is plan
    plan.allocations[0].count = 2
    plan.allocations[2].count = 3
    with pytest.raises(ValueError, match="最大余数"):
        validate_plan(plan)


def test_allocation_counts_reject_fractions_and_booleans():
    for count in (True, 1.5, "3"):
        with pytest.raises(ValidationError):
            QuestionAllocation(type="compute", difficulty="中", count=count)


def test_strict_sdk_patch_schema_requires_nullable_fields_without_default_resets():
    from agents.strict_schema import ensure_strict_json_schema

    schema = ensure_strict_json_schema(QuestionRequirementsPatch.model_json_schema())
    assert set(schema["required"]) == set(QuestionRequirementsPatch.model_fields)
    for name in QuestionRequirementsPatch.model_fields:
        assert {"type": "null"} in schema["properties"][name]["anyOf"]


def test_completed_task_starts_with_clean_quotas_and_keeps_source_preferences():
    plan = _plan()
    plan.requirements.total_count = 10
    plan.requirements.quotas = [RequirementQuota(type="compute", count=10)]
    state = {"question_requirements": plan.requirements.model_dump(mode="json"),
             "question_plan": plan.model_dump(mode="json"), "types": [],
             "question_progress": {"active": False, "published_question_ids": ["published-1"]}}
    fresh = prepare_planning_state(state)
    assert "question_progress" not in fresh and "question_plan" not in fresh
    requirements = requirements_from_state(fresh)
    assert requirements.total_count is None and requirements.quotas == []
    assert requirements.allowed_sources == plan.requirements.allowed_sources
    assert requirements.chapter_sources == plan.requirements.chapter_sources
    assert state["question_progress"]["published_question_ids"] == ["published-1"]


def test_source_confirmation_keeps_new_plan_when_no_execution_checkpoint_exists():
    plan = _plan()
    state = {"question_requirements": plan.requirements.model_dump(mode="json"),
             "question_plan": plan.model_dump(mode="json"), "types": [],
             "source_clarification_id": "confirmation-id"}
    assert prepare_planning_state(state)["question_plan"] == state["question_plan"]


def test_catalog_context_is_access_checked_pinned_and_lazy(monkeypatch):
    from app.services.rag import chapter_material, material_retrieval

    pins = []
    loads = []
    pinned = SimpleNamespace(bank_id="bank", document_id="doc", original_version="pinned-original",
                             simplified_version="pinned-simple")

    def pin(bank_id, document_id, *, user_id):
        pins.append((bank_id, document_id, user_id))
        return pinned

    def load(scope, cancel_check):
        assert scope is pinned
        cancel_check()
        loads.append(scope)
        return SimpleNamespace(chapters=[_chapter(1)], complete=False,
                               issues=["目录尚不完整"]), {}

    monkeypatch.setattr(material_retrieval, "pin_material", pin)
    monkeypatch.setattr(chapter_material, "load_snapshot", load)
    ctx = SimpleNamespace(session=SimpleNamespace(bank_id="bank", document_id="doc"),
                          user=SimpleNamespace(id="user"), message="导数知识点出题",
                          slot_state={}, cancel_check=lambda: False, check_access=None)
    ordinary = prepare_planning_context(ctx)
    assert ordinary["original_version"] == "pinned-original" and loads == []
    ctx.message = "全书每章至少5道题"
    chapters = prepare_planning_context(ctx)
    assert chapters["catalog"] == [_chapter(1).model_dump()]
    assert not chapters["catalog_complete"] and chapters["catalog_issues"]
    assert len(loads) == 1 and pins == [("bank", "doc", "user")] * 2


def test_legacy_single_type_total_supplement_preserves_explicit_type_and_difficulty():
    requirements = requirements_from_state({"scope": "导数", "difficulty": "中",
                                           "types": [{"type": "single"}]})
    updated = merge_requirements({"question_requirements": requirements.model_dump(mode="json")},
                                 {"count": 3})
    plan = finalize_plan({"question_requirements": updated.model_dump(mode="json")})
    assert plan.total_count == 3
    assert [(row.type, row.difficulty, row.count) for row in plan.allocations] == [("single", "中", 3)]
    assert plan.requirements.quotas[0].count is None


def test_legacy_missing_count_updates_keep_other_explicit_type_quotas():
    requirements = requirements_from_state({"scope": "导数", "difficulty": "中", "types": [
        {"type": "single", "count": 3}, {"type": "judge", "count": None},
    ]})
    updated = merge_requirements({"question_requirements": requirements.model_dump(mode="json")}, {
        "types": [{"type": "single", "count": None}, {"type": "judge", "count": 2}],
    })
    plan = finalize_plan({"question_requirements": updated.model_dump(mode="json")})
    assert {row.type: row.count for row in plan.allocations} == {"single": 3, "judge": 2}


def test_legacy_mixed_difficulty_keeps_explicit_levels_without_single_tier_default():
    requirements = QuestionRequirements(scope="导数", difficulties=["低", "高"],
                                        quotas=[RequirementQuota(type="compute", count=3)])
    plan = finalize_plan({"question_requirements": requirements.model_dump(mode="json")})
    assert [(row.difficulty, row.count) for row in plan.allocations] == [("低", 2), ("高", 1)]


def test_finalization_revalidates_catalog_dicts_without_serialization_warnings():
    import warnings

    plan = _plan()
    facts = {"catalog": [row.model_dump(mode="json") for row in plan.catalog],
             "catalog_complete": True, "original_version": "original-v1"}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = finalize_plan({"question_requirements": plan.requirements.model_dump(mode="json")},
                               plan, facts)
        result.model_dump(mode="json")
    assert all(isinstance(row, ChapterReference) for row in result.catalog)


def test_legacy_chapter_requirements_migrate_exactly_without_promoting_old_ai_groups():
    state = {"scope": "教材", "maximum_original_count": 3, "chapter_difficulty": "高",
             "chapter_requirements": {
                 "minimum_per_chapter": 5, "required_types": ["compute", "proof"],
                 "maximum_original_percent": 30, "maximum_original_count": 2,
                 "type_quotas": [{"type": "compute", "count": 3, "exact": False}],
             }, "legacy_chapter_plan": {"groups": [
                 {"chapter_id": "chapter-1", "type": "single", "count": 99},
             ]}}
    facts = {"catalog": [_chapter(1), _chapter(2)], "catalog_complete": True,
             "original_version": "original-v1"}
    assert requirements_from_state(state).maximum_original_percent is None
    migrated = migrate_legacy_requirements(state, facts)
    req = requirements_from_state(migrated)
    assert req.all_chapters and req.chapters == [_chapter(1), _chapter(2)]
    assert req.minimum_per_chapter == 5 and req.difficulties == [Difficulty.high]
    assert req.maximum_original_percent is None and req.maximum_original_count == 3
    assert [(row.target_chapter.id, row.maximum_original_percent, row.maximum_original_count)
            for row in req.chapter_sources] == [("chapter-1", 30, 2), ("chapter-2", 30, 2)]
    assert len(req.quotas) == 6 and all(row.count is None for row in req.quotas)
    assert {row.type for row in req.quotas} == {QuestionType.compute, QuestionType.proof}
    assert not {"chapter_requirements", "chapter_difficulty", "legacy_chapter_plan"} & migrated.keys()
    assert "chapter_requirements" in state
    assert migrate_legacy_requirements(migrated, facts) == migrated


def test_legacy_selectors_match_real_titles_and_preserve_exact_type_counts():
    state = {"chapter_requirements": {"chapters": ["第二章"],
                                       "type_quotas": [{"type": "proof", "count": 2}]}}
    facts = {"catalog": [_chapter(1), _chapter(2)], "catalog_complete": False,
             "original_version": "original-v1"}
    req = requirements_from_state(migrate_legacy_requirements(state, facts))
    assert req.chapters == [_chapter(2)] and not req.all_chapters
    assert req.quotas == [RequirementQuota(target_chapter=_chapter(2), type="proof", count=2)]


@pytest.mark.parametrize("catalog,complete", [([], True),
                                             ([_chapter(1), _chapter(1)], True)])
def test_legacy_missing_incomplete_or_ambiguous_catalog_preserves_original_state(catalog, complete):
    state = {"chapter_requirements": {"chapters": ["第1章"] if complete else None,
                                       "maximum_original_percent": 30}}
    before = repr(state)
    with pytest.raises(ValueError, match="目录|唯一"):
        migrate_legacy_requirements(state, {"catalog": catalog, "catalog_complete": complete,
                                            "original_version": "original-v1"})
    assert repr(state) == before


def test_incomplete_catalog_retains_whole_book_intent_with_pending_coverage():
    state = {"chapter_requirements": {"minimum_per_chapter": 5, "detailed_analysis": True}}
    facts = {"catalog": [_chapter(1).model_dump()], "catalog_complete": False,
             "catalog_issues": ["其余章节待定位"], "original_version": "original-v1"}
    migrated = migrate_legacy_requirements(state, facts)
    req = requirements_from_state(migrated)
    assert req.all_chapters and req.minimum_per_chapter == 5 and req.detailed_analysis
    proposal = _plan(counts=(5,), requirements=req)
    plan = finalize_plan(migrated, proposal, facts)
    assert plan.requirements == req and not plan.catalog_complete
    assert plan.unresolved_scope == ["其余章节待定位"]
    assert "已定位范围出题，尚未确认全书覆盖" in plan.reason
    assert validate_actual(plan, _questions(plan)) == []


def test_requirement_conflicts_distinguish_missing_choices_from_infeasible_hard_constraints():
    assert requirement_conflicts(QuestionRequirements(scope="导数")) == []
    req = QuestionRequirements(scope="教材", all_chapters=True, total_count=4,
                               minimum_per_chapter=5)
    assert any("少于" in error for error in requirement_conflicts(req, [_chapter(1)]))
    req = QuestionRequirements(scope="导数", total_count=3, quotas=[
        RequirementQuota(type="compute", count=2), RequirementQuota(type="proof", minimum=2),
    ])
    assert requirement_conflicts(req)
    req.total_count = 4
    assert requirement_conflicts(req) == []
    req.quotas.append(RequirementQuota(type="compute", difficulty="高", minimum=3))
    assert any("配额" in error for error in requirement_conflicts(req))


def test_catalog_chapter_quota_without_explicit_selection_remains_unrestricted():
    req = QuestionRequirements(scope="导数", total_count=3, quotas=[
        RequirementQuota(target_chapter=_chapter(1), type="proof", count=2),
    ], chapter_sources=[ChapterSourceRequirement(target_chapter=_chapter(1),
                                               maximum_original_percent=0)])
    plan = QuestionPlan(requirements=req, original_version="original-v1", catalog=[_chapter(1)],
                        reason="章节证明与普通知识点结合。", allocations=[
                            QuestionAllocation(target_chapter=_chapter(1), type="proof",
                                               difficulty="高", count=2),
                            QuestionAllocation(type="compute", difficulty="中", count=1),
                        ])
    assert requirement_conflicts(req, plan.catalog) == []
    assert validate_plan(plan) == plan
    req.quotas = [RequirementQuota(target_chapter=_chapter(index), minimum=5)
                  for index in (1, 2)]
    req.total_count = 6
    assert any("10" in error for error in requirement_conflicts(req, [_chapter(1), _chapter(2)]))
    req.total_count = 10
    assert requirement_conflicts(req, [_chapter(1), _chapter(2)]) == []


@pytest.mark.parametrize("req,needs_clarification,request_kwargs", [
    (QuestionRequirements(scope="教材", all_chapters=True, total_count=4,
                          minimum_per_chapter=5), True, {}),
    (QuestionRequirements(scope="导数", allowed_sources=["original"],
                          maximum_original_percent=30), True, {}),
    (QuestionRequirements(scope="导数"), False, {}),
    (QuestionRequirements(scope="导数", allowed_sources=["original", "new"]), False, {
        "question_plan": {"requirements": {"allowed_sources": ["new"]},
                          "allocations": [{"type": "compute", "difficulty": "中", "count": 1}],
                          "reason": "建议采用全新题"},
    }),
    (QuestionRequirements(scope="导数", constraints=[
        RequirementConstraint(id="integer", text="答案必须为整数"),
        RequirementConstraint(id="irrational", text="答案必须为无理数"),
    ]), True, {"clarification": "整数答案与无理数答案互相冲突，请选择保留哪项。",
               "clarification_reason": "conflicting_requirements",
               "clarification_requirement_refs": ["integer", "irrational"]}),
    (QuestionRequirements(scope="导数"), False, {
        "clarification_reason": "conflicting_requirements",
        "clarification_requirement_refs": ["total_count", "difficulties"],
    }),
    (QuestionRequirements(scope="导数"), False, {"clarification_reason": "material_missing"}),
    (QuestionRequirements(scope="导数"), False, {"clarification_reason": "scope_unresolved"}),
    (QuestionRequirements(scope="导数", quotas=[RequirementQuota(type="single", count=100)]),
     False, {"types_action": "append", "types": [{"type": "single", "count": 1}]}),
    (QuestionRequirements(scope="导数", maximum_original_count=0, constraints=[
        RequirementConstraint(id="original-required", text="至少需要一道原题"),
    ]), True, {"clarification": "原题最多零道与至少一道原题冲突，请选择保留哪项。",
               "clarification_reason": "conflicting_requirements",
               "clarification_requirement_refs": ["maximum_original_count", "original-required"]}),
    (QuestionRequirements(scope="导数", total_count=4, difficulties=["低"],
                          difficulty_weights=[DifficultyWeight(difficulty="高", weight=1)]),
     True, {}),
])
def test_real_sdk_terminal_tool_clarifies_hard_conflicts_but_retries_missing_ai_plan(
    monkeypatch, req, needs_clarification, request_kwargs,
):
    import asyncio
    import json
    from agents.tool_context import ToolContext
    from app.models import ChatSession, User
    from app.schemas.question import QuestionRequest
    from app.services import question_planning
    from app.services.rag import sdk_tools
    from app.services.rag.skills import ChatContext

    facts = {"catalog": [_chapter(1).model_dump()], "catalog_complete": True,
             "catalog_loaded": True, "original_version": "original-v1"}
    monkeypatch.setattr(question_planning, "prepare_planning_context", lambda *a, **kw: facts)
    ctx = ChatContext(db=None, user=User(id="user"),
                      session=ChatSession(bank_id="bank", document_id="doc"),
                      doc_name="教材", message="按明确要求出题", history=[],
                      slot_state={"question_requirements": req.model_dump(mode="json")},
                      existing_stems=[], api_key=None, hyde_text=None, images=None,
                      progress_cb=lambda *a: None, cancel_check=lambda: False)

    def run(_mode, _instruction, _items, _key, tools, **kwargs):
        terminal = next(tool for tool in tools if tool.name == "request_questions")
        request = QuestionRequest(**{"clarification": "请指定题量和难度。", **request_kwargs})
        arguments = json.dumps({"requirements": request.model_dump(mode="json")})
        result = asyncio.run(terminal.on_invoke_tool(
            ToolContext(context=None, tool_name=terminal.name, tool_call_id="planning-call",
                        tool_arguments=arguments), arguments,
        ))
        payload = result if isinstance(result, dict) else json.loads(result)
        assert kwargs["accept_terminal"](payload) is needs_clarification
        return payload

    monkeypatch.setattr(sdk_tools.sdk_runtime, "run_agent", run)
    result = sdk_tools.plan_turn(ctx, "generate")
    if needs_clarification:
        assert "冲突" in result["clarification"] and "question_plan" not in result
        assert result["_canonical_requirements"] == req.model_dump(mode="json")
    else:
        assert "validation_errors" in result and "clarification" not in result
        if "question_plan" in request_kwargs:
            assert "来源" in result["validation_errors"][0]
        if request_kwargs.get("types_action") == "append":
            assert "追加后不能超过 100 道" in result["validation_errors"][0]
            assert "question_plan" not in result


def _mixed_chapter_source_plan() -> QuestionPlan:
    plan = _plan(counts=(1, 1))
    plan.requirements.minimum_per_chapter = 1
    plan.requirements.total_count = 2
    plan.requirements.allowed_sources = None
    plan.requirements.maximum_original_percent = 50
    plan.requirements.maximum_original_count = 1
    plan.requirements.chapter_sources = [
        ChapterSourceRequirement(target_chapter=_chapter(1), allowed_sources=["original"]),
        ChapterSourceRequirement(target_chapter=_chapter(2), allowed_sources=["new"]),
    ]
    return plan


def test_global_original_caps_use_whole_batch_instead_of_original_only_chapter_denominator():
    plan = _mixed_chapter_source_plan()
    assert requirement_conflicts(plan.requirements, plan.catalog) == []
    assert validate_plan(plan) == plan
    questions = _questions(plan)
    questions[0].source_mode = "original"
    questions[0].classification = "original"
    questions[1].source_mode = "new"
    questions[1].classification = "innovative"
    assert validate_actual(plan, questions) == []


@pytest.mark.parametrize("changes", [
    {"maximum_original_percent": 49}, {"maximum_original_count": 0},
])
def test_chapter_source_minimum_originals_cannot_exceed_global_cap(changes):
    plan = _mixed_chapter_source_plan()
    plan.requirements = plan.requirements.model_copy(update=changes)
    assert any("全局原题上限" in error
               for error in requirement_conflicts(plan.requirements, plan.catalog))
    with pytest.raises(ValueError, match="全局原题上限"):
        validate_plan(plan)


def test_chapter_original_cap_still_uses_its_own_denominator():
    plan = _mixed_chapter_source_plan()
    plan.requirements.chapter_sources[0].maximum_original_percent = 50
    assert requirement_conflicts(plan.requirements, plan.catalog)
    with pytest.raises(ValueError, match="只允许原题与原题上限冲突"):
        validate_plan(plan)


def test_execution_sources_union_explicit_chapter_permissions_without_inventing_global_requirement():
    plan = _mixed_chapter_source_plan()
    params, _ = params_from_plan({"question_plan": plan.model_dump(mode="json")}, "bank", "doc")
    assert params.allowed_sources == ["original", "new"]
    assert "source_mode" in params.model_fields_set
    assert params.question_plan.requirements.allowed_sources is None
    assert plan.requirements.allowed_sources is None
    plan.requirements.chapter_sources[0].allowed_sources = ["new"]
    params, _ = params_from_plan({"question_plan": plan.model_dump(mode="json")}, "bank", "doc")
    assert params.allowed_sources == ["new"] and params.source_mode == "new"


@pytest.mark.parametrize("unscoped", [False, True])
def test_execution_union_requires_explicit_permission_for_every_planned_scope(unscoped):
    plan = _mixed_chapter_source_plan()
    if unscoped:
        plan.requirements.all_chapters = False
        plan.requirements.scope = "导数"
        plan.allocations[1].target_chapter = None
    else:
        plan.requirements.chapter_sources[1].allowed_sources = None
    params, _ = params_from_plan({"question_plan": plan.model_dump(mode="json")}, "bank", "doc")
    assert params.allowed_sources is None and "source_mode" not in params.model_fields_set


def test_canonical_source_removal_cannot_be_resurrected_by_compatibility_slots():
    from app.services.rag.slots import merge_slots

    req = QuestionRequirements(scope="导数", allowed_sources=["original"])
    state = {"question_requirements": req.model_dump(mode="json"),
             "allowed_sources": ["original"], "source_mode": "original"}
    result = merge_slots(state, {"requirement_updates": [{
        "action": "remove", "requirements": {"allowed_sources": []},
    }]})
    assert requirements_from_state(result).allowed_sources is None
    assert "source_mode" not in result and "allowed_sources" not in result
    assert "source_mode" not in merge_slots(result, {})
    legacy = merge_slots({"scope": "导数", "source_mode": "original"}, {})
    assert requirements_from_state(legacy).allowed_sources == ["original"]
    assert legacy["source_mode"] == "original"


@pytest.mark.parametrize("canonical", [False, True])
@pytest.mark.parametrize("structured", [False, True])
def test_blank_scope_edits_preserve_confirmed_scope(canonical, structured):
    from app.services.rag.slots import merge_slots

    state = {"scope": "导数的定义", "source_mode": "variant_data"}
    if canonical:
        state["question_requirements"] = QuestionRequirements(
            scope="导数的定义", allowed_sources=["variant_data"],
        ).model_dump(mode="json")
    update = {"requirement_updates": [{"action": "set", "requirements": {"scope": "  "}}]}
    result = merge_slots(state, update if structured else {"scope": "  "})
    assert result["scope"] == "导数的定义"
    assert requirements_from_state(result).scope == "导数的定义"
    cleared = merge_slots(result, {"requirement_updates": [{
        "action": "remove", "requirements": {"scope": "导数的定义"},
    }]})
    assert requirements_from_state(cleared).scope == ""


def test_new_task_reloads_existing_plan_material_outside_event_loop(monkeypatch):
    import asyncio
    import json
    import threading

    from agents.tool_context import ToolContext
    from app.models import ChatSession, User
    from app.services import question_planning
    from app.services.rag import sdk_tools
    from app.services.rag.skills import ChatContext

    previous = _plan()
    ctx = ChatContext(
        db=None, user=User(id="user"), session=ChatSession(bank_id="bank", document_id="doc"),
        doc_name="教材", message="重新出题", history=[], existing_stems=[], api_key=None,
        hyde_text=None, images=None, progress_cb=lambda *a: None, cancel_check=lambda: False,
        slot_state={"question_plan": previous.model_dump(mode="json"),
                    "question_progress": {"active": True}},
    )
    loop_thread = threading.get_ident()

    def query(context, **kwargs):
        continuing = "question_plan" in context.slot_state
        if not continuing:
            assert threading.get_ident() != loop_thread
        return {"catalog": [], "catalog_complete": True,
                "original_version": "old" if continuing else "fresh"}

    def run(mode, instructions, items, key, tools, **kwargs):
        terminal = next(tool for tool in tools if tool.name == "request_questions")
        arguments = json.dumps({"requirements": {"task_action": "new"}})
        result = asyncio.run(terminal.on_invoke_tool(
            ToolContext(context=None, tool_name=terminal.name, tool_call_id="new-plan",
                        tool_arguments=arguments), arguments,
        ))
        return result if isinstance(result, dict) else json.loads(result)

    monkeypatch.setattr(question_planning, "prepare_planning_context", query)
    monkeypatch.setattr(sdk_tools.sdk_runtime, "run_agent", run)
    result = sdk_tools.plan_turn(ctx, "generate")
    assert result["planning_material"]["original_version"] == "fresh"


def test_attachment_chapter_plan_rechecks_material_without_textbook(monkeypatch):
    from app.services.question_planning import bind_requested_chapters
    from app.services.rag import chapter_material, material_retrieval
    from app.services.rag.attachment_generation import generation_attachment_context
    from app.services.rag.chat_attachment_context import AttachmentContext

    def forbidden(*args, **kwargs):
        pytest.fail("附件规划不应访问教材")

    monkeypatch.setattr(material_retrieval, "pin_material", forbidden)
    monkeypatch.setattr(chapter_material, "load_snapshot", forbidden)
    text = "# 第一章 函数\n一次函数的斜率为二。\n# 第二章 导数\n常数函数的导数为零。\n# 第三章 空章"
    ctx = SimpleNamespace(
        session=SimpleNamespace(bank_id=None, document_id=None), message="按第二章出题",
        cancel_check=lambda: False, check_access=lambda: None, slot_state={},
        attachment_context=AttachmentContext(text=text, fresh_text=text),
    )
    facts = prepare_planning_context(ctx, force_catalog=True)
    assert [row["title"] for row in facts["catalog"]] == ["第一章 函数", "第二章 导数"]
    req = bind_requested_chapters(QuestionRequirements(total_count=1), facts)
    assert [chapter.title for chapter in req.chapters] == ["第二章 导数"]
    plan = QuestionPlan(
        requirements=req, reason="按指定章节出题", allocations=[QuestionAllocation(
            target_chapter=req.chapters[0], type=QuestionType.blank, difficulty=Difficulty.mid,
            count=1,
        )],
    )
    state = {"question_requirements": req.model_dump(mode="json")}
    frozen = finalize_plan(state, plan, facts)
    params, _ = params_from_plan({"question_plan": frozen.model_dump()}, None, None)
    assert (params.kb_id, params.doc_id) == ("", "")
    scoped = params.model_copy(update={"target_chapter": req.chapters[0]})
    selected = generation_attachment_context(scoped, text)
    assert "常数函数" in selected and "斜率" not in selected
    ctx.attachment_context = AttachmentContext(text=text, carried_reads=())
    assert prepare_planning_context(ctx)["catalog"] == facts["catalog"]
    ctx.attachment_context = text.replace("常数函数", "常量函数")
    with pytest.raises(ValueError):
        finalize_plan(state, frozen, prepare_planning_context(ctx))


def test_attachment_continuation_requires_owned_null_binding_and_unchanged_material():
    from unittest.mock import Mock

    from app.schemas.question import GenerateParams
    from app.services.question_turn import (
        QuestionProgress, load_published_questions, record_published_questions,
    )

    params = GenerateParams(kb_id="", doc_id="", types=[], allowed_sources=["new"])
    question = Question(id="saved", type=QuestionType.blank, stem="常数函数的导数为____。",
                        source_mode="new", classification="innovative", answer="0", analysis="常数不变")
    slots = {}
    record_published_questions(slots, [question])
    progress = QuestionProgress.model_validate(slots["question_progress"])
    row = SimpleNamespace(
        created_by="owner", bank_id=None, document_id=None, batch_id="batch", type="blank",
        score=question.score, difficulty=question.difficulty, stem=question.stem, options_json="[]",
        answer=question.answer, analysis=question.analysis, knowledge_point="", source_mode="new",
        classification="innovative", provenance_json=None, target_chapter_json=None,
    )
    batch = SimpleNamespace(user_id="owner", bank_id=None, document_id=None)

    def restore(same=True):
        db = Mock()
        db.get.side_effect = [row, batch]
        return load_published_questions(
            db, "owner", params, progress, same_attachment_material=same,
            attachment_context="常数函数的导数为零。",
        )

    assert restore() == [question]
    assert not restore(False)
    batch.user_id = "other"
    assert not restore()
    batch.user_id = "owner"
    row.document_id = "doc"
    assert not restore()
