"""Exercise the batch strategy through the real SDK with an offline model."""

from collections import Counter
from contextlib import asynccontextmanager

import pytest
from agents import function_tool

from app.schemas.question import GenerateParams, Question, TypeCount
from app.services.question_delivery import review_with_refill
from app.services.question_review import ReviewStats
from app.services.rag import llm, sdk_runtime
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag.question_gen import OriginalCandidates, ParentRequired
from sdk_model_support import question_strategy_state


def _content(questions):
    return [question.model_dump(exclude={"source_mode"}) for question in questions]


def test_agent_uses_actual_rejection_and_deficit_before_generating(sdk_model):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type="blank", count=1)],
    )
    rejected = Question(id="bad", type="blank", stem="缺少条件的题", answer="1", analysis="待审核")
    replacement = Question(id="good", type="blank", stem="计算 2+3", answer="5", analysis="两数相加")
    feedback = []

    def decide(call):
        state = question_strategy_state(call)
        feedback.append(state)
        return {"decision": {"action": "generate", "kind": "blank", "difficulty": "中",
                             "count": 1}} if state["missing"] else {
            "decision": {"action": "deliver"},
        }

    sdk_model.on_tool("question_strategy_step", decide)

    def review(pool, *_args):
        if pool[0].id == rejected.id:
            return [], ReviewStats(
                rejections={(rejected.type, rejected.difficulty): Counter({"题设不足": 1})},
                candidate_rejections={rejected.id: "题设不足"},
            )
        return pool, ReviewStats(solved=len(pool))

    delivered, stats, groups = review_with_refill(
        [rejected], params, 1, [], review, lambda *_args: [replacement],
    )

    assert _content(delivered) == _content([replacement])
    assert stats.delivery_status == "complete"
    assert groups[0].missing == 0
    assert feedback[0]["candidate_rejections"] == {rejected.id: "题设不足"}
    assert feedback[0]["missing"] == 1
    assert len(feedback) == 1


@pytest.mark.parametrize("first_count", [0, 1])
def test_early_delivery_cannot_bypass_missing_quota_and_turn_budget(sdk_model, first_count):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type="blank", count=2)],
    )
    candidate = Question(id="passed", type="blank", stem="计算 2+3", answer="5", analysis="相加")
    feedback = []

    def deliver(call):
        feedback.append(question_strategy_state(call))
        return {"decision": {"action": "deliver"}}

    sdk_model.on_tool("question_strategy_step", deliver)
    questions, stats, groups = review_with_refill(
        [candidate] * first_count, params, 2, [],
        lambda pool, *_: (pool, ReviewStats()), lambda *_: pytest.fail("未经策略动作不得生成"),
    )

    assert _content(questions) == _content([candidate]) * first_count
    assert stats.delivery_status == ("partial" if first_count else "budget_exhausted")
    assert stats.delivery_reason == "turn_budget_exhausted"
    assert groups[0].missing == 2 - first_count
    assert any(state["error"] for state in feedback)


def test_rejected_revision_requires_generated_replacement(sdk_model):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type="blank", count=1)],
    )
    candidate = Question(id="repair", type="blank", stem="计算 2+3", answer="4", analysis="错误答案")
    replacement = Question(id="replacement", type="blank", stem="计算 3+3", answer="6",
                           analysis="由两数相加得6")
    reviews = []
    observations = []
    generations = []

    def decide(call):
        state = question_strategy_state(call)
        observations.append(state)
        if len(observations) == 1:
            return {"decision": {"action": "revise", "candidate_id": candidate.id,
                                 "revision": {"stem": candidate.stem, "options": [],
                                              "answer": "5", "analysis": "由两数相加得5"}}}
        return {"decision": {"action": "generate", "kind": "blank", "difficulty": "中"}}

    sdk_model.on_tool("question_strategy_step", decide)

    def review(pool, *_):
        reviews.extend(pool)
        if pool[0].id == replacement.id:
            return pool, ReviewStats()
        return [], ReviewStats(
            candidate_rejections={candidate.id: "题面缺陷"},
            rejections={(candidate.type, candidate.difficulty): Counter({"题面缺陷": 1})},
        )

    def generate(pending, *_):
        generations.append(pending)
        return [replacement]

    questions, stats, _ = review_with_refill([candidate], params, 1, [], review, generate)
    assert [q.id for q in reviews] == [candidate.id, replacement.id]
    assert questions[0].answer == "6" and len(generations) == 1
    assert len(observations) == 2 and "generate" in observations[1]["error"]
    assert observations[1]["groups"] == observations[0]["groups"]
    assert observations[1]["candidate_rejections"] == observations[0]["candidate_rejections"]
    assert stats.delivery_status == "complete"
    assert candidate.answer == "4"


