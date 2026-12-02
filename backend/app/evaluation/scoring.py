"""Score reviewed MathCraft observations with explicit local or model-backed metrics."""

import json
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

from app.evaluation.schema import EvaluationCase, EvaluationDataset, Material

Metric = Literal[
    "answer_relevancy", "faithfulness", "contextual_precision", "contextual_recall",
    "question_correctness", "material_alignment",
]


@dataclass(frozen=True)
class Sample:
    """The only fields sent to a judge, drawn from a validated dataset case."""

    input: str
    output: str
    context: tuple[str, ...]
    expected: str | None = None


class Judge(Protocol):
    """Score one named metric independently of dataset and report storage."""

    def score(self, metric: Metric, sample: Sample) -> float:
        """Return the metric score on the unit interval."""
        ...


class Score(TypedDict):
    """A metric result. Provider exception text is deliberately excluded."""

    status: Literal["scored", "error", "skipped"]
    score: float | None
    reason: str | None


def _score(judge: Judge, metric: Metric, sample: Sample) -> Score:
    try:
        score = judge.score(metric, sample)
        if not 0.0 <= score <= 1.0:
            raise ValueError("score outside unit interval")
    except Exception:
        return {"status": "error", "score": None, "reason": "judge_failed"}
    return {"status": "scored", "score": score, "reason": None}


def _skipped(reason: str) -> Score:
    return {"status": "skipped", "score": None, "reason": reason}


def _context(material: list[Material]) -> tuple[str, ...]:
    return tuple(item.text for item in material if item.text.strip())


def _retrieval_reports(case: EvaluationCase) -> list[dict[str, object]]:
    relevant_ids = set(case.relevant_chunk_ids or ())
    reports: list[dict[str, object]] = []
    for invocation in case.retrieval:
        stages: dict[str, object] = {}
        for name in ("dense", "sparse", "fused", "reranked"):
            ids = getattr(invocation, name)
            hits = relevant_ids.intersection(ids)
            stages[name] = {
                "chunk_ids": ids,
                "recall": len(hits) / len(relevant_ids) if relevant_ids else None,
                "reciprocal_rank": next(
                    (1 / rank for rank, key in enumerate(ids, 1) if key in relevant_ids), 0.0,
                ) if relevant_ids else None,
            }
        reports.append({
            "source": invocation.source, "source_version": invocation.source_version,
            "used_hyde": invocation.used_hyde, "dense_failed": invocation.dense_failed,
            "sparse_failed": invocation.sparse_failed, "rerank": invocation.rerank,
            "stages": stages,
        })
    return reports


def _qa_report(case: EvaluationCase, judge: Judge) -> dict[str, object]:
    assert case.qa is not None
    qa = case.qa
    context = _context(qa.material)
    sample = Sample(case.input, qa.answer or "", context, case.expected_output)
    scores: dict[str, Score] = {}
    metrics: tuple[Metric, ...] = (
        "answer_relevancy", "faithfulness", "contextual_precision", "contextual_recall",
    )
    for metric in metrics:
        if qa.image_count:
            result = _skipped("image_context_unavailable")
        elif metric in ("answer_relevancy", "faithfulness") and qa.outcome != "answered":
            result = _skipped("no_answer")
        elif metric != "answer_relevancy" and not context:
            result = _skipped("no_material")
        elif metric in ("contextual_precision", "contextual_recall") and not sample.expected:
            result = _skipped("no_reference_answer")
        else:
            result = _score(judge, metric, sample)
        scores[metric] = result
    return {
        "outcome": qa.outcome, "expected_outcome": case.expected_outcome,
        "outcome_matches": (
            qa.outcome == case.expected_outcome if case.expected_outcome is not None else None
        ),
        "model_chunk_ids": [part.chunk_id for part in qa.material if part.kind == "chunk"],
        "attachment_count": sum(part.kind == "attachment" for part in qa.material),
        "image_count": qa.image_count, "scores": scores,
    }


def _generation_report(case: EvaluationCase, judge: Judge) -> dict[str, object]:
    assert case.delivery is not None
    candidates = {
        candidate.id: (nomination, candidate)
        for nomination in case.nominations for candidate in nomination.candidates
    }
    questions = []
    for question in case.delivery.questions:
        matched = candidates.get(question.candidate_id) if question.candidate_id else None
        context = _context(matched[0].material) if matched else ()
        sample = Sample(case.input, json.dumps({
            "stem": question.stem, "options": [option.model_dump() for option in question.options],
            "answer": question.answer, "analysis": question.analysis,
        }, ensure_ascii=False), context, case.expected_output)
        has_original_source = (
            question.provenance is not None and question.provenance.source_role == "original"
            and bool(question.provenance.chunk_ids)
        )
        matches_original = None
        if question.classification == "original" and matched:
            nomination, candidate = matched
            matches_original = (
                nomination.method == "extraction"
                and question.stem == candidate.stem
                and question.options == candidate.options
                and question.provenance == nomination.source_provenance
            )
        questions.append({
            "candidate_id": question.candidate_id, "question_id": question.id,
            "classification": question.classification, "nomination_captured": matched is not None,
            "has_original_provenance": has_original_source,
            "original_matches_extraction": matches_original,
            "math_verification": {"status": "not_run"},
            "scores": {
                "question_correctness": _score(judge, "question_correctness", sample),
                "material_alignment": (
                    _score(judge, "material_alignment", sample) if context
                    else _skipped("no_captured_nomination_material")
                ),
            },
        })
    return {
        "groups": [group.model_dump() for group in case.delivery.groups],
        "nominations": [{
            "method": event.method, "kind": event.kind, "difficulty": event.difficulty,
            "attempt": event.attempt, "outcome": event.outcome,
            "candidate_ids": [candidate.id for candidate in event.candidates],
            "skipped_candidate_ids": event.skipped_candidate_ids,
            "material_chunk_ids": [part.chunk_id for part in event.material if part.kind == "chunk"],
            "source_chunk_ids": event.source_provenance.chunk_ids if event.source_provenance else [],
        } for event in case.nominations],
        "questions": questions,
    }


def evaluate(dataset: EvaluationDataset, judge: Judge, judge_model: str) -> dict[str, object]:
    """Produce a JSON-ready report with no raw prompts, materials or answers."""
    return {"version": 1, "judge": judge_model, "cases": [{
        "id": case.id, "kind": case.kind, "retrieval": _retrieval_reports(case),
        **(_qa_report(case, judge) if case.kind == "qa" else _generation_report(case, judge)),
    } for case in dataset.cases]}
