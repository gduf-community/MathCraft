"""Trace routes enforce authentication and ownership before storage access."""

from unittest.mock import Mock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.evaluation import question_trace
from app.models import ChatSession
from app.services import question_trace_store


@pytest.fixture
def trace_context(client, teacher, student, db, monkeypatch):
    owner = client.get("/api/auth/me", headers=teacher).json()["user"]["id"]
    db.add(ChatSession(id="chat_trace_test", user_id=owner, bank_id="bank", document_id="doc"))
    db.commit()
    monkeypatch.setattr(question_trace, "deepeval_available", lambda: True)
    record = {"trace_id": "trace_test", "user_id": owner, "session_id": "chat_trace_test",
              "run_id": None, "status": "armed", "spans": [{
                  "id": "span", "parent_id": None, "name": "question_generation",
                  "status": "running", "start_time": 1.0, "end_time": None,
                  "duration_ms": None, "details": {"truncated_spans": 0},
              }], "created_at": 1.0,
              "updated_at": 1.0, "expires_at": 2.0}
    arm = Mock(return_value=record)
    get = Mock(side_effect=lambda user_id, trace_id: record if user_id == owner else None)
    monkeypatch.setattr(question_trace_store, "arm_trace", arm)
    monkeypatch.setattr(question_trace_store, "get_trace", get)
    return owner, record, arm, get


def test_trace_authentication_and_ownership(client, teacher, student, trace_context):
    owner, record, arm, get = trace_context
    post = "/api/chat/sessions/chat_trace_test/question-traces"
    path = "/api/question-traces/trace_test"
    assert client.post(post).status_code == 401
    assert client.get(path).status_code == 401
    assert client.post(post, headers=student).status_code == 404
    assert client.post("/api/chat/sessions/missing/question-traces", headers=teacher).status_code == 404
    arm.assert_not_called()
    response = client.post(post, headers=teacher)
    assert response.status_code == 200
    assert response.json()["trace_id"] == record["trace_id"]
    assert "user_id" not in response.json()
    assert response.headers["cache-control"] == "no-store"
    arm.assert_called_once_with(owner, "chat_trace_test")
    assert client.get(path, headers=student).status_code == 404
    response = client.get(path, headers=teacher)
    assert response.status_code == 200
    assert response.json()["status"] == "armed"
    assert response.json()["spans"][0]["details"]["truncated_spans"] == 0
    assert response.headers["cache-control"] == "no-store"
    assert get.call_args.args == (owner, "trace_test")


@pytest.mark.parametrize("method,path,operation", [
    ("post", "/api/chat/sessions/chat_trace_test/question-traces", "arm_trace"),
    ("get", "/api/question-traces/trace_test", "get_trace"),
])
def test_storage_unavailable_is_sanitized(client, teacher, trace_context, monkeypatch,
                                          method, path, operation):
    monkeypatch.setattr(question_trace_store, operation, Mock(side_effect=RedisConnectionError("private")))
    response = getattr(client, method)(path, headers=teacher)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "QUESTION_TRACE_UNAVAILABLE"
    assert "private" not in response.text


def test_missing_deepeval_rejects_reservation(client, teacher, trace_context, monkeypatch):
    monkeypatch.setattr(question_trace, "deepeval_available", lambda: False)
    response = client.post("/api/chat/sessions/chat_trace_test/question-traces", headers=teacher)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "QUESTION_TRACE_DEPENDENCY_UNAVAILABLE"
    assert "eval" in response.json()["detail"]["message"]
    trace_context[2].assert_not_called()


def test_trace_quota_is_reported(client, teacher, trace_context, monkeypatch):
    monkeypatch.setattr(question_trace_store, "arm_trace",
                        Mock(side_effect=question_trace_store.TraceLimitExceeded()))
    response = client.post("/api/chat/sessions/chat_trace_test/question-traces", headers=teacher)
    assert response.status_code == 429
    assert response.json()["detail"]["code"] == "QUESTION_TRACE_LIMIT"


def test_openapi_exposes_typed_spans(client):
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    assert paths["/api/chat/sessions/{session_id}/question-traces"]["post"]["operationId"] == (
        "arm_question_trace"
    )
    assert paths["/api/question-traces/{trace_id}"]["get"]["operationId"] == "get_question_trace"
    response = spec["components"]["schemas"]["QuestionTraceResponse"]
    assert response["properties"]["spans"]["items"]["$ref"].endswith("/QuestionTraceSpan")
    span = spec["components"]["schemas"]["QuestionTraceSpan"]
    assert set(span["required"]) == {
        "id", "parent_id", "name", "status", "start_time", "end_time", "duration_ms", "details",
    }
