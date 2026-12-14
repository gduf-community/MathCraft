"""Exercise opt-in evaluation evidence through the actual SDK model and tool loop."""

import asyncio
import json
from contextvars import copy_context

import httpx
import pytest
from agents import Agent, function_tool

from app.evaluation.capture import capture_case
from app.evaluation.schema import EvaluationCase, EvaluationDataset, ExpectedTool
from app.evaluation.scoring import evaluate
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag.chat_flow import ChatCanceled
from app.services.rag import context_budget, llm, material_retrieval, qa, sdk_runtime
from test_chat_modes import PNG, chat_context
from test_sdk_runtime_request import _COMPATIBLE, _completion, _user_key, wire


def test_capture_preserves_all_model_decisions_and_tool_results(wire):
    calls = []

    @function_tool(failure_error_function=None)
    def lookup_topic(topic: str) -> dict[str, str]:
        """Return synthetic material for the requested topic."""
        return {"material": topic + ": x + 3 = 7"}

    @function_tool(failure_error_function=None)
    def verify_answer(answer: int) -> dict[str, int]:
        """Verify a synthetic answer."""
        return {"answer": answer}

    def respond(request, body):
        calls.append(body)
        if len(calls) == 1:
            return _completion(body["model"], tool=("lookup_topic", {"topic": "equations"}))
        if len(calls) == 2:
            return _completion(body["model"], tool=("verify_answer", {"answer": 4}))
        return _completion(body["model"], text='{"answer":4}')

    wire(respond)
    with capture_case(approved_data="public") as capture:
        output = sdk_runtime.run_json_agent(
            "solver", "Use material and verify", "Solve x + 3 = 7", _user_key(_COMPATIBLE),
            tools=[lookup_topic, verify_answer],
        )
    case = capture.case(
        "trajectory", "agent", "Solve x + 3 = 7", actual_output=json.dumps(output),
        expected_tools=[ExpectedTool(name="lookup_topic", arguments={"topic": "equations"}),
                        ExpectedTool(name="verify_answer", arguments={"answer": 4})],
    )
    assert [span.kind for span in case.trajectory] == ["agent", "llm", "tool", "llm", "tool", "llm"]
    root, *steps = case.trajectory
    assert all(span.parent_id == root.id and span.status == "completed" for span in steps)
    tools = [span for span in steps if span.kind == "tool"]
    assert json.loads(tools[0].input) == {"topic": "equations"}
    assert json.loads(tools[1].output) == {"answer": 4}
    assert all(span.call_id for span in tools)
    assert "lookup_topic" in steps[0].output
    assert "material" in steps[2].input
    dataset = EvaluationDataset(version=1, cases=[case])
    assert EvaluationDataset.model_validate_json(dataset.model_dump_json()) == dataset


def test_provider_context_retry_keeps_tool_evidence_and_does_not_repeat_tool(wire, monkeypatch):
    output = "START " + "ordinary educational excerpt " * 270 + " END"
    requests = []
    executions = []
    monkeypatch.setattr(context_budget, "window_for", lambda *args: (
        context_budget.ContextBudget(20_000, 20_000, 9_000, 15_000)
    ))

    @function_tool(failure_error_function=None)
    def read_excerpt() -> str:
        """Read the synthetic textbook excerpt."""
        executions.append(True)
        return output

    def respond(request, body):
        requests.append(body["messages"])
        if len(requests) == 1:
            return _completion(body["model"], tool=("read_excerpt", {}))
        if len(requests) == 2:
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
        return _completion(body["model"], text="Excerpt processed.")

    wire(respond)
    with capture_case(approved_data="public") as capture:
        assert sdk_runtime.run_agent(
            "reader", "Read the excerpt.", "Read it.", _user_key(_COMPATIBLE), [read_excerpt],
        ) == "Excerpt processed."

    assert executions == [True]
    assert len(requests) == 3
    original, projected = requests[1][-1], requests[2][-1]
    assert original == {"role": "tool", "tool_call_id": "call_read_excerpt", "content": output}
    assert projected["tool_call_id"] == original["tool_call_id"]
    assert "工具结果已裁剪" in projected["content"]
    assert projected["content"].startswith("START ") and projected["content"].endswith(" END")
    case = capture.case("pruned-tool", "agent", "Read it.", actual_output="Excerpt processed.")
    [tool] = [span for span in case.trajectory if span.kind == "tool"]
    assert "工具结果已裁剪" not in tool.output
    assert "START " in tool.output
    model_spans = [span for span in case.trajectory if span.kind == "llm"]
    assert [span.status for span in model_spans] == ["completed", "error", "completed"]
    assert "工具结果已裁剪" in model_spans[-1].input


