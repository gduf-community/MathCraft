"""Metadata-only execution events emitted locally as JSON lines."""
import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING, ParamSpec, TypeVar
from uuid import uuid4

import httpx
from openai import DefaultAsyncHttpxClient, DefaultHttpxClient

from app.models.ops_run import RunErrorCode
from app.schemas.question import Difficulty
from app.services.generation_cancellation import GenerationCanceled

if TYPE_CHECKING:
    from httpx._client import UseClientDefault
    from httpx._types import AuthTypes

    from app.schemas.api import GenerationReviewGroup

logger = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")
_IDENTIFIER = re.compile(r"[a-zA-Z0-9_.:-]{1,100}\Z")
_EVENT_NAME = "mathcraft.run_stage"
_Error = str | None
_Value = str | int | float | list[str] | list[float] | dict[str, int] | None

_STAGES = frozenset({
    "planning", "nomination", "generation", "refill", "candidate_review", "independent_solve",
    "solution_completion", "repair", "re_review", "final_acceptance", "corpus_dedup",
    "finished_dedup", "delivery", "summary", "symbolic_solve", "retrieval", "answer",
    "difficulty_shadow", "condition_solve", "template_solve",
    "ai_judgment", "question_optimization", "lightweight_check", "final_repair",
})
_QUESTION_DECISIONS = frozenset({
    "formed", "passed", "rejected", "repaired", "failed", "selected", "skipped", "committed",
})
_REASON_CODES = {
    "题面缺陷": "invalid_stem",
    "题设不足": "insufficient_conditions",
    "命题为假": "false_proposition",
    "条件矛盾": "contradictory_conditions",
    "无法验证": "unverifiable",
    "答案不成立": "invalid_answer",
    "解析不成立": "invalid_explanation",
    "解析方法超出范围": "explanation_out_of_scope",
    "解析补全失败": "solution_completion_failed",
    "补全结论与答案冲突": "answer_conflict",
    "解析为空": "empty_explanation",
    "解析公式格式错误": "explanation_formula",
    "解析含草稿": "explanation_draft",
    "选项不合格": "invalid_options",
    "超出范围": "out_of_scope",
    "难度不符": "difficulty_mismatch",
    "难度偏低": "difficulty_too_low",
    "难度偏高": "difficulty_too_high",
    "难度待复核": "difficulty_unresolved",
    "原题选项缺失": "original_options_missing",
    "原题被改动": "original_changed",
    "重复题目": "duplicate",
    "原题选项缺失或无法与材料核对": "original_options_unverified",
    "生成未返回可用候选题": "no_usable_candidates",
    "生成未返回候选题": "refill_underproduced",
    "首轮候选产出不足": "initial_underproduced",
    "可用原题不足": "original_shortage",
}
_SAFE_REASON_CODES = frozenset(_REASON_CODES.values()) | {
    "wrong_type", "quota_filled", "invalid_output", "generation_underproduced",
    "legacy_stem", "exact_duplicate", "semantic_duplicate", "previously_rejected",
    "embedding_unavailable", "verdict_unavailable", "verdict_uncertain",
    "rerank_fallback", "rerank_skipped", "no_candidates",
    "no_context", "model_error", "refused",
}
_QUESTION_FAILURE_PRIORITY = (
    "protected_fields_changed", "independent_options_mismatch", "invalid_distractors",
    "answer_conflict", "explanation_formula", "explanation_draft", "empty_explanation",
    "missing_conclusion", "missing_evidence", "invalid_output",
    "symbolic_unsupported", "symbolic_timeout", "symbolic_error",
    "unverifiable_output", "model_timeout", "model_rate_limit", "model_auth", "model_balance",
    "model_error", "duplicate_check_failed",
)
_QUESTION_FAILURE_CODES = frozenset(_QUESTION_FAILURE_PRIORITY)
_SAFE_REASON_CODES |= _QUESTION_FAILURE_CODES
_REPAIR_MODES = frozenset({"explanation_only", "full"})
_QUESTION_TYPES = frozenset({"single", "multiple", "judge", "blank", "compute", "proof", "essay"})
_DIFFICULTIES = frozenset(tier.value for tier in Difficulty)
_CANDIDATE_ID = re.compile(r"(?:q-[a-f0-9]{10}|q_[a-f0-9]{16}|q-src-[a-f0-9]{32})\Z")

