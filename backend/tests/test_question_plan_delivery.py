"""Chapter delivery invariants exercised with offline SDK tools and in-memory Redis."""

import json
from collections import Counter
from threading import Barrier, Event, Lock, get_ident

import pytest

from app.schemas.question import (
    ChapterReference, ChapterSourceRequirement, GenerateParams, OriginalPartialItem,
    Question, QuestionAllocation, QuestionPlan, QuestionProvenance, QuestionRequirements,
    QuestionType, RequirementQuota, TypeCount,
)
from app.services.question_dedup import QuestionDeduper
from app.services.question_delivery import review_with_refill
from app.services.question_planning import params_from_plan, validate_actual
from app.services.question_review import ReviewStats
from app.services.rag import sdk_runtime
from app.services.rag.original_source import SourceExercise, original_candidate_id
from app.services.rag.question_gen import (
    NeedConfirmError, OriginalCandidates, ParentRequired, QuestionWithParent,
)
from sdk_model_support import question_strategy_state

FIRST = ChapterReference(id="chapter-first", title="第一章")
SECOND = ChapterReference(id="chapter-second", title="第二章")


def _allocation(chapter=FIRST, *, count=1, kind="blank"):
    return QuestionAllocation(target_chapter=chapter, type=kind, difficulty="中", count=count)


def _params(allocations, **requirements):
    total = sum(item.count for item in allocations)
    req = QuestionRequirements(
        scope="指定章节", chapters=[FIRST, SECOND], total_count=total,
        allowed_sources=["original", "new"], **requirements,
    )
    plan = QuestionPlan(
        requirements=req, allocations=allocations, reason="离线分配", catalog=[FIRST, SECOND],
        original_version="fixture-v1", catalog_complete=True,
    )
    return GenerateParams(
        kb_id="fake-bank", doc_id="fake-document", scope=req.scope,
        source_mode="new", allowed_sources=req.allowed_sources,
        types=[TypeCount(type="blank", count=min(100, total))], question_plan=plan,
    )


def _question(identifier, chapter=FIRST, *, original=False, kind="blank"):
    return Question(
        id=identifier, type=kind, difficulty="中", stem=f"计算 {identifier} 对应的结果",
        answer="5", analysis="依题意计算得到5", target_chapter=chapter,
        source_mode="original" if original else "new",
        classification="original" if original else "innovative",
    )


def _accept(pool, *_):
    return pool, ReviewStats(solved=len(pool))


def _script(sdk_model, monkeypatch, steps):
    """Run the real SDK, choosing the prescribed business tool on each model turn."""
    states = []
    position = 0

    def reply(call):
        nonlocal position
        states.append(question_strategy_state(call))
        payload = steps[min(position, len(steps) - 1)][1]
        position += 1
        return payload

    for name, _ in steps:
        sdk_model.on_tool(name, reply)
    respond = sdk_model.get_response

    async def select_action(system_instructions, input, model_settings, tools, **kwargs):
        name = steps[min(position, len(steps) - 1)][0]
        return await respond(system_instructions, input, model_settings,
                             [tool for tool in tools if tool.name == name], **kwargs)

    monkeypatch.setattr(sdk_model, "get_response", select_action)
    return states


def _generate(chapter=FIRST, *, count=1, source="new", kind="blank"):
    return ("question_strategy_step", {"decision": {
        "action": "generate", "chapter_id": chapter.id, "kind": kind, "difficulty": "中",
        "count": count, "source_mode": source,
    }})


DELIVER = ("question_strategy_step", {"decision": {"action": "deliver"}})


def test_legacy_revise_preserves_rejection_and_budget_then_generates_replacement(monkeypatch):
    import asyncio

    from agents.tool_context import ToolContext

    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-document", source_mode="new", allowed_sources=["new"],
        types=[TypeCount(type="blank", count=1)],
    )
    rejected = _question("rejected", None)
    replacement = _question("replacement", None)
    reviewed = []
    generated = []

    def review(pool, *_):
        reviewed.extend(q.id for q in pool)
        if pool[0].id == rejected.id:
            return [], ReviewStats(candidate_rejections={rejected.id: "题设不足"})
        return _accept(pool)

    def generate(pending, *_):
        generated.append(pending)
        return [replacement]

    def strategy(_name, _instructions, messages, _key, tools, **_kwargs):
        initial = json.loads(messages[0]["content"])
        step = next(tool for tool in tools if tool.name == "question_strategy_step")

        async def invoke(decision):
            arguments = json.dumps({"decision": decision})
            return await step.on_invoke_tool(
                ToolContext(context=None, tool_name=step.name, tool_call_id="offline-step",
                            tool_arguments=arguments), arguments,
            )

        for candidate_id in (rejected.id, "unknown-candidate"):
            feedback = asyncio.run(invoke({
                "action": "revise", "candidate_id": candidate_id,
                "revision": {
                    "stem": "改写后的题干", "options": [], "answer": "6", "analysis": "修订解析",
                },
            }))
            assert not feedback["terminal"] and "generate" in feedback["error"]
            for field in ("groups", "missing", "approved", "candidate_rejections",
                          "rejected_candidates"):
                assert feedback[field] == initial[field]
            assert reviewed == [rejected.id] and generated == []

        feedback = asyncio.run(invoke({
            "action": "generate", "kind": "blank", "difficulty": "中", "source_mode": "new",
        }))
        assert feedback["terminal"] and feedback["status"] == "complete"

    monkeypatch.setattr(sdk_runtime, "run_agent", strategy)
    questions, stats, groups = review_with_refill(
        [rejected], params, 1, [], review, generate,
    )
    assert reviewed == [rejected.id, replacement.id] and len(generated) == 1
    assert [q.id for q in questions] == [replacement.id]
    assert stats.delivery_status == "complete" and groups[0].missing == 0
    assert rejected.answer == "5" and rejected.stem != "改写后的题干"