def test_nested_agent_belongs_to_the_executing_tool(wire):
    @function_tool(failure_error_function=None)
    async def consult() -> dict[str, int]:
        """Consult a nested synthetic agent."""
        return await asyncio.to_thread(
            sdk_runtime.run_json_agent, "inner", "Return the inner answer", "Compute 2+2",
            _user_key(_COMPATIBLE),
        )

    def respond(request, body):
        if body["messages"][0]["content"] == "Return the inner answer":
            return _completion(body["model"], text='{"answer":4}')
        if body["messages"][-1]["role"] == "tool":
            return _completion(body["model"], text='{"answer":4}')
        return _completion(body["model"], tool=("consult", {}))

    wire(respond)
    with capture_case(approved_data="public") as capture:
        output = sdk_runtime.run_json_agent(
            "outer", "Consult and answer", "Compute", _user_key(_COMPATIBLE), tools=[consult],
        )
    case = capture.case("nested", "agent", "Compute", actual_output=json.dumps(output))
    tool = next(span for span in case.trajectory if span.kind == "tool")
    inner = next(span for span in case.trajectory if span.name == "inner" and span.kind == "agent")
    assert inner.parent_id == tool.id
    assert inner.status == tool.status == "completed"


def test_failed_tool_retains_failure_without_exception_text(wire):
    @function_tool(failure_error_function=None)
    def fail() -> str:
        """Raise a synthetic private error."""
        raise ValueError("private-provider-detail")

    wire(lambda request, body: _completion(body["model"], tool=("fail", {})))
    with capture_case(approved_data="redacted") as capture:
        with pytest.raises(ValueError, match="private-provider-detail"):
            sdk_runtime.run_json_agent("failure", "Fail", "Fail", _user_key(_COMPATIBLE), tools=[fail])
    case = capture.case("failed", "agent", "Fail", actual_output="Run failed")
    assert case.trajectory[0].status == "error"
    assert case.trajectory[-1].status == "error"
    assert "private-provider-detail" not in case.model_dump_json()


@pytest.mark.parametrize("cancel_type", [GenerationCanceled, ChatCanceled])
def test_business_tool_cancellation_is_not_a_model_error(wire, cancel_type):
    @function_tool(failure_error_function=None)
    def cancel() -> str:
        """Cancel the isolated business operation."""
        raise cancel_type()

    wire(lambda request, body: _completion(body["model"], tool=("cancel", {})))
    with capture_case(approved_data="public") as capture:
        with pytest.raises(cancel_type):
            sdk_runtime.run_json_agent("cancel", "Cancel", "Cancel", _user_key(_COMPATIBLE), tools=[cancel])
    case = capture.case("cancel-tool", "agent", "Cancel", actual_output="Canceled")
    assert case.trajectory[0].status == "canceled"
    assert case.trajectory[-1].status == "canceled"


@pytest.mark.asyncio
async def test_canceled_tool_and_run_retain_canceled_status(sdk_model):
    started = asyncio.Event()

    @function_tool(failure_error_function=None)
    async def wait_tool() -> str:
        """Wait until the isolated request is canceled."""
        started.set()
        await asyncio.Future()
        return "unreachable"

    original = wait_tool.on_invoke_tool
    sdk_model.on_tool("wait_tool", lambda _: {})
    agent = Agent(name="cancel", instructions="Wait", model=sdk_model, tools=[wait_tool])
    with capture_case(approved_data="public") as capture:
        task = asyncio.create_task(sdk_runtime._run_turn(agent, "Wait", None))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    case = capture.case("canceled", "agent", "Wait", actual_output="Canceled")
    assert case.trajectory[0].status == "canceled"
    assert case.trajectory[-1].status == "canceled"
    assert wait_tool.on_invoke_tool is original


