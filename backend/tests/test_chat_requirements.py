"""快速出题需求回归：严格数量、逐轮补齐及参数构造的完整性检查。"""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.schemas.question import Difficulty, Question, QuestionType, TypeCount
from app.services.rag import chat_flow, question_gen, slots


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
    monkeypatch.setattr(chat_flow, "generate_questions", generate)
    return extract, generate


def _chat(state):
    return chat_flow.handle_chat("bank-test", "doc-test", "导数教材", "继续", [], state)


def _assert_followup(result, generate):
    assert result["done"] is False
    assert result["questions"] == []
    assert result["reply"]
    generate.assert_not_called()


@pytest.mark.parametrize("question_type", list(QuestionType))
def test_each_type_requires_explicit_count(question_type, complete_state, mocked_services):
    extract, generate = mocked_services
    extract.return_value = {**complete_state,
                            "types": [{"type": question_type.value, "count": None}]}
    result = _chat({})
    _assert_followup(result, generate)
    assert "count" in slots.missing_keys(result["slot_state"])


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
        assert "判断" in result["reply"]
        assert "选择" not in result["reply"]
        state = result["slot_state"]
    result = _chat(state)
    assert result["done"] is True
    generate.assert_called_once()
    assert {item.type.value: item.count for item in generate.call_args.args[0].types} == {
        "single": 3, "judge": 2,
    }


INVALID_COUNTS = [0, -1, True, False, 1.5, float("nan"), float("inf"), -float("inf"), 101]


@pytest.mark.parametrize("count", INVALID_COUNTS)
def test_invalid_extracted_count_never_generates(count, complete_state, mocked_services):
    extract, generate = mocked_services
    extract.return_value = {**complete_state, "types": [{"type": "single", "count": count}]}
    _assert_followup(_chat({}), generate)


@pytest.mark.parametrize("count", INVALID_COUNTS)
def test_invalid_total_count_never_generates(count, complete_state, mocked_services):
    extract, generate = mocked_services
    extract.return_value = {**complete_state, "types": [{"type": "single", "count": None}],
                            "count": count}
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
def test_valid_boundaries_reach_generator(count, complete_state, mocked_services):
    extract, generate = mocked_services
    extract.return_value = {**complete_state, "types": [{"type": "single", "count": count}]}
    assert _chat({})["done"] is True
    assert generate.call_args.args[0].types == [TypeCount(type=QuestionType.single, count=count)]


def test_null_extraction_preserves_count_without_mutating_input(complete_state, mocked_services):
    extract, generate = mocked_services
    complete_state.pop("difficulty")
    before = deepcopy(complete_state)
    extract.return_value = {"types": [{"type": "single", "count": None}]}
    result = _chat(complete_state)
    _assert_followup(result, generate)
    assert result["slot_state"]["types"][0]["count"] == 3
    assert complete_state == before


def test_total_count_applies_only_to_single_type(complete_state):
    state = slots.merge_slots({}, {"count": 4})
    assert slots.missing_keys(state) == ["types", "difficulty", "scope"]
    merged = slots.merge_slots(state, {**complete_state,
                                     "types": [{"type": "single", "count": None}]})
    assert merged["types"][0]["count"] == 4
    assert slots.missing_keys(merged) == []
    assert state == {"total_count": 4}
    multiple = slots.merge_slots({}, {**complete_state, "count": 4,
                                      "types": [{"type": "single", "count": None},
                                                {"type": "judge", "count": None}]})
    assert slots.missing_keys(multiple) == ["count"]


def test_source_mode_prompt_preserves_completed_slots(complete_state, mocked_services):
    extract, generate = mocked_services
    complete_state.pop("source_mode")
    extract.return_value = complete_state
    first = _chat({})
    _assert_followup(first, generate)
    assert "全新命题" in first["reply"]
    extract.return_value = {}
    assert chat_flow.handle_chat(
        "bank-test", "doc-test", "导数教材", "改数据", [], first["slot_state"], source_mode="variant_data",
    )["done"]
    assert generate.call_args.args[0].source_mode == "variant_data"


def test_followup_remains_callable_without_state():
    assert "多少" in slots.build_followup(["count"])


def test_multi_level_difficulty_phrase_becomes_mixed_without_followup(complete_state, mocked_services):
    """用户一次给出多个难度档（含同义词）时按混合难度出题，不再追问难度。"""
    extract, generate = mocked_services
    extract.return_value = {**complete_state,
                            "difficulty": "简单，中等，高难", "mixed_difficulty": True}
    result = _chat({})
    assert result["done"] is True
    generate.assert_called_once()
    assert generate.call_args.kwargs.get("mixed_difficulty") is True
    assert generate.call_args.kwargs.get("difficulty_note") == "简单，中等，高难"
    assert result["slot_state"]["difficulty"] == "中"
    assert result["slot_state"]["mixed_difficulty"] is True


@pytest.mark.parametrize("phrase,expected", [
    ("简单", "低"), ("容易", "低"), ("基础", "低"), ("中等", "中"), ("常规", "中"),
    ("偏难", "高"), ("高难", "高"), ("困难", "高"), ("地狱", "高"), ("难度偏低", "低"),
])
def test_single_difficulty_synonyms_normalize(phrase, expected):
    assert slots._norm_difficulty(phrase) == expected


def test_mixed_phrase_falls_back_to_first_level_without_mid(complete_state, mocked_services):
    extract, generate = mocked_services
    extract.return_value = {**complete_state,
                            "difficulty": "简单和高难", "mixed_difficulty": True}
    assert _chat({})["done"] is True
    assert generate.call_args.kwargs.get("difficulty_note") == "简单和高难"
    assert generate.call_args.kwargs.get("mixed_difficulty") is True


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


