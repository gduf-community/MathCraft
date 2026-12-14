"""Verify Chat Completions policies against the actual SDK HTTP payload."""

import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Event
from types import ModuleType

import httpx
import pytest
from agents import ToolOutputImage, ToolOutputText, function_tool, get_current_trace

from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import llm, memory, qa, sdk_runtime
from app.services.rag.sdk_runtime import open_model
from app.services.run_events import AgentMetadataClient

_OFFICIAL = "https://api.openai.com/v1"
_COMPATIBLE = "https://api.openai.com.gateway.invalid/v1"
_ANSWER = {"related": True, "answer": "The answer is 4.", "coverage": "Arithmetic"}


@pytest.fixture(autouse=True)
def pdf_context(monkeypatch):
    """Keep runtime tests independent of PDF storage and context setup."""
    module = ModuleType("app.services.rag.pdf_context")
    monkeypatch.setattr(
        module, "prepare_agent", lambda name, instructions, inputs, tools: (
            instructions, inputs, tools,
        ), raising=False,
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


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


@pytest.mark.parametrize(("arguments", "category"), [
    ('{"secret":"fixture-private",', "truncated"),
    ('{"secret":"fixture-private"}', "schema_mismatch"),
    ('["fixture-private"]', "top_level_non_object"),
])
def test_sdk_strategy_tool_format_has_safe_diagnostic(wire, arguments, category):
    @function_tool(failure_error_function=None)
    def decide(count: int) -> int:
        """Return the requested count."""
        pytest.fail("invalid arguments reached the business tool")

    def response(request, body):
        reply = _completion(body["model"], tool=("decide", {})).json()
        reply["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = arguments
        return httpx.Response(200, json=reply)

    wire(response)
    with pytest.raises(sdk_runtime.InvalidTermination) as error:
        sdk_runtime.run_agent(
            "question_batch_strategy", "Choose an action.", "Fixture", _user_key(_COMPATIBLE),
            [decide], terminal_tools=["decide"],
        )
    diag = error.value.diagnostic
    assert (diag.kind, diag.stage, diag.client) == ("invalid_termination", "refill", "sdk")
    assert diag.format_error == category and diag.response_fragment
    assert (diag.json_error_position is not None) == (category == "truncated")
    assert diag.http_status is None
    assert "fixture-private" not in diag.model_dump_json() + str(error.value)


def test_sdk_json_tool_business_failure_keeps_its_type(wire):
    @function_tool(failure_error_function=None)
    def read_rows() -> int:
        """Read fixture rows."""
        raise ValueError("fixture business error")

    wire(lambda _, body: _completion(body["model"], tool=("read_rows", {})))
    with pytest.raises(ValueError, match="fixture business error"):
        sdk_runtime.run_json_agent(
            "fixture_reader", "Read rows.", "Fixture", _user_key(_COMPATIBLE), tools=[read_rows],
        )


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
    with pytest.raises(llm.LLMError, match=llm._INVALID_JSON) as caught:
        sdk_runtime.run_json_agent("fixture", "Return JSON", "Solve", _user_key(_COMPATIBLE))
    diagnostic = caught.value.diagnostic
    assert diagnostic.client == "sdk" and diagnostic.response_fragment == text
    assert diagnostic.format_error == ("truncated" if text == "{" else "top_level_non_object")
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


@pytest.mark.parametrize("url", [_OFFICIAL, _COMPATIBLE])
@pytest.mark.parametrize("json_mode", [False, True])
def test_tool_images_reach_api_after_all_parallel_receipts_once(wire, url, json_mode):
    calls = []
    started = set()
    both_started = asyncio.Event()
    images = [f"data:image/png;base64,fixture{i}" for i in range(3)]

    async def rendezvous(name):
        started.add(name)
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2)

    @function_tool(failure_error_function=None)
    async def read_page() -> list[ToolOutputText | ToolOutputImage]:
        """Read a page with source metadata and two images."""
        await rendezvous("page")
        return [
            ToolOutputText(text="document=fixture; version=1; page=3"),
            ToolOutputImage(image_url=images[0], detail="low"),
            ToolOutputImage(image_url=images[1], detail="high"),
        ]

    @function_tool(failure_error_function=None)
    async def read_diagram() -> ToolOutputImage:
        """Read an image-only diagram."""
        await rendezvous("diagram")
        return ToolOutputImage(image_url=images[2])

    @function_tool(failure_error_function=None)
    def read_text() -> str:
        """Read another excerpt in a later round."""
        return "additional excerpt"

    def handler(request, body):
        calls.append(body)
        if len(calls) == 1:
            return _completion(body["model"], tools=[("read_page", {}), ("read_diagram", {})])
        messages = body["messages"]
        receipts = [message for message in messages if message["role"] == "tool"]
        assert all(isinstance(message["content"], str) for message in receipts)
        assert receipts[0]["content"] == "document=fixture; version=1; page=3"
        assert receipts[1]["content"]
        assert all("data:image" not in message["content"] for message in receipts)
        image_messages = [
            message for message in messages
            if message["role"] == "user" and isinstance(message["content"], list)
        ]
        assert len(image_messages) == 2
        assert messages.index(image_messages[0]) > messages.index(receipts[1])
        for message, name in zip(image_messages, ("read_page", "read_diagram"), strict=True):
            assert f"call_id=call_{name}" in message["content"][0]["text"]
            assert name in message["content"][0]["text"]
        parts = [
            part["image_url"] for message in image_messages for part in message["content"]
            if part["type"] == "image_url"
        ]
        assert parts == [
            {"url": images[0], "detail": "low"},
            {"url": images[1], "detail": "high"},
            {"url": images[2], "detail": "auto"},
        ]
        if len(calls) == 2:
            return _completion(body["model"], tool=("read_text", {}))
        assert messages[:-2] == calls[1]["messages"]
        return _completion(body["model"], text='{"ok":true}' if json_mode else "OK")

    wire(handler)
    args = ("fixture", "Read sources and reply in JSON", "Solve", _user_key(url))
    tools = [read_page, read_diagram, read_text]
    result = (
        sdk_runtime.run_json_agent(*args, tools=tools) if json_mode
        else sdk_runtime.run_agent(*args, tools)
    )
    assert result == ({"ok": True} if json_mode else "OK")
    assert len(calls) == 3


def test_tool_image_compatibility_probe_keeps_payload_and_does_not_replay(wire):
    calls, reads = [], []

    @function_tool(failure_error_function=None)
    def read_page() -> ToolOutputImage:
        """Read the fixture page once."""
        reads.append(1)
        return ToolOutputImage(image_url="data:image/png;base64,fixture")

    def handler(request, body):
        calls.append(body)
        if len(calls) == 1:
            return _completion(body["model"], tool=("read_page", {}))
        if len(calls) == 2:
            return httpx.Response(400, json={"error": {"message": "Unsupported thinking option"}})
        assert body["messages"] == calls[1]["messages"]
        assert body["messages"][-1]["content"][-1]["type"] == "image_url"
        return _completion(body["model"], text="OK")

    wire(handler)
    assert sdk_runtime.run_agent(
        "fixture", "Read page", "Solve", _user_key(_COMPATIBLE), [read_page],
        max_output_tokens=600,
    ) == "OK"
    assert reads == [1]
    assert len(calls) == 3


@pytest.mark.parametrize("error", [
    {"code": "unsupported_modality", "message": "fixture rejection"},
    {"message": "This endpoint does not support image content"},
])
def test_model_image_rejection_is_friendly_and_does_not_log_image(wire, caplog, error):
    calls = []
    image = "data:image/png;base64,fixture-private-image"

    @function_tool(failure_error_function=None)
    def read_page() -> ToolOutputImage:
        """Read a fixture image."""
        return ToolOutputImage(image_url=image)

    def handler(request, body):
        calls.append(body)
        if len(calls) == 1:
            return _completion(body["model"], tool=("read_page", {}))
        assert body["messages"][-1]["content"][-1]["image_url"]["url"] == image
        return httpx.Response(400, json={"error": {**error, "echo": image}})

    wire(handler)
    caplog.set_level("DEBUG")
    with pytest.raises(llm.LLMError, match=llm.IMAGE_UNSUPPORTED) as caught:
        sdk_runtime.run_agent(
            "fixture", "Read page", "Solve", _user_key(_COMPATIBLE, model="unknown-name"),
            [read_page],
        )
    assert len(calls) == 2
    assert image not in str(caught.value) and image not in caplog.text


@pytest.mark.parametrize("detail", ["low", "high"])
def test_tool_images_are_budgeted_before_api_without_counting_base64(wire, monkeypatch, detail):
    calls = []
    image = "data:image/png;base64," + "A" * 100_000
    monkeypatch.setattr(sdk_runtime.context_budget, "window_for", lambda *_: (
        sdk_runtime.context_budget.ContextBudget(2000, 2000, 1500, 1800)
    ))

    @function_tool(failure_error_function=None)
    def read_page() -> ToolOutputImage:
        """Read a large encoded image."""
        return ToolOutputImage(image_url=image, detail=detail)

    def handler(request, body):
        calls.append(body)
        if len(calls) == 1:
            return _completion(body["model"], tool=("read_page", {}))
        assert body["messages"][-1]["content"][-1]["image_url"]["url"] == image
        return _completion(body["model"], text="OK")

    wire(handler)
    args = ("fixture", "Read page", "Solve", _user_key(_OFFICIAL), [read_page])
    if detail == "low":
        assert sdk_runtime.run_agent(*args) == "OK"
        assert len(calls) == 2
    else:
        with pytest.raises(sdk_runtime.ContextLimitError):
            sdk_runtime.run_agent(*args)
        assert len(calls) == 1


@pytest.mark.parametrize("stop", ["cancel", "file_id"])
def test_tool_image_unavailable_or_canceled_never_sends_lossy_request(wire, stop):
    calls = []
    canceled = Event()

    @function_tool(failure_error_function=None)
    def read_page() -> ToolOutputImage:
        """Return an image or cancel after reading."""
        if stop == "cancel":
            canceled.set()
            return ToolOutputImage(image_url="data:image/png;base64,fixture")
        return ToolOutputImage(file_id="file-fixture")

    def check():
        if canceled.is_set():
            raise GenerationCanceled

    def handler(request, body):
        calls.append(body)
        return _completion(body["model"], tool=("read_page", {}))

    wire(handler)
    error = GenerationCanceled if stop == "cancel" else llm.LLMError
    with pytest.raises(error):
        sdk_runtime.run_agent(
            "fixture", "Read page", "Solve", _user_key(_OFFICIAL), [read_page],
            cancel_check=check,
        )
    assert len(calls) == 1


@pytest.mark.parametrize("json_mode", [False, True])
def test_prepare_agent_runs_once_and_injects_all_inputs_before_retry(
    wire, monkeypatch, pdf_context, json_mode,
):
    preparations, calls = [], []

    @function_tool(failure_error_function=None)
    def injected_reader() -> str:
        """Read injected context."""
        return "fixture source"

    def prepare(name, instructions, inputs, tools):
        preparations.append((name, instructions, inputs, tools))
        return "Prepared JSON instructions", "Prepared input", [injected_reader]

    monkeypatch.setattr(pdf_context, "prepare_agent", prepare)

    def handler(request, body):
        calls.append(body)
        assert body["messages"][0]["content"] == "Prepared JSON instructions"
        assert body["messages"][1]["content"] == "Prepared input"
        assert body["tools"][0]["function"]["name"] == "injected_reader"
        text = "{" if json_mode and len(calls) == 1 else '{"ok":true}'
        return _completion(body["model"], text=text)

    wire(handler)
    args = ("fixture", "Original JSON", "Original input", _user_key(_OFFICIAL))
    if json_mode:
        assert sdk_runtime.run_json_agent(*args, retries=1) == {"ok": True}
    else:
        assert sdk_runtime.run_agent(*args, []) == '{"ok":true}'
    assert preparations == [("fixture", "Original JSON", "Original input", [])]


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize(("provider_overflow", "hard_limit"), [
    (False, 22000), (True, 22000), (False, 3000),
])
def test_compaction_preserves_prepared_pdf_evidence_in_api_payload(
    wire, monkeypatch, pdf_context, json_mode, provider_overflow, hard_limit,
):
    calls, fitted, prepared = [], [], []
    image = "data:image/png;base64,fixture-pinned-page"
    evidence = {"role": "user", "content": [
        {"type": "input_text", "text": (
            "【本轮原页核对依据；修正未经独立确认】"
            '{"reference_id":"fixture-reference","original_version":"v1",'
            '"original_text":"x2","corrected_text":"x^2"}'
        )},
        {"type": "input_image", "image_url": image, "detail": "high"},
    ]}

    def prepare(name, instructions, inputs, tools):
        prepared.append(inputs)
        return instructions, [evidence, *inputs], tools

    def fit(runtime, budget, target, *, compact):
        assert compact
        fitted.append(target)
        return memory.ConversationHistory(
            [], summary="compressed history", fit=fit, check_access=lambda: None,
        )

    history = memory.ConversationHistory(
        [{"role": "user", "text": "prior " * 4000}], summary="",
        fit=fit, check_access=lambda: None,
    )
    monkeypatch.setattr(pdf_context, "prepare_agent", prepare)
    monkeypatch.setattr(sdk_runtime.context_budget, "window_for", lambda *_: (
        sdk_runtime.context_budget.ContextBudget(
            24000, 24000, min(hard_limit, 18000 if provider_overflow else 6000), hard_limit,
        )
    ))

    @function_tool(failure_error_function=None)
    def read_more() -> str:
        """Read more text after history compaction."""
        return "additional excerpt"

    def handler(request, body):
        calls.append(body)
        assert hard_limit >= 4096, "fixed evidence exceeding the hard limit must not reach the API"
        messages = body["messages"]
        assert messages[1] == {"role": "user", "content": [
            {"type": "text", "text": evidence["content"][0]["text"]},
            {"type": "image_url", "image_url": {"url": image, "detail": "high"}},
        ]}
        assert json.dumps(messages, ensure_ascii=False).count(image) == 1
        if provider_overflow and len(calls) == 1:
            return httpx.Response(400, json={"error": {
                "code": "context_length_exceeded", "message": "maximum context length",
            }})
        assert "compressed history" in messages[2]["content"]
        assert messages[3] == {"role": "user", "content": "Current request"}
        if len(calls) == (2 if provider_overflow else 1):
            return _completion(body["model"], tool=("read_more", {}))
        assert messages[-1]["role"] == "tool"
        return _completion(body["model"], text='{"ok":true}' if json_mode else "OK")

    wire(handler)
    with memory.bind_conversation_input(
        "fixture", history, lambda recent: memory.conversation_input(recent, "Current request"),
    ) as inputs:
        args = ("fixture", "Reply in JSON", inputs, _user_key(_OFFICIAL))

        def invoke():
            return (
                sdk_runtime.run_json_agent(*args, tools=[read_more]) if json_mode
                else sdk_runtime.run_agent(*args, [read_more])
            )

        if hard_limit < 4096:
            with pytest.raises(sdk_runtime.ContextLimitError):
                invoke()
            assert not calls and len(prepared) == len(fitted) == 1
            return
        result = invoke()
        assert inputs is prepared[0]
        assert len(inputs) == 2 and inputs[-1]["content"] == "Current request"
    assert result == ({"ok": True} if json_mode else "OK")
    assert len(prepared) == len(fitted) == 1
    assert len(calls) == (3 if provider_overflow else 2)


def test_compaction_keeps_pdf_and_current_upload_once(wire, monkeypatch, pdf_context):
    page = "data:image/png;base64,fixture-page"
    upload = "data:image/png;base64,fixture-upload"
    evidence = sdk_runtime.user_input("PDF evidence", [page])

    def prepare(name, instructions, inputs, tools):
        return instructions, [evidence, *inputs], tools

    def fit(runtime, budget, target, *, compact):
        return memory.ConversationHistory(
            [], summary="summary", fit=fit, check_access=lambda: None,
        )

    def render(recent):
        text = json.dumps({"history": recent, "summary": getattr(recent, "summary", ""),
                           "request": "current request"})
        return [sdk_runtime.user_input(text, [upload], image_filenames=("exercise.png",))]

    history = memory.ConversationHistory(
        [{"role": "user", "text": "obsolete " * 8000}], summary="",
        fit=fit, check_access=lambda: None,
    )
    monkeypatch.setattr(pdf_context, "prepare_agent", prepare)
    monkeypatch.setattr(sdk_runtime.context_budget, "window_for", lambda *_: (
        sdk_runtime.context_budget.ContextBudget(24000, 24000, 10000, 12000)
    ))

    def handler(request, body):
        sent = json.dumps(body["messages"], ensure_ascii=False)
        assert "obsolete" not in sent
        assert sent.index(page) < sent.index(upload)
        for value in (page, upload, "current request", "exercise.png"):
            assert sent.count(value) == 1
        return _completion(body["model"], text="OK")

    wire(handler)
    with memory.bind_conversation_input("fixture", history, render) as inputs:
        assert sdk_runtime.run_agent(
            "fixture", "Answer", inputs, _user_key(_OFFICIAL), [],
        ) == "OK"