def test_conversation_capture_links_two_actual_sdk_requests(wire):
    wire(lambda request, body: _completion(body["model"], text="Use addition to solve it."))
    with capture_case(approved_data="public") as capture:
        with capture.turn("I am a seventh-grade student.") as turn:
            answer = sdk_runtime.run_agent(
                "tutor", "Teach simply", "I am a seventh-grade student.", _user_key(_COMPATIBLE), [],
            )
            turn.reply(answer)
        with capture.turn("Explain equations at my grade level.") as turn:
            answer = sdk_runtime.run_agent(
                "tutor", "Teach simply", [
                    {"role": "user", "content": "I am a seventh-grade student."},
                    {"role": "assistant", "content": "Use addition to solve it."},
                    {"role": "user", "content": "Explain equations at my grade level."},
                ], _user_key(_COMPATIBLE), [],
            )
            turn.reply(answer)
    case = capture.case("conversation", "conversation", "Teach equations")
    assert [turn.role for turn in case.turns] == ["user", "assistant", "user", "assistant"]
    assert case.turns[1].span_ids == [case.trajectory[0].id]
    assert case.turns[3].span_ids == [case.trajectory[2].id]
    assert "seventh-grade" in case.trajectory[3].input


def test_actual_qa_conversation_can_be_captured_across_http_requests(
    client, teacher, chat_context, monkeypatch,
):
    monkeypatch.setattr(qa, "_prefetch_material", lambda *args, **kwargs: (
        material_retrieval.MaterialHits("public-v1", [
            {"chunk_id": "public-equation", "text": "An equation preserves equality."},
        ]), None,
    ))
    _, _, session_id, _ = chat_context
    with capture_case(approved_data="public") as capture:
        for message in ("请讲一讲方程", "按照刚才的内容继续解释"):
            with capture.turn(message) as turn:
                response = client.post(
                    f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                    json={"message": message, "mode": "qa"},
                )
                assert response.status_code == 200, response.text
                turn.reply(response.json()["reply"])
    case = capture.case("http-conversation", "conversation", "Explain equations")
    assert case.qa is None
    assert len(case.turns) == 4
    assert all(turn.span_ids for turn in case.turns if turn.role == "assistant")
    assert any(span.name == "answer_from_material" for span in case.trajectory)


