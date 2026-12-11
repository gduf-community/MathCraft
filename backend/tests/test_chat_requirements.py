"""对话出题需求回归：有限计划、显式约束与安全准备边界。"""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.schemas.question import (
    Difficulty, Question, QuestionAllocation, QuestionPlan, QuestionRequest,
    QuestionRequirements, QuestionType, TypeCount,
)
from app.services.rag import chat_flow, question_gen, slots
from app.services.rag.chat_attachment_context import (
    SCOPE_ATTACHMENT_REFERENCES, AttachmentContext, _Read,
)


@pytest.fixture
def complete_state():
    return {"types": [{"type": "single", "count": 3}], "scope": "导数",
            "source_mode": "new", "difficulty": "中"}


@pytest.fixture
def mocked_services(monkeypatch):
    extract = Mock(return_value={})
    generate = Mock(return_value=[Question(
        type=QuestionType.compute, score=5, difficulty=Difficulty.mid,
        stem="求函数 $f(x)=x^2$ 的导数", answer="2x", analysis="幂函数求导",
    )])
    monkeypatch.setattr(chat_flow, "extract_slots", extract)
    monkeypatch.setattr(question_gen, "generate_questions", generate)
    return extract, generate


@pytest.fixture
def proposed_plan():
    """提供规划 Agent 的显式输出；每个用例自行确定题量与难度。"""
    def make(*allocations: tuple[str, int, str]) -> dict:
        return QuestionPlan(
            requirements=QuestionRequirements(),
            allocations=[QuestionAllocation(type=kind, count=count, difficulty=level)
                         for kind, count, level in allocations],
            reason="按导数教学目标安排练习，保留用户明确配额。",
        ).model_dump(mode="json")

    return make


def _chat(state):
    return chat_flow.handle_chat("bank-test", "doc-test", "导数教材", "继续", [], state)


def _assert_followup(result, generate):
    assert result["done"] is False
    assert not result.get("generation_ready", False)
    assert "generation_params" not in result
    assert result["questions"] == []
    assert result["reply"]
    generate.assert_not_called()


def test_unified_task_preserves_range_and_source_constraints_across_turns():
    """章节文字与普通范围共用任务，后轮补数量不放宽来源硬约束。"""
    state = slots.merge_slots({}, {
        "scope": "第三章 导数", "types": [{"type": "proof"}], "difficulty": "高",
        "allowed_sources": ["original", "variant_data", "new"],
        "maximum_original_percent": 30, "detailed_analysis": True,
        "constraints": ["原题最多30%，其余改编或新题"],
    })
    assert slots.missing_keys(state) == []
    state = slots.merge_slots(state, {"types": [{"type": "proof", "count": 6}]})
    params, scope = slots.build_params(state, "bank", "doc")
    assert scope == "第三章 导数"
    assert params.allowed_sources == ["original", "variant_data", "new"]
    assert params.maximum_original_percent == 30
    assert params.detailed_analysis
    assert params.constraints == ["原题最多30%，其余改编或新题"]
    assert params.types == [TypeCount(type=QuestionType.proof, count=6, difficulty=Difficulty.high)]
    assert state["question_requirements"]["quotas"][0]["count"] == 6


@pytest.mark.parametrize("maximum", [0, 2])
def test_mixed_sources_replace_previous_exclusive_original_task(complete_state, maximum):
    state = {**complete_state, "source_mode": "original", "allowed_sources": ["original"]}
    state = slots.merge_slots(state, {
        "allowed_sources": ["original", "new"], "maximum_original_count": maximum,
    })
    state = slots.merge_slots(state, {})
    assert "source_mode" not in state
    params, _ = slots.build_params(state, "bank", "doc")
    assert params.allowed_sources == ["original", "new"]
    assert params.maximum_original_count == maximum


