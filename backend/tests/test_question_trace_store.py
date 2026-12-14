"""Reservation, concurrency, expiry and isolation of question traces."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from redis.exceptions import ConnectionError

from app.services import cache, question_trace_store as store


def test_reservation_is_idempotent_and_history_survives_rearming(isolated_redis):
    first = store.arm_trace("user", "session")
    assert store.arm_trace("user", "session") == first
    assert store.claim_trace("user", "session", "run-1") == first["trace_id"]
    second = store.arm_trace("user", "session")
    assert second["trace_id"] != first["trace_id"]
    store.publish_trace(first["trace_id"], "user", "completed", [{"name": "step"}])
    assert store.get_trace("user", first["trace_id"])["spans"] == [{"name": "step"}]
    assert store.get_trace("user", second["trace_id"])["status"] == "armed"


def test_concurrent_arm_and_claim_are_atomic(isolated_redis):
    with ThreadPoolExecutor(max_workers=12) as executor:
        reservations = list(executor.map(lambda _: store.arm_trace("u", "s"), range(30)))
    trace_ids = {reservation["trace_id"] for reservation in reservations}
    assert len(trace_ids) == 1
    with ThreadPoolExecutor(max_workers=12) as executor:
        claims = list(executor.map(lambda n: store.claim_trace("u", "s", str(n)), range(30)))
    assert [claim for claim in claims if claim] == list(trace_ids)
    assert store.get_trace("u", next(iter(trace_ids)))["run_id"] is not None


def test_timeout_prevents_late_publish_and_preserves_history(isolated_redis, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    first = store.arm_trace("u", "s")
    assert store.claim_trace("u", "s", "run") == first["trace_id"]
    now[0] += store.RUN_TTL_SECONDS + 1
    store.publish_trace(first["trace_id"], "u", "completed", [{"late": True}])
    timed_out = store.get_trace("u", first["trace_id"])
    assert timed_out["status"] == "timed_out"
    assert timed_out["spans"] == []
    store.publish_trace(first["trace_id"], "u", "failed", [])
    assert store.get_trace("u", first["trace_id"]) == timed_out


def test_expired_reservation_cannot_be_claimed(isolated_redis, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    trace = store.arm_trace("u", "s")
    now[0] += store.ARM_TTL_SECONDS + 1
    assert store.claim_trace("u", "s", "run") is None
    assert store.get_trace("u", trace["trace_id"])["status"] == "timed_out"
    assert store.arm_trace("u", "s")["trace_id"] != trace["trace_id"]


def test_user_and_session_isolation_and_terminal_write_once(isolated_redis):
    trace = store.arm_trace("alice", "session")
    trace_id = trace["trace_id"]
    assert store.claim_trace("bob", "session", "run") is None
    assert store.claim_trace("alice", "other", "run") is None
    assert store.get_trace("bob", trace_id) is None
    store.publish_trace(trace_id, "bob", "completed", [{"forged": True}])
    assert store.claim_trace("alice", "session", "run") == trace_id
    store.publish_trace(trace_id, "alice", "failed", [{"error": "safe"}])
    store.publish_trace(trace_id, "alice", "completed", [])
    assert store.get_trace("alice", trace_id)["status"] == "failed"
    assert store.get_trace("alice", trace_id)["spans"] == [{"error": "safe"}]
    with pytest.raises(ValueError):
        store.publish_trace(trace_id, "alice", "armed", [])


def test_redis_errors_propagate(monkeypatch):
    class Unavailable:
        def get(self, key):
            raise ConnectionError("unavailable")

    monkeypatch.setattr(cache, "get_redis", lambda: Unavailable())
    with pytest.raises(ConnectionError):
        store.claim_trace("u", "s", "run")


def test_cancelled_result_is_retained(isolated_redis):
    trace_id = store.arm_trace("u", "s")["trace_id"]
    store.claim_trace("u", "s", "run")
    store.publish_trace(trace_id, "u", "cancelled", [])
    assert store.get_trace("u", trace_id)["status"] == "cancelled"


def test_live_progress_cannot_overwrite_terminal_result(isolated_redis):
    trace_id = store.arm_trace("u", "s")["trace_id"]
    store.publish_trace(trace_id, "u", "running", [{"step": "unclaimed"}])
    assert store.get_trace("u", trace_id)["spans"] == []
    store.claim_trace("u", "s", "run")
    store.publish_trace(trace_id, "u", "running", [{"step": 1}])
    assert store.get_trace("u", trace_id)["spans"] == [{"step": 1}]
    store.publish_trace(trace_id, "u", "completed", [{"step": 2}])
    store.publish_trace(trace_id, "u", "running", [{"step": "late"}])
    assert store.get_trace("u", trace_id)["spans"] == [{"step": 2}]


def test_per_user_limit_is_atomic_and_idempotent(isolated_redis, monkeypatch):
    monkeypatch.setattr(store, "MAX_TRACES_PER_USER", 4)

    def reserve(n):
        try:
            return store.arm_trace("u", str(n))
        except store.TraceLimitExceeded:
            return None

    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(reserve, range(24)))
    accepted = [result for result in results if result]
    assert len(accepted) == 4
    assert store.arm_trace("u", accepted[0]["session_id"]) == accepted[0]
    with pytest.raises(store.TraceLimitExceeded):
        store.arm_trace("u", "new")
    assert store.arm_trace("other", "new")["status"] == "armed"


def test_expired_history_releases_quota(isolated_redis, monkeypatch):
    monkeypatch.setattr(store, "MAX_TRACES_PER_USER", 1)
    now = [1000.0]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    old = store.arm_trace("u", "first")
    now[0] += store.HISTORY_TTL_SECONDS + 1
    new = store.arm_trace("u", "second")
    assert new["trace_id"] != old["trace_id"]
    assert store.get_trace("u", old["trace_id"]) is None
