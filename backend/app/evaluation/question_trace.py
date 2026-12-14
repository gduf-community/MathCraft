"""Metadata-only native DeepEval traces for explicitly reserved sessions."""

import asyncio
import logging
import math
import os
import re
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from importlib import import_module
from threading import Condition, RLock, Thread
from time import monotonic, time
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from app.services.generation_cancellation import GenerationCanceled

if TYPE_CHECKING:
    from deepeval.tracing.types import BaseSpan

Status = Literal["running", "completed", "failed", "cancelled"]
_IDENTIFIER = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}\Z")
_SENSITIVE = re.compile(r"secret|token|password|key|prompt|input|output|content|text|answer", re.I)
_TOKEN_COUNTS = frozenset({"input_tokens", "output_tokens", "total_tokens", "token_count"})
_ENUM_KEYS = frozenset({"result", "status", "outcome", "mode", "reason", "stage", "tool",
                        "type", "difficulty", "decision", "source", "rerank",
                        "delivery_status", "delivery_reason", "error_code"})
_LOCAL_ID = re.compile(
    r"(?:q-[a-f0-9]{10}|q_[a-f0-9]{16}|q-src-[a-f0-9]{32}|"
    r"[a-f0-9]{8}-[a-f0-9-]{27,28}|[a-f0-9]{32})\Z"
)
_BATCH_ID = re.compile(r"batch_[a-f0-9]{16}\Z")
_MAX_SPANS = 200
_MAX_PENDING = 128
_pending: OrderedDict[tuple[str, str], tuple[Status, list[dict]]] = OrderedDict()
_reserved: set[tuple[str, str]] = set()
_condition = Condition()
_worker_started = False
_logger = logging.getLogger(__name__)


def _disable_telemetry() -> None:
    os.environ.update({"DEEPEVAL_TELEMETRY_OPT_OUT": "1", "CONFIDENT_TRACING_ENABLED": "NO",
                       "CONFIDENT_TRACE_INTERNAL": "0", "DEEPEVAL_AUTO_TRACE": "0",
                       "DEEPEVAL_GLOBAL_TRACER_PROVIDER": "0", "DEEPEVAL_DISABLE_DOTENV": "1",
                       "DEEPEVAL_DISABLE_LEGACY_KEYFILE": "1", "DEEPEVAL_FILE_SYSTEM": "READ_ONLY"})


def deepeval_available() -> bool:
    """Return whether the pinned native trace types can be imported, without uploading.

    Reservation endpoints should return 503 when this is false.
    """
    try:
        _disable_telemetry()
        types = import_module("deepeval.tracing.types")
        return all(hasattr(types, name) for name in ("Trace", "BaseSpan", "TraceSpanStatus"))
    except Exception:
        return False


def _worker() -> None:
    while True:
        with _condition:
            while not _pending:
                _condition.wait()
            (trace_id, user_id), (status, spans) = _pending.popitem(last=False)
        try:
            from app.services.question_trace_store import publish_trace

            publish_trace(trace_id, user_id, status, spans)
        except Exception:
            _logger.warning("Question trace publication failed")
        finally:
            if status != "running":
                with _condition:
                    _reserved.discard((trace_id, user_id))


def _submit(trace_id: str, user_id: str, status: Status, spans: list[dict]) -> None:
    global _worker_started
    try:
        with _condition:
            key = (trace_id, user_id)
            if key not in _reserved:
                if len(_reserved) >= _MAX_PENDING:
                    _logger.warning("Question trace publisher capacity reached")
                    return
                _reserved.add(key)
            if not _worker_started:
                Thread(target=_worker, name="question-trace-publisher", daemon=True).start()
                _worker_started = True
            _pending[key] = (status, spans)
            _condition.notify()
    except Exception:
        _logger.warning("Question trace enqueue failed")


