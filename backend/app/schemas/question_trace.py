"""Contracts for question-generation trace reservations."""

from typing import Literal

from pydantic import BaseModel


class QuestionTraceSpan(BaseModel):
    """A metadata-only span; timestamps are Unix seconds."""

    id: str
    parent_id: str | None
    name: str
    status: Literal["running", "completed", "failed", "cancelled"]
    start_time: float
    end_time: float | None
    duration_ms: float | None
    details: dict[str, str | int | float | bool | None]


class QuestionTraceResponse(BaseModel):
    """Reservation status and its ordered spans."""

    trace_id: str
    session_id: str
    run_id: str | None
    status: Literal["armed", "running", "completed", "failed", "cancelled", "timed_out"]
    spans: list[QuestionTraceSpan]
    created_at: float
    updated_at: float
    expires_at: float
