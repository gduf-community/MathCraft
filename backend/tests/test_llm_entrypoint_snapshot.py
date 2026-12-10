"""个人连接测试和扫描简化沿用平台运行快照，不混用部署模型。"""

import json

import httpx
import pytest

from app.config import settings
from app.services import knowledge_simplify
from app.services.rag import llm
from test_llm_merge_runtime import runtime_sdk as runtime_sdk

PLATFORM = ("fake-platform-entry-key", "https://entry.example.test/v1", "entry-model")


def _response() -> httpx.Response:
    return httpx.Response(200, json={"choices": [{
        "index": 0, "message": {"role": "assistant", "content": "ok"},
        "finish_reason": "stop",
    }]})


def test_personal_connection_test_accepts_platform_without_personal_or_deployment_key(
    client, teacher, runtime_sdk, monkeypatch,
):
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    monkeypatch.setattr(llm, "get_platform_llm", lambda: PLATFORM)
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        assert request.url.host == "entry.example.test"
        assert request.headers["authorization"] == "Bearer fake-platform-entry-key"
        return _response()

    runtime_sdk(PLATFORM, respond)
    path = "/api/users/me/model-settings"
    config = client.get(path, headers=teacher).json()
    assert config["deepseek_model_id"] == config["deepseek_model"] == "entry-model"
    assert config["deepseek_base_url"] == ""
    assert config["deepseek_key_configured"] is False

    response = client.post(f"{path}/test-deepseek", headers=teacher)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "model": "entry-model", "reply": "ok"}
    assert [call["model"] for call in calls] == ["entry-model"]


@pytest.mark.parametrize("status", [200, 401])
def test_personal_probe_uses_saved_url_with_draft_key_without_platform_retry(
    client, teacher, runtime_sdk, monkeypatch, status,
) -> None:
    monkeypatch.setattr(llm, "get_platform_llm", lambda: PLATFORM)
    path = "/api/users/me/model-settings"
    personal_url = "https://personal.example.test/v1"
    saved = client.put(path, headers=teacher, json={
        "deepseek_api_key": "fake-saved-key-0001", "deepseek_base_url": personal_url,
    })
    assert saved.status_code == 200
    calls: list[str | None] = []

    def personal(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        assert request.headers["authorization"] == "Bearer fake-draft-key-0002"
        assert json.loads(request.content)["model"] == PLATFORM[2]
        if status == 401:
            return httpx.Response(401, json={"error": {"message": "fixture rejection"}})
        return _response()

    def platform(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return _response()

    runtime_sdk(("fake-draft-key-0002", personal_url, PLATFORM[2]), personal)
    runtime_sdk(PLATFORM, platform)
    response = client.post(f"{path}/test-deepseek", headers=teacher, json={
        "deepseek_api_key": " fake-draft-key-0002 ",
    })

    assert calls == ["personal.example.test"]
    if status == 200:
        assert response.status_code == 200
        assert response.json()["model"] == PLATFORM[2]
    else:
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "LLM_ERROR"
    assert client.get(path, headers=teacher).json()["deepseek_key_masked"] == "fak****0001"


@pytest.mark.parametrize("retry_effort", [False, True])
def test_simplify_uses_snapshot_model_for_initial_request_and_parameter_retry(
    runtime_sdk, monkeypatch, retry_effort,
):
    current = [PLATFORM]
    monkeypatch.setattr(llm, "get_platform_llm", lambda: current[0])
    key = llm.ResolvedApiKey(llm.resolve_llm_runtime())
    current[0] = ("fake-replacement-key", "https://replacement.example.test/v1", "other-model")
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.url.host == "entry.example.test"
        assert request.headers["authorization"] == "Bearer fake-platform-entry-key"
        if retry_effort and len(calls) == 1:
            return httpx.Response(400, json={"error": {"message": "effort unsupported"}})
        return _response()

    runtime_sdk(PLATFORM, respond)
    content, _usage = knowledge_simplify._chat_text(
        [{"role": "user", "content": "fixture"}], api_key=key,
    )
    assert content == "ok"
    assert len(calls) == (2 if retry_effort else 1)
    assert all(call["model"] == "entry-model" for call in calls)
    assert all("max_tokens" not in call for call in calls)
