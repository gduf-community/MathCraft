"""Versioned JSON contract shared by offline capture and evaluation."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from app.schemas.question import (
    ChapterReference, Difficulty, OptionItem, QuestionProvenance, QuestionType,
)

NominationOutcome = Literal["produced", "invalid_output", "filtered", "model_error"]
ApprovedData = Literal["public", "redacted"]
RerankOutcome = Literal["applied", "fallback", "skipped", "empty"]
CaseKind = Literal["qa", "generation", "agent", "conversation", "retrieval"]
QAOutcome = Literal["answered", "no_context", "refused", "invalid_output", "model_error"]
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Record(BaseModel):
    """Strictly bounded record shape for data sent to the offline runner."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Material(Record):
    """One text item supplied to the application model, in prompt order."""

    kind: Literal["chunk", "attachment", "source_exercise"]
    text: str
    chunk_id: str | None = None


class Retrieval(Record):
    """Visible chunk identifiers in the order returned by each retrieval stage."""

    source: Literal["simplified", "original"]
    source_version: str | None = None
    used_hyde: bool
    dense_failed: bool = False
    sparse_failed: bool = False
    rerank: RerankOutcome
    dense: list[str]
    sparse: list[str]
    fused: list[str]
    reranked: list[str]


class QAResult(Record):
    """Materials actually sent to QA and the outcome returned to its caller."""

    outcome: QAOutcome
    answer: str | None = None
    material: list[Material] = Field(default_factory=list)
    image_count: int = Field(default=0, ge=0)


class Candidate(Record):
    """Candidate identity and content needed to score generation or verify provenance."""

    id: str
    stem: str
    options: list[OptionItem]
    type: QuestionType | None = None
    difficulty: Difficulty | None = None
    target_chapter: ChapterReference | None = None
    classification: Literal["original", "variant", "innovative"] | None
    provenance: QuestionProvenance | None = None


class Nomination(Record):
    """One nomination attempt or a direct extraction of an original question."""

    method: Literal["model", "extraction", "template"]
    kind: str
    difficulty: str
    attempt: int = Field(ge=1)
    outcome: NominationOutcome
    material: list[Material]
    candidates: list[Candidate]
    skipped_candidate_ids: list[str] = Field(default_factory=list)
    source_provenance: QuestionProvenance | None = None


class DeliveredQuestion(Candidate):
    """Persisted question with its pre-persistence candidate identity."""

    candidate_id: str | None
    answer: str
    analysis: str


class DeliveryGroup(Record):
    """Aggregate reviewed delivery totals for a type and difficulty."""

    type: str
    difficulty: str
    requested: int
    delivered: int
    missing: int
    rejected: int
    target_chapter: ChapterReference | None = None


class Delivery(Record):
    """The delivery snapshot recorded after successful persistence."""

    questions: list[DeliveredQuestion]
    groups: list[DeliveryGroup] = Field(default_factory=list)


class TraceSpan(Record):
    """Ordered SDK evidence captured only inside an approved evaluation context."""

    id: NonEmpty
    parent_id: NonEmpty | None = None
    kind: Literal["agent", "llm", "tool"]
    name: NonEmpty
    input: str
    output: str | None = None
    status: Literal["incomplete", "completed", "error", "canceled"] = "incomplete"
    call_id: str | None = None
    image_count: int = Field(default=0, ge=0)


class ExpectedTool(Record):
    """An ordered expected tool invocation, with optional exact argument matching."""

    name: NonEmpty
    arguments: dict[str, JsonValue] | None = None


class ConversationTurn(Record):
    """A visible message, optionally linked to the SDK runs that produced its reply."""

    role: Literal["user", "assistant"]
    content: NonEmpty
    span_ids: list[NonEmpty] = Field(default_factory=list)


class EvaluationCase(Record):
    """One reviewed case from an isolated run, with optional reference labels."""

    id: NonEmpty
    kind: CaseKind
    approved_data: ApprovedData
    input: str
    expected_output: NonEmpty | None = None
    expected_outcome: QAOutcome | None = None
    relevant_chunk_ids: list[NonEmpty] | None = None
    retrieval: list[Retrieval] = Field(default_factory=list)
    qa: QAResult | None = None
    nominations: list[Nomination] = Field(default_factory=list)
    delivery: Delivery | None = None
    actual_output: NonEmpty | None = None
    trajectory: list[TraceSpan] = Field(default_factory=list)
    expected_tools: list[ExpectedTool] | None = None
    turns: list[ConversationTurn] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_evidence(self) -> "EvaluationCase":
        """Reject incomplete or mixed snapshots before invoking a judge."""
        seen: dict[str, TraceSpan] = {}
        for span in self.trajectory:
            if span.id in seen or (span.parent_id is not None and span.parent_id not in seen):
                raise ValueError("trajectory IDs must be unique and parents must precede children")
            if span.parent_id is None and span.kind != "agent":
                raise ValueError("trajectory roots must be agents")
            seen[span.id] = span
        for turn in self.turns:
            if any(key not in seen or seen[key].kind != "agent" for key in turn.span_ids):
                raise ValueError("conversation links must identify captured agents")
        if self.kind in ("agent", "conversation"):
            if self.qa is not None or self.delivery is not None or self.nominations:
                raise ValueError("agent and conversation cases cannot contain QA or delivery evidence")
            if self.expected_outcome is not None:
                raise ValueError("QA outcome labels require a QA case")
            if self.kind == "agent" and (not self.trajectory or self.actual_output is None):
                raise ValueError("agent case requires a trajectory and actual output")
            if self.kind == "conversation":
                if len(self.turns) < 4 or len(self.turns) % 2:
                    raise ValueError("conversation requires at least two completed exchanges")
                for index, turn in enumerate(self.turns):
                    if turn.role != ("user" if index % 2 == 0 else "assistant"):
                        raise ValueError("conversation roles must alternate from user to assistant")
            elif self.turns:
                raise ValueError("conversation turns require a conversation case")
            return self
        if self.turns or self.actual_output is not None or self.expected_tools is not None:
            raise ValueError("agent labels and conversation turns require their respective case kinds")
        if self.kind == "retrieval":
            if (
                not self.retrieval or self.qa is not None or self.delivery is not None
                or self.nominations
            ):
                raise ValueError("retrieval case requires only retrieval evidence")
            if self.expected_output is not None or self.expected_outcome is not None or self.trajectory:
                raise ValueError("retrieval case cannot contain answer references or SDK spans")
            return self
        if self.kind == "qa":
            if self.qa is None or self.nominations or self.delivery is not None:
                raise ValueError("QA case requires only QA evidence")
            if self.qa.outcome == "answered" and not self.qa.answer:
                raise ValueError("answered QA requires an answer")
        elif self.delivery is None or self.qa is not None or self.expected_outcome is not None:
            raise ValueError("generation case requires a committed delivery snapshot")
        return self


class EvaluationDataset(Record):
    """A versioned local file whose cases are explicitly approved for the judge."""

    version: Literal[1]
    cases: list[EvaluationCase] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_case_ids(self) -> "EvaluationDataset":
        """Prevent ambiguous case identifiers in the report."""
        ids = [case.id for case in self.cases]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate case IDs")
        return self