def test_fixed_new_chapters_review_groups_together_and_refill_only_rejection():
    params = _params([_allocation(FIRST), _allocation(FIRST, kind="single"), _allocation(SECOND)])
    params.allowed_sources = params.question_plan.requirements.allowed_sources = ["new"]
    batches = []
    attempts = []

    def generate(pending, *_):
        kind = pending.types[0].type
        attempts.append((pending.target_chapter.id, kind.value))
        return [_question(f"item-{len(attempts)}", pending.target_chapter, kind=kind)]

    def review(pool, pending, *_):
        assert all(q.target_chapter == pending.target_chapter for q in pool)
        batches.append([q.id for q in pool])
        if len(batches) == 1:
            return [pool[0]], ReviewStats(solved=1, candidate_rejections={pool[1].id: "选项不合格"})
        return _accept(pool)

    questions, stats, groups = review_with_refill([], params, 3, [], review, generate)
    assert stats.delivery_status == "complete" and len(questions) == 3
    assert batches == [["item-1", "item-2"], ["item-3"], ["item-4"]]
    assert attempts[-1] == (FIRST.id, "single") and all(not group.missing for group in groups)


@pytest.mark.parametrize("reject_first", [False, True])
def test_fixed_new_chapters_run_only_missing_slots(sdk_model, reject_first):
    from app.services.rag import chat_flow

    plan = _params([_allocation(FIRST), _allocation(SECOND, kind="single")]).question_plan
    plan.requirements.allowed_sources = None
    turn = chat_flow.handle_chat(
        "bank", "doc", "教材", "这两章各原创一道练习。", [],
        {"question_requirements": plan.requirements.model_dump(mode="json")},
        extracted_slots={"question_plan": plan.model_dump(mode="json"),
                         "requirement_updates": [
                             {"action": "set", "requirements": {"allowed_sources": ["new"]}},
                         ]},
    )
    params = turn["generation_params"]
    assert params.question_plan.requirements.allowed_sources == ["new"]
    chapters = []

    def generate(pending, *_):
        chapter = pending.target_chapter
        chapters.append(chapter)
        assert pending.source_mode == "new" and pending.allowed_sources == ["new"]
        group, = pending.types
        assert group.count == 1 and group.difficulty == "中"
        return [_question(f"candidate-{len(chapters)}", chapter, kind=group.type)]

    def review(pool, *_):
        if reject_first and pool[0].target_chapter == FIRST:
            return [], ReviewStats(candidate_rejections={pool[0].id: "题设不足"})
        return _accept(pool)

    questions, stats, groups = review_with_refill([], params, 2, [], review, generate)
    assert sdk_model.calls == []
    assert chapters.count(FIRST) == (3 if reject_first else 1)
    assert chapters.count(SECOND) == 1
    assert [g.missing for g in groups] == [int(reject_first), 0]
    assert len(questions) == (1 if reject_first else 2)
    assert stats.delivery_status == ("partial" if reject_first else "complete")


@pytest.mark.parametrize("limit", [{"maximum_original_count": 1}, {"maximum_original_percent": 50}])
def test_mixed_book_reserves_original_for_restricted_chapter(limit):
    params = _params(
        [_allocation(FIRST), _allocation(SECOND)], all_chapters=True,
        chapter_sources=[ChapterSourceRequirement(
            target_chapter=SECOND, allowed_sources=["original"],
        )], **limit,
    )
    calls = []

    def generate(pending, *_):
        chapter = pending.target_chapter
        calls.append((chapter, pending.source_mode))
        return [_question(chapter.id, chapter, original=pending.source_mode == "original")]

    questions, stats, _ = review_with_refill([], params, 2, [], _accept, generate)
    assert calls == [(FIRST, "new"), (SECOND, "original")]
    assert stats.delivery_status == "complete"
    assert not validate_actual(params.question_plan, questions)