class _EventWriter:
    def __init__(self, capacity: int, sink: Callable[[str], None]) -> None:
        self.queue: Queue[dict[str, _Value]] = Queue(capacity)
        self.sink = sink
        self.stopping = Event()
        self.lock = Lock()
        self.dropped = 0
        self.thread = Thread(target=self._work, name="mathcraft-run-events", daemon=True)
        self.thread.start()

    def submit(self, fields: dict[str, _Value]) -> None:
        with self.lock:
            if self.stopping.is_set():
                return
            try:
                self.queue.put_nowait(fields)
            except Full:
                self.dropped += 1

    def _work(self) -> None:
        while not self.stopping.is_set() or not self.queue.empty():
            try:
                fields = self.queue.get(timeout=0.1)
            except Empty:
                continue
            self._write(fields)
        with self.lock:
            dropped = self.dropped
        if dropped:
            self._write({"event": "mathcraft.run_events_dropped", "count": dropped})

    def _write(self, fields: dict[str, _Value]) -> None:
        try:
            self.sink(json.dumps(fields, ensure_ascii=True, separators=(",", ":")))
        except Exception:
            # A broken sink must neither log its own exception nor affect the request.
            with self.lock:
                self.dropped += 1

    def close(self) -> None:
        with self.lock:
            self.stopping.set()
        self.thread.join(timeout=1.0)


_writer: _EventWriter | None = None


def _write_to_server_log(line: str) -> None:
    logger.info("%s", line)


def configure(*, capacity: int = 1024, sink: Callable[[str], None] | None = None) -> None:
    """Start the bounded background writer during application startup."""
    global _writer
    shutdown()
    if sink is None and not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    _writer = _EventWriter(capacity, sink if sink is not None else _write_to_server_log)


def shutdown() -> None:
    """Stop accepting events and allow a bounded drain."""
    global _writer
    writer, _writer = _writer, None
    if writer is not None:
        writer.close()


@dataclass
class _RunContext:
    entrypoint: str
    run_id: str | None = None
    error: RunErrorCode | None = None
    root_id: str = field(default_factory=lambda: uuid4().hex)


_run: ContextVar[_RunContext | None] = ContextVar("run_events_run", default=None)
_parent: ContextVar[str | None] = ContextVar("run_events_parent", default=None)
_refill_round: ContextVar[int] = ContextVar("run_events_round", default=0)


def bind_run_id(run_id: str) -> None:
    """Associate this execution with the ID chosen by the business entry point."""
    context = _run.get()
    if context is not None and _IDENTIFIER.fullmatch(run_id):
        context.run_id = run_id


def mark_run_error(run_id: str, code: RunErrorCode) -> None:
    """Attach a business failure handled within the current run."""
    context = _run.get()
    if context is not None and context.run_id == run_id:
        context.error = code


def current_run_id() -> str | None:
    """Read diagnostic context without using it to create a business run."""
    context = _run.get()
    return context.run_id if context is not None else None


@dataclass
class _Event:
    writer: _EventWriter
    fields: dict[str, _Value]
    started: float = field(default_factory=monotonic)

    def finish(self, error: _Error = None, *, incomplete: bool = False) -> None:
        self.fields.update({
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "duration_ms": round((monotonic() - self.started) * 1000, 3),
            "status": "error" if error else ("closed" if incomplete else "ok"),
        })
        if error:
            self.fields["error_code"] = error
        self.writer.submit(self.fields)


def _error_code(exc: BaseException) -> str:
    return "CANCELED" if isinstance(exc, GenerationCanceled) else "EXECUTION_ERROR"


