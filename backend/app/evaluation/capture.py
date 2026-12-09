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
    ConversationTurn,
    DeliveredQuestion,
    Delivery,
    DeliveryGroup,
    EvaluationCase,
    ExpectedTool,
    Material,
    Nomination,
    QAOutcome,
    QAResult,
    Retrieval,
    TraceSpan,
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
    _trajectory: list[TraceSpan] = field(default_factory=list, init=False, repr=False)
    _turns: list[ConversationTurn] = field(default_factory=list, init=False, repr=False)
    _open_turn: bool = field(default=False, init=False, repr=False)
    _turn_error: bool = field(default=False, init=False, repr=False)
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
        actual_output: str | None = None, expected_tools: list[ExpectedTool] | None = None,
    ) -> EvaluationCase:
        """Build the reviewed dataset case from a finished execution."""
        with self._lock:
            if self._delivery_error is not None:
                raise ValueError(self._delivery_error)
            if self._open_turn or self._turn_error:
                raise ValueError("conversation capture contains an unfinished turn")
            return EvaluationCase(
                id=case_id, kind=kind, input=input_text, approved_data=self.approved_data,
                expected_output=expected_output, expected_outcome=expected_outcome,
                relevant_chunk_ids=relevant_chunk_ids, qa=self._qa if kind == "qa" else None,
                retrieval=list(self._retrieval),
                nominations=list(self._nominations) if kind == "generation" else [],
                delivery=self._delivery if kind == "generation" else None,
                trajectory=[span.model_copy(deep=True) for span in self._trajectory],
                turns=[turn.model_copy(deep=True) for turn in self._turns],
                actual_output=actual_output, expected_tools=expected_tools,
            )

    @contextmanager
    def turn(self, content: str) -> Iterator["CapturedReply"]:
        """Associate one isolated application request and its visible reply with SDK evidence."""
        user = ConversationTurn(role="user", content=content)
        with self._lock:
            if self._closed or self._open_turn or _active.get() is not self:
                raise ValueError("turn requires the active capture and sequential requests")
            self._open_turn = True
            start = len(self._trajectory)
            self._turns.append(user)
        reply = CapturedReply()
        try:
            yield reply
            assistant = ConversationTurn(role="assistant", content=reply.content or "")
            with self._lock:
                assistant.span_ids = [
                    span.id for span in self._trajectory[start:]
                    if span.parent_id is None
                ]
                self._turns.append(assistant)
        except BaseException:
            with self._lock:
                self._turn_error = True
            raise
        finally:
            with self._lock:
                self._open_turn = False


@dataclass
class CapturedReply:
    """The caller supplies the actual user-visible reply after the request completes."""

    content: str | None = field(default=None, init=False)

    def reply(self, content: str) -> None:
        """Record exactly one non-empty assistant message."""
        if self.content is not None:
            raise ValueError("reply was already captured")
        self.content = ConversationTurn(role="assistant", content=content).content


_active: ContextVar[Capture | None] = ContextVar("offline_eval_capture", default=None)
_parent_span: ContextVar[str | None] = ContextVar("offline_eval_parent", default=None)


@contextmanager
def capture_case(*, approved_data: ApprovedData) -> Iterator[Capture]:
    """Explicitly enable capture around one isolated public or already redacted run."""
    if approved_data not in ("public", "redacted"):
        raise ValueError("evaluation capture requires public or redacted inputs")
    capture = Capture(approved_data)
    token = _active.set(capture)
    parent_token = _parent_span.set(None)
    try:
        yield capture
    finally:
        with capture._lock:
            capture._closed = True
        _active.reset(token)
        _parent_span.reset(parent_token)


def start_span(
    kind: Literal["agent", "llm", "tool"], name: str, input_text: str, *,
    call_id: str | None = None, image_count: int = 0,
) -> TraceSpan | None:
    """Append a span before execution, so failures retain their position in the trace."""
    capture = _active.get()
    if capture is None:
        return None
    with capture._lock:
        if capture._closed:
            return None
        parent_id = _parent_span.get()
        if parent_id is not None and any(
            parent.id == parent_id and parent.status != "incomplete"
            for parent in capture._trajectory
        ):
            return None
        span = TraceSpan(
            id=f"span-{len(capture._trajectory) + 1}", parent_id=parent_id,
            kind=kind, name=name, input=input_text, call_id=call_id, image_count=image_count,
        )
        capture._trajectory.append(span)
        return span


def finish_span(
    span: TraceSpan | None, output: str | None, *,
    status: Literal["completed", "error", "canceled"] = "completed", image_count: int = 0,
) -> None:
    """Update only the active capture; late worker results cannot mutate closed evidence."""
    capture = _active.get()
    if capture is not None and span is not None:
        with capture._lock:
            if not capture._closed and span.status not in ("error", "canceled"):
                span.output = output
                span.status = status
                span.image_count += image_count
                if status != "completed":
                    descendants = {span.id}
                    for child in capture._trajectory:
                        if child.parent_id in descendants:
                            descendants.add(child.id)
                            if child.status == "incomplete":
                                child.status = status


@contextmanager
def span_parent(span: TraceSpan) -> Iterator[None]:
    """Propagate nesting through asyncio tasks and copied worker contexts."""
    token = _parent_span.set(span.id)
    try:
        yield
    finally:
        _parent_span.reset(token)


def capture_enabled() -> bool:
    """Check the capture context before constructing text-bearing records."""
    capture = _active.get()
    if capture is None:
        return False
    with capture._lock:
        return not capture._closed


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
        type=question.type, difficulty=question.difficulty,
        target_chapter=question.target_chapter.model_copy(deep=True)
        if question.target_chapter else None,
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
                target_chapter=group.target_chapter.model_copy(deep=True)
                if group.target_chapter else None,
            ) for group in groups],
        ))
    except Exception:
        with capture._lock:
            if not capture._closed:
                capture._delivery_error = "delivery_capture_failed"
