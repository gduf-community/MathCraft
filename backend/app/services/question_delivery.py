"""Shared delivery quotas, refill rounds and teacher-facing review summaries."""
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Protocol

from app.schemas.api import GenerationReviewGroup
from app.schemas.question import (
    Difficulty, ExistingQuestion, GenerateParams, OriginalAvailability, OriginalPartialItem,
    Question, QuestionType, TypeCount,
)
from app.services import run_events as trace
from app.services.generation_cancellation import check_cancellation
from app.services.question_dedup import QuestionDeduper, QuestionKey
from app.services.question_review import ReviewStats
from app.services.rag import llm
from app.services.rag.original_source import original_candidate_id, original_source_version, source_text
from app.services.rag.question_gen import (
    MIXED_DIFFICULTY_FEEDBACK,
    NO_USABLE_CANDIDATES,
    REFILL_GUIDANCE,
    FailureCB,
    NeedConfirmError,
    OriginalCandidates,
    QuestionOutputError,
    refill_candidate_key,
)

MAX_REFILL_ROUNDS = 3
_DIFFICULTY_REJECTIONS = frozenset({"难度不符", "难度偏低", "难度偏高", "难度待复核"})
_REPLACE_CANDIDATE_REASONS = _DIFFICULTY_REJECTIONS | {
    "题面缺陷", "题设不足", "条件矛盾", "命题为假", "超出范围", "重复题目",
    "原题选项缺失", "变式与原题相同", "无法核对题目出处",
}
Progress = Callable[[int, str], None]
GroupKey = tuple[QuestionType, Difficulty]
SourceKey = tuple[GroupKey, str]


class Reviewer(Protocol):
    """Review a candidate pool against the remaining quotas."""

    def __call__(
        self, pool: list[Question], params: GenerateParams, stems: list[str], /
    ) -> tuple[list[Question], ReviewStats]: ...


def _valid_preapproved(
    question: Question, params: GenerateParams, inventory: OriginalCandidates | None,
) -> bool:
    provenance = question.provenance
    version = original_source_version(params)
    return (
        question.classification == "original"
        and provenance is not None and provenance.source_role == "original"
        and provenance.document_id == params.doc_id and bool(provenance.chunk_ids)
        and (version is None or (provenance.source_version or "legacy") == version)
        and source_text(question.knowledgePoint) == source_text(params.scope)
        and bool(question.answer.strip() and question.analysis.strip())
        and question.id == original_candidate_id(
            params.kb_id, params.scope, question.type, question.stem, question.options, provenance,
        )
        and (inventory is None or question.id in inventory.source_ids)
    )


def _can_retry(reason: str | None) -> bool:
    return reason is not None and reason not in _REPLACE_CANDIDATE_REASONS


def _refill_guidance(rejections: Counter[str]) -> tuple[str, ...]:
    if rejections["难度偏低"] and rejections["难度偏高"]:
        rejections = rejections.copy()
        rejections[MIXED_DIFFICULTY_FEEDBACK] = (
            rejections.pop("难度偏低") + rejections.pop("难度偏高")
        )
    ranked = sorted(rejections, key=lambda name: (-rejections[name], name))
    return tuple(name for name in ranked if name in REFILL_GUIDANCE)[:2]