@pytest.mark.parametrize(("percent", "maximum_count", "originals"), [(30, None, 0), (None, 1, 1)])
def test_strategy_first_generation_selects_allowed_source_and_respects_final_limits(
    sdk_model, percent, maximum_count, originals,
):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", scope="第三章 导数",
        source_mode="original",
        types=[TypeCount(type="blank", count=3)], allowed_sources=["original", "new"],
        maximum_original_percent=percent, maximum_original_count=maximum_count,
        constraints=["详细解析"],
    )
    observations = []
    generated_sources = []

    def decide(call):
        state = question_strategy_state(call)
        observations.append(state)
        if len(observations) == 1:
            return {"decision": {"action": "generate", "kind": "blank", "difficulty": "中",
                                 "count": 3, "source_mode": "variant_data"}}
        if len(observations) == 2:
            return {"decision": {"action": "generate", "kind": "blank", "difficulty": "中",
                                 "count": 3, "source_mode": "original"}}
        if len(observations) == 3 or not state["missing"]:
            return {"decision": {"action": "deliver"}}
        return {"decision": {"action": "generate", "kind": "blank", "difficulty": "中",
                             "count": state["missing"], "source_mode": "new"}}

    sdk_model.on_tool("question_strategy_step", decide)

    def generate(pending, *_):
        generated_sources.append(pending.source_mode)
        assert pending.scope == "第三章 导数"
        assert pending.constraints == ["详细解析"]
        return [Question(
            id=f"{pending.source_mode}-{i}", type="blank", stem=f"{pending.source_mode} 计算{i}+3",
            answer="5", analysis="详细解析",
            classification="original" if pending.source_mode == "original" else "innovative",
        ) for i in range(pending.types[0].count)]

    questions, stats, groups = review_with_refill(
        [], params, 3, [], lambda pool, *_: (pool, ReviewStats()), generate,
    )
    assert observations[0]["task"]["scope"] == "第三章 导数"
    assert observations[0]["task"]["allowed_sources"] == ["original", "new"]
    assert observations[0]["task"]["maximum_original_percent"] == percent
    assert observations[0]["task"]["maximum_original_count"] == maximum_count
    assert observations[1]["error"]
    assert generated_sources == ["original", "new"]
    assert len(questions) == 3
    assert sum(q.classification == "original" for q in questions) == originals
    assert all(q.source_mode == ("original" if q.classification == "original" else "new")
               for q in questions)
    assert stats.delivery_status == "complete" and groups[0].missing == 0


