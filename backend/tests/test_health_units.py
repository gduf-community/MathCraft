"""健康检查与 RAG 单元测试。"""
import sqlite3
from threading import Event

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ReadOnlyError
from sqlalchemy.exc import IntegrityError, OperationalError

from app.api import health as health_api
from app.db import get_db
from app.main import app
from app.services import rag_settings
from app.services.rag import embeddings, rerank, retrieval, vectorstore

_FAKE_DB_DETAIL = "test-only-driver-message"
_FAKE_SQL = "SELECT test_only_statement"
_FAKE_PARAMETER = "test-only-bound-value"


def _db_error(
    error_type: type[IntegrityError | OperationalError],
) -> IntegrityError | OperationalError:
    return error_type(_FAKE_SQL, {"value": _FAKE_PARAMETER}, sqlite3.Error(_FAKE_DB_DETAIL))


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["database"] == "ok"
    assert data["redis"] == "ok"
    assert data["chroma"] == "ok"
    assert data["mineru_default_token"] is True
    assert data["siliconflow_embedding"].startswith("ok")
    assert data["siliconflow_rerank"] == "ok"


@pytest.mark.parametrize("dependency", ["database", "redis", "chroma"])
def test_readiness_fails_and_recovers_without_affecting_liveness(
    client, isolated_redis, monkeypatch, dependency,
):
    calls = []

    def unavailable():
        calls.append(dependency)
        if dependency == "database":
            raise _db_error(OperationalError)
        if dependency == "redis":
            raise RedisConnectionError("test-only-redis-detail")
        raise RuntimeError("test-only-chroma-detail")

    with monkeypatch.context() as fault:
        if dependency == "database":
            fault.setattr(health_api.engine, "connect", unavailable)
        elif dependency == "redis":
            fault.setattr(isolated_redis, "ping", unavailable)
        else:
            fault.setattr(vectorstore, "get_client", unavailable)

        live = client.get("/api/health/live")
        assert live.status_code == 200
        assert live.json() == {"status": "ok"}
        assert live.headers["Cache-Control"] == "no-store"
        assert not calls

        ready = client.get("/api/health/ready")
        expected = {"status": "not_ready", "database": "ok", "redis": "ok", "chroma": "ok"}
        expected[dependency] = "fail"
        assert ready.status_code == 503
        assert ready.json() == expected
        assert ready.headers["Cache-Control"] == "no-store"

        legacy = client.get("/api/health")
        assert legacy.status_code == 200
        assert legacy.json()[dependency] == "fail"
        assert calls == [dependency, dependency]

    ready = client.get("/api/health/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "database": "ok", "redis": "ok", "chroma": "ok"}


def test_optional_failures_are_reported_only_by_legacy_health(client, monkeypatch):
    optional_calls = []

    def unavailable(*_args, **_kwargs):
        optional_calls.append(True)
        raise RuntimeError("test-only-optional-detail")

    monkeypatch.setattr(health_api, "_embed_cache", {"ts": float("-inf")})
    monkeypatch.setattr(health_api, "_rerank_cache", {"ts": float("-inf")})
    monkeypatch.setattr(embeddings, "embed_one", unavailable)
    monkeypatch.setattr(rerank, "rerank", unavailable)
    monkeypatch.setattr(health_api.local_secrets, "MINERU_DEFAULT_TOKEN", "")

    assert client.get("/api/health/live").status_code == 200
    assert client.get("/api/health/ready").status_code == 200
    assert not optional_calls

    legacy = client.get("/api/health")
    assert legacy.status_code == 200
    assert legacy.json() == {
        "database": "ok", "redis": "ok", "chroma": "ok", "mineru_default_token": False,
        "siliconflow_embedding": "fail", "siliconflow_rerank": "fail",
    }
    assert len(optional_calls) == 2


def test_readiness_detects_unreadable_chroma_catalog_with_healthy_heartbeat(client, monkeypatch):
    def unavailable():
        raise RuntimeError("test-only-chroma-catalog-detail")

    chroma = vectorstore.get_client()
    with monkeypatch.context() as fault:
        fault.setattr(chroma, "count_collections", unavailable)
        ready = client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {
            "status": "not_ready", "database": "ok", "redis": "ok", "chroma": "fail",
        }
        legacy = client.get("/api/health")
        assert legacy.status_code == 200
        assert legacy.json()["chroma"] == "ok"

    assert client.get("/api/health/ready").status_code == 200


def test_readiness_reports_timeout_while_chroma_catalog_is_blocked(client, monkeypatch):
    release = Event()
    finished = Event()

    def blocked_catalog():
        try:
            release.wait(5)
            return 0
        finally:
            finished.set()

    monkeypatch.setattr(vectorstore.get_client(), "count_collections", blocked_catalog)
    monkeypatch.setattr(health_api, "_READINESS_TIMEOUT", 0.25)
    try:
        ready = client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json()["chroma"] == "fail"
        assert not finished.is_set()
        assert client.get("/api/health/live").status_code == 200
    finally:
        release.set()
        assert finished.wait(5)


def test_readiness_detects_read_only_redis_and_leaves_no_probe_keys(
    client, isolated_redis, monkeypatch,
):
    isolated_redis.set("test-existing-key", "keep")
    original_pipeline = isolated_redis.pipeline

    def readonly_pipeline(*args, **kwargs):
        pipeline = original_pipeline(*args, **kwargs)
        execute = pipeline.execute

        def reject_writes():
            if any(command[0][0] in {"SET", "DEL"} for command in pipeline.command_stack):
                raise ReadOnlyError("test-only-redis-read-only")
            return execute()

        pipeline.execute = reject_writes
        return pipeline

    with monkeypatch.context() as fault:
        fault.setattr(isolated_redis, "pipeline", readonly_pipeline)
        ready = client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {
            "status": "not_ready", "database": "ok", "redis": "fail", "chroma": "ok",
        }
        legacy = client.get("/api/health")
        assert legacy.status_code == 200
        assert legacy.json()["redis"] == "ok"

    assert client.get("/api/health/ready").status_code == 200
    assert list(isolated_redis.scan_iter()) == ["test-existing-key"]
    assert isolated_redis.get("test-existing-key") == "keep"


@pytest.mark.parametrize(("error_type", "status_code", "code", "auth_code"), [
    (IntegrityError, 409, "DATABASE_CONFLICT", "AUTH_FAILED"),
    (OperationalError, 503, "DATABASE_UNAVAILABLE", "AUTH_SERVICE_UNAVAILABLE"),
])
def test_database_fallback_is_sanitized_and_auth_compatible(
    client, monkeypatch, caplog, error_type, status_code, code, auth_code,
):
    def unavailable():
        raise _db_error(error_type)

    monkeypatch.setitem(app.dependency_overrides, get_db, unavailable)
    for path, expected in [("/api/banks", code), ("/api/auth/me", auth_code)]:
        result = client.get(path, headers={"Authorization": "Bearer test-only-fake-credential"})
        assert result.status_code == status_code
        assert result.json()["detail"]["code"] == expected
        assert result.headers["Cache-Control"] == "no-store"
        for value in (_FAKE_DB_DETAIL, _FAKE_SQL, _FAKE_PARAMETER):
            assert value not in result.text
            assert value not in caplog.text


def test_required_startup_recovery_fails_closed_without_driver_details(monkeypatch, caplog):
    def fail_recovery():
        raise _db_error(OperationalError)

    monkeypatch.setattr(rag_settings, "recover_interrupted_rebuild", fail_recovery)
    with pytest.raises(RuntimeError, match="^Database startup recovery failed$") as failure:
        with TestClient(app):
            pytest.fail("HTTP service started before required recovery completed")

    assert failure.value.__suppress_context__
    assert "Database startup recovery failed type=OperationalError" in caplog.text
    for value in (_FAKE_DB_DETAIL, _FAKE_SQL, _FAKE_PARAMETER):
        assert value not in caplog.text


def test_rrf_prefers_chunks_in_both_lists():
    dense = [{"chunk_id": "a"}, {"chunk_id": "b"}, {"chunk_id": "c"}]
    sparse = [("c", 1.0), ("b", 2.0), ("d", 3.0)]
    fused = retrieval._rrf_fuse(dense, sparse)
    ids = [item["chunk_id"] for item in fused]
    # c 在稠密第 3、稀疏第 1，b 在稠密第 2、稀疏第 2，两者都应排在只出现一次的前面
    assert set(ids[:2]) == {"b", "c"}
    assert "a" in ids and "d" in ids


def test_rrf_empty():
    assert retrieval._rrf_fuse([], []) == []


def test_jieba_tokenize_chinese():
    from app.services.rag.tokenizer import terms, tokenize

    tokens = tokenize("隐函数求导的基本方法")
    assert " " in tokens
    ts = terms("隐函数求导")
    assert any("求导" in t or "隐函数" in t for t in ts)
