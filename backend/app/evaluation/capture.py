"""In-memory capture for caller-approved, isolated evaluation runs."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import TYPE_CHECKING, Literal

from app.evaluation.schema import (
    ApprovedData,
    Candidate,
    CaseKind,
    DeliveredQuestion,
    Delivery,
    DeliveryGroup,
    EvaluationCase,
    Material,
    Nomination,
    QAOutcome,
    QAResult,
    Retrieval,
)

if TYPE_CHECKING:
    from app.schemas.api import GenerationReviewGroup
    from app.schemas.question import Question


@dataclass
class Capture:
    """Accumulate evidence in the current context, including propagated worker contexts."""

    approved_data: ApprovedData
    _qa: QAResult | None = field(default=None, init=False, repr=False)
    _retrieval: list[Retrieval] = field(default_factory=list, init=False, repr=False)
    _nominations: list[Nomination] = field(default_factory=list, init=False, repr=False)
    _delivery: Delivery | None = field(default=None, init=False, repr=False)
    _delivery_error: Literal["delivery_capture_failed"] | None = field(
        default=None, init=False, repr=False,
    )
    _closed: bool = field(default=False, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def _record(self, event: QAResult | Retrieval | Nomination | Delivery) -> None:
        with self._lock:
            if self._closed:
                return
            if isinstance(event, QAResult):
                self._qa = event
            elif isinstance(event, Retrieval):
                self._retrieval.append(event)
            elif isinstance(event, Nomination):
                self._nominations.append(event)
            else:
                self._delivery = event

    def case(
        self, case_id: str, kind: CaseKind, input_text: str, *,
        expected_output: str | None = None, expected_outcome: QAOutcome | None = None,
        relevant_chunk_ids: list[str] | None = None,
    ) -> EvaluationCase:
        """Build the reviewed dataset case from a finished execution."""
        with self._lock:
            if self._delivery_error is not None:
                raise ValueError(self._delivery_error)
            return EvaluationCase(
                id=case_id, kind=kind, input=input_text, approved_data=self.approved_data,
                expected_output=expected_output, expected_outcome=expected_outcome,
                relevant_chunk_ids=relevant_chunk_ids, qa=self._qa,
                retrieval=list(self._retrieval), nominations=list(self._nominations),
                delivery=self._delivery,
            )


_active: ContextVar[Capture | None] = ContextVar("offline_eval_capture", default=None)


@contextmanager
def capture_case(*, approved_data: ApprovedData) -> Iterator[Capture]:
    """Explicitly enable capture around one isolated public or already redacted run."""
    if approved_data not in ("public", "redacted"):
        raise ValueError("evaluation capture requires public or redacted inputs")
    capture = Capture(approved_data)
    token = _active.set(capture)
    try:
        yield capture
    finally:
        with capture._lock:
            capture._closed = True
        _active.reset(token)


def capture_enabled() -> bool:
    """Check the capture context before constructing text-bearing records."""
    return _active.get() is not None


def record(event: QAResult | Retrieval | Nomination) -> None:
    """Save one observation to the current offline capture, if present."""
    if (capture := _active.get()) is not None:
        capture._record(event)


def chunk_material(chunk: dict[str, object], text: str) -> Material:
    """Pair the exact rendered prompt segment with its chunk identifier."""
    chunk_id = chunk.get("chunk_id")
    return Material(kind="chunk", text=text, chunk_id=chunk_id if isinstance(chunk_id, str) else None)


def candidate_snapshot(question: "Question") -> Candidate:
    """Detach evaluation evidence from the mutable business question."""
    return Candidate(
        id=question.id, stem=question.stem,
        options=[option.model_copy(deep=True) for option in question.options],
        classification=question.classification,
        provenance=question.provenance.model_copy(deep=True) if question.provenance else None,
    )


def capture_delivery(
    candidate_ids: Sequence[str | None], questions: Sequence["Question"], *,
    groups: Sequence["GenerationReviewGroup"] = (),
) -> None:
    """Map reviewed candidate IDs to persisted IDs after the business commit succeeds."""
    capture = _active.get()
    if capture is None:
        return
    try:
        captured = [
            DeliveredQuestion(
                **candidate_snapshot(question).model_dump(), candidate_id=candidate_id or None,
                answer=question.answer, analysis=question.analysis,
            )
            for candidate_id, question in zip(candidate_ids, questions, strict=True)
        ]
        capture._record(Delivery(
            questions=captured,
            groups=[DeliveryGroup(
                type=group.type.value, difficulty=group.difficulty.value, requested=group.requested,
                delivered=group.delivered, missing=group.missing, rejected=sum(group.rejections.values()),
            ) for group in groups],
        ))
    except Exception:
        with capture._lock:
            if not capture._closed:
                capture._delivery_error = "delivery_capture_failed"
