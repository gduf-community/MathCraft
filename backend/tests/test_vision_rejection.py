"""生产 SDK 图片能力拒绝的安全提示与聊天异常路径。"""

import httpx
import pytest
from openai import BadRequestError

from app.services.rag import llm, material_retrieval, qa
from test_chat_modes import PNG, chat_context as chat_context
from test_sdk_runtime_request import wire as wire


IMAGE_UNSUPPORTED = "当前模型不支持图片输入，请切换支持图片的模型，或将图片内容转为文字后重试。"
PRIVATE = "FAKE_PRIVATE_IMAGE_DIAGNOSTIC Bearer fake-vision-key https://private.example.test"


@pytest.mark.parametrize("message,expected", [
    ("This model does not support image inputs.", IMAGE_UNSUPPORTED),
    ("Image input is not supported for this model.", IMAGE_UNSUPPORTED),
    ("Invalid content type. image_url is only supported by certain models.", IMAGE_UNSUPPORTED),
    ("Image inputs are not supported by this model.", IMAGE_UNSUPPORTED),
    ("The model does not support vision.", IMAGE_UNSUPPORTED),
    ("Invalid image: failed to decode image_url.", "模型调用失败，请稍后重试"),
    ("Unsupported image format, use PNG or JPEG.", "模型调用失败，请稍后重试"),
])
def test_image_capability_error_is_distinct_from_bad_image(message, expected):
    response = httpx.Response(400, request=httpx.Request("POST", "https://model.example.test/v1"))
    error = BadRequestError(message + " " + PRIVATE, response=response, body=None)
    safe = llm.friendly_error(error)
    assert safe == expected
    assert llm.friendly_error(llm.LLMError(safe)) == expected
    assert llm.friendly_error(llm.LLMError(safe + " " + PRIVATE)) == "模型调用失败，请稍后重试"


@pytest.mark.parametrize("mode", ["generate", "qa"])
@pytest.mark.parametrize("intent_fails", [False, True])
@pytest.mark.parametrize("provider_message", [
    "This model does not support image inputs.",
    "Image input is not supported for this model.",
])
def test_production_image_rejection_reaches_chat_after_intent_preflight(
    client, teacher, chat_context, wire, monkeypatch, caplog, mode, intent_fails, provider_message,
):
    """真实 SDK 收到图片拒绝，意图预检成功或失败都不能伪装成业务完成。"""
    _, _, session_id, _ = chat_context
    monkeypatch.setattr(llm.settings, "deepseek_base_url", "https://model.example.test/v1")
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        material_retrieval.MaterialHits("test-version", []), None,
    ))
    calls = []

    def reject(request, body):
        names = {tool["function"]["name"] for tool in body["tools"]}
        calls.append(names)
        if "record_intent" in names:
            if intent_fails:
                return httpx.Response(503, json={"error": {"message": PRIVATE}})
            from test_sdk_runtime_request import _completion

            return _completion(body["model"], tool=("record_intent", {
                "intent": mode, "confidence": "high", "reason": "按当前模式处理图片",
                "need_confirm": False, "reply": "", "slots": None,
            }))
        assert any(
            isinstance(content := message.get("content"), list)
            and any(part.get("type") == "image_url" for part in content)
            for message in body["messages"]
        ), "业务首轮必须实际携带图片"
        return httpx.Response(400, json={"error": {
            "message": provider_message + " " + PRIVATE,
        }})

    wire(reject)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "请处理这张图", "images": [PNG], "mode": mode})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reply"] == IMAGE_UNSUPPORTED
    assert not body["done"] and body["delivery_status"] == "failed"
    assert body["error"]["code"] == "MODEL_ERROR" and body["questions"] == []
    assert calls[0] == {"record_intent"}
    assert len(calls) == 2, "图片能力拒绝不能触发思考参数试探或丢图重试"
    for marker in ("FAKE_PRIVATE_IMAGE_DIAGNOSTIC", "fake-vision-key", "private.example.test", "Bearer"):
        assert marker not in response.text + caplog.text
