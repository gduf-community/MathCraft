"""Score reviewed MathCraft observations with explicit local or model-backed metrics."""

import json
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

from app.evaluation.schema import (
    ConversationTurn,
    EvaluationCase,
    EvaluationDataset,
    Material,
    TraceSpan,
)

Metric = Literal[
    "answer_relevancy", "faithfulness", "contextual_precision", "contextual_recall",
    "question_correctness", "answer_detailedness", "material_alignment",
    "task_completion", "step_efficiency", "turn_relevancy", "knowledge_retention",
    "conversation_completeness",
]


@dataclass(frozen=True)
class Sample:
    """The only fields sent to a judge, drawn from a validated dataset case."""

    input: str
    output: str
    context: tuple[str, ...]
    expected: str | None = None
    trajectory: tuple[TraceSpan, ...] = ()
    turns: tuple[ConversationTurn, ...] = ()


class Judge(Protocol):
    """Score one named metric independently of dataset and report storage."""

    def score(self, metric: Metric, sample: Sample) -> float:
        """Return the metric score on the unit interval."""
        ...


class NoValidVerdictsError(ValueError):
    """The judge produced no usable evidence from which to compute a score."""


class Score(TypedDict):
    """A metric result. Provider exception text is deliberately excluded."""

    status: Literal["scored", "error", "skipped"]
    score: float | None
    reason: str | None


def _score(judge: Judge | None, metric: Metric, sample: Sample) -> Score:
    if judge is None:
        return _skipped("judge_not_requested")
    try:
        score = judge.score(metric, sample)
        if not 0.0 <= score <= 1.0:
            raise ValueError("score outside unit interval")
    except NoValidVerdictsError:
        return _skipped("no_valid_verdicts")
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


def _qa_report(case: EvaluationCase, judge: Judge | None) -> dict[str, object]:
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


def _generation_report(case: EvaluationCase, judge: Judge | None) -> dict[str, object]:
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
            "type": question.type,
            "difficulty": question.difficulty,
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
            "type": question.type, "difficulty": question.difficulty,
            "target_chapter": question.target_chapter.model_dump()
            if question.target_chapter else None,
            "classification": question.classification, "nomination_captured": matched is not None,
            "has_answer": bool(question.answer.strip()),
            "has_analysis": bool(question.analysis.strip()),
            "has_original_provenance": has_original_source,
            "original_matches_extraction": matches_original,
            "math_verification": {"status": "not_run"},
            "scores": {
                "question_correctness": _score(judge, "question_correctness", sample),
                "answer_detailedness": _score(judge, "answer_detailedness", sample),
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


def _tool_correctness(case: EvaluationCase) -> Score:
    if case.expected_tools is None:
        return _skipped("no_expected_tools")
    if not case.trajectory:
        return _skipped("no_trajectory")
    actual = [span for span in case.trajectory if span.kind == "tool"]
    matches = len(actual) == len(case.expected_tools)
    for observed, expected in zip(actual, case.expected_tools):
        if observed.name != expected.name:
            matches = False
        if expected.arguments is not None:
            try:
                arguments = json.loads(observed.input)
                matches = matches and isinstance(arguments, dict) and (
                    json.dumps(arguments, sort_keys=True, allow_nan=False)
                    == json.dumps(expected.arguments, sort_keys=True, allow_nan=False)
                )
            except (ValueError, TypeError):
                matches = False
    return {"status": "scored", "score": float(matches), "reason": None}


def _agent_report(case: EvaluationCase, judge: Judge | None) -> dict[str, object]:
    statuses = {
        status: sum(span.status == status for span in case.trajectory)
        for status in ("incomplete", "completed", "error", "canceled")
    }
    outcome = next(
        (status for status in ("error", "canceled", "incomplete") if statuses[status]),
        "completed" if case.trajectory else "unavailable",
    )
    image_count = sum(span.image_count for span in case.trajectory)
    output = case.actual_output or (case.turns[-1].content if case.turns else "")
    sample = Sample(
        case.input, output, (), case.expected_output,
        trajectory=tuple(case.trajectory), turns=tuple(case.turns),
    )
    metrics: tuple[Metric, ...] = ("task_completion", "step_efficiency")
    if case.kind == "conversation":
        metrics += ("turn_relevancy", "knowledge_retention", "conversation_completeness")
    scores: dict[str, Score] = {"tool_correctness": _tool_correctness(case)}
    for metric in metrics:
        if image_count:
            result = _skipped("image_context_unavailable")
        elif case.trajectory and outcome != "completed":
            result = _skipped("trajectory_not_completed")
        elif metric in ("task_completion", "step_efficiency") and not case.trajectory:
            result = _skipped("no_trajectory")
        elif not output.strip():
            result = _skipped("no_answer")
        elif metric in ("turn_relevancy", "knowledge_retention", "conversation_completeness") and (
            len(case.turns) < 4
        ):
            result = _skipped("insufficient_turns")
        else:
            result = _score(judge, metric, sample)
        scores[metric] = result
    return {
        "outcome": outcome, "span_count": len(case.trajectory), "span_status_counts": statuses,
        "agent_count": sum(span.kind == "agent" for span in case.trajectory),
        "llm_count": sum(span.kind == "llm" for span in case.trajectory),
        "tool_count": sum(span.kind == "tool" for span in case.trajectory),
        "expected_tool_count": len(case.expected_tools) if case.expected_tools is not None else None,
        "turn_count": len(case.turns), "image_count": image_count, "scores": scores,
    }


def _case_report(case: EvaluationCase, judge: Judge | None) -> dict[str, object]:
    if case.kind == "retrieval":
        return {"id": case.id, "kind": case.kind, "retrieval": _retrieval_reports(case)}
    if case.kind in ("agent", "conversation"):
        return {"id": case.id, "kind": case.kind, **_agent_report(case, judge)}
    return {
        "id": case.id, "kind": case.kind, "retrieval": _retrieval_reports(case),
        **(_qa_report(case, judge) if case.kind == "qa" else _generation_report(case, judge)),
    }


def report_has_errors(value: object) -> bool:
    """Detect execution errors in nested metric results, including per-question scores."""
    if isinstance(value, dict):
        return value.get("status") == "error" or any(
            report_has_errors(item) for item in value.values()
        )
    if isinstance(value, list):
        return any(report_has_errors(item) for item in value)
    return False


def evaluate(dataset: EvaluationDataset, judge: Judge | None, judge_model: str | None) -> dict[str, object]:
    """Produce a JSON-ready report with no raw prompts, materials or answers."""
    return {"version": 1, "judge": judge_model, "cases": [
        _case_report(case, judge) for case in dataset.cases
    ]}