@pytest.mark.parametrize("missing", ["source", "count"])
def test_scoped_task_retains_uploaded_parent_when_supplementing_requirements(complete_state, missing):
    parent = "例1 已知函数 f(x)=x^2，求 f 在 x=3 处的导数。"
    read = _Read(attachment_id="parent-upload")
    requirements = {**complete_state, "source_mode": "variant_data"}
    if missing == "source":
        requirements.pop("source_mode")
        supplement = {"source_mode": "variant_data"}
        message = "改数据"
    else:
        requirements["types"] = [{"type": "single"}]
        supplement = {"count": 3}
        message = "三道"
    first = chat_flow.handle_chat(
        "bank", "doc", "教材", "按上传母题出导数题", [], {}, extracted_slots=requirements,
        attachment_context=AttachmentContext(text=parent, fresh_text=parent, fresh_reads=(read,)),
    )
    assert not first["done"] and first["questions"] == []
    assert first["slot_state"][SCOPE_ATTACHMENT_REFERENCES] == [{"attachment_id": "parent-upload"}]
    last = chat_flow.handle_chat(
        "bank", "doc", "教材", message, [], first["slot_state"], extracted_slots=supplement,
        attachment_context=AttachmentContext(text=parent, carried_reads=(read,)),
    )
    assert last["generation_ready"]
    assert last["generation_params"].source_mode == "variant_data"
    assert last["generation_params"].scope == "导数"
    assert last["generation_attachment_context"] == parent
    assert last["slot_state"][SCOPE_ATTACHMENT_REFERENCES] == [{"attachment_id": "parent-upload"}]


@pytest.mark.parametrize("supplement,expected", [
    ({}, (30, 2)),
    ({"maximum_original_percent": None, "maximum_original_count": None}, (30, 2)),
    ({"clear_original_limits": ["maximum_original_percent"]}, (None, 2)),
    ({"clear_original_limits": ["maximum_original_count"]}, (30, None)),
    ({"clear_original_limits": ["maximum_original_percent", "maximum_original_count"]}, (None, None)),
    ({"clear_original_limits": ["maximum_original_count"], "maximum_original_count": 0}, (30, 0)),
])
def test_only_explicit_limit_removal_changes_confirmed_original_caps(
    complete_state, supplement, expected,
):
    """缺项补充保留上限，显式解除可分别生效，同轮新的明确数值优先。"""
    state = {**complete_state, "allowed_sources": ["original", "new"],
             "maximum_original_percent": 30, "maximum_original_count": 2}
    original = deepcopy(state)
    extracted = QuestionRequest.model_validate(supplement).model_dump(exclude_none=True)
    result = chat_flow.handle_chat(
        "bank", "doc", "教材", "调整原题要求", [], state, extracted_slots=extracted,
    )
    params = result["generation_params"]
    assert (params.maximum_original_percent, params.maximum_original_count) == expected
    assert state == original
    resumed = chat_flow.handle_chat(
        "bank", "doc", "教材", "继续", [], result["slot_state"], extracted_slots={},
    )["generation_params"]
    assert (resumed.maximum_original_percent, resumed.maximum_original_count) == expected
    if expected == (None, None):
        assert "原题" not in result["generation_directive"]


@pytest.mark.parametrize("message,excluded", [
    ("改数据，也参考本轮上传的补充材料", False),
    ("不要参考附件，改数据", True),
    ("不再用上传的文件出题，改数据", True),
])
def test_scoped_parent_reads_merge_new_material_and_respect_explicit_exclusion(
    complete_state, message, excluded,
):
    old = _Read(attachment_id="parent-upload")
    fresh = _Read(attachment_id="fresh-upload")
    state = {**complete_state, SCOPE_ATTACHMENT_REFERENCES: [{"attachment_id": "parent-upload"}]}
    result = chat_flow.handle_chat(
        "bank", "doc", "教材", message, [], state,
        extracted_slots={"source_mode": "variant_data"},
        attachment_context=AttachmentContext(
            text="母题片段\n补充材料", fresh_text="补充材料",
            carried_reads=(old,), fresh_reads=(fresh,),
        ),
    )
    if excluded:
        assert result["generation_attachment_context"] == ""
        assert SCOPE_ATTACHMENT_REFERENCES not in result["slot_state"]
    else:
        assert result["generation_attachment_context"] == "母题片段\n补充材料"
        assert result["slot_state"][SCOPE_ATTACHMENT_REFERENCES] == [
            {"attachment_id": "parent-upload"}, {"attachment_id": "fresh-upload"},
        ]