def test_short_window_summary_survives_reopening_and_switching_chat_mode(
    client, teacher, chat_context, wire, monkeypatch,
):
    _, _, session_id, _ = chat_context
    session_url = f"/api/chat/sessions/{session_id}"
    settings = client.put("/api/users/me/model-settings", headers=teacher, json={
        "deepseek_api_key": "fixture-personal-key", "deepseek_base_url": _COMPATIBLE,
    })
    assert settings.status_code == 200, settings.text
    platform_url = "https://platform.gateway.invalid/v1"
    platform_model = "fixture-platform-model"
    monkeypatch.setattr(llm, "get_platform_llm", lambda: (
        "fixture-platform-key", platform_url, platform_model,
    ))
    window_for = context_budget.window_for

    def short_platform_window(runtime, max_output_tokens=None):
        if runtime.base_url == platform_url:
            return context_budget.ContextBudget(12_000, 12_000, 2_400, 5_500)
        return window_for(runtime, max_output_tokens)

    monkeypatch.setattr(context_budget, "window_for", short_platform_window)
    monkeypatch.setattr(qa, "_prefetch_material", lambda *args, **kwargs: (
        material_retrieval.MaterialHits("public-v1", [
            {"chunk_id": "public-equation", "text": "等式两边可以同时减去同一个数。"},
        ]), None,
    ))
    first_question = "讲解方程，请用天平比喻。" + "等式两边保持平衡。" * 190
    first_answer = "可以把等式想成一架天平。"
    next_question = "仅根据教材讲解怎样把等式两边同时减去三。"
    next_answer = "两边同时减三，天平仍然平衡。"
    data_question = "查询我的试卷"
    summary = "用户希望用天平比喻理解方程，已经讲过等式两边的平衡。"
    summary_requests = []
    fallback_answers = []
    data_inputs = []
    first_qa_inputs = []

    def respond(request, body):
        route = (str(request.url), request.headers["authorization"], body["model"])
        current_input = body["messages"][-1]["content"]
        tools = {tool["function"]["name"] for tool in body.get("tools", [])}
        if body.get("response_format") == {"type": "json_object"}:
            summary_requests.append((route, body["messages"][1:]))
            return _completion(body["model"], text=json.dumps({"summary": summary}))
        if "query_data" in tools:
            if body["messages"][-1]["role"] == "tool":
                return _completion(body["model"], tool=("finish_data", {"result_ids": []}))
            data_inputs.append(json.loads(current_input))
            return _completion(body["model"], tool=("query_data", {
                "queries": [{"entity": "papers", "aggregate": "count", "selection": {}}],
            }))
        assert "answer_from_material" in tools
        if isinstance(current_input, list):
            first_qa_inputs.append(current_input)
            answer = first_answer
        elif request.url.host == httpx.URL(_COMPATIBLE).host:
            return httpx.Response(401, json={"error": {"message": "fixture auth failure"}})
        else:
            fallback_answers.append((route, body["messages"]))
            answer = next_answer
        return _completion(body["model"], tool=("answer_from_material", {
            "related": True, "answer": answer, "coverage": "方程",
        }))

    wire(respond)

    def send(capture, text, mode, **fields):
        with capture.turn(text) as turn:
            response = client.post(f"{session_url}/messages", headers=teacher, json={
                "message": text, "mode": mode, **fields,
            })
            assert response.status_code == 200, response.text
            result = response.json()
            turn.reply(result["reply"])
            return result

    with capture_case(approved_data="public") as capture:
        assert send(capture, first_question, "qa", images=[PNG])["reply"] == first_answer
        assert send(capture, next_question, "qa")["reply"] == next_answer
        reopened = client.get(session_url, headers=teacher)
        assert reopened.status_code == 200, reopened.text
        history = reopened.json()["messages"]
        result = send(capture, data_question, "data")
        assert result["mode"] == "data" and result["mode_changed"] is True
        assert "共 0 条记录" in result["reply"]

    assert any(part["type"] == "image_url" for parts in first_qa_inputs for part in parts)
    assert [(message["role"], message["text"]) for message in history] == [
        ("user", first_question), ("assistant", first_answer),
        ("user", next_question), ("assistant", next_answer),
    ]
    assert len(summary_requests) == 1
    [(summary_route, [summary_input])] = summary_requests
    [(fallback_route, fallback_input)] = fallback_answers
    assert summary_route == fallback_route == (
        f"{platform_url}/chat/completions", "Bearer fixture-platform-key", platform_model,
    )
    assert summary_input["role"] == "user"
    assert json.loads(summary_input["content"]) == {
        "previous_summary": "",
        "messages": [
            {"id": history[0]["id"], "role": "user", "text": first_question},
            {"id": history[1]["id"], "role": "assistant", "text": first_answer},
        ],
    }
    assert any(summary in message["content"] for message in fallback_input)
    [reopened_input] = data_inputs
    assert reopened_input["conversation_summary"] == summary
    assert reopened_input["history"] == [
        {"role": "user", "text": next_question}, {"role": "assistant", "text": next_answer},
    ]

    case = capture.case("compacted-http-conversation", "conversation", "Explain equations")
    assert [span.name for span in case.trajectory if span.kind == "tool"] == [
        "answer_from_material", "answer_from_material", "query_data", "finish_data",
    ]
    assert all(turn.span_ids for turn in case.turns if turn.role == "assistant")
    assert all(span.name != "context_compaction" for span in case.trajectory)