def test_confirmed_mixed_book_switches_source_after_inventory_miss(monkeypatch):
    params = _params([_allocation(FIRST), _allocation(SECOND)],
                     maximum_original_count=1, all_chapters=True)
    params.question_plan.requirements.chapter_sources = [
        ChapterSourceRequirement(target_chapter=SECOND, maximum_original_percent=30),
    ]
    attempts = []

    def generate(pending, *_):
        chapter, mode = pending.target_chapter, pending.source_mode
        attempts.append((chapter, mode))
        if mode == "original":
            assert chapter == FIRST
            return OriginalCandidates(has_source=True)
        return [_question(f"new-{chapter.id}-{len(attempts)}", chapter)]

    def review(pool, *_):
        if pool[0].target_chapter == FIRST and attempts.count((FIRST, "new")) == 1:
            return [], ReviewStats(candidate_rejections={pool[0].id: "题设不足"})
        return _accept(pool)

    monkeypatch.setattr(sdk_runtime, "run_agent", lambda *_a, **_k: pytest.fail("重复规划"))
    questions, stats, groups = review_with_refill([], params, 2, [], review, generate)
    assert attempts == [(FIRST, "original"), (SECOND, "new"), (FIRST, "new"), (FIRST, "new")]
    assert [group.missing for group in groups] == [0, 0]
    assert stats.delivery_status == "complete" and not validate_actual(params.question_plan, questions)


def test_invalid_strategy_stop_completes_authorized_mixed_groups(monkeypatch):
    params = _params([_allocation(FIRST, count=2), _allocation(SECOND)],
                     maximum_original_percent=30)
    params.source_mode = "original"
    params.question_plan.requirements.chapter_sources = [
        ChapterSourceRequirement(target_chapter=SECOND, allowed_sources=["new"]),
    ]
    original = _question("original", FIRST, original=True)
    approved = _question("approved", FIRST)
    calls = []

    def invalid(*args, **kwargs):
        raise sdk_runtime.InvalidTermination("fixture")

    def generate(pending, *_):
        chapter = pending.target_chapter
        calls.append((chapter, pending.source_mode))
        if pending.source_mode == "original":
            return [original]
        return [_question(f"new-{chapter.id}", chapter)]

    monkeypatch.setattr(sdk_runtime, "run_agent", invalid)
    questions, stats, groups = review_with_refill(
        [], params, 3, [], _accept, generate, preapproved_questions=[approved],
    )
    assert calls == [(FIRST, "original"), (SECOND, "new"), (FIRST, "new")]
    assert {q.id for q in questions} == {"approved", "new-chapter-first", "new-chapter-second"}
    assert stats.delivery_status == "complete" and [g.missing for g in groups] == [0, 0]


def test_invalid_strategy_stop_without_explicit_grant_asks_for_sources(monkeypatch):
    params = _params([_allocation(FIRST), _allocation(SECOND)])

    params.question_plan.requirements.allowed_sources = None
    params.question_plan.reason = "建议本套优先全新命题"

    def invalid(*args, **kwargs):
        raise sdk_runtime.InvalidTermination("fixture")

    monkeypatch.setattr(sdk_runtime, "run_agent", invalid)
    questions, stats, groups = review_with_refill(
        [], params, 2, [], _accept, lambda *_: pytest.fail("来源有歧义"),
    )
    assert not questions and [group.missing for group in groups] == [1, 1]
    assert stats.delivery_status == "waiting_input" and "来源" in stats.clarification


def test_chapters_share_strategy_but_count_only_actual_tagged_candidates(sdk_model, monkeypatch):
    params = _params([_allocation(FIRST), _allocation(SECOND)])
    params.question_plan.requirements.allowed_sources = None
    params, _ = params_from_plan({"question_plan": params.question_plan.model_dump()}, "bank", "doc")
    seen = []
    _script(sdk_model, monkeypatch, [_generate(FIRST), DELIVER])

    def review(pool, pending, *_):
        seen.append((pending.target_chapter, pending.scope))
        assert pending.source_mode == "new"
        assert all(q.target_chapter == pending.target_chapter for q in pool)
        return _accept(pool)

    def generate(pending, *_):
        assert pending.target_chapter == FIRST and pending.scope == FIRST.title
        assert pending.source_mode == "variant_data" and pending.permits_knowledge_fallback
        return [_question("first-result", FIRST)]

    questions, stats, groups = review_with_refill(
        [_question("untagged", None), _question("second-result", SECOND)], params, 2, [],
        review, generate,
    )
    assert {q.id for q in questions} == {"first-result", "second-result"}
    assert stats.delivery_status == "complete"
    assert {(g.target_chapter.id, g.delivered, g.missing) for g in groups} == {
        (FIRST.id, 1, 0), (SECOND.id, 1, 0),
    }
    assert (FIRST, FIRST.title) in seen and (SECOND, SECOND.title) in seen


def test_premature_deliver_keeps_original_until_other_slots_are_filled(sdk_model, monkeypatch):
    params = _params(
        [_allocation(FIRST, count=2), _allocation(SECOND, count=3)],
        maximum_original_percent=30,
    )
    original = _question("retained-original", FIRST, original=True)
    states = _script(sdk_model, monkeypatch, [
        DELIVER, _generate(FIRST), _generate(SECOND, count=3), DELIVER,
    ])

    def generate(pending, *_):
        return [_question(f"fresh-{pending.target_chapter.id}-{i}", pending.target_chapter)
                for i in range(pending.types[0].count)]

    questions, stats, _ = review_with_refill([original], params, 5, [], _accept, generate)
    assert states[1]["error"] and states[1]["approved"][0]["id"] == original.id
    assert len(questions) == 5 and sum(q.classification == "original" for q in questions) == 1
    assert stats.delivery_status == "complete"