def test_strategy_reads_injected_authorized_material_before_first_generation(sdk_model, monkeypatch):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", scope="第三章",
        types=[TypeCount(type="blank", count=1)],
    )
    reads, routes = [], []
    runtime = llm.LlmRuntime("fake-personal-key", "https://model.example.test", "fake", "personal")

    @asynccontextmanager
    async def open_model(active_runtime):
        routes.append(active_runtime)
        yield sdk_model

    monkeypatch.setattr(sdk_runtime, "open_model", open_model)

    @function_tool(failure_error_function=None)
    def read_authorized_material() -> str:
        """Read the fixture's already authorized and version-pinned material."""
        reads.append("第三章原文v1")
        return reads[-1]

    sdk_model.on_tool("read_authorized_material", lambda _: {})
    respond = sdk_model.get_response

    async def select_action(system_instructions, input, model_settings, tools, **kwargs):
        assert {tool.name for tool in tools} == {"question_strategy_step", "read_authorized_material"}
        assert model_settings.parallel_tool_calls is False
        selected = "question_strategy_step" if reads else "read_authorized_material"
        return await respond(system_instructions, input, model_settings,
                             [tool for tool in tools if tool.name == selected], **kwargs)

    monkeypatch.setattr(sdk_model, "get_response", select_action)

    def decide(call):
        # The first observation is material text, followed by strategy feedback.
        state = next((item for item in reversed(call.input)
                      if item.get("type") == "function_call_output"), None)
        return {"decision": {"action": "deliver"}} if state and "approved" in str(state) else {
            "decision": {"action": "generate", "kind": "blank", "difficulty": "中", "count": 1},
        }

    sdk_model.on_tool("question_strategy_step", decide)

    def generate(pending, *_):
        assert reads == ["第三章原文v1"] and pending.scope == "第三章"
        return [Question(id="read", type="blank", stem="计算2+3", answer="5", analysis="相加")]

    questions, stats, _ = review_with_refill(
        [], params, 1, [], lambda pool, *_: (pool, ReviewStats()), generate,
        api_key=llm.ResolvedApiKey(runtime), material_tools=[read_authorized_material],
    )
    assert len(questions) == 1 and stats.delivery_status == "complete"
    assert routes == [runtime]


def test_original_revision_requires_replacement_and_records_actual_source(sdk_model):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode="original",
        types=[TypeCount(type="blank", count=1)],
    )
    candidate = Question(id="original", type="blank", stem="计算2+3", answer="4", analysis="错解",
                         classification="original")
    replacement = Question(id="replacement-original", type="blank", stem="计算2+4", answer="6",
                           analysis="相加得到6", classification="original")
    reviews = []
    observations = []
    generations = []

    def decide(call):
        observations.append(question_strategy_state(call))
        if len(observations) == 1:
            return {"decision": {"action": "revise", "candidate_id": candidate.id,
                                 "revision": {"stem": candidate.stem,
                                              "answer": "5", "analysis": "相加"}}}
        return {"decision": {"action": "generate", "kind": "blank", "difficulty": "中",
                             "source_mode": "original"}}

    sdk_model.on_tool("question_strategy_step", decide)

    def review(pool, *_):
        reviews.extend(pool)
        if pool[0].id == replacement.id:
            return pool, ReviewStats()
        return [], ReviewStats(candidate_rejections={candidate.id: "题面缺陷"})

    def generate(pending, *_):
        generations.append(pending.source_mode)
        return [replacement]

    questions, stats, _ = review_with_refill([candidate], params, 1, [], review, generate)
    assert [q.id for q in reviews] == [candidate.id, replacement.id]
    assert generations == ["original"]
    assert questions[0].source_mode == "original" and questions[0].id == replacement.id
    assert "generate" in observations[1]["error"]
    assert observations[1]["groups"] == observations[0]["groups"]
    assert candidate.answer == "4"
    assert stats.delivery_status == "complete"


def test_parent_required_propagates_as_confirmation_instead_of_budget_failure(sdk_model):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode="new",
        types=[TypeCount(type="blank", count=1)],
    )

    confirmation = ParentRequired("第三章", original_unavailable=False)
    generations = []

    def generate(*_):
        generations.append(True)
        raise confirmation

    with pytest.raises(ParentRequired) as raised:
        review_with_refill([], params, 1, [], lambda pool, *_: (pool, ReviewStats()), generate)
    assert raised.value is confirmation
    assert generations == [True]


