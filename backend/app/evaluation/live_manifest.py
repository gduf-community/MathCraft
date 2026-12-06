"""Declare the workloads used to replay the live MathCraft pipeline."""

import re
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from app.evaluation.schema import ApprovedData, NonEmpty, Record
from app.schemas.question import SourceMode


class LiveCase(Record):
    """One search or an ordered sequence of chat turns in a dedicated session."""

    id: NonEmpty
    kind: Literal["retrieval", "qa", "generation"]
    document: NonEmpty
    message: NonEmpty = Field(max_length=2048)
    followups: list[NonEmpty] = Field(default_factory=list, max_length=4)
    source: Literal["original", "simplified"] = "simplified"
    source_mode: SourceMode | None = None
    relevant_text: list[NonEmpty] = Field(default_factory=list)
    expected_output: NonEmpty | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> "LiveCase":
        """Keep reference labels and input controls tied to their execution path."""
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", self.id):
            raise ValueError("case ID must use 1 to 80 ASCII letters, digits, _ or -")
        if self.kind != "generation" and (self.followups or self.source_mode is not None):
            raise ValueError("followups and source_mode require a generation case")
        if any(len(value) > 2048 for value in self.followups):
            raise ValueError("followup is too long")
        if self.kind != "retrieval" and (self.source != "simplified" or self.relevant_text):
            raise ValueError("source and relevant_text apply to direct retrieval cases")
        if self.kind == "retrieval" and (len(self.message) > 512 or self.expected_output):
            raise ValueError("direct query is too long or has an unsupported reference answer")
        return self


class LiveManifest(Record):
    """Version 1 manifest with reviewed documents and a fixed case order."""

    version: Literal[1]
    approved_data: ApprovedData
    documents: dict[NonEmpty, Path] = Field(min_length=1)
    cases: list[LiveCase] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_cases(self) -> "LiveManifest":
        """Resolve each case to an explicitly declared document."""
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case ID")
        if any(case.document not in self.documents for case in self.cases):
            raise ValueError("unknown case document")
        return self