def test_global_and_chapter_limits_use_final_counts_independently(sdk_model, monkeypatch):
    params = _params(
        [_allocation(FIRST, count=3), _allocation(SECOND, count=2)],
        maximum_original_percent=30,
        chapter_sources=[ChapterSourceRequirement(target_chapter=FIRST, maximum_original_count=0)],
    )
    initial = [_question("original-first", FIRST, original=True),
               _question("original-second", SECOND, original=True),
               _question("new-first-1", FIRST), _question("new-first-2", FIRST),
               _question("new-second", SECOND)]
    _script(sdk_model, monkeypatch, [DELIVER, _generate(FIRST), DELIVER])
    questions, stats, groups = review_with_refill(
        initial, params, 5, [], _accept, lambda *_: [_question("replacement-first", FIRST)],
    )
    assert len(questions) == 5 and sum(q.classification == "original" for q in questions) == 1
    assert all(not (q.target_chapter == FIRST and q.classification == "original")
               for q in questions)
    assert stats.delivery_status == "complete"
    assert validate_actual(params.question_plan, questions) == []
    assert groups[0].rejections["超出原题数量上限"] == 1


def test_chapter_source_permissions_apply_to_actions(sdk_model, monkeypatch):
    params = _params(
        [_allocation(FIRST), _allocation(SECOND)],
        chapter_sources=[ChapterSourceRequirement(target_chapter=FIRST, allowed_sources=["new"])],
    )
    states = _script(sdk_model, monkeypatch, [
        _generate(FIRST, source="original"), _generate(FIRST), DELIVER,
    ])
    generated = []

    def generate(pending, *_):
        generated.append(pending.source_mode)
        return [_question("permitted", FIRST)]

    questions, stats, _ = review_with_refill(
        [_question("already-second", SECOND)], params, 2, [], _accept, generate,
    )
    assert states[1]["error"] and generated == ["new"]
    assert len(questions) == 2 and stats.delivery_status == "complete"


def test_preapproved_questions_are_semantically_deduplicated_across_chapters(
    sdk_model, monkeypatch,
):
    params = _params([_allocation(FIRST), _allocation(SECOND)])
    first = _question("semantic-first", FIRST)
    second = _question("semantic-second", SECOND)
    verdicts = []

    def verdict(messages):
        verdicts.append(messages)
        duplicate = "replacement" not in json.loads(messages[-1]["content"])["question"]["stem"]
        return {"verdict": "duplicate" if duplicate else "distinct",
                "duplicate_index": 0 if duplicate else None}

    deduper = QuestionDeduper(
        None, "", params.kb_id, [], [], None,
        embedding=lambda texts: [[1.0, 0.0] for _ in texts], llm_verdict=verdict,
    )
    _script(sdk_model, monkeypatch, [_generate(SECOND), DELIVER])
    questions, stats, _ = review_with_refill(
        [], params, 2, [], _accept, lambda *_: [_question("replacement", SECOND)],
        preapproved_questions=[first, second], deduper=deduper,
    )
    assert verdicts and {q.id for q in questions} == {first.id, "replacement"}
    assert stats.delivery_status == "complete"


def test_reallocation_uses_chapter_grants_without_borrowing_other_chapter_permissions(
    sdk_model, monkeypatch,
):
    ungranted = ChapterReference(id="chapter-ungranted", title="未授权章节")
    plan = QuestionPlan(
        requirements=QuestionRequirements(
            scope="教材章节", total_count=1, chapter_sources=[
                ChapterSourceRequirement(target_chapter=FIRST, allowed_sources=["original"]),
                ChapterSourceRequirement(
                    target_chapter=SECOND, allowed_sources=["new", "variant_data"],
                ),
                ChapterSourceRequirement(target_chapter=SECOND, allowed_sources=["new"]),
            ],
        ),
        allocations=[_allocation(FIRST)], reason="先安排第一章练习。",
        catalog=[FIRST, SECOND, ungranted], original_version="fixture-v1",
    )
    params, _ = params_from_plan(
        {"question_plan": plan.model_dump(mode="json")}, "fake-bank", "fake-document",
    )
    assert params.allowed_sources == ["original"] and params.source_mode == "original"
    requirements = params.question_plan.requirements.model_dump(mode="json")
    revised = [_allocation(SECOND)]
    states = _script(sdk_model, monkeypatch, [
        _generate(FIRST, source="original"),
        ("question_plan_reallocate", {
            "allocations": [_allocation(ungranted).model_dump(mode="json")],
        }),
        ("question_plan_reallocate", {
            "allocations": [item.model_dump(mode="json") for item in revised],
        }),
        _generate(SECOND, source="original"),
        _generate(SECOND, source="variant_data"),
        _generate(SECOND), DELIVER,
    ])
    generations = []

    def generate(pending, *_):
        generations.append((pending.target_chapter, pending.source_mode))
        if pending.target_chapter == FIRST:
            return []
        assert pending.allowed_sources == ["new"]
        assert pending.target_chapter == SECOND and pending.scope == SECOND.title
        return [_question("permitted-after-reallocation", SECOND)]

    questions, stats, _ = review_with_refill([], params, 1, [], _accept, generate)
    assert generations == [(FIRST, "original"), (SECOND, "new")]
    assert states[2]["error"]
    assert states[2]["question_plan"]["allocations"] == [_allocation(FIRST).model_dump(mode="json")]
    assert states[3]["task"]["allowed_sources"] == ["new"]
    assert states[3]["groups"][0]["allowed_sources"] == ["new"]
    assert states[3]["groups"][0]["remaining_generations"] == 2
    assert all(state["error"] for state in states[4:6])
    assert all(state["groups"][0]["remaining_generations"] == 2 for state in states[4:6])
    assert len(states) == 6  # 达到配额后直接交付。
    assert params.allowed_sources == ["new"] and params.source_mode == "new"
    assert params.question_plan.allocations == revised
    assert params.question_plan.requirements.model_dump(mode="json") == requirements
    assert [question.id for question in questions] == ["permitted-after-reallocation"]
    assert stats.delivery_status == "complete"
    assert validate_actual(params.question_plan, questions) == []