def test_excluding_upload_still_allows_selected_document_scope(complete_state):
    state = {key: value for key, value in complete_state.items() if key != "scope"}
    read = _Read(attachment_id="parent-upload")
    result = chat_flow.handle_chat(
        "bank", "doc", "教材", "不要参考附件，按当前文档改数据", [], state,
        extracted_slots={"source_mode": "variant_data"},
        attachment_context=AttachmentContext(text="旧母题", carried_reads=(read,)),
    )
    assert result["generation_ready"]
    assert result["generation_params"].scope == "当前所选知识库文档覆盖的知识点"
    assert result["generation_attachment_context"] == ""
    assert SCOPE_ATTACHMENT_REFERENCES not in result["slot_state"]


def test_complete_requirements_prepare_task_without_generating(complete_state, mocked_services):
    """需求入口不能在策略决定动作之前执行首批生成。"""
    extract, generate = mocked_services
    extract.return_value = complete_state
    result = _chat({})
    assert result["generation_ready"] and not result["done"]
    assert result["questions"] == []
    assert result["generation_params"].scope == "导数"
    generate.assert_not_called()


@pytest.mark.parametrize("question_type", list(QuestionType))
def test_each_type_waits_for_ai_plan_then_uses_its_count(
    question_type, complete_state, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    extract.return_value = {**complete_state,
                            "types": [{"type": question_type.value, "count": None}]}
    result = _chat({})
    _assert_followup(result, generate)
    assert slots.missing_keys(result["slot_state"]) == []
    assert "question_plan" not in result["slot_state"]
    extract.return_value = {"question_plan": proposed_plan((question_type.value, 7, "中"))}
    ready = _chat(result["slot_state"])
    assert ready["generation_ready"] and not ready["done"]
    assert ready["generation_params"].types == [
        TypeCount(type=question_type, count=7, difficulty=Difficulty.mid),
    ]
    requirements = ready["slot_state"]["question_requirements"]
    assert requirements["total_count"] is None
    assert requirements["quotas"][0]["count"] is None
    generate.assert_not_called()


def test_counts_complete_across_turns_preserving_confirmed_values(complete_state, mocked_services):
    extract, generate = mocked_services
    extract.side_effect = [
        {**complete_state, "types": [{"type": "single", "count": 3},
                                     {"type": "judge", "count": None}]},
        {}, {},
        {"types": [{"type": "single", "count": None}, {"type": "judge", "count": 2}]},
    ]
    state = {}
    for _ in range(3):
        result = _chat(state)
        _assert_followup(result, generate)
        assert slots.missing_keys(result["slot_state"]) == []
        quotas = result["slot_state"]["question_requirements"]["quotas"]
        assert {row["type"]: row["count"] for row in quotas} == {"single": 3, "judge": None}
        state = result["slot_state"]
    result = _chat(state)
    assert result["generation_ready"] and not result["done"]
    generate.assert_not_called()
    assert {item.type.value: item.count for item in result["generation_params"].types} == {
        "single": 3, "judge": 2,
    }


def test_ai_plan_cannot_replace_confirmed_quota_or_difficulty(
    complete_state, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    for allocation in [("single", 4, "中"), ("single", 3, "高"), ("judge", 3, "中")]:
        extract.return_value = {"question_plan": proposed_plan(allocation)}
        _assert_followup(_chat(complete_state), generate)
    assert complete_state["types"] == [{"type": "single", "count": 3}]
    assert complete_state["difficulty"] == "中"


def test_partial_type_quota_needs_plan_even_when_another_quota_is_complete(
    complete_state, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    extract.return_value = {**complete_state, "types": [
        {"type": "single", "count": 3}, {"type": "judge", "count": None},
    ]}
    first = _chat({})
    _assert_followup(first, generate)
    extract.return_value = {"question_plan": proposed_plan(("single", 3, "中"), ("judge", 4, "中"))}
    result = _chat(first["slot_state"])
    assert result["generation_ready"]
    assert [(row.type.value, row.count) for row in result["generation_params"].types] == [
        ("single", 3), ("judge", 4),
    ]
    assert {row["type"]: row["count"]
            for row in result["slot_state"]["question_requirements"]["quotas"]} == {
        "single": 3, "judge": None,
    }
    generate.assert_not_called()


@pytest.mark.parametrize("count,level", [(2, "低"), (8, "高")])
def test_unspecified_type_count_and_difficulty_come_only_from_the_ai_plan(
    count, level, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    extract.return_value = {"scope": "导数", "source_mode": "new"}
    first = _chat({})
    _assert_followup(first, generate)
    assert slots.missing_keys(first["slot_state"]) == []
    plan = proposed_plan(("compute", count, level))
    extract.return_value = {"question_plan": plan}
    result = _chat(first["slot_state"])
    assert result["generation_ready"]
    assert result["generation_params"].types == [
        TypeCount(type=QuestionType.compute, count=count, difficulty=Difficulty(level)),
    ]
    assert str(count) in result["reply"] and plan["reason"] in result["reply"]
    requirements = result["slot_state"]["question_requirements"]
    assert requirements["total_count"] is None
    assert requirements["allowed_types"] is None
    assert requirements["difficulties"] is None
    assert requirements["quotas"] == []
    generate.assert_not_called()


def test_explicit_total_above_one_allocation_limit_uses_multiple_plan_groups(
    mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    extract.return_value = {
        "scope": "导数", "source_mode": "new", "count": 101,
        "question_plan": proposed_plan(("compute", 50, "中"), ("proof", 51, "高")),
    }
    result = _chat({})
    assert result["generation_ready"]
    assert sum(row.count for row in result["generation_params"].types) == 101
    assert result["slot_state"]["question_requirements"]["total_count"] == 101
    generate.assert_not_called()


INVALID_COUNTS = [0, -1, True, False, 1.5, float("nan"), float("inf"), -float("inf"), 101]
INVALID_TOTAL_COUNTS = [*INVALID_COUNTS[:-1], 10001]


@pytest.mark.parametrize("count", INVALID_COUNTS)
@pytest.mark.parametrize("with_plan", [False, True])
def test_invalid_extracted_count_never_generates(
    count, with_plan, complete_state, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    extract.return_value = {**complete_state, "types": [{"type": "single", "count": count}]}
    if with_plan:
        extract.return_value["question_plan"] = proposed_plan(("single", 7, "中"))
    _assert_followup(_chat({}), generate)


@pytest.mark.parametrize("count", INVALID_TOTAL_COUNTS)
@pytest.mark.parametrize("with_plan", [False, True])
def test_invalid_total_count_never_generates(
    count, with_plan, complete_state, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    extract.return_value = {**complete_state, "types": [{"type": "single", "count": None}],
                            "count": count}
    if with_plan:
        extract.return_value["question_plan"] = proposed_plan(("single", 7, "中"))
    _assert_followup(_chat({}), generate)


@pytest.mark.parametrize("count", INVALID_COUNTS)
def test_build_params_rejects_invalid_persisted_count(count, complete_state):
    complete_state["types"][0]["count"] = count
    with pytest.raises(ValueError):
        slots.build_params(complete_state, "bank-test", "doc-test")


@pytest.mark.parametrize("field", ["types", "scope", "difficulty"])
def test_build_params_rejects_missing_requirement(field, complete_state):
    complete_state.pop(field)
    with pytest.raises(ValueError):
        slots.build_params(complete_state, "bank-test", "doc-test")


@pytest.mark.parametrize("field,value", [("scope", "  "), ("difficulty", "无效"),
                                        ("types", [{"type": "unknown", "count": 1}])])
def test_persisted_invalid_requirements_do_not_generate(field, value, complete_state,
                                                       mocked_services):
    _, generate = mocked_services
    complete_state[field] = value
    _assert_followup(_chat(complete_state), generate)


def test_build_params_rejects_one_missing_count(complete_state):
    complete_state["types"].append({"type": "judge", "count": None})
    with pytest.raises(ValueError):
        slots.build_params(complete_state, "bank-test", "doc-test")


@pytest.mark.parametrize("count", [1, 20, 50, 100, 1.0, 50.0, 100.0])
def test_valid_boundaries_prepare_task(count, complete_state, mocked_services):
    extract, generate = mocked_services
    extract.return_value = {**complete_state, "types": [{"type": "single", "count": count}]}
    result = _chat({})
    assert result["generation_ready"] and not result["done"]
    assert result["generation_params"].types == [
        TypeCount(type=QuestionType.single, count=count, difficulty=Difficulty.mid),
    ]
    generate.assert_not_called()


def test_null_extraction_preserves_count_without_mutating_input(
    complete_state, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    complete_state.pop("difficulty")
    before = deepcopy(complete_state)
    extract.return_value = {"types": [{"type": "single", "count": None}]}
    result = _chat(complete_state)
    _assert_followup(result, generate)
    assert result["slot_state"]["types"][0]["count"] == 3
    assert result["slot_state"]["question_requirements"]["quotas"][0]["count"] == 3
    extract.return_value = {"question_plan": proposed_plan(("single", 3, "高"))}
    ready = _chat(result["slot_state"])
    assert ready["generation_ready"]
    assert ready["generation_params"].types == [
        TypeCount(type=QuestionType.single, count=3, difficulty=Difficulty.high),
    ]
    assert ready["slot_state"]["question_requirements"]["difficulties"] is None
    assert complete_state == before


def test_total_count_is_preserved_for_ai_allocation(complete_state, proposed_plan):
    state = slots.merge_slots({}, {"count": 4})
    before = deepcopy(state)
    assert slots.missing_keys(state) == ["scope"]
    merged = slots.merge_slots(state, {**complete_state,
                                     "types": [{"type": "single", "count": None}]})
    assert merged["question_requirements"]["total_count"] == 4
    assert merged["question_requirements"]["quotas"][0]["count"] is None
    assert slots.missing_keys(merged) == []
    assert state == before
    multiple = slots.merge_slots({}, {**complete_state, "count": 4,
                                      "types": [{"type": "single", "count": None},
                                                {"type": "judge", "count": None}]})
    assert slots.missing_keys(multiple) == []
    assert multiple["question_requirements"]["total_count"] == 4
    result = chat_flow.handle_chat(
        "bank", "doc", "教材", "继续", [], multiple,
        extracted_slots={"question_plan": proposed_plan(("single", 1, "中"), ("judge", 3, "中"))},
    )
    assert result["generation_ready"]
    assert {row.type.value: row.count for row in result["generation_params"].types} == {
        "single": 1, "judge": 3,
    }
    assert all(row["count"] is None
               for row in result["slot_state"]["question_requirements"]["quotas"])


def test_source_mode_prompt_preserves_completed_slots(complete_state, mocked_services):
    extract, generate = mocked_services
    complete_state.pop("source_mode")
    extract.return_value = complete_state
    first = _chat({})
    assert first["generation_ready"] and not first["done"]
    assert first["generation_params"].allowed_sources == [
        "variant_data", "variant_context", "new",
    ]
    assert first["slot_state"]["question_requirements"]["allowed_sources"] is None
    extract.return_value = {"source_mode": "variant_data"}
    result = chat_flow.handle_chat(
        "bank-test", "doc-test", "导数教材", "改数据", [], first["slot_state"],
    )
    assert result["generation_ready"] and not result["done"]
    assert result["generation_params"].source_mode == "variant_data"
    assert result["generation_params"].allowed_sources == ["variant_data"]
    generate.assert_not_called()


def test_followup_remains_callable_without_state():
    assert "多少" in slots.build_followup(["count"])


def test_multi_level_difficulty_phrase_uses_explicit_mixed_plan(
    complete_state, mocked_services, proposed_plan,
):
    """用户一次给出多个难度档（含同义词）时按混合难度出题，不再追问难度。"""
    extract, generate = mocked_services
    extract.return_value = {**complete_state,
                            "difficulty": "简单，中等，高难", "mixed_difficulty": True,
                            "question_plan": proposed_plan(
                                ("single", 1, "低"), ("single", 1, "中"), ("single", 1, "高"),
                            )}
    result = _chat({})
    assert result["generation_ready"] and not result["done"]
    generate.assert_not_called()
    assert result["slot_state"]["difficulty_note"] == "简单，中等，高难"
    assert result["slot_state"]["difficulty"] == "中"
    assert result["slot_state"]["mixed_difficulty"] is True
    assert [(row.difficulty, row.count) for row in result["generation_params"].types] == [
        (Difficulty.low, 1), (Difficulty.mid, 1), (Difficulty.high, 1),
    ]


@pytest.mark.parametrize("phrase,expected", [
    ("简单", "低"), ("容易", "低"), ("基础", "低"), ("中等", "中"), ("常规", "中"),
    ("偏难", "高"), ("高难", "高"), ("困难", "高"), ("地狱", "高"), ("难度偏低", "低"),
])
def test_single_difficulty_synonyms_normalize(phrase, expected):
    assert slots._norm_difficulty(phrase) == expected


def test_mixed_phrase_plan_preserves_allowed_levels_without_adding_mid(
    complete_state, mocked_services, proposed_plan,
):
    extract, generate = mocked_services
    extract.return_value = {**complete_state,
                            "difficulty": "简单和高难", "mixed_difficulty": True,
                            "question_plan": proposed_plan(("single", 1, "低"), ("single", 2, "高"))}
    result = _chat({})
    assert result["generation_ready"] and not result["done"]
    assert result["slot_state"]["difficulty_note"] == "简单和高难"
    assert result["slot_state"]["mixed_difficulty"]
    assert [(row.difficulty, row.count) for row in result["generation_params"].types] == [
        (Difficulty.low, 1), (Difficulty.high, 2),
    ]
    generate.assert_not_called()


def test_per_type_difficulty_satisfies_requirement_without_followup(complete_state, mocked_services):
    """按题型分别说明难度时不追问难度；缺知识点仍追问 scope。"""
    extract, generate = mocked_services
    extract.return_value = {
        "types": [
            {"type": "single", "count": 5, "difficulty": "低"},
            {"type": "blank", "count": 2, "difficulty": "高"},
            {"type": "compute", "count": 4, "difficulty": "中"},
        ],
        "mixed_difficulty": True,
    }
    result = _chat({})
    _assert_followup(result, generate)
    assert slots.missing_keys(result["slot_state"]) == ["scope"]


def test_build_params_carries_per_type_difficulty(complete_state):
    complete_state.pop("difficulty")
    complete_state["types"] = [
        {"type": "single", "count": 5, "difficulty": "低"},
        {"type": "blank", "count": 2, "difficulty": "高"},
    ]
    params, _ = slots.build_params(complete_state, "bank-test", "doc-test")
    assert params.types[0].difficulty == Difficulty.low
    assert params.types[1].difficulty == Difficulty.high
    assert params.difficulty == Difficulty.low


def test_preparation_materializes_global_difficulty_for_each_type(complete_state):
    """执行参数各配额携带明确难度，保留用户全局难度约束。"""
    complete_state["types"] = [{"type": "single", "count": 3, "difficulty": None}]
    result = chat_flow.handle_chat(
        "bank-test", "doc-test", "教材", "继续", [], complete_state, extracted_slots={},
    )
    params = result["generation_params"]
    assert params.difficulty == Difficulty.mid
    assert params.types[0].difficulty == Difficulty.mid
    assert result["slot_state"]["question_requirements"]["difficulties"] == ["中"]


def test_merge_slots_updates_type_difficulty_across_turns():
    state = slots.merge_slots({}, {"types": [{"type": "single", "count": 5}]})
    state = slots.merge_slots(state, {"types": [{"type": "single", "count": None,
                                                 "difficulty": "简单"}]})
    assert state["types"] == [{"type": "single", "count": 5, "difficulty": "低"}]
    assert "difficulty" not in slots.missing_keys(state)


def test_chat_preserves_separate_quotas_for_the_same_question_type(complete_state):
    state = slots.merge_slots(complete_state, {"types": [
        {"type": "single", "count": 2, "difficulty": "低"},
        {"type": "single", "count": 1, "difficulty": "高"},
    ]})
    params, _ = slots.build_params(state, "bank-test", "doc-test")
    assert [(item.difficulty, item.count) for item in params.types] == [
        (Difficulty.low, 2), (Difficulty.high, 1),
    ]


def test_legacy_difficulty_quotas_preserve_total_after_merging_tiers(complete_state):
    state = slots.merge_slots(complete_state, {"types": [
        {"type": "single", "count": 2, "difficulty": "高"},
        {"type": "single", "count": 3, "difficulty": "地狱"},
    ]})
    params, _ = slots.build_params(state, "bank-test", "doc-test")
    assert sum(item.count for item in params.types) == 5
    assert all(item.difficulty == Difficulty.high for item in params.types)


def test_legacy_mixed_note_collapses_to_high_without_adding_mid(complete_state):
    state = {**complete_state, "difficulty": "地狱", "mixed_difficulty": True,
             "difficulty_note": "高、地狱"}
    normalized = slots.normalize_difficulty_slots(state)
    assert normalized["difficulty"] == "高"
    assert "mixed_difficulty" not in normalized
    params, _ = slots.build_params(state, "bank-test", "doc-test")
    assert params.difficulty == Difficulty.high
    assert all(item.difficulty in (None, Difficulty.high) for item in params.types)


def test_natural_followup_uses_high_when_model_echoes_legacy_difficulty(monkeypatch):
    monkeypatch.setattr(slots, "chat_text", Mock(return_value="地狱难度计算题需要几道？"))
    reply = slots.build_natural_followup(
        "请按地狱难度出计算题",
        {"types": [{"type": "compute", "count": None, "difficulty": "高"}]},
        ["count"],
        api_key="fake-key",
    )
    assert reply == "高难度计算题需要几道？"


@pytest.mark.parametrize("handler", [chat_flow.handle_chat, chat_flow.handle_creative])
def test_injected_slots_and_explicit_knowledge_only_consent(handler, monkeypatch):
    monkeypatch.setattr(chat_flow, "extract_slots", Mock(side_effect=AssertionError("duplicate extraction")))
    monkeypatch.setattr(chat_flow, "build_natural_followup", lambda *args, **kwargs: None)
    assert not handler("bank", "doc", "教材", "继续", [], {}, extracted_slots={})["done"]
    supplied = {"types": [{"type": "compute", "count": 2, "difficulty": "中"},
                          {"type": "essay", "count": 1, "difficulty": "高"}],
                "source_mode": "new", "scope": "第一章"}
    first = handler("bank", "doc", "教材", "命题", [], {}, extracted_slots=supplied)
    assert first["generation_ready"] and not first["generation_params"].allow_knowledge_only
    state = {**first["slot_state"], "parent_confirmation_pending": True}
    last = handler("bank", "doc", "教材", "同意只按知识点创新", [], state, extracted_slots={})
    assert last["generation_ready"] and not last["done"]
    params = last["generation_params"]
    assert params.allow_knowledge_only and params.scope == "第一章"
    assert [(g.type.value, g.count, g.difficulty.value) for g in params.types] == [
        ("compute", 2, "中"), ("essay", 1, "高"),
    ]
    assert "parent_confirmation_pending" not in last["slot_state"]


def test_preparation_retains_new_material_and_changed_scope_for_strategy():
    state = {"types": [{"type": "compute", "count": 1}], "difficulty": "低",
             "scope": "第一章", "source_mode": "new", "parent_confirmation_pending": True}
    attached = chat_flow.handle_chat(
        "bank", "doc", "教材", "已补充母题", [], state, extracted_slots={},
        attachment_context="例1 已知半径为 3，求圆的面积。",
    )
    assert attached["generation_ready"]
    assert "半径为 3" in attached["generation_attachment_context"]
    assert not attached["generation_params"].allow_knowledge_only
    rescoped = chat_flow.handle_chat(
        "bank", "doc", "教材", "改成第二章", [], state, extracted_slots={"scope": "第二章"},
    )
    assert rescoped["generation_params"].scope == "第二章"


@pytest.mark.parametrize(("previous", "extracted", "button", "expected"), [
    (None, None, None, "new"), ("variant_context", None, None, "variant_context"),
    ("new", "original", None, "original"), ("original", "variant_data", None, "variant_data"),
    ("variant_data", None, "variant_context", "variant_context"),
])
def test_legacy_creative_source_precedence(previous, extracted, button, expected, monkeypatch):
    generate = Mock(return_value=[])
    monkeypatch.setattr(question_gen, "generate_questions", generate)
    state = {"types": [{"type": "compute", "count": 1}], "difficulty": "低", "scope": "导数"}
    if previous:
        state["source_mode"] = previous
    result = chat_flow.handle_creative("bank", "doc", "教材", "继续", [], state, source_mode=button,
                                     extracted_slots={"source_mode": extracted})
    assert result["generation_params"].source_mode == expected
    generate.assert_not_called()


@pytest.mark.parametrize("mode", ["variant_data", "variant_context", "new"])
def test_knowledge_only_consent_replaces_original_source_constraint(mode):
    state = {"types": [{"type": "compute", "count": 1}], "difficulty": "低", "scope": "导数",
             "source_mode": mode, "allowed_sources": [mode], "parent_confirmation_pending": True}
    result = chat_flow.handle_chat(
        "b", "d", "教材", "同意只按知识点创新", [], state,
        source_mode=mode, extracted_slots={},
    )
    effective = result["generation_params"]
    assert effective.source_mode == "new" and effective.allow_knowledge_only
    assert effective.allowed_sources == ["new"]


@pytest.mark.parametrize("handler", [chat_flow.handle_chat, chat_flow.handle_creative])
@pytest.mark.parametrize("with_plan", [False, True])
def test_cancellation_prevents_preparing_or_generating_a_planned_task(
    handler, with_plan, complete_state, mocked_services, proposed_plan,
):
    _, generate = mocked_services
    original = deepcopy(complete_state)
    on_generate = Mock()
    extracted = {"question_plan": proposed_plan(("single", 3, "中"))} if with_plan else {}
    with pytest.raises(chat_flow.ChatCanceled):
        handler(
            "bank", "doc", "教材", "继续", [], complete_state, extracted_slots=extracted,
            cancel_check=lambda: True, on_generate=on_generate,
        )
    assert complete_state == original
    on_generate.assert_not_called()
    generate.assert_not_called()


def test_cancellation_propagates_while_scope_is_still_missing(mocked_services):
    _, generate = mocked_services
    with pytest.raises(chat_flow.ChatCanceled):
        chat_flow.handle_chat(
            "bank", "doc", "教材", "出题", [], {}, extracted_slots={"source_mode": "new"},
            cancel_check=lambda: True,
        )
    generate.assert_not_called()