def review_with_refill(
    first_pool: list[Question],
    params: GenerateParams,
    requested: int,
    existing_stems: list[str] | None,
    review_fn: Reviewer,
    gen_fn: Callable[[GenerateParams, list[str], Progress, FailureCB], list[Question]],
    progress_cb: Progress | None = None,
    cancel_check: Callable[[], None] | None = None,
    *,
    initial_events: Mapping[GroupKey, Counter[str]] | None = None,
    deduper: QuestionDeduper | None = None,
    preapproved_originals: list[Question] | None = None,
) -> tuple[list[Question], ReviewStats, list[GenerationReviewGroup]]:
    """Review candidates and seed a confirmed request with already delivered originals."""
    quota: Counter[GroupKey] = Counter()
    for item in params.types:
        quota[item.type, item.difficulty or params.difficulty] += item.count
    delivered: Counter[GroupKey] = Counter()
    events = {key: Counter((initial_events or {}).get(key, {})) for key in quota}
    accepted: list[Question] = []
    exclusions = list(dict.fromkeys((existing_stems or []) + params.existing_stems))
    if deduper is None:
        deduper = QuestionDeduper(
            None, "", params.kb_id, exclusions, params.existing_questions, None, cancel_check,
        )
    stats = ReviewStats()
    original_mode = params.source_mode == "original"
    inventory = first_pool if isinstance(first_pool, OriginalCandidates) else None
    resuming = (
        original_mode and params.original_shortage_choice is not None
        and preapproved_originals is not None
    )
    variant_provider_error: llm.LLMError | None = None
    attempted_sources: dict[SourceKey, Question] = {}
    source_rejections: dict[SourceKey, str] = {}
    source_attempts: Counter[SourceKey] = Counter()
    rejected_candidates: dict[QuestionKey, Question] = {}
    difficulty_rejections: dict[GroupKey, dict[QuestionKey, Question]] = {}
    last_review_guidance: dict[GroupKey, tuple[str, ...]] = {}
    if resuming:
        preapproved_ids: set[str] = set()
        for question in preapproved_originals or []:
            check_cancellation(cancel_check)
            key = question.type, question.difficulty
            if (
                delivered[key] < quota[key] and len(accepted) < requested
                and question.id not in preapproved_ids
                and _valid_preapproved(question, params, inventory)
            ):
                accepted.append(question)
                preapproved_ids.add(question.id)
                attempted_sources[key, question.id] = question
                delivered[key] += 1
                stats.solved += 1
                deduper.remember(question)
    pool = [] if resuming else first_pool
    initial_counts = delivered if resuming else Counter(
        (question.type, question.difficulty) for question in pool
    )
    for key, count in quota.items():
        if initial_counts[key] < count and not resuming:
            events[key]["首轮候选产出不足"] += 1
    candidate_rejections = stats.candidate_rejections

    def report(percent: int, stage: str) -> None:
        check_cancellation(cancel_check)
        if progress_cb:
            progress_cb(percent, stage)
        check_cancellation(cancel_check)

    def round_params(
        types: list[TypeCount], reasons: tuple[str, ...] = (),
        *, avoid: list[Question] | None = None,
    ) -> GenerateParams:
        return params.model_copy(update={
            "types": types, "existing_stems": exclusions, "refill_reasons": reasons,
            "existing_questions": params.existing_questions + [
                ExistingQuestion.model_construct(type=q.type, stem=q.stem, options=q.options)
                for q in (accepted[-12:] if avoid is None else avoid)
            ],
        })

    def remaining() -> dict[GroupKey, int]:
        return {key: count - delivered[key] for key, count in quota.items()
                if count > delivered[key]}

    def record_failure(kind: QuestionType, difficulty: Difficulty, reason: str) -> None:
        events[kind, difficulty][reason] += 1

    def type_counts(key: GroupKey, count: int) -> list[TypeCount]:
        kind, difficulty = key
        return [
            TypeCount(type=kind, difficulty=difficulty, count=min(100, count - offset))
            for offset in range(0, count, 100)
        ]

    def record_selection(
        question: Question, round_number: int, outcome: str, reason: str | None = None,
    ) -> None:
        with trace.question_round(round_number):
            trace.question_decision(
                "delivery", outcome, reason, candidate_id=question.id,
                kind=question.type.value, difficulty=question.difficulty.value,
            )

    for round_no in range(MAX_REFILL_ROUNDS + 1):
        percent = 78 + round_no * 5
        report(percent, "正在审核题目" if not round_no else f"正在审核第 {round_no} 轮补题")
        deficits = remaining()
        types = [item for key, count in deficits.items() for item in type_counts(key, count)]
        previous_rejections: dict[GroupKey, Counter[str]] = {}
        prefiltered_groups: set[GroupKey] = set()
        if pool:
            with trace.question_round(round_no):
                pending = []
                seen_sources: set[str] = set()
                for index, question in enumerate(pool):
                    check_cancellation(cancel_check)
                    key = question.type, question.difficulty
                    if original_mode and question.classification == "original":
                        identity = question.id or f"{round_no}:{index}"
                        source_key = key, identity
                        if identity in seen_sources or (
                            source_key in attempted_sources
                            and not _can_retry(source_rejections.get(source_key))
                        ):
                            continue
                        seen_sources.add(identity)
                        attempted_sources[source_key] = question
                    candidate_key = refill_candidate_key(question)
                    duplicate = (
                        "previously_rejected" if (
                            candidate_key in rejected_candidates
                            or candidate_key in difficulty_rejections.get(key, {})
                        ) else deduper.check_exact(question).reason
                    )
                    if duplicate is None:
                        pending.append(question)
                        continue
                    trace.question_decision(
                        "corpus_dedup", "rejected", duplicate, candidate_id=question.id,
                        kind=question.type.value, difficulty=question.difficulty.value, revision=0,
                    )
                    stats.duplicates += 1
                    stats.rejections.setdefault(key, Counter())["重复题目"] += 1
                    prefiltered_groups.add(key)
                    if (key, question.id) in attempted_sources:
                        source_rejections[key, question.id] = "重复题目"
                    prior_reason = candidate_rejections.get(question.id)
                    if question.id and prior_reason not in _REPLACE_CANDIDATE_REASONS:
                        candidate_rejections[question.id] = "重复题目"
                passed, current = (
                    review_fn(pending, round_params(types), list(exclusions))
                    if pending else ([], ReviewStats())
                )
            check_cancellation(cancel_check)
            stats.duplicates += current.duplicates
            stats.repaired += current.repaired
            stats.regenerated += current.regenerated
            stats.solved += current.solved
            candidate_rejections.update(current.candidate_rejections)
            nominees = {q.id: q for q in pending if q.id}
            for candidate_id, reason in current.candidate_rejections.items():
                nominee = nominees.get(candidate_id)
                if nominee is None:
                    continue
                key = nominee.type, nominee.difficulty
                source_key = key, candidate_id
                if source_key in attempted_sources:
                    source_rejections[source_key] = reason
                if reason in _DIFFICULTY_REJECTIONS:
                    difficulty_rejections.setdefault(key, {})[refill_candidate_key(nominee)] = nominee
                elif reason in _REPLACE_CANDIDATE_REASONS:
                    rejected_candidates[refill_candidate_key(nominee)] = nominee
            for key, reasons in current.rejections.items():
                stats.rejections.setdefault(key, Counter()).update(reasons)
                previous_rejections.setdefault(key, Counter()).update(reasons)
            for question in passed:
                key = question.type, question.difficulty
                source_key = key, question.id
                if source_key in attempted_sources:
                    source_rejections.pop(source_key, None)
                    candidate_rejections.pop(question.id, None)
                elif _can_retry(candidate_rejections.get(question.id)):
                    candidate_rejections.pop(question.id)
                if original_mode and question.classification not in (
                    ("original", "variant") if params.original_shortage_choice == "fill_with_variants"
                    else ("original",)
                ):
                    reason = "无法核对题目出处"
                    nominee = nominees.get(question.id, question)
                    rejected_candidates[refill_candidate_key(nominee)] = nominee
                    record_selection(question, round_no, "rejected", reason)
                    stats.rejections.setdefault(key, Counter())[reason] += 1
                    previous_rejections.setdefault(key, Counter())[reason] += 1
                    if question.id:
                        candidate_rejections[question.id] = reason
                    stats.solved = max(0, stats.solved - 1)
                    continue
                if delivered[key] >= quota[key] or len(accepted) >= requested:
                    record_selection(question, round_no, "skipped", "quota_filled")
                    continue
                with trace.question_round(round_no), trace.question_stage(
                    "finished_dedup", candidate_id=question.id, kind=question.type.value,
                    difficulty=question.difficulty.value,
                ) as observation:
                    duplicate = deduper.check(question)
                    if duplicate.duplicate:
                        observation.decision("rejected", duplicate.code)
                    else:
                        observation.decision(
                            "passed", duplicate.code if duplicate.code != "unique" else None,
                        )
                if duplicate.duplicate:
                    nominee = nominees.get(question.id, question)
                    rejected_candidates[refill_candidate_key(nominee)] = nominee
                    record_selection(question, round_no, "rejected", "duplicate")
                    stats.duplicates += 1
                    stats.solved = max(0, stats.solved - 1)
                    stats.rejections.setdefault(key, Counter())["重复题目"] += 1
                    previous_rejections.setdefault(key, Counter())["重复题目"] += 1
                    if question.id:
                        candidate_rejections[question.id] = "重复题目"
                        if source_key in attempted_sources:
                            source_rejections[source_key] = "重复题目"
                    continue
                record_selection(question, round_no, "selected")
                delivered[key] += 1
                accepted.append(question)
                deduper.remember(question)
        deficits = remaining()
        if (
            not deficits or len(accepted) >= requested or round_no == MAX_REFILL_ROUNDS
            or (resuming and params.original_shortage_choice == "original_only")
        ):
            break

        pool = []
        for key, count in deficits.items():
            round_number = round_no + 1

            def refill_progress(_percent: int, stage: str) -> None:
                report(percent + 2, f"第 {round_number} 轮补题 · {stage}")

            for item in type_counts(key, count):
                check_cancellation(cancel_check)
                with trace.question_round(round_number), trace.question_stage(
                    "refill", kind=key[0].value, difficulty=key[1].value,
                ) as observation:
                    failure: str | None = None

                    def generate(pending: GenerateParams, stems: list[str]) -> list[Question]:
                        nonlocal failure, variant_provider_error
                        try:
                            return gen_fn(pending, stems, refill_progress, record_failure)
                        except NeedConfirmError:
                            failure = "可用原题不足"
                        except llm.LLMError as exc:
                            failure = llm.friendly_error(exc)
                            if resuming and pending.variants_only and variant_provider_error is None:
                                variant_provider_error = exc
                        except (ValueError, QuestionOutputError):
                            failure = NO_USABLE_CANDIDATES
                        check_cancellation(cancel_check)
                        events[key][failure] += 1
                        return []

                    guidance = _refill_guidance(previous_rejections.get(key, Counter()))
                    if guidance:
                        last_review_guidance[key] = guidance
                    else:
                        guidance = last_review_guidance.get(key, ())
                        if not guidance and key in prefiltered_groups:
                            guidance = ("重复题目",)
                    prior = accepted if original_mode else accepted[-12:]
                    avoid = {refill_candidate_key(q): q for q in prior}
                    if original_mode:
                        for source_key, q in attempted_sources.items():
                            if (source_key[0] == key or
                                    source_rejections.get(source_key) not in _DIFFICULTY_REJECTIONS):
                                avoid[refill_candidate_key(q)] = q
                        for q in pool:
                            if q.classification == "original":
                                avoid[refill_candidate_key(q)] = q
                    avoid.update(rejected_candidates)
                    avoid.update(difficulty_rejections.get(key, {}))
                    refill_params = round_params([item], guidance, avoid=list(avoid.values()))
                    if original_mode:
                        refill_params = refill_params.model_copy(update={"original_refill": True})
                    fresh = [] if resuming else generate(refill_params, list(exclusions))
                    if inventory is None and isinstance(fresh, OriginalCandidates):
                        inventory = fresh
                    pool.extend(fresh)
                    fresh_count = len(fresh)
                    missing = item.count - fresh_count
                    if (
                        missing > 0 and original_mode
                        and params.original_shortage_choice == "fill_with_variants"
                    ):
                        variant_params = refill_params.model_copy(update={
                            "source_mode": "variant_data", "variants_only": True,
                            "types": [item.model_copy(update={"count": missing})],
                        })
                        variants = generate(variant_params, list(exclusions))
                        pool.extend(variants)
                        fresh_count += len(variants)
                        missing -= len(variants)
                    if missing > 0 and original_mode and not resuming:
                        retry_keys = [
                            source_key for source_key, q in attempted_sources.items()
                            if source_key[0] == key
                            and _can_retry(source_rejections.get(source_key))
                            and q not in pool
                        ]
                        retry_keys.sort(key=source_attempts.__getitem__)
                        for source_key in retry_keys[:missing]:
                            pool.append(attempted_sources[source_key])
                            source_attempts[source_key] += 1
                            missing -= 1
                    check_cancellation(cancel_check)
                    stats.regenerated += fresh_count
                    if failure:
                        observation.decision("failed", failure)
                    elif missing > 0:
                        events[key]["生成未返回候选题"] += 1
                        observation.decision("failed", "生成未返回候选题")
                    else:
                        observation.decision("passed")

    if not accepted and variant_provider_error is not None:
        check_cancellation(cancel_check)
        raise variant_provider_error

    report(98, "题目审核结束")
    groups = [
        GenerationReviewGroup(
            type=kind, difficulty=difficulty, requested=count,
            delivered=delivered[kind, difficulty], missing=count - delivered[kind, difficulty],
            rejections=dict(stats.rejections.get((kind, difficulty), {})),
            generation_events=dict(events[kind, difficulty]),
        )
        for (kind, difficulty), count in quota.items()
    ]
    if original_mode and params.original_shortage_choice is None and any(g.missing for g in groups):
        selected_ids = {q.id for q in accepted if q.id}
        attempted_locations = [
            q.provenance for q in attempted_sources.values() if q.provenance is not None
        ]
        availability = []
        for group in groups:
            items: list[OriginalPartialItem] = []
            reasons: Counter[str] = Counter(group.rejections)
            for source_key, q in attempted_sources.items():
                if source_key[0] != (group.type, group.difficulty):
                    continue
                reason = source_rejections.get(source_key)
                if reason is None and q.id not in selected_ids and q not in accepted:
                    reason = "未通过交付审核"
                items.append(OriginalPartialItem(
                    question_number=q.provenance.question_number if q.provenance else None,
                    excerpt=q.stem[:160], provenance=q.provenance, reason=reason,
                ))
            if inventory is not None:
                for exercise in inventory.partials:
                    if (exercise.kind in (group.type, None)
                            and exercise.item.provenance not in attempted_locations):
                        items.append(exercise.item)
                        if exercise.item.reason:
                            reasons[exercise.item.reason] += 1
            if group.missing and not reasons:
                if inventory is None:
                    reason = "符合审核要求的原题不足"
                elif inventory.has_source:
                    reason = "范围内可识别的原题不足"
                else:
                    reason = "所选文档没有已发布的原文"
                reasons[reason] = group.missing
            availability.append(OriginalAvailability(
                type=group.type, difficulty=group.difficulty, requested=group.requested,
                available=group.delivered, reasons=dict(reasons), items=items,
            ))
        raise NeedConfirmError.from_groups(params.scope, availability, approved_questions=accepted)
    return accepted, stats, groups