@pytest.mark.parametrize("violation", ["total", "chapter", "explicit", "accepted"])
def test_reallocation_cannot_weaken_hard_requirements_or_drop_accepted(
    sdk_model, monkeypatch, violation,
):
    params = _params(
        [_allocation(FIRST, count=2), _allocation(SECOND)], minimum_per_chapter=1,
        quotas=[RequirementQuota(type="blank", minimum=3)] if violation == "explicit" else [],
    )
    proposed = {
        "total": [_allocation(FIRST), _allocation(SECOND)],
        "chapter": [_allocation(FIRST, count=3)],
        "explicit": [_allocation(FIRST, count=2, kind="proof"), _allocation(SECOND)],
        "accepted": [_allocation(FIRST), _allocation(SECOND, count=2)],
    }[violation]
    states = _script(sdk_model, monkeypatch, [
        ("question_plan_reallocate", {
            "allocations": [item.model_dump(mode="json") for item in proposed],
        }),
        ("question_strategy_step", {"decision": {"action": "clarify", "question": "请补充范围"}}),
    ])
    original = params.question_plan.model_dump()
    initial = [_question("kept-1"), _question("kept-2")] if violation == "accepted" else []
    review_with_refill(initial, params, 3, [], _accept, lambda *_: pytest.fail("未授权生成"))
    assert states[1]["error"] and params.question_plan.model_dump() == original


def test_valid_soft_reallocation_updates_params_and_preserves_execution_budget(
    sdk_model, monkeypatch,
):
    params = _params([_allocation(FIRST, count=2), _allocation(SECOND)], minimum_per_chapter=1)
    revised = [_allocation(FIRST, kind="proof"), _allocation(SECOND, count=2)]
    states = _script(sdk_model, monkeypatch, [
        _generate(FIRST),
        ("question_plan_reallocate", {
            "allocations": [item.model_dump(mode="json") for item in revised],
        }),
        *[_generate(FIRST, kind="proof")] * 6,
        *[_generate(SECOND)] * 6,
        DELIVER,
    ])
    generations = []

    def generate(pending, *_):
        generations.append((pending.target_chapter.id, pending.types[0].type))
        return []

    questions, stats, _ = review_with_refill([], params, 3, [], _accept, generate)
    assert not questions and stats.delivery_status == "budget_exhausted"
    assert stats.delivery_reason == "generation_budget_exhausted"
    assert params.question_plan.allocations == revised
    assert params.question_plan.requirements.minimum_per_chapter == 1
    assert len(generations) == 12
    assert generations.count((FIRST.id, QuestionType.proof)) == 6
    assert generations.count((SECOND.id, QuestionType.blank)) == 5
    assert states[-1]["error"]
    assert all(group["remaining_generations"] == 0 for group in states[-1]["groups"])


def test_published_references_count_toward_quota_without_republication(sdk_model, monkeypatch):
    params = _params([_allocation(FIRST), _allocation(SECOND)])
    published = _question("published", FIRST)
    _script(sdk_model, monkeypatch, [_generate(SECOND), DELIVER])
    questions, stats, groups = review_with_refill(
        [], params, 2, [], _accept, lambda *_: [_question("new-publication", SECOND)],
        published_questions=[published, published, _question("historical-untagged", None)],
    )
    assert [q.id for q in questions] == ["new-publication"]
    assert sum(g.delivered for g in groups) == 2 and stats.delivery_status == "complete"


def test_parent_required_carries_unpublished_approved_parent_material(sdk_model, monkeypatch):
    params = _params([_allocation(FIRST, count=2), _allocation(SECOND)])
    question = _question("approved-parent", FIRST)
    parent = SourceExercise(QuestionType.blank, "计算2+3", [], OriginalPartialItem(excerpt="计算2+3"))
    approved = QuestionWithParent.from_parent(question, parent)
    published = _question("published", SECOND)
    _script(sdk_model, monkeypatch, [_generate(FIRST)])

    def generate(*_):
        raise ParentRequired(FIRST.title, original_unavailable=False)

    with pytest.raises(ParentRequired) as raised:
        review_with_refill([], params, 3, [], _accept, generate,
                           preapproved_questions=[approved], published_questions=[published])
    checkpoint, = raised.value.approved_questions
    assert isinstance(checkpoint, QuestionWithParent) and checkpoint.parent == parent
    assert checkpoint.id == approved.id