def test_build_params_global_difficulty_overrides_missing_type_level(complete_state):
    """整体难度存在、题型未单独说明时，题型难度留空由整体档兜底。"""
    complete_state["types"] = [{"type": "single", "count": 3, "difficulty": None}]
    params, _ = slots.build_params(complete_state, "bank-test", "doc-test")
    assert params.difficulty == Difficulty.mid
    assert params.types[0].difficulty is None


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
def test_injected_slots_and_missing_parent_choice(handler, monkeypatch):
    monkeypatch.setattr(chat_flow, "extract_slots", Mock(side_effect=AssertionError("duplicate extraction")))
    monkeypatch.setattr(chat_flow, "build_natural_followup", lambda *args, **kwargs: None)
    assert not handler("bank", "doc", "教材", "继续", [], {}, extracted_slots={})["done"]
    supplied = {"types": [{"type": "compute", "count": 2, "difficulty": "中"},
                          {"type": "essay", "count": 1, "difficulty": "高"}],
                "source_mode": "new", "scope": "第一章"}
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *args, **kwargs: [])
    nominate = Mock(side_effect=AssertionError("missing parent must pause before nomination"))
    monkeypatch.setattr(question_gen.llm, "chat_stream", nominate)
    first = handler("bank", "doc", "教材", "命题", [], {}, extracted_slots=supplied)
    assert not first["done"] and "母题" in first["reply"]
    nominate.assert_not_called()
    state = first["slot_state"]
    again = handler("bank", "doc", "教材", "不同意只按知识点创新", [], state, extracted_slots={})
    assert not again["done"] and "母题" in again["reply"]
    generate = Mock(return_value=[])
    monkeypatch.setattr(chat_flow, "generate_questions", generate)
    last = handler("bank", "doc", "教材", "同意只按知识点创新", [], state, extracted_slots={})
    assert last["done"]
    params = generate.call_args.args[0]
    assert params.allow_knowledge_only and params.scope == "第一章"
    assert [(g.type.value, g.count, g.difficulty.value) for g in params.types] == [
        ("compute", 2, "中"), ("essay", 1, "高"),
    ]
    assert "parent_confirmation_pending" not in last["slot_state"]


def test_missing_parent_requires_attachment_with_question_or_changed_scope(monkeypatch):
    slots_ = {"types": [{"type": "compute", "count": 1}], "difficulty": "低",
              "scope": "第一章", "source_mode": "new"}
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *args, **kwargs: [{
        "document_id": "doc", "source": "original", "chunk_id": "ref", "page": 7,
        "text": "# 第二章\n例1 求导数。",
    }])
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", lambda *a, **kw: [])
    def turn(state, message, extracted, attachment=""):
        return chat_flow.handle_chat("bank", "doc", "教材", message, [], state,
                                     extracted_slots=extracted, attachment_context=attachment)

    blocked = turn({}, "按第一章出题", slots_, "附件仅有章节目录和知识点列表。")
    assert blocked["slot_state"]["parent_confirmation_pending"]
    state = blocked["slot_state"]
    attached = turn(state, "已补充母题", {}, "例1 已知半径为 3，求圆的面积。")
    question, = attached["questions"]
    assert question.classification == "innovative" and question.provenance is None
    rescoped = turn(state, "改成第二章", {"scope": "第二章"})
    question, = rescoped["questions"]
    assert question.provenance is not None and question.provenance.page == 7


@pytest.mark.parametrize(("previous", "extracted", "button", "expected"), [
    (None, None, None, "new"), ("variant_context", None, None, "variant_context"),
    ("new", "original", None, "original"), ("original", "variant_data", None, "variant_data"),
    ("variant_data", None, "variant_context", "variant_context"),
])
def test_legacy_creative_source_precedence(previous, extracted, button, expected, monkeypatch):
    generate = Mock(return_value=[])
    monkeypatch.setattr(chat_flow, "generate_questions", generate)
    state = {"types": [{"type": "compute", "count": 1}], "difficulty": "低", "scope": "导数"}
    if previous:
        state["source_mode"] = previous
    chat_flow.handle_creative("bank", "doc", "教材", "继续", [], state, source_mode=button,
                              extracted_slots={"source_mode": extracted})
    assert generate.call_args.args[0].source_mode == expected


@pytest.mark.parametrize("mode", ["variant_data", "variant_context", "new"])
@pytest.mark.parametrize("attachment", ["本章学习要求掌握导数。", "1. 学习目标"])
def test_explicit_source_requires_exercise_before_knowledge_only(mode, attachment, monkeypatch):
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *a, **kw: [])
    supplied = {"types": [{"type": "compute", "count": 1}], "difficulty": "低", "scope": "导数"}
    first = chat_flow.handle_chat("b", "d", "教材", "出题", [], {}, source_mode=mode,
                                  extracted_slots=supplied, attachment_context=attachment)
    assert first["slot_state"]["parent_confirmation_pending"] and not first["questions"]
    generate = Mock(return_value=[])
    monkeypatch.setattr(chat_flow, "generate_questions", generate)
    chat_flow.handle_chat("b", "d", "教材", "同意只按知识点创新", [], first["slot_state"],
                          source_mode=mode, extracted_slots={})
    effective = generate.call_args.args[0]
    assert effective.source_mode == "new" and effective.allow_knowledge_only