def trace_run(entrypoint: str) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Isolate the diagnostic context of a synchronous business entry point."""
    def decorate(function: Callable[P, T]) -> Callable[P, T]:
        @wraps(function)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
            context = _RunContext(entrypoint)
            token = _run.set(context)
            parent = _parent.set(context.root_id)
            round_token = _refill_round.set(0)
            stage_token = _current_stage.set(None)
            started = monotonic()
            error = None
            try:
                return function(*args, **kwargs)
            except BaseException as exc:
                error = _error_code(exc)
                raise
            finally:
                _current_stage.reset(stage_token)
                _refill_round.reset(round_token)
                _parent.reset(parent)
                _run.reset(token)
                writer = _writer
                if writer is not None and context.run_id is not None:
                    _Event(writer, {
                        "event": _EVENT_NAME, "run_id": context.run_id, "entrypoint": entrypoint,
                        "stage": "run", "stage_id": context.root_id, "parent_stage_id": None,
                    }, started).finish(context.error or error)
        return wrapped
    return decorate


def _new_stage(stage: str) -> _Event | None:
    writer, context = _writer, _run.get()
    if writer is None or context is None or context.run_id is None:
        return None
    return _Event(writer, {
        "event": _EVENT_NAME, "run_id": context.run_id, "entrypoint": context.entrypoint,
        "stage": stage, "stage_id": uuid4().hex, "parent_stage_id": _parent.get(),
        "refill_round": _refill_round.get(),
    })

def _reason_code(reason: str) -> str:
    if reason in _SAFE_REASON_CODES:
        return reason
    if reason in _REASON_CODES:
        return _REASON_CODES[reason]
    from app.services.rag.llm import model_error_trace_code

    return model_error_trace_code(reason)


@dataclass
class QuestionStage:
    """Collect allowlisted metadata about a stage for the local event sink."""

    event: _Event | None
    _failures: set[str] = field(default_factory=set)
    _lock: Lock = field(default_factory=Lock)

    def decision(
        self, outcome: str, reason: str | None = None, *, prefer_failure: bool = False,
    ) -> None:
        """Record a known business outcome and reason code."""
        if self.event is None or outcome not in _QUESTION_DECISIONS:
            return
        self.event.fields["decision"] = outcome
        code = _reason_code(reason) if reason is not None else None
        with self._lock:
            if prefer_failure or (outcome in {"failed", "rejected"} and code in {
                None, "unverifiable", "solution_completion_failed",
            }):
                code = next((item for item in _QUESTION_FAILURE_PRIORITY if item in self._failures), code)
        if code is not None:
            self.event.fields["reason_code"] = code

    def generation_counts(self, requested: int, produced: int) -> None:
        """Record the number of candidates requested and returned."""
        if self.event is not None:
            self.event.fields.update(requested=requested, produced=produced)

    def retrieval_counts(self, *, dense: int, sparse: int, fused: int, reranked: int) -> None:
        """Record how many candidates survived each retrieval step."""
        if self.event is not None:
            self.event.fields.update(dense=dense, sparse=sparse, fused=fused, reranked=reranked)


_current_stage: ContextVar[QuestionStage | None] = ContextVar("run_events_stage", default=None)
_NOOP_STAGE = QuestionStage(None)


@contextmanager
def question_round(round_number: int) -> Iterator[None]:
    """Bind the refill round for all stages and their workers."""
    token = _refill_round.set(round_number)
    try:
        yield
    finally:
        _refill_round.reset(token)


@contextmanager
def question_stage(
    stage: str, *, candidate_id: str | None = None, kind: str | None = None,
    difficulty: str | None = None, revision: int | None = None, repair_mode: str | None = None,
) -> Iterator[QuestionStage]:
    """Emit one completed stage and parent child stages and model calls."""
    event = _new_stage(stage) if stage in _STAGES else None
    if event is None:
        yield _NOOP_STAGE
        return
    if candidate_id is None:
        candidate_id = _stage_candidate()
    if candidate_id is not None and _CANDIDATE_ID.fullmatch(candidate_id):
        event.fields["candidate_id"] = candidate_id
    if kind in _QUESTION_TYPES:
        event.fields["question_type"] = kind
    if difficulty in _DIFFICULTIES:
        event.fields["target_difficulty"] = difficulty
    if revision in (0, 1):
        event.fields["revision"] = revision
    if stage == "repair" and repair_mode in _REPAIR_MODES:
        event.fields["repair_mode"] = repair_mode
    parent = _parent.set(str(event.fields["stage_id"]))
    observation = QuestionStage(event)
    token = _current_stage.set(observation)
    error = None
    try:
        yield observation
    except BaseException as exc:
        error = _error_code(exc)
        raise
    finally:
        _current_stage.reset(token)
        _parent.reset(parent)
        with observation._lock:
            if observation._failures:
                event.fields["failure_codes"] = sorted(observation._failures)
        event.finish(error)


def record_difficulty_comparison(
    *, legacy_tier: str, legacy_total: float | None, shadow_tier: str, version: str,
    judge_totals: Sequence[float],
) -> None:
    """保存最终验收阶段的新旧档位及四维评分元数据。"""
    stage = _current_stage.get()
    if stage is None or stage.event is None or stage.event.fields["stage"] != "final_acceptance":
        return
    if (
        legacy_tier not in _DIFFICULTIES | {"待复核"}
        or shadow_tier not in _DIFFICULTIES | {"待复核", "不可用"}
        or not _IDENTIFIER.fullmatch(version)
    ):
        return
    stage.event.fields.update(
        legacy_difficulty=legacy_tier,
        legacy_difficulty_score=legacy_total,
        legacy_judge_totals=list(judge_totals),
        shadow_difficulty=shadow_tier,
        shadow_difficulty_version=version,
    )


def record_question_failure(code: str) -> None:
    """Attach an allowlisted failure to the current diagnostic stage."""
    if code in _QUESTION_FAILURE_CODES and (stage := _current_stage.get()) is not None:
        with stage._lock:
            stage._failures.add(code)


def question_decision(
    stage: str, outcome: str, reason: str | None = None, *,
    candidate_id: str | None = None, kind: str | None = None, difficulty: str | None = None,
    revision: int | None = None,
) -> None:
    """Emit a stage for a decision without an ongoing operation."""
    with question_stage(
        stage, candidate_id=candidate_id, kind=kind, difficulty=difficulty, revision=revision,
    ) as observation:
        observation.decision(outcome, reason)


def record_question_delivery(groups: "Sequence[GenerationReviewGroup]") -> None:
    """Emit the group totals after the business result commits."""
    for group in groups:
        with question_stage(
            "summary", kind=group.type.value, difficulty=group.difficulty.value,
        ) as observation:
            if observation.event is None:
                continue
            observation.decision("committed")
            observation.event.fields.update(
                requested=group.requested, delivered=group.delivered, missing=group.missing,
            )
            for category, counts in (
                ("rejections", group.rejections), ("generation_events", group.generation_events),
            ):
                merged: Counter[str] = Counter()
                for reason, count in counts.items():
                    merged[_reason_code(reason)] += count
                observation.event.fields[category] = dict(merged)


class TracingThreadPoolExecutor(ThreadPoolExecutor):
    """Carry a separate copy of all context variables into each worker."""

    def submit(self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> Future[T]:
        """Submit one operation with the submitting context."""
        return super().submit(copy_context().run, fn, *args, **kwargs)


def _end(event: _Event | None, error: _Error = None, *, incomplete: bool = False) -> None:
    if event is not None:
        event.finish(error, incomplete=incomplete)


def _stage_candidate() -> str | None:
    stage = _current_stage.get()
    if stage is not None and stage.event is not None:
        value = stage.event.fields.get("candidate_id")
        if isinstance(value, str):
            return value
    return None


def _usage_counts(usage: object) -> dict[str, int]:
    counts = {}
    for provider_field, name in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"),
                        ("total_tokens", "total_tokens")):
        value = usage.get(provider_field) if isinstance(usage, dict) else getattr(usage, provider_field, None)
        if type(value) is int and 0 <= value < 2**63:
            counts[name] = value
    return counts


def _buffered_usage(span: _Event, response: httpx.Response) -> None:
    if response.is_success and response.is_stream_consumed:
        try:
            data = response.json()
        except (ValueError, RecursionError, httpx.ResponseNotRead):
            return
        if isinstance(data, dict):
            span.fields.update(_usage_counts(data.get("usage")))


def record_stream_usage(response: object, usage: object) -> None:
    """Attach only provider-reported integer counts from a decoded SDK chunk."""
    if isinstance(response, httpx.Response):
        span = response.extensions.get("mathcraft_usage_event")
        if isinstance(span, _Event):
            span.fields.update(_usage_counts(usage))


def _model_span(model: str) -> _Event | None:
    event = _new_stage("model_call")
    if event is not None:
        candidate = _stage_candidate()
        if candidate is not None:
            event.fields["candidate_id"] = candidate
        event.fields["model"] = model if _IDENTIFIER.fullmatch(model) else "unknown"
    return event


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, inner: httpx.SyncByteStream, span: _Event, status: int) -> None:
        self.inner, self.span, self.status = inner, span, status
        self.finished = False
        self.lock = Lock()

    def _finish(self, error: str | None, *, incomplete: bool = False) -> None:
        with self.lock:
            if not self.finished:
                self.finished = True
                _end(self.span, error, incomplete=incomplete)

    def __iter__(self) -> Iterator[bytes]:
        try:
            yield from self.inner
        except BaseException:
            self._finish("STREAM_INTERRUPTED")
            raise
        else:
            self._finish("HTTP_ERROR" if self.status >= 400 else None)

    def close(self) -> None:
        try:
            self.inner.close()
        finally:
            # SDKs also close healthy SSE responses at [DONE], before HTTP EOF.
            # A transport-level close alone cannot establish success or cancellation.
            error = "HTTP_ERROR" if self.status >= 400 else None
            self._finish(error, incomplete=error is None)


class MetadataClient(DefaultHttpxClient):
    """Observe requests while preserving SDK proxy, redirect and connection defaults."""

    def __init__(self, model: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self.model = model
        super().__init__(transport=transport)

    def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: "AuthTypes | UseClientDefault | None" = httpx.USE_CLIENT_DEFAULT,
        follow_redirects: "bool | UseClientDefault" = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        """Keep streaming responses open until consumed or explicitly closed."""
        span = (_model_span(self.model) if request.method == "POST"
                and request.url.path.endswith("/chat/completions") else None)
        try:
            response = super().send(
                request, stream=stream, auth=auth, follow_redirects=follow_redirects,
            )
        except BaseException as exc:
            _end(span, "TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "REQUEST_ERROR")
            raise
        if span:
            try:
                span.fields["http_status"] = response.status_code
                if response.is_stream_consumed:
                    _buffered_usage(span, response)
                    _end(span, "HTTP_ERROR" if response.status_code >= 400 else None)
                else:
                    assert isinstance(response.stream, httpx.SyncByteStream)
                    response.extensions["mathcraft_usage_event"] = span
                    response.stream = _ResponseStream(response.stream, span, response.status_code)
            except Exception:
                _end(span, "TRACING_ERROR")
        return response


agent_usage: ContextVar[dict[str, int] | None] = ContextVar("agent_usage", default=None)


def _provider_counts(response: httpx.Response) -> dict[str, int]:
    """Keep absent counts distinct from SDK-generated zeros, including cache hits."""
    if not response.is_stream_consumed:
        return {}
    try:
        data = response.json()
    except (ValueError, RecursionError, httpx.ResponseNotRead):
        return {}
    usage = data.get("usage") if isinstance(data, dict) else None
    counts = _usage_counts(usage)
    if isinstance(usage, dict):
        details = usage.get("prompt_tokens_details")
        cached = usage.get("prompt_cache_hit_tokens")
        if cached is None and isinstance(details, dict):
            cached = details.get("cached_tokens")
        if type(cached) is int and cached >= 0:
            counts["prompt_cache_hit_tokens"] = cached
    return counts


class AgentMetadataClient(DefaultAsyncHttpxClient):
    """Record timings of the agent runner's non-streaming chat completions."""

    def __init__(self, model: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__(transport=transport)
        self.model = model

    async def send(
        self, request: httpx.Request, *, stream: bool = False,
        auth: "AuthTypes | UseClientDefault | None" = httpx.USE_CLIENT_DEFAULT,
        follow_redirects: "bool | UseClientDefault" = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        span = _model_span(self.model) if request.url.path.endswith("/chat/completions") else None
        try:
            response = await super().send(request, stream=stream, auth=auth,
                                          follow_redirects=follow_redirects)
        except BaseException as exc:
            _end(span, "TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "REQUEST_ERROR")
            raise
        counts = _provider_counts(response)
        agent_usage.set(counts)
        if span:
            span.fields["http_status"] = response.status_code
            if response.is_success:
                for key in ("input_tokens", "output_tokens", "total_tokens"):
                    if key in counts:
                        span.fields[key] = counts[key]
            _end(span, "HTTP_ERROR" if response.is_error else None)
        return response