def test_cancellation_inside_strategy_tool_never_returns_partial_delivery(sdk_model):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type="blank", count=1)],
    )

    def generate(*_):
        raise GenerationCanceled()

    with pytest.raises(GenerationCanceled):
        review_with_refill([], params, 1, [], lambda pool, *_: (pool, ReviewStats()), generate)


@pytest.mark.parametrize("clarify", [True, False])
def test_original_without_source_scan_keeps_clarification_or_turn_budget(sdk_model, clarify):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode="original",
        types=[TypeCount(type="blank", count=1)],
    )
    sdk_model.on_tool("question_strategy_step", lambda _: {"decision": (
        {"action": "clarify", "question": "请明确原题范围"} if clarify else {"action": "deliver"}
    )})
    questions, stats, _ = review_with_refill(
        [], params, 1, [], lambda pool, *_: (pool, ReviewStats()),
        lambda *_: pytest.fail("策略未选择生成，不应检索或生成"),
    )
    assert questions == []
    assert stats.delivery_status == ("waiting_input" if clarify else "budget_exhausted")
    if clarify:
        assert stats.clarification == "请明确原题范围"
    else:
        assert stats.delivery_reason == "turn_budget_exhausted"


def test_empty_first_input_does_not_claim_generation_underproduced(sdk_model):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type="blank", count=1)],
    )
    initial = []

    def decide(call):
        initial.append(question_strategy_state(call))
        return {"decision": {"action": "clarify", "question": "请补充母题"}}

    sdk_model.on_tool("question_strategy_step", decide)
    _, stats, groups = review_with_refill(
        [], params, 1, [], lambda pool, *_: (pool, ReviewStats()), lambda *_: [],
    )
    assert initial[0]["groups"][0]["generation_events"] == {}
    assert groups[0].generation_events == {}
    assert stats.delivery_status == "waiting_input"


def test_explicit_clarification_after_provider_failure_preserves_waiting_input(sdk_model):
    params = GenerateParams(kb_id="fake-bank", doc_id="fake-doc",
                            types=[TypeCount(type="blank", count=1)])
    failed = []

    def generate(*_):
        failed.append(True)
        raise llm.LLMError("临时模型故障")

    sdk_model.on_tool("question_strategy_step", lambda _: {"decision": (
        {"action": "clarify", "question": "请补充母题"} if failed else
        {"action": "generate", "kind": "blank", "difficulty": "中", "count": 1}
    )})
    questions, stats, groups = review_with_refill(
        [], params, 1, [], lambda pool, *_: (pool, ReviewStats()), generate,
    )
    assert not questions and groups[0].missing == 1
    assert stats.delivery_status == "waiting_input" and stats.clarification == "请补充母题"
    assert failed == [True]


def test_partial_original_turn_budget_never_claims_source_shortage(sdk_model):
    params = GenerateParams(kb_id="fake-bank", doc_id="fake-doc", source_mode="original",
                            types=[TypeCount(type="blank", count=2)])
    inventory = OriginalCandidates(has_source=True)
    inventory.source_ids.update(["available-1", "available-2"])
    inventory.append(Question(id="available-1", type="blank", stem="计算2+3", answer="5",
                              analysis="相加", classification="original"))
    generated = []

    def generate(*_):
        generated.append(True)
        return inventory

    sdk_model.on_tool("question_strategy_step", lambda _: {"decision": (
        {"action": "deliver"} if generated else
        {"action": "generate", "kind": "blank", "difficulty": "中", "count": 1}
    )})
    questions, stats, groups = review_with_refill(
        [], params, 2, [], lambda pool, *_: (pool, ReviewStats()), generate,
    )
    assert [q.id for q in questions] == ["available-1"] and groups[0].missing == 1
    assert stats.delivery_status == "partial" and stats.delivery_reason == "turn_budget_exhausted"
