"""Aggregate workflow results and the existing offline evaluation report."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from statistics import fmean

_CASE_KINDS = ("qa", "generation", "retrieval")
_RETRIEVAL_STAGES = ("dense", "sparse", "fused", "reranked")
_SCORE_STATUSES = ("scored", "skipped", "error")
_DELIVERY_COUNTS = ("requested", "delivered", "missing", "rejected")


@dataclass
class _ChapterCounts:
    chapter: dict[str, object] | None
    requested: int = 0
    group_delivered: int = 0
    delivered: int = 0
    original: int = 0
    types: Counter[str] = field(default_factory=Counter)
    answer_complete: int = 0
    missing_classification: int = 0
    missing_type: int = 0
    missing_answer_evidence: int = 0
    incomplete_answers: int = 0

    def observe(self, question: dict[str, object]) -> None:
        self.delivered += 1
        question_type = question.get("type")
        if isinstance(question_type, str) and question_type:
            self.types[question_type] += 1
        else:
            self.missing_type += 1
        classification = question.get("classification")
        if classification == "original":
            self.original += 1
        elif classification not in ("variant", "innovative"):
            self.missing_classification += 1
        has_answer, has_analysis = question.get("has_answer"), question.get("has_analysis")
        if has_answer is True and has_analysis is True:
            self.answer_complete += 1
        elif has_answer is False or has_analysis is False:
            self.incomplete_answers += 1
        else:
            self.missing_answer_evidence += 1

    @property
    def original_ratio(self) -> float | None:
        if not self.delivered or self.missing_classification:
            return None
        return self.original / self.delivered

    @property
    def original_ratio_pass(self) -> bool | None:
        ratio = self.original_ratio
        return ratio <= 0.30 if ratio is not None else None

    @property
    def answers_present(self) -> bool | None:
        if self.incomplete_answers or not self.delivered:
            return False
        return None if self.missing_answer_evidence else True


def _type_coverage(
    counts: _ChapterCounts, required_types: dict[str, set[str]],
) -> dict[str, bool | None]:
    return {
        label: True if type_names.intersection(counts.types)
        else None if counts.missing_type else False
        for label, type_names in required_types.items()
    }


def _records(value: object) -> Iterator[dict[str, object]]:
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                yield item


def _workflow_summary(runs: list[dict[str, object]]) -> dict[str, object]:
    statuses = {kind: {"captured": 0, "failed": 0} for kind in _CASE_KINDS}
    failures: list[dict[str, object]] = []
    failed_by_code: Counter[str] = Counter()
    for run in runs:
        kind, status = run.get("kind"), run.get("status")
        if not isinstance(kind, str) or kind not in statuses:
            continue
        if status == "captured":
            statuses[kind]["captured"] += 1
        elif status == "failed":
            statuses[kind]["failed"] += 1
            failure = {key: run.get(key) for key in ("id", "kind", "code", "elapsed_ms")}
            for key in ("description", "stage_events"):
                if key in run:
                    failure[key] = run[key]
            failures.append(failure)
            code = run.get("code")
            if isinstance(code, str) and code:
                failed_by_code[code] += 1
    return {
        "total": len(runs),
        "captured": sum(counts["captured"] for counts in statuses.values()),
        "failed": len(failures),
        "by_kind": statuses,
        "failed_by_code": dict(failed_by_code),
        "failures": failures,
    }


def _generation_latency(
    runs: list[dict[str, object]], cases: list[dict[str, object]],
) -> dict[str, object]:
    """摊销整个对话工作负载的墙钟时间，包含失败和零交付轮次。"""
    deliveries = {
        case["id"]: len(questions)
        for case in cases if case.get("kind") == "generation"
        and isinstance(case.get("id"), str)
        and isinstance(questions := case.get("questions"), list)
    }
    elapsed_ms = delivered = measured = missing = zero_delivery = 0
    for run in runs:
        if run.get("kind") != "generation":
            continue
        elapsed = run.get("elapsed_ms")
        count = 0 if run.get("status") == "failed" else deliveries.get(run.get("id"))
        if type(elapsed) is not int or elapsed < 0 or count is None:
            missing += 1
            continue
        measured += 1
        elapsed_ms += elapsed
        delivered += count
        zero_delivery += count == 0
    average = elapsed_ms / (1000 * delivered) if delivered and not missing else None
    return {
        "measured_cases": measured, "unmeasured_cases": missing,
        "zero_delivery_cases": zero_delivery, "elapsed_ms": elapsed_ms,
        "delivered_questions": delivered, "seconds_per_question": average,
        "target_seconds": 90, "within_target": average <= 90 if average is not None else None,
    }


def _delivery_summary(cases: list[dict[str, object]]) -> dict[str, object]:
    totals: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    gaps: list[dict[str, object]] = []
    audits: list[dict[str, object]] = []
    required_types = {
        "填空": {"blank"}, "选择": {"single", "multiple"},
        "计算": {"compute"}, "证明": {"proof"},
    }
    for case in cases:
        if case.get("kind") != "generation":
            continue
        chapters: dict[str, _ChapterCounts] = {}

        def chapter_entry(value: object) -> _ChapterCounts:
            chapter = value if isinstance(value, dict) else {}
            chapter_id = chapter.get("id") if isinstance(chapter.get("id"), str) else None
            key = chapter_id or "__unspecified__"
            if key not in chapters:
                chapters[key] = _ChapterCounts(chapter=chapter or None)
            return chapters[key]

        for group in _records(case.get("groups")):
            question_type, difficulty = group.get("type"), group.get("difficulty")
            if not isinstance(question_type, str) or not isinstance(difficulty, str):
                continue
            counts = totals[question_type, difficulty]
            group_counts = {
                field: value for field in _DELIVERY_COUNTS
                if type(value := group.get(field)) is int
            }
            counts.update(group_counts)
            if group_counts.get("missing", 0) > 0:
                gaps.append({
                    "id": case.get("id"), "type": question_type, "difficulty": difficulty,
                    **group_counts,
                })
            chapter = chapter_entry(group.get("target_chapter"))
            chapter.requested += group_counts.get("requested", 0)
            chapter.group_delivered += group_counts.get("delivered", 0)

        delivered_questions = list(_records(case.get("questions")))
        overall = _ChapterCounts(chapter=None)
        for question in delivered_questions:
            chapter = chapter_entry(question.get("target_chapter"))
            chapter.observe(question)
            overall.observe(question)

        chapter_audits = []
        named_chapters = [
            value for key, value in chapters.items() if key != "__unspecified__"
        ]
        for value in sorted(
            chapters.values(),
            key=lambda item: str((item.chapter or {}).get("title", "")),
        ):
            delivered = value.delivered
            originals = value.original
            types = value.types
            type_coverage = _type_coverage(value, required_types)
            chapter_audits.append({
                "chapter": value.chapter, "requested": value.requested,
                "delivered": delivered, "original": originals,
                "original_ratio": value.original_ratio,
                "missing_classification_count": value.missing_classification,
                "minimum_five_pass": delivered >= 5,
                "original_ratio_pass": value.original_ratio_pass,
                "type_counts": dict(types), "required_type_coverage": type_coverage,
                "missing_type_count": value.missing_type,
                "answer_complete": value.answer_complete,
            })
        global_type_coverage = _type_coverage(overall, required_types)
        all_required_types_covered = (
            False if False in global_type_coverage.values()
            else None if None in global_type_coverage.values() else True
        )
        chapter_assignment_complete = bool(named_chapters) and "__unspecified__" not in chapters
        original_ratios_pass = (
            all(item.original_ratio_pass is True
                for item in named_chapters)
            if chapter_assignment_complete and not overall.missing_classification else None
        )
        minimums_pass = (
            all(item.delivered >= 5 for item in named_chapters)
            if chapter_assignment_complete else None
        )
        audits.append({
            "id": case.get("id"), "delivered": len(delivered_questions),
            "original": overall.original,
            "original_ratio": overall.original_ratio,
            "missing_classification_count": overall.missing_classification,
            "chapters": chapter_audits,
            "chapter_assignment_complete": chapter_assignment_complete,
            "minimum_five_per_chapter_pass": minimums_pass,
            "original_ratio_per_chapter_pass": original_ratios_pass,
            "required_type_coverage": global_type_coverage,
            "all_required_types_covered": all_required_types_covered,
            "missing_type_count": overall.missing_type,
            "answer_complete": overall.answer_complete,
            "missing_answer_evidence_count": overall.missing_answer_evidence,
            "all_answers_and_analyses_present": overall.answers_present,
        })
    return {
        "groups": [
            {"type": question_type, "difficulty": difficulty,
             **{field: counts[field] for field in _DELIVERY_COUNTS}}
            for (question_type, difficulty), counts in sorted(totals.items())
        ],
        "gaps": gaps,
        "criteria": {
            "minimum_per_chapter": 5, "maximum_original_ratio_per_chapter": 0.30,
            "required_types": list(required_types),
        },
        "case_audits": audits,
    }


def _retrieval_summary(cases: list[dict[str, object]]) -> dict[str, object]:
    stages: dict[str, list[dict[str, object]]] = {name: [] for name in _RETRIEVAL_STAGES}
    for case in cases:
        for invocation in _records(case.get("retrieval")):
            results = invocation.get("stages")
            if isinstance(results, dict):
                for name, scores in stages.items():
                    stage = results.get(name)
                    if isinstance(stage, dict):
                        scores.append(stage)

    summary: dict[str, object] = {}
    for name, scores in stages.items():
        recalls: list[float] = []
        reciprocal_ranks: list[float] = []
        for result in scores:
            recall, rank = result.get("recall"), result.get("reciprocal_rank")
            if isinstance(recall, (int, float)) and isinstance(rank, (int, float)):
                recalls.append(recall)
                reciprocal_ranks.append(rank)
        summary[name] = {
            "invocations": len(scores),
            "annotated": len(recalls),
            "mean_recall": fmean(recalls) if recalls else None,
            "mean_reciprocal_rank": fmean(reciprocal_ranks) if reciprocal_ranks else None,
        }
    return summary


def _deepeval_summary(cases: list[dict[str, object]]) -> dict[str, object]:
    results: dict[str, list[dict[str, object]]] = defaultdict(list)
    for case in cases:
        scored_items = [case] if case.get("kind") == "qa" else _records(case.get("questions"))
        for item in scored_items:
            scores = item.get("scores")
            if isinstance(scores, dict):
                for metric, result in scores.items():
                    if isinstance(metric, str) and isinstance(result, dict):
                        results[metric].append(result)

    summary: dict[str, object] = {}
    for metric, scores in sorted(results.items()):
        statuses: Counter[str] = Counter()
        values: list[float] = []
        for result in scores:
            status, score = result.get("status"), result.get("score")
            if isinstance(status, str):
                statuses[status] += 1
            if status == "scored" and isinstance(score, (int, float)):
                values.append(score)
        summary[metric] = {
            **{status: statuses[status] for status in _SCORE_STATUSES},
            "mean_score": fmean(values) if values else None,
        }
    return summary


def summarize_run(
    report: dict[str, object] | None, runs: list[dict[str, object]],
) -> dict[str, object]:
    """Summarize capture status, delivery, retrieval, and available judge scores."""
    cases = [
        case for case in _records(report.get("cases") if report is not None else None)
        if case.get("kind") in _CASE_KINDS
    ]
    return {
        "workflow": _workflow_summary(runs),
        "generation_latency": _generation_latency(runs, cases),
        "delivery": _delivery_summary(cases),
        "retrieval": _retrieval_summary(cases),
        "deepeval": _deepeval_summary(cases),
    }

def summarize_stages(stages: Path) -> dict[str, object]:
    """Summarize recorded review decisions, difficulty comparisons and refill events."""
    decisions: dict[str, Counter[str]] = defaultdict(Counter)
    reasons: Counter[str] = Counter()
    generation_events: Counter[str] = Counter()
    difficulty: Counter[tuple[str, str]] = Counter()
    refill_rounds: set[tuple[str, str, int]] = set()
    durations: dict[str, list[float]] = defaultdict(list)
    dropped = 0
    if stages.is_file():
        with stages.open(encoding="utf-8") as source:
            for line in source:
                row = json.loads(line)
                event = row["stage_event"]
                if event["event"] == "mathcraft.run_events_dropped":
                    dropped += event["count"]
                    continue
                stage = event["stage"]
                duration = event.get("duration_ms")
                if type(duration) in (int, float) and duration >= 0:
                    durations[stage].append(duration)
                if decision := event.get("decision"):
                    decisions[stage][decision] += 1
                if reason := event.get("reason_code"):
                    reasons[reason] += 1
                if stage == "summary":
                    generation_events.update(event.get("generation_events", {}))
                if stage == "final_acceptance" and "shadow_difficulty" in event:
                    difficulty[event["legacy_difficulty"], event["shadow_difficulty"]] += 1
                if round_no := event.get("refill_round"):
                    refill_rounds.add((row["case_id"], event["run_id"], round_no))
    return {
        "decisions": {stage: dict(values) for stage, values in sorted(decisions.items())},
        "reason_counts": dict(reasons),
        "generation_events": dict(generation_events),
        "refill_rounds_observed": len(refill_rounds),
        "stage_duration_ms": {
            stage: {"calls": len(times), "mean": round(fmean(times), 3), "max": max(times)}
            for stage, times in sorted(durations.items())
        },
        "difficulty_comparisons": [
            {"legacy": legacy, "shadow": shadow, "count": count}
            for (legacy, shadow), count in sorted(difficulty.items())
        ],
        "dropped_events": dropped,
    }
