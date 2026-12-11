"""Regression coverage for shared question delivery quotas and refill results."""

from collections import Counter

import pytest

from app.schemas.api import GenerationReviewGroup
from app.schemas.question import Difficulty, GenerateParams, OptionItem, Question, QuestionType, TypeCount
from app.services.question_delivery import review_with_refill
from app.services.question_review import ReviewStats
from app.services.rag import question_gen
from app.services.rag.question_gen import NeedConfirmError


def _content(questions):
    return [question.model_dump(exclude={"source_mode"}) for question in questions]


def _candidate(stem: str, kind: QuestionType, difficulty: Difficulty) -> Question:
    options = [
        OptionItem(label="A", text="合成选项一"),
        OptionItem(label="B", text="合成选项二"),
    ] if kind == QuestionType.single else []
    return Question(
        type=kind, difficulty=difficulty, stem=stem, options=options, answer="A", analysis="合成解析",
    )


def test_three_refill_rounds_report_zero_delivery_and_all_candidate_rejections():
    kind, difficulty = QuestionType.single, Difficulty.high
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", difficulty=difficulty,
        types=[TypeCount(type=kind, count=2)],
    )
    refill_requests = []

    def generate(refill_params, stems, progress, on_failure):
        group, = refill_params.types
        refill_requests.append((group.type, group.difficulty, group.count, refill_params.refill_reasons))
        return [_candidate(f"补题 {len(refill_requests)}", kind, difficulty)]

    def reject(pool, review_params, stems):
        return [], ReviewStats(rejections={
            (kind, difficulty): Counter({"题设不足": len(pool)}),
        })

    accepted, _, groups = review_with_refill(
        [_candidate("首轮候选题", kind, difficulty)], params, 2, [], reject, generate,
    )

    assert _content(accepted) == _content([])
    assert refill_requests == [(kind, difficulty, 2, ("题设不足",))] * 3
    assert groups == [GenerationReviewGroup(
        type=kind, difficulty=difficulty, requested=2, delivered=0, missing=2,
        rejections={"题设不足": 4},
        generation_events={"首轮候选产出不足": 1, "生成未返回候选题": 3},
    )]


def test_same_type_difficulty_tiers_have_independent_quotas():
    kind = QuestionType.single
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", difficulty=Difficulty.high,
        types=[
            TypeCount(type=kind, count=1, difficulty=Difficulty.low),
            TypeCount(type=kind, count=1),
        ],
    )
    low = _candidate("低档题", kind, Difficulty.low)
    surplus_low = _candidate("多余低档题", kind, Difficulty.low)
    high = _candidate("高档补题", kind, Difficulty.high)
    refill_requests = []

    def generate(refill_params, stems, progress, on_failure):
        group, = refill_params.types
        refill_requests.append((group.type, group.difficulty, group.count))
        return [high]

    accepted, _, groups = review_with_refill(
        [low, surplus_low], params, 2, [], _accept, generate,
    )

    assert _content(accepted) == _content([low, high])
    assert refill_requests == [(kind, Difficulty.high, 1)]
    assert {(group.difficulty, group.requested, group.delivered, group.missing)
            for group in groups} == {(Difficulty.low, 1, 1, 0), (Difficulty.high, 1, 1, 0)}


def test_original_shortage_during_refill_preserves_other_group_delivery():
    difficulty = Difficulty.mid
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", difficulty=difficulty, source_mode="original",
        original_shortage_choice="original_only",
        types=[
            TypeCount(type=QuestionType.single, count=2),
            TypeCount(type=QuestionType.blank, count=1),
        ],
    )
    initial = _candidate("首轮单选题", QuestionType.single, difficulty)
    blank = _candidate("材料填空题", QuestionType.blank, difficulty)
    initial.classification = blank.classification = "original"
    refill_requests = []

    def generate(refill_params, stems, progress, on_failure):
        group, = refill_params.types
        refill_requests.append(group.type)
        if group.type == QuestionType.single:
            raise NeedConfirmError("单选题", 0, group.count)
        return [blank]

    accepted, _, groups = review_with_refill([initial], params, 3, [], _accept, generate)

    assert _content(accepted) == _content([initial, blank])
    assert refill_requests == [
        QuestionType.single, QuestionType.blank, QuestionType.single, QuestionType.single,
    ]
    assert {group.type: group for group in groups} == {
        QuestionType.single: GenerationReviewGroup(
            type=QuestionType.single, difficulty=difficulty, requested=2, delivered=1, missing=1,
            rejections={}, generation_events={"首轮候选产出不足": 1, "可用原题不足": 3},
        ),
        QuestionType.blank: GenerationReviewGroup(
            type=QuestionType.blank, difficulty=difficulty, requested=1, delivered=1, missing=0,
            rejections={}, generation_events={"首轮候选产出不足": 1},
        ),
    }