def test_plain_runtime_does_not_construct_evaluation_evidence(wire, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("ordinary requests must not capture bodies")

    wire(lambda request, body: _completion(body["model"], text="OK"))
    monkeypatch.setattr(sdk_runtime, "start_span", unexpected)
    assert sdk_runtime.run_agent("plain", "Reply", "Hi", _user_key(_COMPATIBLE), []) == "OK"


def test_late_worker_context_cannot_extend_a_closed_capture(wire):
    wire(lambda request, body: _completion(body["model"], text="Late reply"))
    key = _user_key(_COMPATIBLE)
    with capture_case(approved_data="public") as capture:
        late_context = copy_context()
    assert late_context.run(sdk_runtime.run_agent, "late", "Reply", "Hi", key, []) == "Late reply"
    assert capture._trajectory == []


def test_images_are_omitted_from_text_evidence(wire):
    wire(lambda request, body: _completion(body["model"], text="Image read"))
    with capture_case(approved_data="public") as capture:
        sdk_runtime.run_agent(
            "vision", "Read", [sdk_runtime.user_input("Read", ["data:image/png;base64,FAKE-IMAGE"])],
            _user_key(_COMPATIBLE), [],
        )
    case = capture.case("image", "agent", "Read", actual_output="Image read")
    assert case.trajectory[0].image_count == 1
    assert "FAKE-IMAGE" not in case.model_dump_json()


def test_unfinished_turn_cannot_be_evaluated():
    with capture_case(approved_data="public") as capture:
        with pytest.raises(ValueError):
            with capture.turn("Question"):
                pass
    with pytest.raises(ValueError, match="unfinished turn"):
        capture.case("unfinished", "conversation", "Question")


@pytest.mark.parametrize("trajectory", [
    [{"id": "a", "kind": "llm", "name": "model", "input": "x"}],
    [{"id": "a", "parent_id": "unknown", "kind": "agent", "name": "solver", "input": "x"}],
    [{"id": "a", "kind": "agent", "name": "solver", "input": "x"}] * 2,
])
def test_invalid_trace_structure_is_rejected(trajectory):
    with pytest.raises(ValueError):
        EvaluationCase.model_validate({
            "id": "bad", "kind": "agent", "approved_data": "public", "input": "x",
            "actual_output": "y", "trajectory": trajectory,
        })


@pytest.mark.parametrize("status", ["incomplete", "error", "canceled"])
def test_unfinished_trajectories_skip_judge_but_retain_status(status):
    class UnusedJudge:
        def score(self, *args):
            raise AssertionError("unfinished evidence must not reach the judge")

    case = EvaluationCase.model_validate({
        "id": "unfinished", "kind": "agent", "approved_data": "public", "input": "private task",
        "actual_output": "private failure", "trajectory": [{
            "id": "root", "kind": "agent", "name": "solver", "input": "private context",
            "status": status,
        }],
    })
    report = evaluate(EvaluationDataset(version=1, cases=[case]), UnusedJudge(), "unused")
    result = report["cases"][0]
    assert result["outcome"] == status
    assert result["scores"]["task_completion"]["reason"] == "trajectory_not_completed"
    assert "private" not in json.dumps(report)


@pytest.mark.parametrize("arguments,expected", [
    ({"answer": 4}, 1.0), ({"answer": "4"}, 0.0), ({"answer": True}, 0.0),
])
def test_tool_labels_compare_the_full_sequence_and_argument_types(arguments, expected):
    class ConstantJudge:
        def score(self, *args):
            return 0.8

    case = EvaluationCase.model_validate({
        "id": "tools", "kind": "agent", "approved_data": "public", "input": "Solve",
        "actual_output": "4", "expected_tools": [{"name": "verify", "arguments": arguments}],
        "trajectory": [
            {"id": "a", "kind": "agent", "name": "solver", "input": "x", "status": "completed"},
            {"id": "b", "parent_id": "a", "kind": "tool", "name": "verify",
             "input": '{"answer":4}', "output": "4", "status": "completed"},
        ],
    })
    report = evaluate(EvaluationDataset(version=1, cases=[case]), ConstantJudge(), "fake")
    assert report["cases"][0]["scores"]["tool_correctness"]["score"] == expected


@pytest.mark.asyncio
async def test_late_nested_worker_cannot_overwrite_canceled_spans(sdk_model, wire):
    """Keep canceled evidence unchanged when a nested SDK worker finishes later."""
    from threading import Event

    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), Event()
    worker: asyncio.Task[object] | None = None

    def respond(request, body):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5), "late worker was not released"
        return _completion(body["model"], text="Late reply")

    @function_tool(failure_error_function=None)
    async def consult() -> str:
        """Wait for a nested SDK run that survives cancellation of its caller."""
        nonlocal worker
        worker = asyncio.create_task(asyncio.to_thread(
            sdk_runtime.run_agent, "inner", "Reply", "Hi", _user_key(_COMPATIBLE), [],
        ))
        result = await asyncio.shield(worker)
        assert isinstance(result, str)
        return result

    wire(respond)
    sdk_model.on_tool("consult", lambda _: {})
    agent = Agent(name="outer", instructions="Consult", model=sdk_model, tools=[consult])
    with capture_case(approved_data="public") as capture:
        task = asyncio.create_task(sdk_runtime._run_turn(agent, "Wait", None))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            before = capture.case("late-worker", "agent", "Wait", actual_output="Canceled")
            inner = [span for span in before.trajectory if span.name == "inner"]
            assert {span.kind for span in inner} == {"agent", "llm"}
            assert all(span.status == "canceled" and span.output is None for span in inner)
            assert before.trajectory[0].status == "canceled"
            assert next(span for span in before.trajectory if span.kind == "tool").status == "canceled"

            release.set()
            assert worker is not None
            assert await asyncio.wait_for(asyncio.shield(worker), timeout=5) == "Late reply"
            after = capture.case("late-worker", "agent", "Wait", actual_output="Canceled")
            assert after == before
        finally:
            release.set()
            if not task.done():
                task.cancel()
            pending = [task] if worker is None else [task, worker]
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=10)
