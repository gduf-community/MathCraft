"""平台模型连接探测的授权、凭据边界和调用记账。"""

import json
from unittest.mock import Mock, create_autospec

import httpx
import pytest
from cryptography.fernet import Fernet

from app.models import User
from app.models.platform_llm import PlatformLlmSetting
from app.services import model_usage, secure_store
from app.services.rag.llm import LlmRuntime
from test_admin import admin_headers

PATH = "/api/admin/llm-settings"
URL = "https://model.example.invalid/v1"
KEY = "synthetic-platform-key"


@pytest.fixture
def probe(monkeypatch):
    cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr(secure_store, "_fernet", lambda: cipher)
    record = create_autospec(model_usage.record_usage)
    monkeypatch.setattr(model_usage, "record_usage", record)
    send = Mock(return_value=httpx.Response(200, json={
        "model": "resolved-model",
        "choices": [{"message": {"role": "assistant", "content": "synthetic-reply"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return send, record


def test_admin_only_and_no_implicit_deployment_key(client, teacher, db, probe):
    send, record = probe
    for headers, status in [({}, 401), (teacher, 403), (admin_headers(client, db), 400)]:
        assert client.post(PATH + "/test", headers=headers, json={}).status_code == status
    assert db.get(PlatformLlmSetting, 1) is None
    send.assert_not_called()
    record.assert_not_called()


def test_saved_key_stays_bound_to_original_endpoint(client, db, probe):
    send, record = probe
    headers = admin_headers(client, db)
    body = {"base_url": URL, "model": "original", "api_key": KEY}
    assert client.put(PATH, headers=headers, json=body).status_code == 200
    changed = {"base_url": URL + "/other", "model": "draft", "api_key": "__KEEP__"}
    assert client.put(PATH, headers=headers, json=changed).status_code == 400
    for key in ("", "__KEEP__"):
        response = client.post(PATH + "/test", headers=headers, json={**changed, "api_key": key})
        assert response.status_code == 400
    send.assert_not_called()
    record.assert_not_called()
    for draft, key, url, model in [
        ({}, KEY, URL, "original"),
        ({**changed, "base_url": URL + "/"}, KEY, URL, "draft"),
        ({**changed, "api_key": "fake-new"}, "fake-new", URL + "/other", "draft"),
    ]:
        response = client.post(PATH + "/test", headers=headers, json=draft)
        assert response.status_code == 200 and response.json()["ok"]
        assert response.json()["model"] == "resolved-model"
        assert response.json()["latency_ms"] >= 0
        assert key not in response.text and "synthetic-reply" not in response.text
        send.assert_called_once()
        request = send.call_args.args[0]
        assert str(request.url) == url + "/chat/completions"
        assert request.headers["authorization"] == "Bearer " + key
        assert json.loads(request.content)["model"] == model
        record.assert_called_once()
        runtime, usage = record.call_args.args
        assert runtime == LlmRuntime(key, url, model, "platform")
        assert usage.total_tokens == 3
        assert record.call_args.kwargs == {
            "success": True, "scene": "connection_test",
            "user_id": db.query(User).filter_by(account="admin").one().id,
        }
        send.reset_mock()
        record.reset_mock()
    db.expire_all()
    row = db.get(PlatformLlmSetting, 1)
    assert (row.base_url, row.model, secure_store.decrypt_secret(row.encrypted_key)) == (
        URL, "original", KEY,
    )


@pytest.mark.parametrize(("status", "code"), [
    (307, "LLM_SERVICE_ERROR"), (500, "LLM_SERVICE_ERROR"), (200, "LLM_SERVICE_ERROR"),
    (401, "LLM_AUTH_FAILED"), (403, "LLM_AUTH_FAILED"), (404, "LLM_MODEL_NOT_FOUND"),
    (429, "LLM_RATE_LIMITED"), (None, "LLM_TIMEOUT"),
])
def test_failed_call_counted_once_without_redirect_or_retry(client, db, probe, status, code):
    send, record = probe
    headers = admin_headers(client, db)
    if status is None:
        send.side_effect = httpx.ReadTimeout(KEY)
    else:
        send.return_value = httpx.Response(
            status, headers={"location": URL + "/other"}, json={"error": KEY, "choices": []},
        )
    response = client.post(PATH + "/test", headers=headers, json={
        "api_key": KEY, "base_url": URL, "model": "draft",
    })
    assert response.status_code == 400 and KEY not in response.text
    detail = response.json()["detail"]
    assert detail["code"] == code and detail["latency_ms"] >= 0 and detail["model"] == "draft"
    send.assert_called_once()
    record.assert_called_once_with(
        LlmRuntime(KEY, URL, "draft", "platform"), None, success=False,
        scene="connection_test", user_id=db.query(User).filter_by(account="admin").one().id,
    )
    assert db.get(PlatformLlmSetting, 1) is None
