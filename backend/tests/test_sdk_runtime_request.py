"""Verify Chat Completions policies against the actual SDK HTTP payload."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Event

import httpx
import pytest
from agents import function_tool, get_current_trace

from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import llm, memory, qa, sdk_runtime
from app.services.rag.sdk_runtime import open_model
from app.services.run_events import AgentMetadataClient

_OFFICIAL = "https://api.openai.com/v1"
_COMPATIBLE = "https://api.openai.com.gateway.invalid/v1"
_ANSWER = {"related": True, "answer": "The answer is 4.", "coverage": "Arithmetic"}


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr(sdk_runtime, "open_model", open_model)
    monkeypatch.setattr(llm, "_thinking_off_cache", {})
    monkeypatch.setattr(llm, "_thinking_variant_cache", {})

    def install(handler):
        def intercept(request):
            assert request.url.path == "/v1/chat/completions"
            trace = get_current_trace()
            assert trace is None or trace.export() is None
            return handler(request, json.loads(request.content))

        transport = httpx.MockTransport(intercept)
        monkeypatch.setattr(sdk_runtime, "AgentMetadataClient", lambda model: AgentMetadataClient(
            model, transport=transport,
        ))

    return install


def _completion(model, *, text=None, tool=None, tools=None, call_id=None):
    message = {"role": "assistant", "content": text}
    if tools is not None:
        message["tool_calls"] = [
            {
                "id": f"call_{name}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for name, arguments in tools
        ]
    elif tool is not None:
        name, arguments = tool
        message["tool_calls"] = [{
            "id": call_id or f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }]
    return httpx.Response(200, json={
        "id": "fixture-completion", "object": "chat.completion", "created": 1, "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if tool is not None or tools else "stop"}],
    })


def _user_key(base_url, model="fixture-model"):
    return llm.ResolvedApiKey(llm.LlmRuntime("fixture-personal-key", base_url, model, "personal"))


@pytest.mark.parametrize(("personal_url", "platform_url", "status"), [
    (_OFFICIAL, _COMPATIBLE, 401),
    (_COMPATIBLE, _OFFICIAL, 403),
])
def test_smalltalk_payload_follows_provider_on_auth_fallback(
    wire, monkeypatch, personal_url, platform_url, status,
):
    platform = ("fixture-platform-key", platform_url, "platform-model")
    monkeypatch.setattr(llm, "get_platform_llm", lambda: platform)
    calls = []

    def handler(request, body):
        calls.append((request.url.host, request.headers["authorization"], body))
        if len(calls) == 1:
            return httpx.Response(status, json={"error": {"message": "fixture auth failure"}})
        return _completion(body["model"], text="Hello.")

    wire(handler)
    assert memory.answer_casually("qa", "Fixture", [], "Hello", _user_key(personal_url)) == "Hello."
    assert len(calls) == 2
    for (host, authorization, body), url, key, model in zip(
        calls, (personal_url, platform_url), ("fixture-personal-key", platform[0]),
        ("fixture-model", platform[2]), strict=True,
    ):
        assert host == httpx.URL(url).host
        assert authorization == f"Bearer {key}"
        assert body["model"] == model
        assert body["messages"][-1] == {"role": "user", "content": "Hello"}
        assert "chat_template_kwargs" not in body
        if url == _OFFICIAL:
            assert body["store"] is False
            assert body["max_completion_tokens"] == 600
            assert "max_tokens" not in body and "thinking" not in body
        else:
            assert body["max_tokens"] == 600
            assert body["thinking"] == {"type": "disabled"}
            assert "store" not in body and "max_completion_tokens" not in body


@pytest.mark.parametrize("url", [_OFFICIAL, _COMPATIBLE])
def test_uncapped_sdk_mode_only_applies_store_policy(wire, url):
    def handler(request, body):
        assert {"max_tokens", "max_completion_tokens", "thinking",
                "chat_template_kwargs"}.isdisjoint(body)
        if url == _OFFICIAL:
            assert body["store"] is False
        else:
            assert "store" not in body
        return _completion(body["model"], text="OK")

    wire(handler)
    assert sdk_runtime.run_agent("fixture", "Reply", "Test", _user_key(url), []) == "OK"


def test_sdk_model_calls_share_process_slot(wire, monkeypatch):
    monkeypatch.setattr(llm, "_model_call_slots", BoundedSemaphore(1))
    first_started, release_first, second_started = Event(), Event(), Event()
    calls = []

    def handler(request, body):
        calls.append(body)
        if len(calls) == 1:
            first_started.set()
            assert release_first.wait(5)
        else:
            second_started.set()
        return _completion(body["model"], text="OK")

    wire(handler)
    args = ("fixture", "Reply", "Hello", _user_key(_OFFICIAL), [])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(sdk_runtime.run_agent, *args)
        assert first_started.wait(5)
        second = pool.submit(sdk_runtime.run_agent, *args)
        assert not second_started.wait(0.2)
        release_first.set()
        assert first.result(timeout=5) == "OK"
        assert second.result(timeout=5) == "OK"

    assert len(calls) == 2


def test_sdk_releases_model_slot_while_tool_waits_for_retrieval(wire, monkeypatch):
    """A retrieval worker can request a rewrite while an SDK tool waits for it."""
    monkeypatch.setattr(llm, "_model_call_slots", BoundedSemaphore(1))
    tool_waiting, retrieval_done = Event(), Event()

    @function_tool(failure_error_function=None)
    def read_material() -> str:
        """Read a fixture excerpt after retrieval completes."""
        tool_waiting.set()
        assert retrieval_done.wait(3), "model rewrite could not finish while the tool waited"
        return "fixture excerpt"

    def handler(request, body):
        if body["messages"][-1]["content"] == "Rewrite query":
            return _completion(body["model"], text='{"query":"algebra"}')
        return _completion(body["model"], tool=("read_material", {}))

    def rewrite_in_retrieval_worker():
        result = sdk_runtime.run_json_agent("rewrite", "Rewrite", "Rewrite query", key)
        retrieval_done.set()
        return result

    wire(handler)
    key = _user_key(_OFFICIAL)
    with ThreadPoolExecutor(max_workers=2) as pool:
        turn = pool.submit(
            sdk_runtime.run_agent, "answer", "Read material", "Explain algebra", key,
            [read_material], terminal_tools=["read_material"],
        )
        assert tool_waiting.wait(3)
        rewrite = pool.submit(rewrite_in_retrieval_worker)
        assert rewrite.result(timeout=3) == {"query": "algebra"}
        assert turn.result(timeout=3) == "fixture excerpt"


def test_official_qa_sends_completion_token_budget(wire):
    def handler(request, body):
        assert body["store"] is False
        assert body["max_completion_tokens"] == 2400
        assert {"max_tokens", "thinking", "chat_template_kwargs"}.isdisjoint(body)
        return _completion(body["model"], tool=("answer_from_material", _ANSWER))

    wire(handler)
    assert qa.answer_with_sdk(
        [{"role": "user", "content": "What is 2 + 2?"}], instructions="Answer with a source",
        api_key=_user_key(_OFFICIAL), tools=[], cancel_check=None,
    ) == _ANSWER


@pytest.mark.parametrize("accept_vllm", [True, False], ids=["vllm", "no-thinking-option"])
def test_compatible_qa_reprobes_after_tool_without_replaying_it(wire, accept_vllm):
    tool_calls = []
    calls = []

    @function_tool(failure_error_function=None)
    def read_material(query: str) -> str:
        """Read the fixture material."""
        tool_calls.append(query)
        return "2 + 2 = 4"

    def handler(request, body):
        calls.append(body)
        if len(calls) == 1:
            return _completion(body["model"], tool=("read_material", {"query": "addition"}))
        if "thinking" in body or (not accept_vllm and "chat_template_kwargs" in body):
            return httpx.Response(400, json={"error": {"message": "Unsupported thinking option"}})
        return _completion(body["model"], tool=("answer_from_material", _ANSWER))

    wire(handler)
    for _ in range(2):
        assert qa.answer_with_sdk(
            [{"role": "user", "content": "What is 2 + 2?"}], instructions="Answer with a source",
            api_key=_user_key(_COMPATIBLE), tools=[read_material], cancel_check=None,
        ) == _ANSWER
    assert tool_calls == ["addition"]
    assert len(calls) == (4 if accept_vllm else 5)
    for body in calls:
        assert body["max_tokens"] == 2400
        assert "max_completion_tokens" not in body and "store" not in body
    for body in calls[1:-1]:
        assert body["messages"] == calls[1]["messages"]
        assert body["messages"][-1] == {
            "role": "tool", "tool_call_id": "call_read_material", "content": "2 + 2 = 4",
        }
    assert calls[0]["thinking"] == calls[1]["thinking"] == {"type": "disabled"}
    assert calls[2]["chat_template_kwargs"] == {"thinking": False}
    assert "thinking" not in calls[-1]
    if accept_vllm:
        assert calls[-1]["chat_template_kwargs"] == {"thinking": False}
    else:
        assert "chat_template_kwargs" not in calls[-2] and "chat_template_kwargs" not in calls[-1]


def test_cancellation_stops_a_compatibility_probe(wire):
    canceled = Event()
    calls = []

    def handler(request, body):
        calls.append(body)
        canceled.set()
        return httpx.Response(422, json={"error": {"message": "Unsupported thinking option"}})

    def check():
        if canceled.is_set():
            raise GenerationCanceled

    wire(handler)
    with pytest.raises(GenerationCanceled):
        memory.answer_casually("qa", "Fixture", [], "Hello", _user_key(_COMPATIBLE),
                               cancel_check=check)
    assert len(calls) == 1


def test_missing_compatible_model_does_not_retry_thinking_options(wire):
    calls = []

    def handler(request, body):
        calls.append(body)
        return httpx.Response(404, json={
            "error": {"code": "model_not_found", "message": "Unknown fixture model"},
        })

    wire(handler)
    with pytest.raises(llm.LLMError):
        sdk_runtime.run_agent("fixture", "Reply", "Hello", _user_key(_COMPATIBLE), [], max_output_tokens=600)
    assert len(calls) == 1


def test_compatible_model_retries_when_404_names_the_rejected_thinking_parameter(wire):
    calls = []

    def handler(request, body):
        calls.append(body)
        if "thinking" in body:
            return httpx.Response(404, json={
                "error": {"param": "thinking", "message": "Unsupported thinking option"},
            })
        assert body["chat_template_kwargs"] == {"thinking": False}
        return _completion(body["model"], text="OK")

    wire(handler)
    assert sdk_runtime.run_agent(
        "fixture", "Reply", "Hello", _user_key(_COMPATIBLE), [], max_output_tokens=600,
    ) == "OK"
    assert len(calls) == 2



@pytest.mark.parametrize("thinking", [True, False, None])
def test_json_agent_requests_object_mode_and_explicit_thinking(wire, thinking):
    calls = []

    def handler(request, body):
        calls.append(body)
        if body.get("chat_template_kwargs") == {"thinking": True}:
            return httpx.Response(422, json={"error": {"message": "Unsupported option"}})
        text = r'{"answer":"x \neq \frac{1}{2}"}'
        if len([call for call in calls if "chat_template_kwargs" not in call]) > 1:
            text = f"```json\n{text}\n```"
        return _completion(body["model"], text=text)

    wire(handler)
    for _ in range(2):
        assert sdk_runtime.run_json_agent(
            "fixture", "Return JSON", "Solve", _user_key(_COMPATIBLE),
            max_output_tokens=500, temperature=0.2, thinking=thinking,
        ) == {"answer": r"x \neq \frac{1}{2}"}

    assert len(calls) == (3 if thinking else 2)
    for body in calls:
        assert body["response_format"] == {"type": "json_object"}
        assert body["temperature"] == 0.2
        assert body["max_tokens"] == 500
        assert "store" not in body and "max_completion_tokens" not in body
    for body in calls[-2:]:
        if thinking is None:
            assert "thinking" not in body
        else:
            assert body["thinking"] == {"type": "enabled" if thinking else "disabled"}
        assert "chat_template_kwargs" not in body


@pytest.mark.parametrize("terminal", [True, False], ids=["terminal-tool", "json-agent"])
def test_sdk_forces_the_first_tool_and_continues_only_for_json(wire, terminal):
    calls = []
    tool_calls = []

    @function_tool(failure_error_function=None)
    def verify(value: int) -> dict[str, int]:
        """Verify the fixture value."""
        tool_calls.append(value)
        return {"answer": value}

    def handler(request, body):
        calls.append(body)
        assert body["parallel_tool_calls"] is True
        if len(calls) == 1:
            assert body["tool_choice"] == {"type": "function", "function": {"name": "verify"}}
            return _completion(body["model"], tool=("verify", {"value": 4}))
        assert body.get("tool_choice") in (None, "auto")
        assert body["response_format"] == {"type": "json_object"}
        assert body["messages"][-1]["role"] == "tool"
        return _completion(body["model"], text='{"answer":4}')

    wire(handler)
    args = ("fixture", "Verify and return JSON", "Solve", _user_key(_OFFICIAL))
    if terminal:
        result = sdk_runtime.run_agent(
            *args, [verify], first_tool="verify", terminal_tools=["verify"],
        )
    else:
        result = sdk_runtime.run_json_agent(*args, tools=[verify], first_tool="verify")
    assert result == {"answer": 4}
    assert tool_calls == [4]
    assert len(calls) == (1 if terminal else 2)


def test_json_agent_escalates_budget_before_adding_format_feedback(wire):
    calls = []

    def handler(request, body):
        calls.append(body)
        text = '{"answer":4}' if len(calls) == 3 else '{"answer":'
        return _completion(body["model"], text=text)

    wire(handler)
    assert sdk_runtime.run_json_agent(
        "fixture", "Return JSON", "Solve", _user_key(_OFFICIAL),
        max_output_tokens=100, budget_escalations=1, retries=1,
    ) == {"answer": 4}
    assert [body["max_completion_tokens"] for body in calls] == [100, 160, 160]
    assert [body["temperature"] for body in calls] == [0.7, 0.3, 0.3]
    assert calls[0]["messages"] == calls[1]["messages"] == calls[2]["messages"][:-2]
    assert calls[2]["messages"][-2] == {"role": "assistant", "content": '{"answer":'}
    assert "JSON" in calls[2]["messages"][-1]["content"]


@pytest.mark.parametrize("text", ["[]", "{"])
def test_json_agent_rejects_invalid_output_without_implicit_retry(wire, text):
    calls = []

    def handler(request, body):
        calls.append(body)
        return _completion(body["model"], text=text)

    wire(handler)
    with pytest.raises(llm.LLMError, match=llm._INVALID_JSON):
        sdk_runtime.run_json_agent("fixture", "Return JSON", "Solve", _user_key(_COMPATIBLE))
    assert len(calls) == 1


def test_domain_gate_returns_missing_items_to_same_agent(wire):
    attempts = []

    @function_tool(failure_error_function=None)
    def deliver() -> dict[str, int]:
        """Check the current reviewed items."""
        attempts.append(None)
        return {"missing": max(0, 2 - len(attempts))}

    def handler(request, body):
        if attempts:
            assert body["messages"][-1]["role"] == "tool"
            assert "missing" in body["messages"][-1]["content"]
        return _completion(body["model"], tool=("deliver", {}), call_id=f"call_{len(attempts)}")

    wire(handler)
    result = sdk_runtime.run_agent(
        "delivery", "Deliver reviewed items", "Generate", _user_key(_OFFICIAL), [deliver],
        terminal_tools=["deliver"], accept_terminal=lambda output: output == {"missing": 0},
        max_turns=2,
    )
    assert result == {"missing": 0}
    assert len(attempts) == 2

def test_auth_failure_after_observation_cannot_replay_business_action(wire, monkeypatch):
    runs = []

    @function_tool(failure_error_function=None)
    def attempt() -> str:
        """Run a fixture business action."""
        runs.append(1)
        return "reviewed"

    def handler(request, body):
        if body["messages"][-1]["role"] == "tool":
            return httpx.Response(401, json={"error": {"message": "fixture expired"}})
        return _completion(body["model"], tool=("attempt", {}))

    wire(handler)
    monkeypatch.setattr(llm, "get_platform_llm", lambda: ("fixture-backup", _COMPATIBLE, "backup"))
    with pytest.raises(llm.LLMError):
        sdk_runtime.run_agent(
            "delivery", "Review", "Generate", _user_key(_OFFICIAL), [attempt],
            terminal_tools=["attempt"], accept_terminal=lambda _: False,
        )
    assert len(runs) == 1

def test_parallel_read_tools_from_provider_are_executed(wire):
    actions = []
    calls = 0

    @function_tool(failure_error_function=None)
    def read_catalog() -> str:
        """Read the fixture catalog."""
        actions.append("catalog")
        return "catalog"

    @function_tool(failure_error_function=None)
    def read_sources() -> str:
        """Read the fixture sources."""
        actions.append("sources")
        return "sources"

    def handler(request, body):
        nonlocal calls
        calls += 1
        assert body["parallel_tool_calls"] is True
        if calls == 1:
            return _completion(body["model"], tools=[("read_catalog", {}), ("read_sources", {})])
        return _completion(body["model"], text="complete")

    wire(handler)
    result = sdk_runtime.run_agent(
        "planner", "Read the catalog and sources", "Plan", _user_key(_OFFICIAL),
        [read_catalog, read_sources],
    )
    assert sorted(actions) == ["catalog", "sources"]
    assert result == "complete"


def test_terminal_tool_is_rejected_with_other_parallel_calls_before_execution(wire):
    actions = []

    @function_tool(failure_error_function=None)
    def deliver() -> str:
        """Submit the fixture plan."""
        actions.append("deliver")
        return "delivered"

    @function_tool(failure_error_function=None)
    def read_catalog() -> str:
        """Read the fixture catalog."""
        actions.append("catalog")
        return "catalog"

    def handler(request, body):
        return _completion(body["model"], tools=[("deliver", {}), ("read_catalog", {})])

    wire(handler)
    with pytest.raises(sdk_runtime.InvalidTermination):
        sdk_runtime.run_agent(
            "fixture", "Read and deliver", "Go", _user_key(_OFFICIAL),
            [deliver, read_catalog], terminal_tools=["deliver"],
        )
    assert actions == []
