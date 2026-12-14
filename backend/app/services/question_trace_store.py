"""Redis-backed one-shot reservations and retained question-generation traces."""

import hashlib
import json
import time
import uuid

from redis.exceptions import WatchError

from app.services import cache

ARM_TTL_SECONDS = 600
RUN_TTL_SECONDS = 1800
HISTORY_TTL_SECONDS = 86400
MAX_TRACES_PER_USER = 100


class TraceLimitExceeded(Exception):
    """The user has reached the retained trace limit."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pending_key(user_id: str, session_id: str) -> str:
    return f"question_trace:pending:{_digest(user_id)}:{_digest(session_id)}"


def _trace_key(user_id: str, trace_id: str) -> str:
    return f"question_trace:record:{_digest(user_id)}:{_digest(trace_id)}"


def _index_key(user_id: str) -> str:
    return f"question_trace:index:{_digest(user_id)}"


def _load(raw: str | bytes) -> dict:
    return json.loads(raw)


def _text(value: str | bytes) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else value


def arm_trace(user_id: str, session_id: str) -> dict:
    """Reserve one future run per user/session; repeated calls return the same record."""
    client = cache.get_redis()
    pending = _pending_key(user_id, session_id)
    index = _index_key(user_id)
    while True:
        try:
            with client.pipeline() as pipe:
                pipe.watch(pending, index)
                existing = pipe.get(pending)
                if existing:
                    record = pipe.get(_trace_key(user_id, _text(existing)))
                    if record:
                        return _load(record)
                now = time.time()
                if pipe.zcount(index, f"({now}", "+inf") >= MAX_TRACES_PER_USER:
                    raise TraceLimitExceeded("retained trace limit reached")
                trace_id = uuid.uuid4().hex
                record = {
                    "trace_id": trace_id, "user_id": user_id, "session_id": session_id,
                    "run_id": None, "status": "armed", "spans": [], "created_at": now,
                    "updated_at": now, "expires_at": now + ARM_TTL_SECONDS,
                }
                pipe.multi()
                pipe.zremrangebyscore(index, "-inf", now)
                pipe.set(_trace_key(user_id, trace_id), json.dumps(record), ex=HISTORY_TTL_SECONDS)
                pipe.zadd(index, {trace_id: now + HISTORY_TTL_SECONDS + 1})
                pipe.expire(index, HISTORY_TTL_SECONDS + 1)
                pipe.set(pending, trace_id, ex=ARM_TTL_SECONDS)
                pipe.execute()
                return record
        except WatchError:
            continue


def get_trace(user_id: str, trace_id: str) -> dict | None:
    """Return the owner's record, marking an expired reservation or run timed out."""
    client = cache.get_redis()
    key = _trace_key(user_id, trace_id)
    while True:
        try:
            with client.pipeline() as pipe:
                pipe.watch(key)
                raw = pipe.get(key)
                if raw is None:
                    return None
                record = _load(raw)
                now = time.time()
                if record["status"] not in ("armed", "running") or now < record["expires_at"]:
                    return record
                record.update(status="timed_out", updated_at=now)
                pipe.multi()
                pipe.set(key, json.dumps(record), keepttl=True)
                pipe.execute()
                return record
        except WatchError:
            continue


def claim_trace(user_id: str, session_id: str, run_id: str) -> str | None:
    """Atomically consume an available reservation for a single run."""
    client = cache.get_redis()
    pending = _pending_key(user_id, session_id)
    if not client.get(pending):
        return None
    while True:
        try:
            with client.pipeline() as pipe:
                pipe.watch(pending)
                raw_trace_id = pipe.get(pending)
                if not raw_trace_id:
                    return None
                trace_id = _text(raw_trace_id)
                key = _trace_key(user_id, trace_id)
                pipe.watch(key)
                raw = pipe.get(key)
                now = time.time()
                if raw is None:
                    pipe.multi()
                    pipe.delete(pending)
                    pipe.execute()
                    return None
                record = _load(raw)
                if record["status"] != "armed" or now >= record["expires_at"]:
                    pipe.multi()
                    pipe.delete(pending)
                    pipe.execute()
                    return None
                record.update(run_id=run_id, status="running", updated_at=now,
                              expires_at=now + RUN_TTL_SECONDS)
                pipe.multi()
                pipe.set(key, json.dumps(record), keepttl=True)
                pipe.delete(pending)
                pipe.execute()
                return trace_id
        except WatchError:
            continue


def publish_trace(trace_id: str, user_id: str, status: str, spans: list[dict]) -> None:
    """Update an active run; ignore updates after expiry or a terminal result."""
    if status not in ("running", "completed", "failed", "cancelled"):
        raise ValueError("invalid trace status")
    client = cache.get_redis()
    key = _trace_key(user_id, trace_id)
    while True:
        try:
            with client.pipeline() as pipe:
                pipe.watch(key)
                raw = pipe.get(key)
                if raw is None:
                    return
                record = _load(raw)
                now = time.time()
                if record["status"] != "running" or now >= record["expires_at"]:
                    return
                record.update(status=status, spans=spans, updated_at=now)
                payload = json.dumps(record, ensure_ascii=False)
                pipe.multi()
                pipe.set(key, payload, keepttl=True)
                pipe.execute()
                return
        except WatchError:
            continue
