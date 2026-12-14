"""Exercise provider logging with real SDKs and an in-process HTTP transport."""
import json
import logging

import httpx
import pytest
from agents import _debug, function_tool

from app.services import run_events
from app.services.rag import llm, sdk_runtime
from app.services.rag.llm import chat_stream
from app.services.rag.sdk_runtime import open_model


# All inputs, credentials and responses in these tests are synthetic.
_PRIVATE = "PRIVATE-FIXTURE-"
_RUNTIME = llm.LlmRuntime(_PRIVATE + "key", "https://model.invalid/" + _PRIVATE + "url",
                          "fixture-model", "deployment")


@pytest.fixture(params=[logging.INFO, logging.DEBUG], ids=["info", "debug"])
def logs(request, monkeypatch, caplog):
    caplog.set_level(request.param)
    for source in ("openai", "openai.agents", "httpx", "httpcore"):
        caplog.set_level(request.param, logger=source)
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    monkeypatch.setattr(llm, "resolve_llm_runtime", lambda _: _RUNTIME)
    return caplog


def completion(message):
    return httpx.Response(200, headers={"x-request-id": _PRIVATE + "header"}, json={
        "id": "fixture-completion", "object": "chat.completion", "created": 1,
        "model": _RUNTIME.model, "choices": [{"index": 0, "message": message,
            "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
    })


@pytest.mark.parametrize(("outcome", "error_code", "status", "stage_error"), [
    ("answer", None, 200, None),
    ("provider_error", "model_rate_limit", 429, "HTTP_ERROR"),
    ("timeout", "model_timeout", None, "TIMEOUT"),
    ("invalid_tool", "invalid_termination", 200, None),
])
def test_runner_logs_only_safe_metadata(logs, monkeypatch, outcome, error_code, status, stage_error):
    calls = []
    executed = []

    @function_tool(failure_error_function=None)
    def read_material(query: str) -> str:
        """Read a synthetic excerpt."""
        executed.append(query)
        return _PRIVATE + "tool-result"

    def provider(request):
        calls.append(json.loads(request.content))
        if outcome == "timeout":
            raise httpx.ReadTimeout(_PRIVATE + "upstream-timeout", request=request)
        if outcome == "provider_error":
            return httpx.Response(429, headers={"x-request-id": _PRIVATE + "error-header"},
                                  json={"error": {"message": _PRIVATE + "provider-error"}})
        if len(calls) == 1:
            arguments = (json.dumps({"query": _PRIVATE + "tool-input"}) if outcome == "answer"
                         else _PRIVATE + "malformed-tool-json")
            return completion({"role": "assistant", "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "read_material", "arguments": arguments},
            }]})
        return completion({"role": "assistant", "content": _PRIVATE + "answer"})

    monkeypatch.setattr(sdk_runtime, "open_model", open_model)
    transport = httpx.MockTransport(provider)
    monkeypatch.setattr(sdk_runtime, "AgentMetadataClient",
                        lambda model: run_events.AgentMetadataClient(model, transport=transport))
    events = []
    run_events.configure(sink=events.append)

    @run_events.trace_run("conversation")
    def run():
        run_events.bind_run_id("fixture-run")
        return sdk_runtime.run_agent("fixture", _PRIVATE + "instructions", _PRIVATE + "prompt",
                                     None, [read_material])

    try:
        if outcome == "answer":
            assert run() == _PRIVATE + "answer"
            assert executed == [_PRIVATE + "tool-input"]
            assert calls[1]["messages"][-1]["content"] == _PRIVATE + "tool-result"
        else:
            with pytest.raises(llm.LLMError) as error:
                run()
            if outcome == "invalid_tool":
                assert isinstance(error.value, sdk_runtime.InvalidTermination)
                assert error.value.diagnostic.kind == error_code
                assert _PRIVATE not in error.value.diagnostic.model_dump_json()
            else:
                assert llm.model_error_trace_code(str(error.value)) == error_code
            assert not executed
    finally:
        run_events.shutdown()
    assert calls[0]["messages"][-1]["content"] == _PRIVATE + "prompt"
    assert _PRIVATE not in logs.text
    assert all(_PRIVATE not in line for line in events)
    spans = [item for item in map(json.loads, events) if item["stage"] == "model_call"]
    assert len(spans) == len(calls)
    for span in spans:
        assert span["model"] == _RUNTIME.model and span["run_id"] == "fixture-run"
        assert span["duration_ms"] >= 0
        assert span.get("http_status") == status
        assert span.get("error_code") == stage_error


def test_stream_protects_deferred_read_and_close(logs, monkeypatch):
    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            chunk = {"choices": [{"index": 0, "delta": {"content": _PRIVATE + "stream"}}]}
            yield f"data: {json.dumps(chunk)}\n\n".encode()
            # MockTransport bypasses httpcore. Exercise its deferred exception logging too.
            try:
                raise httpx.ReadError(_PRIVATE + "stream-error")
            except httpx.ReadError:
                logging.getLogger("httpcore.http11").exception("Stream failed")
                raise

        def close(self):
            logging.getLogger("httpcore.connection").warning("close %s", _PRIVATE + "stream-close")

    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Stream()))
    client = run_events.MetadataClient(_RUNTIME.model, transport=transport)
    monkeypatch.setattr(llm, "MetadataClient", lambda _: client)
    monkeypatch.setattr(llm, "_clients", {})
    with client:
        chunks = chat_stream([{"role": "user", "content": _PRIVATE + "prompt"}])
        assert next(chunks) == _PRIVATE + "stream"
        logging.getLogger("httpx").info("unrelated request while stream is paused")
        with pytest.raises(llm.LLMError):
            next(chunks)
    assert "unrelated request while stream is paused" in logs.text
    assert _PRIVATE not in logs.text
