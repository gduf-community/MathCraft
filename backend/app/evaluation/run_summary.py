"""Aggregate workflow results and the existing offline evaluation report."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from statistics import fmean

_CASE_KINDS = ("qa", "generation", "retrieval")
_RETRIEVAL_STAGES = ("dense", "sparse", "fused", "reranked")
_SCORE_STATUSES = ("scored", "skipped", "error")
_DELIVERY_COUNTS = ("requested", "delivered", "missing", "rejected")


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


def _delivery_summary(cases: list[dict[str, object]]) -> dict[str, object]:
    totals: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    gaps: list[dict[str, object]] = []
    for case in cases:
        if case.get("kind") != "generation":
            continue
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
    return {
        "groups": [
            {"type": question_type, "difficulty": difficulty,
             **{field: counts[field] for field in _DELIVERY_COUNTS}}
            for (question_type, difficulty), counts in sorted(totals.items())
        ],
        "gaps": gaps,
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
        "difficulty_comparisons": [
            {"legacy": legacy, "shadow": shadow, "count": count}
            for (legacy, shadow), count in sorted(difficulty.items())
        ],
        "dropped_events": dropped,
    }
