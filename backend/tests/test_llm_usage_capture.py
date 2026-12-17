"""Verify per-attempt accounting independently of the persistence layer."""

import asyncio
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import httpx
import openai
import pytest
from agents import ModelSettings, ModelTracing

from app.services import knowledge_simplify, model_settings, model_usage
from app.services.rag import llm, sdk_runtime
from app.services.rag.llm import chat_stream, chat_text
from app.services.run_events import AgentMetadataClient

RUNTIME = llm.LlmRuntime("fake", "https://fake.invalid", "a", "personal")


@pytest.fixture
def provider(monkeypatch):
    client = MagicMock()
    record = Mock()
    monkeypatch.setattr(llm, "get_client", lambda **kwargs: client)
    monkeypatch.setattr(model_usage, "record_usage", record)
    return client.chat.completions.create, record


def _error(status, message):
    response = httpx.Response(status, request=httpx.Request("POST", RUNTIME.base_url))
    return openai.BadRequestError(message, response=response, body=None)


def _reply():
    usage = SimpleNamespace(prompt_tokens=5, completion_tokens=2, completion_tokens_details=None)
    choice = SimpleNamespace(message=SimpleNamespace(content="ok"))
    return SimpleNamespace(usage=usage, choices=[choice])


def test_personal_retry_uses_actual_runtime(provider, monkeypatch):
    create, record = provider
    fallback = llm.LlmRuntime("fake2", RUNTIME.base_url, "b", "platform")
    monkeypatch.setattr(llm, "get_platform_llm", lambda: fallback.credentials)
    reply = _reply()
    create.side_effect = [_error(401, "unauthorized"), reply]
    assert chat_text([], api_key=llm.ResolvedApiKey(RUNTIME)) == "ok"
    assert record.call_args_list == [
        call(RUNTIME, None, success=False, scene="chat"),
        call(fallback, reply.usage, success=True, scene="chat"),
    ]


@pytest.mark.parametrize("early_close", [True, False])
def test_stream_retry_and_final_usage(provider, early_close):
    create, record = provider
    stream = MagicMock()
    first, last = object(), object()
    choice = SimpleNamespace(delta=SimpleNamespace(content="ok"))
    stream.__iter__.return_value = [
        SimpleNamespace(usage=first, choices=[choice]),
        SimpleNamespace(usage=last, choices=[]),
        SimpleNamespace(usage=None, choices=[]),
    ]
    create.side_effect = [_error(400, "stream_options"), stream]
    iterator = chat_stream([], api_key=llm.ResolvedApiKey(RUNTIME))
    assert next(iterator) == "ok"
    if early_close:
        iterator.close()
    else:
        assert list(iterator) == []
    stream.close.assert_called_once()
    assert record.call_args_list == [
        call(RUNTIME, None, success=False, scene="chat"),
        call(RUNTIME, first if early_close else last, success=not early_close, scene="chat"),
    ]


def test_simplify_effort_retry_and_user_probe(provider):
    create, record = provider
    reply = _reply()
    create.side_effect = [_error(400, "effort"), reply, reply]
    assert knowledge_simplify._chat_text([], api_key=llm.ResolvedApiKey(RUNTIME))[0] == "ok"
    assert model_settings.probe_deepseek(RUNTIME) == "ok"
    assert record.call_args_list == [
        call(RUNTIME, None, success=False, scene="knowledge_simplify"),
        call(RUNTIME, reply.usage, success=True, scene="knowledge_simplify"),
        call(RUNTIME, reply.usage, success=True, scene="user_test"),
    ]


def test_sdk_records_off_loop_with_context(provider, monkeypatch):
    _, record = provider
    threads = []
    record.side_effect = lambda *a, **kw: threads.append((get_ident(), model_usage.usage_user.get()))
    usage = SimpleNamespace(input_tokens=3, output_tokens=2)
    reply = SimpleNamespace(usage=usage, output=[])
    monkeypatch.setattr(
        sdk_runtime.OpenAIChatCompletionsModel, "get_response",
        AsyncMock(side_effect=[RuntimeError("failed"), reply]),
    )

    async def run():
        model_usage.usage_user.set("fake-user")
        model = sdk_runtime._ChatCompletionsModel(RUNTIME, SimpleNamespace(base_url=RUNTIME.base_url))
        args = (None, "test", ModelSettings(), [], None, [], ModelTracing.DISABLED)
        with pytest.raises(RuntimeError, match="failed"):
            await model.get_response(*args)
        assert await model.get_response(*args) is reply

    asyncio.run(run())
    assert record.call_args_list == [
        call(RUNTIME, None, success=False, scene="sdk"),
        call(RUNTIME, usage, success=True, scene="sdk"),
    ]
    assert all(tid != get_ident() and user == "fake-user" for tid, user in threads)


@pytest.mark.parametrize("counts", [None, {
    "prompt_tokens": 27, "completion_tokens": 2, "total_tokens": 29,
    "prompt_cache_hit_tokens": 20,
}])
def test_sdk_preserves_unknown_and_vendor_cache_counts(provider, counts):
    """A compatible endpoint may omit usage or report cache hits outside SDK fields."""
    _, record = provider

    def respond(request):
        return httpx.Response(200, json={
            "id": "mock", "object": "chat.completion", "created": 1, "model": "a",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": counts,
        })

    async def run():
        transport = AgentMetadataClient("a", transport=httpx.MockTransport(respond))
        async with openai.AsyncOpenAI(
            api_key="fake", base_url=RUNTIME.base_url, http_client=transport,
        ) as client:
            model = sdk_runtime._ChatCompletionsModel(RUNTIME, client)
            await model.get_response(None, "test", ModelSettings(), [], None, [],
                                     ModelTracing.DISABLED)

    asyncio.run(run())
    expected = {} if counts is None else {
        "input_tokens": 27, "output_tokens": 2, "total_tokens": 29, "prompt_cache_hit_tokens": 20,
    }
    record.assert_called_once_with(RUNTIME, expected, success=True, scene="sdk")