def test_generation_budget_reports_real_partial_without_accepting_rejected_quality(
    sdk_model, monkeypatch,
):
    params = _params([_allocation(FIRST), _allocation(SECOND)])
    _script(sdk_model, monkeypatch, [_generate(FIRST)] * 6 + [DELIVER])
    calls = []

    def generate(*_):
        calls.append(True)
        return [_question(f"bad-quality-{len(calls)}", FIRST)]

    def review(pool, *_):
        return [], ReviewStats(candidate_rejections={q.id: "题设不足" for q in pool})

    questions, stats, groups = review_with_refill(
        [], params, 2, [], review, generate,
        preapproved_questions=[_question("approved-second", SECOND)],
    )
    assert len(calls) == 6 and [q.id for q in questions] == ["approved-second"]
    assert stats.delivery_status == "partial"
    assert stats.delivery_reason == "generation_budget_exhausted"
    assert groups[0].missing == 1 and groups[1].missing == 0


def test_partial_original_share_uses_actual_remaining_delivery(sdk_model, monkeypatch):
    params = _params([_allocation(FIRST, count=3), _allocation(SECOND, count=2)],
                     maximum_original_percent=30)
    _script(sdk_model, monkeypatch, [DELIVER])
    questions, stats, groups = review_with_refill(
        [_question("partial-original", FIRST, original=True), _question("partial-new", SECOND)],
        params, 5, [], _accept, lambda *_: pytest.fail("策略没有选择生成"),
    )
    assert [q.id for q in questions] == ["partial-new"]
    assert stats.delivery_status == "partial" and stats.delivery_reason == "turn_budget_exhausted"
    assert sum(g.delivered for g in groups) == 1


def test_empty_frozen_original_only_is_truthful_partial(sdk_model, monkeypatch):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-document", source_mode="original",
        types=[TypeCount(type="blank", count=1)], original_shortage_choice="original_only",
    )
    _script(sdk_model, monkeypatch, [DELIVER])
    questions, stats, groups = review_with_refill(
        [], params, 1, [], _accept, lambda *_: pytest.fail("冻结的原题选择不得重新取材"),
        preapproved_originals=[],
    )
    assert questions == [] and groups[0].missing == 1
    assert stats.delivery_status == "partial" and stats.delivery_reason == "original_only"


def test_original_shortage_keeps_scan_evidence_in_its_actual_chapter(sdk_model, monkeypatch):
    params = _params([_allocation(FIRST), _allocation(SECOND)])
    params.source_mode = "original"
    params.allowed_sources = ["original"]
    params.question_plan.requirements.allowed_sources = ["original"]
    first_inventory = OriginalCandidates(has_source=True)
    first_inventory.partials.append(SourceExercise(
        QuestionType.blank, "第一章残题", [],
        OriginalPartialItem(excerpt="第一章残题", reason="第一章缺图"),
    ))
    second_inventory = OriginalCandidates(has_source=False)
    _script(sdk_model, monkeypatch, [
        *[_generate(FIRST, source="original")] * 3,
        *[_generate(SECOND, source="original")] * 3,
        DELIVER,
    ])

    def generate(pending, *_):
        return first_inventory if pending.target_chapter == FIRST else second_inventory

    with pytest.raises(NeedConfirmError) as raised:
        review_with_refill([], params, 2, [], _accept, generate)
    first, second = raised.value.shortage.groups
    assert [item.excerpt for item in first.items] == ["第一章残题"]
    assert first.reasons["第一章缺图"] == 1
    assert second.items == [] and "第一章缺图" not in second.reasons


def test_frozen_originals_also_use_global_semantic_dedup(sdk_model, monkeypatch):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-document", source_mode="original", scope="导数",
        types=[TypeCount(type="blank", count=2)], original_shortage_choice="original_only",
    )
    originals = []
    for number in range(2):
        provenance = QuestionProvenance(source_role="original", document_id=params.doc_id,
                                        chunk_ids=[f"fixture-{number}"], page=number + 1)
        question = _question(f"original-{number}", None, original=True).model_copy(update={
            "provenance": provenance, "knowledgePoint": params.scope,
        })
        question.id = original_candidate_id(params.kb_id, params.scope, question.type,
                                             question.stem, question.options, provenance)
        originals.append(question)
    deduper = QuestionDeduper(
        None, "", params.kb_id, [], [], None,
        embedding=lambda texts: [[1.0, 0.0] for _ in texts],
        llm_verdict=lambda _: {"verdict": "duplicate", "duplicate_index": 0},
    )
    _script(sdk_model, monkeypatch, [DELIVER])
    questions, stats, _ = review_with_refill(
        [], params, 2, [], _accept, lambda *_: pytest.fail("冻结原题不得重新取材"),
        preapproved_originals=originals, deduper=deduper,
    )
    assert len(questions) == 1 and stats.delivery_status == "partial"