def _safe_details(details: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in list(details.items())[:32]:
        if not isinstance(key, str) or not _IDENTIFIER.fullmatch(key):
            continue
        if _SENSITIVE.search(key) and not (
            key in _TOKEN_COUNTS and isinstance(value, int) and not isinstance(value, bool)
        ):
            continue
        if value is None or isinstance(value, bool):
            result[key] = value
        elif isinstance(value, int) and -(2**63) <= value < 2**63:
            result[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            result[key] = value
        elif (isinstance(value, str) and key in _ENUM_KEYS and _IDENTIFIER.fullmatch(value)):
            result[key] = value
        elif (isinstance(value, str) and key in ("candidate_id", "question_id")
              and _LOCAL_ID.fullmatch(value)):
            result[key] = value
        elif isinstance(value, str) and key == "batch_id" and _BATCH_ID.fullmatch(value):
            result[key] = value
    return result


def _cancelled(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (asyncio.CancelledError, GenerationCanceled)):
            return True
        current = current.__cause__ or current.__context__
    return False


class QuestionTrace:
    """One isolated run; ``finish`` records a handled failure or cancellation."""

    def __init__(self, trace_id: str, user_id: str) -> None:
        _disable_telemetry()
        from deepeval.tracing.types import AgentSpan, Trace, TraceSpanStatus

        self.trace_id = trace_id
        self.user_id = user_id
        self._lock = RLock()
        self._status: Status = "running"
        self._closed = False
        self._spans: list[BaseSpan] = []
        self._starts: dict[str, float] = {}
        self._dropped = 0
        self._root = AgentSpan.model_validate({"uuid": uuid4().hex, "trace_uuid": trace_id,
            "name": "question_generation", "status": TraceSpanStatus.IN_PROGRESS,
            "start_time": time(), "metadata": {"details": {}}})
        self.native = Trace.model_validate({"uuid": trace_id, "status": TraceSpanStatus.IN_PROGRESS,
                            "root_spans": [self._root], "start_time": self._root.start_time})
        self._spans.append(self._root)
        self._starts[self._root.uuid] = monotonic()

    def _add(self, name: str, parent_id: str, details: dict) -> "BaseSpan":
        from deepeval.tracing.types import BaseSpan, TraceSpanStatus

        span = BaseSpan.model_validate({"uuid": uuid4().hex, "trace_uuid": self.trace_id,
            "parent_uuid": parent_id, "name": name, "status": TraceSpanStatus.IN_PROGRESS,
            "start_time": time(), "metadata": {"details": details}})
        self._spans.append(span)
        next(parent for parent in self._spans if parent.uuid == parent_id).children.append(span)
        self._starts[span.uuid] = monotonic()
        span.metadata = {"details": details}
        return span

    def _snapshot(self) -> list[dict]:
        from deepeval.tracing.types import TraceSpanStatus

        result = []
        for span in self._spans:
            status = ("running" if span.status == TraceSpanStatus.IN_PROGRESS else
                      "completed" if span.status == TraceSpanStatus.SUCCESS else
                      span.metadata.get("status", "failed") if span.metadata else "failed")
            metadata = span.metadata or {}
            details = _safe_details(metadata.get("details", {}))
            if span is self._root:
                details["truncated_spans"] = self._dropped
            result.append({"id": span.uuid, "parent_id": span.parent_uuid, "name": span.name,
                           "status": status, "start_time": span.start_time,
                           "end_time": span.end_time,
                           "duration_ms": span.metadata.get("duration_ms") if span.metadata else None,
                           "details": details})
        return result

    def _publish(self) -> None:
        try:
            status = self._status if self._closed else "running"
            _submit(self.trace_id, self.user_id, status, self._snapshot())
        except Exception:
            _logger.warning("Question trace snapshot failed")

    def finish(self, status: Literal["failed", "cancelled"]) -> None:
        """Mark a caught business failure or cancellation; success is the default."""
        if status not in ("failed", "cancelled"):
            raise ValueError("finish status must be failed or cancelled")
        with self._lock:
            if not self._closed:
                self._status = status

_active: ContextVar[QuestionTrace | None] = ContextVar("question_trace", default=None)
_parent: ContextVar[str | None] = ContextVar("question_trace_parent", default=None)


def trace_active() -> bool:
    """Return whether this context has a live question trace."""
    trace = _active.get()
    return trace is not None and not trace._closed


class _UnavailableTrace:
    def finish(self, status: Literal["failed", "cancelled"]) -> None:
        """Keep business handling operational when optional tracing is unavailable."""


def _end(trace: QuestionTrace, span: "BaseSpan", status: Status) -> None:
    from deepeval.tracing.types import TraceSpanStatus

    span.status = TraceSpanStatus.SUCCESS if status == "completed" else TraceSpanStatus.ERRORED
    span.end_time = time()
    if span.metadata is None:
        span.metadata = {"details": {}}
    span.metadata["details"] = _safe_details(span.metadata["details"])
    span.metadata.update({"status": status,
                          "duration_ms": round((monotonic() - trace._starts[span.uuid]) * 1000, 3)})


@contextmanager
def active_question_trace(trace_id: str, user_id: str) -> Iterator[QuestionTrace | _UnavailableTrace]:
    """Activate a reserved trace. Redis writes are asynchronous and best-effort."""
    try:
        trace = QuestionTrace(trace_id, user_id)
    except Exception:
        _logger.warning("Question trace initialization failed")
        token = _active.set(None)
        try:
            yield _UnavailableTrace()
        finally:
            _active.reset(token)
        return
    token = _active.set(trace)
    parent_token = _parent.set(trace._root.uuid)
    with trace._lock:
        trace._publish()
    try:
        yield trace
    except BaseException as exc:
        trace.finish("cancelled" if _cancelled(exc) else "failed")
        raise
    finally:
        with trace._lock:
            trace._closed = True
            if trace._status == "running":
                trace._status = "completed"
            try:
                for span in trace._spans:
                    if span.end_time is None:
                        _end(trace, span, trace._status if span is trace._root else "cancelled")
                trace.native.status = trace._root.status
                trace.native.end_time = trace._root.end_time
                trace._publish()
            except Exception:
                _logger.warning("Question trace finalization failed")
        _parent.reset(parent_token)
        _active.reset(token)


@contextmanager
def trace_stage(name: str, **attrs: object) -> Iterator[dict[str, object]]:
    """Capture a nested stage; only bounded safe scalar details are published."""
    details = dict(attrs)
    trace = _active.get()
    if trace is None:
        yield details
        return
    with trace._lock:
        limit = _MAX_SPANS if name == "delivery.commit" else _MAX_SPANS - 1
        if trace._closed or len(trace._spans) >= limit:
            span = None
            if not trace._closed:
                trace._dropped += 1
        else:
            safe_name = name if isinstance(name, str) and _IDENTIFIER.fullmatch(name) else "stage"
            try:
                span = trace._add(safe_name, _parent.get() or trace._root.uuid, details)
                trace._publish()
            except Exception:
                _logger.warning("Question trace stage initialization failed")
                span = None
    if span is None:
        yield details
        return
    token = _parent.set(span.uuid)
    status: Status = "completed"
    try:
        yield details
    except BaseException as exc:
        status = "cancelled" if _cancelled(exc) else "failed"
        raise
    finally:
        _parent.reset(token)
        with trace._lock:
            if not trace._closed:
                try:
                    _end(trace, span, status)
                    trace._publish()
                except Exception:
                    _logger.warning("Question trace stage finalization failed")