def test_variant_failure_keeps_original_found_in_same_refill(monkeypatch):
    monkeypatch.setattr("app.services.question_delivery.MAX_REFILL_ROUNDS", 1)
    kind, tier = QuestionType.single, Difficulty.mid
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode="original",
        original_shortage_choice="fill_with_variants",
        types=[TypeCount(type=kind, difficulty=tier, count=2)],
    )
    original = _candidate("补取的材料原题", kind, tier)
    original.classification = "original"

    def generate(pending, *_args):
        if pending.variants_only:
            raise ValueError("合成变式生成失败")
        return [original]

    delivered, _, groups = review_with_refill([], params, 2, [], _accept, generate)

    assert _content(delivered) == _content([original])
    assert groups[0].missing == 1
    assert groups[0].generation_events["生成未返回可用候选题"] == 1


def _accept(
    pool: list[Question], params: GenerateParams, stems: list[str],
) -> tuple[list[Question], ReviewStats]:
    return pool, ReviewStats()


def test_empty_first_round_enters_refill_and_retains_initial_events():
    single = (QuestionType.single, Difficulty.low)
    blank = (QuestionType.blank, Difficulty.mid)
    failure = "生成未返回可用候选题"
    initial_events = {single: Counter({failure: 1}), blank: Counter({failure: 1})}
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc",
        types=[TypeCount(type=kind, difficulty=tier, count=1) for kind, tier in initial_events],
    )
    candidate = _candidate("补回的单选题", *single)
    refill_requests = []

    def generate(refill_params, stems, progress, on_failure):
        group, = refill_params.types
        key = (group.type, group.difficulty)
        refill_requests.append(key)
        if key == single:
            return [candidate]
        raise ValueError("synthetic refill output failure")

    accepted, _, groups = review_with_refill(
        [], params, 2, [], _accept, generate, initial_events=initial_events,
    )

    assert _content(accepted) == _content([candidate])
    assert refill_requests == [single, blank, blank, blank]
    assert [(group.delivered, group.missing, group.generation_events) for group in groups] == [
        (1, 0, {failure: 1}),
        (0, 1, {failure: 4}),
    ]
    assert initial_events == {single: Counter({failure: 1}), blank: Counter({failure: 1})}


@pytest.mark.parametrize("mixed_output", [False, True])
def test_partial_refill_reports_failure_and_keeps_candidate(mixed_output):
    kind, tier = QuestionType.single, Difficulty.mid
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type=kind, count=2)],
    )
    candidate = _candidate("保留下来的候选", kind, tier)
    failure = "模型响应超时，请稍后重试"

    attempts = 0

    def generate(_params, _stems, _progress, on_failure):
        nonlocal attempts
        attempts += 1
        if mixed_output:
            if attempts == 1:
                raise question_gen.llm.LLMError(failure)
            if attempts == 2:
                raise question_gen.QuestionOutputError("synthetic-private-output")
            return []
        on_failure(kind, tier, failure)
        return [candidate]

    accepted, _, groups = review_with_refill([], params, 2, [], _accept, generate)
    group, = groups
    if mixed_output:
        assert accepted == [] and group.missing == 2
        assert group.generation_events[failure] == 1
        assert "synthetic-private-output" not in str(group.generation_events)
    else:
        assert _content(accepted) == _content([candidate])
        assert group.missing == 1
        assert group.generation_events[failure] == 3