def test_confirmed_planned_original_shortage_can_complete_with_approved_variant(
    sdk_model, monkeypatch,
):
    params = _params([_allocation(FIRST), _allocation(SECOND)])
    params.source_mode = "original"
    params.allowed_sources = ["original"]
    params.original_shortage_choice = "fill_with_variants"
    params.original_version = "fixture-v1"
    params.question_plan.requirements.allowed_sources = ["original"]
    params.question_plan.requirements.chapter_sources = [
        ChapterSourceRequirement(target_chapter=chapter, allowed_sources=["original"])
        for chapter in (FIRST, SECOND)
    ]
    frozen = params.question_plan.model_copy(deep=True)
    provenance = QuestionProvenance(
        source_role="original", document_id=params.doc_id, source_version="fixture-v1",
        chunk_ids=["original-first"], page=1,
    )
    original = _question("approved-first-original", FIRST, original=True).model_copy(update={
        "provenance": provenance, "knowledgePoint": FIRST.title,
    })
    original.id = original_candidate_id(
        params.kb_id, FIRST.title, original.type, original.stem, original.options, provenance,
    )
    variant = _question("approved-second-variant", SECOND).model_copy(update={
        "classification": "variant", "source_mode": "variant_data",
    })
    _script(sdk_model, monkeypatch, [_generate(SECOND, source="variant_data"), DELIVER])

    def generate(pending, *_):
        assert pending.source_mode == "variant_data" and pending.variants_only
        assert pending.target_chapter == SECOND
        assert pending.original_version == "fixture-v1"
        return [variant]

    questions, stats, groups = review_with_refill(
        [], params, 2, [], _accept, generate, preapproved_originals=[original],
    )
    assert {q.id for q in questions} == {original.id, variant.id}
    assert stats.delivery_status == "complete" and all(group.missing == 0 for group in groups)
    assert validate_actual(params.question_plan, questions) == []
    assert params.question_plan.requirements.allowed_sources == ["original", "variant_data"]
    assert all(row.allowed_sources == ["original", "variant_data"]
               for row in params.question_plan.requirements.chapter_sources)
    assert frozen.requirements.allowed_sources == ["original"]
    assert all(row.allowed_sources == ["original"] for row in frozen.requirements.chapter_sources)
    assert params.question_plan.original_version == frozen.original_version
    assert params.allowed_sources == ["original", "variant_data"]

    restored = GenerateParams.model_validate(params.model_dump(mode="json"))
    restored.original_shortage_choice = None
    resumed, resumed_stats, _ = review_with_refill(
        [], restored, 2, [], _accept,
        lambda *_: pytest.fail("已确认的来源许可与已审核题目应直接恢复"),
        preapproved_questions=questions,
    )
    assert {q.id for q in resumed} == {original.id, variant.id}
    assert resumed_stats.delivery_status == "complete"
    assert validate_actual(restored.question_plan, resumed) == []


def test_mixed_book_three_candidate_pipeline_keeps_selection_on_owner_thread():
    chapters = [ChapterReference(id=f"chapter-{i}", title=f"第{i + 1}章") for i in range(4)]
    params = _params([_allocation(chapter, count=2) for chapter in chapters],
                     maximum_original_count=1, all_chapters=True)
    params.question_plan.catalog = chapters
    params.question_plan.requirements.chapters = chapters
    owner = get_ident()
    lock = Lock()
    rendezvous = Barrier(3, timeout=10)
    active = peak = reviewed = 0
    attempts = Counter()
    modes = []
    progress = []

    class OwnerDeduper(QuestionDeduper):
        def check_exact(self, question):
            assert get_ident() == owner
            return super().check_exact(question)

        def check(self, question):
            assert get_ident() == owner
            return super().check(question)

        def remember(self, question):
            assert get_ident() == owner
            return super().remember(question)

    deduper = OwnerDeduper(None, "fixture-user", "fake-bank", embedding=lambda _: [])

    def generate(pending, *_):
        nonlocal active, peak
        assert get_ident() == owner
        assert pending.types[0].count == 1
        with lock:
            active += 1
            peak = max(peak, active)
            assert active <= 3
        chapter = pending.target_chapter
        attempts[chapter.id] += 1
        mode = pending.source_mode
        modes.append(mode)
        q = _question(f"{chapter.id}-{attempts[chapter.id]}", chapter,
                      original=mode == "original")
        if chapter in chapters[1:3] and attempts[chapter.id] == 1:
            q.stem = "同一道待去重题"
        with lock:
            active -= 1
        return [q]

    def review(pool, pending, *_):
        nonlocal active, peak, reviewed
        assert get_ident() != owner and len(pool) == 1
        assert pool[0].target_chapter == pending.target_chapter
        with lock:
            active += 1
            peak = max(peak, active)
            reviewed += 1
            first_wave = reviewed <= 3
            assert active <= 3
        try:
            if first_wave:
                rendezvous.wait()
            return _accept(pool)
        finally:
            with lock:
                active -= 1

    def report(percent, _stage):
        assert get_ident() == owner
        progress.append(percent)

    questions, stats, groups = review_with_refill(
        [], params, 8, [], review, generate, progress_cb=report, deduper=deduper,
    )
    assert peak == 3 and active == 0
    assert len(questions) == 8 and all(group.missing == 0 for group in groups)
    assert stats.delivery_status == "complete" and stats.duplicates >= 1
    assert modes.count("original") == 1
    assert all(count <= 12 for count in attempts.values())
    assert progress == sorted(progress)
    assert not validate_actual(params.question_plan, questions)


