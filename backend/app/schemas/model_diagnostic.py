"""Closed metadata contract for administrator-only model failure diagnostics."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

DiagnosticStage = Literal["planning", "candidate", "refill", "question_turn", "chat", "execution"]
DiagnosticKind = Literal[
    "model_error", "http", "timeout", "connection", "invalid_json", "context_limit",
    "candidate_schema", "no_candidates", "missing_key", "image_unsupported", "invalid_termination", "turn_budget_exceeded",
]
ProviderValue = Literal[
    "invalid_api_key", "insufficient_quota", "insufficient_balance", "rate_limit_exceeded",
    "context_length_exceeded", "invalid_request_error", "authentication_error",
    "rate_limit_error", "server_error", "invalid_value", "unsupported_parameter",
    "model_not_found", "messages", "model", "max_tokens", "response_format", "tools", "other",
]
FormatError = Literal[
    "truncated", "invalid_syntax", "top_level_non_object", "schema_mismatch", "empty_candidates",
]
Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{16}$", min_length=16, max_length=16)]
ShapeField = Literal["error", "message", "code", "type", "param", "content"]
ShapeType = Literal["object", "array", "string", "number", "boolean", "null"]


class ModelDiagnostic(BaseModel):
    """Only closed vocabularies, bounded numbers and fingerprints cross the SQL boundary."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: DiagnosticKind
    stage: DiagnosticStage | None = None
    client: Literal["sdk", "llm"] | None = None
    source: Literal["personal", "platform", "deployment"] | None = None
    model_ref: Fingerprint | None = None
    fallback: bool = False
    http_status: int | None = Field(default=None, ge=100, le=599)
    request_ref: Fingerprint | None = None
    provider_code: ProviderValue | None = None
    provider_type: ProviderValue | None = None
    provider_param: ProviderValue | None = None
    response_shape: dict[ShapeField, ShapeType] = Field(default_factory=dict)
    response_fragment: str | None = Field(default=None, max_length=96, pattern=r"^[{}\[\]:,*]*$")
    format_error: FormatError | None = None
    json_error_position: int | None = Field(default=None, ge=0)
    finish_reason: Literal["stop", "length", "tool_calls", "content_filter", "function_call"] | None = None


MAX_DIAGNOSTICS = 8


class RunDiagnostics(BaseModel):
    """Bounded sample of distinct observations plus the confirmed terminal model cause."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    observations: list[ModelDiagnostic] = Field(max_length=MAX_DIAGNOSTICS)
    terminal: ModelDiagnostic | None = None
    truncated: bool = False