@pytest.mark.parametrize(
    ("reasons", "guidance"),
    [
        (("难度偏低",), ("难度偏低",)),
        (("难度偏高",), ("难度偏高",)),
        (("难度待复核",), ("难度待复核",)),
        (("难度偏低", "难度偏高", "题设不足"), ("mixed_difficulty_feedback", "题设不足")),
    ],
)
def test_refill_uses_difficulty_feedback_and_skips_reissued_candidates(reasons, guidance):
    kind, difficulty = QuestionType.single, Difficulty.high
    key = kind, difficulty
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", difficulty=difficulty,
        types=[TypeCount(type=kind, count=1)],
    )
    first_pool = [
        _candidate(f"首轮候选 {index}", kind, difficulty).model_copy(
            update={"id": f"candidate-{index}", "options": []},
        )
        for index, _ in enumerate(reasons)
    ]
    replacement = _candidate("补充新题", kind, difficulty)
    review_calls = []
    refill_calls = []

    def review(pool, pending, stems):
        review_calls.append(pool)
        if len(review_calls) > 1:
            return _accept(pool, pending, stems)
        return [], ReviewStats(
            rejections={key: Counter(reasons)},
            candidate_rejections=dict(zip((q.id for q in pool), reasons, strict=True)),
        )

    def generate(pending, _stems, _progress, _failure):
        refill_calls.append(pending)
        if len(refill_calls) < 3:
            return [first_pool[0].model_copy(update={
                "id": f"new-id-{len(refill_calls)}", "stem": f"{first_pool[0].stem}？",
            })]
        return [replacement]

    accepted, _, groups = review_with_refill(first_pool, params, 1, [], review, generate)

    assert _content(accepted) == _content([replacement])
    assert review_calls == [first_pool, [replacement]]
    assert [pending.refill_reasons for pending in refill_calls] == [guidance] * 3
    assert {q.stem for q in refill_calls[0].existing_questions} == {q.stem for q in first_pool}
    assert groups[0].rejections == {**Counter(reasons), "重复题目": 2}


@pytest.mark.parametrize("retry_reason", ["无法验证", "解析公式格式错误", "解析补全失败"])
def test_original_refill_retries_temporary_failures_after_trying_unused_sources(retry_reason):
    kind, difficulty = QuestionType.blank, Difficulty.mid
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode="original",
        original_shortage_choice="original_only", types=[TypeCount(type=kind, count=2)],
    )
    transient, rejected, fresh = [
        _candidate(stem, kind, difficulty).model_copy(update={"id": stem, "classification": "original"})
        for stem in ("审核暂时失败的原题", "难度待复核的原题", "未审核的原题")
    ]
    reviewed = []

    def review(pool, pending, stems):
        reviewed.append(pool)
        if len(reviewed) > 1:
            return _accept(pool, pending, stems)
        return [], ReviewStats(
            rejections={(kind, difficulty): Counter({retry_reason: 1, "难度待复核": 1})},
            candidate_rejections={transient.id: retry_reason, rejected.id: "难度待复核"},
        )

    def generate(pending, _stems, _progress, _failure):
        assert {q.stem for q in pending.existing_questions} == {transient.stem, rejected.stem}
        return [fresh]

    accepted, stats, groups = review_with_refill(
        [transient, rejected], params, 2, [], review, generate,
    )

    assert reviewed == [[transient, rejected], [fresh, transient]]
    assert _content(accepted) == _content([fresh, transient])
    assert stats.candidate_rejections == {rejected.id: "难度待复核"}
    assert groups[0].missing == 0