def test_mixed_book_cancellation_drains_running_reviews_without_more_generation():
    from app.services.generation_cancellation import GenerationCanceled

    chapters = [ChapterReference(id=f"cancel-{i}", title=f"第{i + 1}章") for i in range(4)]
    params = _params([_allocation(chapter) for chapter in chapters],
                     maximum_original_count=0, all_chapters=True)
    params.question_plan.catalog = chapters
    params.question_plan.requirements.chapters = chapters
    rendezvous = Barrier(3, timeout=10)
    canceled = Event()
    generated = []

    def check():
        if canceled.is_set():
            raise GenerationCanceled()

    def generate(pending, *_):
        generated.append(pending.target_chapter)
        return [_question(pending.target_chapter.id, pending.target_chapter)]

    def review(pool, *_):
        rendezvous.wait()
        canceled.set()
        return _accept(pool)

    with pytest.raises(GenerationCanceled):
        review_with_refill([], params, 4, [], review, generate, cancel_check=check)
    assert len(generated) == 3


def test_mixed_book_parent_confirmation_keeps_success_after_failed_review():
    third = ChapterReference(id="chapter-third", title="第三章")
    chapters = [FIRST, SECOND, third]
    params = _params([_allocation(chapter) for chapter in chapters],
                     maximum_original_count=0, all_chapters=True)
    params.question_plan.catalog = chapters
    params.question_plan.requirements.chapters = chapters
    missing_parent = Event()
    error = ValueError("审核服务返回无效结果")

    def generate(pending, *_):
        chapter = pending.target_chapter
        if chapter == third:
            missing_parent.set()
            raise ParentRequired(third.title, original_unavailable=False)
        return [_question(chapter.id, chapter)]

    def review(pool, *_):
        assert missing_parent.wait(10)
        if pool[0].target_chapter == FIRST:
            raise error
        return _accept(pool)

    with pytest.raises(ParentRequired) as raised:
        review_with_refill([], params, 3, [], review, generate)
    assert raised.value.__cause__ is error
    assert [q.target_chapter for q in raised.value.approved_questions] == [SECOND]


def test_mixed_book_provider_block_keeps_successful_in_flight_review():
    from app.services.rag import llm

    params = _params([_allocation(FIRST), _allocation(SECOND)],
                     maximum_original_count=0, all_chapters=True)
    generated = []
    rendezvous = Barrier(2, timeout=10)

    def generate(pending, *_):
        generated.append(pending.target_chapter)
        return [_question(pending.target_chapter.id, pending.target_chapter)]

    def review(pool, *_):
        rendezvous.wait()
        if pool[0].target_chapter == FIRST:
            raise llm.LLMError(llm._BALANCE_ERROR)
        return _accept(pool)

    questions, stats, groups = review_with_refill([], params, 2, [], review, generate)
    assert generated == [FIRST, SECOND]
    assert [q.target_chapter for q in questions] == [SECOND]
    assert stats.delivery_status == "partial" and stats.delivery_reason == "model_balance"
    assert stats.provider_message and [group.missing for group in groups] == [1, 0]


def test_turn_review_callback_uses_worker_owned_clean_sessions(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.models import ChatSession, User
    from app.services import question_turn
    from app.services.rag.skills import ChatContext

    engine = create_engine("sqlite://")
    owner_thread = get_ident()
    rendezvous = Barrier(3, timeout=10)
    sessions = []
    with Session(engine) as owner:
        ctx = ChatContext(
            db=owner, user=User(id="fixture-user"), session=ChatSession(id="fixture-chat"),
            doc_name="教材", message="", history=[], slot_state={}, existing_stems=[],
            api_key=None, hyde_text=None, images=None,
            progress_cb=lambda *_: None, cancel_check=lambda: False,
        )

        def review(db, _user, pool, *_args, **_kwargs):
            assert get_ident() != owner_thread and db is not owner
            assert not db.in_transaction() and not (db.new or db.dirty or db.deleted)
            sessions.append(db)
            rendezvous.wait()
            return _accept(pool)

        def deliver(_pool, params, _count, _stems, reviewer, *_args, **_kwargs):
            assert get_ident() == owner_thread
            scoped = params.model_copy(update={"target_chapter": None})
            with ThreadPoolExecutor(max_workers=3) as workers:
                futures = [workers.submit(reviewer, [_question(str(i))], scoped, [])
                           for i in range(3)]
                assert all(future.result()[0] for future in futures)
            return [], ReviewStats(), []

        monkeypatch.setattr(question_turn.sdk_tools, "material_tools", lambda *_a, **_k: [])
        monkeypatch.setattr(question_turn.question_review, "review_questions", review)
        monkeypatch.setattr(question_turn, "review_with_refill", deliver)
        question_turn.approve_candidates(
            owner, "fixture-user", [], _params([_allocation(FIRST)]),
            doc_name="教材", api_key=None, existing_stems=[], directive="",
            attachment_context="", difficulty_note="", mixed_difficulty=False,
            cancel_check=lambda: None, progress=lambda *_: None,
            review_progress=lambda *_: None, initial_events={},
            chapter_evidence=question_turn._ChapterEvidence({}), ctx=ctx,
        )
    assert len({id(session) for session in sessions}) == 3
    engine.dispose()