@pytest.mark.parametrize("source_mode", ["new", "original"])
def test_difficulty_rejection_only_excludes_candidate_from_its_target_tier(source_mode):
    kind = QuestionType.blank
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode=source_mode,
        original_shortage_choice="original_only" if source_mode == "original" else None,
        types=[
            TypeCount(type=kind, count=1, difficulty=Difficulty.high),
            TypeCount(type=kind, count=1, difficulty=Difficulty.mid),
        ],
    )
    too_easy = _candidate("适合中档的题目", kind, Difficulty.high).model_copy(update={
        "id": "first", "classification": "original" if source_mode == "original" else "innovative",
    })
    medium = too_easy.model_copy(update={
        "difficulty": Difficulty.mid, "id": too_easy.id if source_mode == "original" else "mid",
    })
    hard = too_easy.model_copy(update={"id": "hard", "stem": "适合高档的题目"})

    def review(pool, pending, stems):
        if pool == [too_easy]:
            return [], ReviewStats(
                rejections={(kind, Difficulty.high): Counter({"难度偏低": 1})},
                candidate_rejections={too_easy.id: "难度偏低"},
            )
        return _accept(pool, pending, stems)

    def generate(pending, _stems, _progress, _failure):
        group, = pending.types
        blocked = {q.stem for q in pending.existing_questions}
        if group.difficulty == Difficulty.high:
            assert too_easy.stem in blocked
            return [hard]
        assert too_easy.stem not in blocked
        return [medium]

    accepted, _, groups = review_with_refill([too_easy], params, 2, [], review, generate)

    assert _content(accepted) == _content([hard, medium])
    assert all(group.missing == 0 for group in groups)


def test_original_refill_retries_untried_source_before_repeating_failed_retry():
    kind, difficulty = QuestionType.blank, Difficulty.mid
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode="original",
        original_shortage_choice="original_only", types=[TypeCount(type=kind, count=2)],
    )
    first, second, fresh = [
        _candidate(stem, kind, difficulty).model_copy(update={"id": stem, "classification": "original"})
        for stem in ("持续无法验证的题目", "再次审核可通过的题目", "未审核的题目")
    ]
    reviewed = Counter()

    def review(pool, _pending, _stems):
        reviewed.update(q.id for q in pool)
        rejected = {
            q.id: "无法验证" for q in pool if q == first or (q == second and reviewed[q.id] == 1)
        }
        return [q for q in pool if q.id not in rejected], ReviewStats(
            rejections={(kind, difficulty): Counter(rejected.values())},
            candidate_rejections=rejected,
        )

    def generate(pending, _stems, _progress, _failure):
        return [] if fresh.stem in {q.stem for q in pending.existing_questions} else [fresh]

    accepted, _, groups = review_with_refill([first, second], params, 2, [], review, generate)

    assert _content(accepted) == _content([fresh, second])
    assert reviewed == Counter({first.id: 2, second.id: 2, fresh.id: 1})
    assert groups[0].missing == 0


def test_generation_filters_rejected_candidate_before_refill_quota(monkeypatch):
    kind, difficulty = QuestionType.single, Difficulty.high
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", difficulty=difficulty,
        source_mode="new", allow_knowledge_only=True, types=[TypeCount(type=kind, count=1)],
    )
    original = Question(id="first", type=kind, difficulty=difficulty, stem="已退回的候选")
    repeat = original.model_copy(update={"id": "repeat", "stem": f"{original.stem}？"})
    fresh = _candidate("新的候选", kind, difficulty).model_copy(
        update={"classification": "innovative"},
    )
    reviewed = []

    def review(pool, pending, stems):
        reviewed.append(pool)
        if pool == [original]:
            return [], ReviewStats(
                rejections={(kind, difficulty): Counter({"难度偏低": 1})},
                candidate_rejections={original.id: "难度偏低"},
            )
        return _accept(pool, pending, stems)

    def generate(pending, stems, progress, failure):
        return question_gen.generate_questions(
            pending, "fake.pdf", existing_stems=stems, progress_cb=progress,
            on_failure=failure, allow_partial=True,
            retrieve_fn=lambda _query: [{"text": "fixture context"}],
        )

    monkeypatch.setattr(question_gen, "_plan_points", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(question_gen, "_gen_batch", lambda *_args, **_kwargs: [repeat, fresh])

    accepted, _, groups = review_with_refill([original], params, 1, [], review, generate)

    assert _content(accepted) == _content([fresh])
    assert reviewed == [[original], [fresh]]
    assert groups[0].missing == 0
