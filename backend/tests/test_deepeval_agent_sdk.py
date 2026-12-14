"""Exercise real DeepEval trajectory and conversation metrics through offline HTTP."""

import json
from ast import literal_eval
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path

import httpx
import pytest

from app.evaluation.__main__ import main
from app.evaluation.schema import ConversationTurn, EvaluationCase, EvaluationDataset, TraceSpan

pytestmark = pytest.mark.skipif(
    find_spec("deepeval") is None, reason="requires uv run --extra eval",
)

_TASK = "PUBLIC_TASK: calculate 2 + 2 and explain the result."
_ANSWER = "PUBLIC_ANSWER: the result is 4."
_REASON = "JUDGE_BODY_MUST_NOT_APPEAR_IN_REPORT"
_TURNS = (
    "USER_FIRST: I am a seventh grade student; calculate 2 + 2.",
    "ASSISTANT_FIRST: the sum is 4, using simple addition.",
    "USER_SECOND: remember my grade and explain why.",
    "ASSISTANT_SECOND: for seventh grade, add two pairs to get four.",
)


@dataclass(frozen=True)
class JudgeRequest:
    """The schema and prompt actually serialized by the real OpenAI SDK."""

    schema: str
    prompt: str


@pytest.fixture
def judge_requests(monkeypatch: pytest.MonkeyPatch) -> list[JudgeRequest]:
    """Replace only HTTP transport; keep DeepEval metrics and OpenAI parsing real."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-offline-agent-judge")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://offline-eval.invalid/v1")
    for key, value in {
        "DEEPEVAL_TELEMETRY_OPT_OUT": "1",
        "DEEPEVAL_DISABLE_DOTENV": "1",
        "DEEPEVAL_DISABLE_LEGACY_KEYFILE": "1",
        "DEEPEVAL_FILE_SYSTEM": "READ_ONLY",
        "DEEPEVAL_EVAL_MODE": "llm",
        "DEEPEVAL_UPDATE_WARNING_OPT_IN": "0",
        "CONFIDENT_TRACING_ENABLED": "NO",
        "CONFIDENT_TRACE_INTERNAL": "0",
        "DEEPEVAL_AUTO_TRACE": "0",
        "DEEPEVAL_GLOBAL_TRACER_PROVIDER": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("CONFIDENT_API_KEY", raising=False)
    requests: list[JudgeRequest] = []

    def respond(
        _client: httpx.Client, request: httpx.Request, **_kwargs: object,
    ) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "https://offline-eval.invalid/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-only-offline-agent-judge"
        body = json.loads(request.content)
        assert body["model"] == "gpt-4o-mini"
        schema = body["response_format"]["json_schema"]["schema"]
        title = schema["title"]
        prompt_parts: list[str] = []
        for message in body["messages"]:
            content = message["content"]
            if isinstance(content, str):
                prompt_parts.append(content)
            else:
                prompt_parts.extend(part["text"] for part in content if part["type"] == "text")
        prompt = "\n".join(prompt_parts)
        occurrence = sum(item.schema == title for item in requests)
        requests.append(JudgeRequest(title, prompt))
        verdict: str | float = "yes"
        if title == "TaskCompletionVerdict":
            verdict = 0.8
        elif title == "KnowledgeRetentionVerdict":
            verdict = "no" if occurrence == 0 else "yes"
        elif title in ("TurnRelevancyVerdict", "ConversationCompletenessVerdict"):
            verdict = "yes" if occurrence == 0 else "no"
        responses = {
            "task": _TASK,
            "outcome": _ANSWER,
            "verdict": verdict,
            "score": 0.6,
            "reason": _REASON,
            "data": {"grade": "seventh", "request": "calculate 2 + 2"},
            "intentions": ["calculate 2 + 2", "explain for my grade"],
        }
        content = json.dumps({name: responses[name] for name in schema["properties"]})
        return httpx.Response(200, request=request, json={
            "id": "chatcmpl-offline-agent", "object": "chat.completion", "created": 0,
            "model": body["model"], "choices": [{
                "index": 0, "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    monkeypatch.setattr(httpx.Client, "send", respond)
    return requests


def _trajectory() -> list[TraceSpan]:
    """Include nested agents, LLM steps, tool evidence, and a second root."""
    return [
        TraceSpan(id="root-1", kind="agent", name="planner", input=_TASK,
                  output="PLAN_BODY: delegate addition", status="completed"),
        TraceSpan(id="llm-1", parent_id="root-1", kind="llm", name="planning-model",
                  input="MODEL_INPUT: choose calculator", output="MODEL_OUTPUT: delegate",
                  status="completed"),
        TraceSpan(id="nested", parent_id="root-1", kind="agent", name="math-worker",
                  input="WORKER_INPUT: add two pairs", output="WORKER_OUTPUT: 4",
                  status="completed"),
        TraceSpan(id="tool-1", parent_id="nested", kind="tool", name="calculator",
                  input='{"expression": "2 + 2"}', output="TOOL_BODY: 4",
                  status="completed", call_id="fake-call-1"),
        TraceSpan(id="llm-2", parent_id="nested", kind="llm", name="explanation-model",
                  input="EXPLAIN_INPUT: use calculator result", output="EXPLAIN_OUTPUT: two pairs",
                  status="completed"),
        TraceSpan(id="root-2", kind="agent", name="reviewer", input="REVIEW_INPUT: verify 4",
                  output=_ANSWER, status="completed"),
        TraceSpan(id="tool-2", parent_id="root-2", kind="tool", name="verifier",
                  input='{"candidate": 4}', output="VERIFY_BODY: confirmed",
                  status="completed", call_id="fake-call-2"),
    ]


def _run_case(tmp_path: Path, case: EvaluationCase) -> tuple[dict, str]:
    dataset = tmp_path / "dataset.json"
    output = tmp_path / "report.json"
    dataset.write_text(
        EvaluationDataset(version=1, cases=[case]).model_dump_json(indent=2), encoding="utf-8",
    )
    assert main([
        "--dataset", str(dataset), "--output", str(output), "--judge", "gpt-4o-mini",
    ]) == 0
    serialized = output.read_text(encoding="utf-8")
    report = json.loads(serialized)
    assert report["judge"] == "gpt-4o-mini"
    assert report["dataset"] == {
        "version": 1, "sha256": sha256(dataset.read_bytes()).hexdigest(),
    }
    assert _REASON not in serialized
    assert case.input not in serialized
    assert case.actual_output not in serialized
    for span in case.trajectory:
        assert span.input not in serialized
        assert span.output not in serialized
    for turn in case.turns:
        assert turn.content not in serialized
    return report["cases"][0], serialized


def _json_objects(prompt: str) -> Iterator[dict]:
    decoder = json.JSONDecoder()
    for index, character in enumerate(prompt):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(prompt, index)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            yield value


def _assert_nested_evidence(prompt: str) -> None:
    roots = [item for item in _json_objects(prompt) if item.get("input") == _TASK
             and {child["name"] for child in item.get("children", [])}
             == {"planner", "reviewer"}]
    assert len(roots) == 1, "judge must receive both roots in one complete nested trace"
    root = roots[0]
    assert root["output"] == _ANSWER
    planner, reviewer = root["children"]
    assert planner["name"] == "planner"
    assert reviewer["name"] == "reviewer"
    planning_model, worker = planner["children"]
    assert planning_model["name"] == "planning-model"
    assert worker["name"] == "math-worker"
    calculator, explanation_model = worker["children"]
    assert calculator["name"] == "calculator"
    assert explanation_model["name"] == "explanation-model"
    verifier, = reviewer["children"]
    assert verifier["name"] == "verifier"
    observed = {item["name"]: item for item in (
        planner, reviewer, planning_model, worker, calculator, explanation_model, verifier,
    )}
    for span in _trajectory():
        item = observed[span.name]
        assert item["type"] == span.kind
        assert item["input"] == span.input
        assert item["output"] == span.output


def _turns_from_prompt(prompt: str) -> list[tuple[str, str]]:
    for line in prompt.splitlines():
        if not line.lstrip().startswith("["):
            continue
        try:
            value = literal_eval(line)
        except (ValueError, SyntaxError):
            continue
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            if any(item.get("content") == _TURNS[0] for item in value):
                return [(item["role"], item["content"]) for item in value]
    raise AssertionError("judge prompt must contain the original role/content message list")


def test_real_sdk_scores_complete_nested_agent_trace(
    tmp_path: Path, judge_requests: list[JudgeRequest],
) -> None:
    """Both trajectory metrics receive all branches, and CLI emits scores without bodies."""
    case = EvaluationCase(
        id="agent-sdk", kind="agent", approved_data="public", input=_TASK,
        actual_output=_ANSWER, trajectory=_trajectory(),
        expected_tools=[{"name": "calculator", "arguments": {"expression": "2 + 2"}},
                        {"name": "verifier", "arguments": {"candidate": 4}}],
    )
    report, _ = _run_case(tmp_path, case)
    assert report["outcome"] == "completed"
    assert report["span_count"] == 7
    assert (report["agent_count"], report["llm_count"], report["tool_count"]) == (3, 2, 2)
    assert report["scores"] == {
        "tool_correctness": {"status": "scored", "score": 1.0, "reason": None},
        "task_completion": {"status": "scored", "score": 0.8, "reason": None},
        "step_efficiency": {"status": "scored", "score": 0.6, "reason": None},
    }
    for schema in ("TaskAndOutcome", "Task", "EfficiencyVerdict"):
        request, = [item for item in judge_requests if item.schema == schema]
        _assert_nested_evidence(request.prompt)
    assert any(item.schema == "TaskCompletionVerdict" for item in judge_requests)


def test_real_sdk_scores_original_conversation_order(
    tmp_path: Path, judge_requests: list[JudgeRequest],
) -> None:
    """Real multi-turn metrics receive chronological messages and produce fractional scores."""
    case = EvaluationCase(
        id="conversation-sdk", kind="conversation", approved_data="public", input=_TASK,
        actual_output=_ANSWER, trajectory=_trajectory(),
        turns=[ConversationTurn(role=role, content=content, span_ids=links)
               for role, content, links in zip(
                   ("user", "assistant", "user", "assistant"), _TURNS,
                   ([], ["root-1"], [], ["root-2"]), strict=True,
               )],
    )
    report, _ = _run_case(tmp_path, case)
    assert report["turn_count"] == 4
    assert report["scores"] == {
        "tool_correctness": {"status": "skipped", "score": None, "reason": "no_expected_tools"},
        "task_completion": {"status": "scored", "score": 0.8, "reason": None},
        "step_efficiency": {"status": "scored", "score": 0.6, "reason": None},
        "turn_relevancy": {"status": "scored", "score": 0.5, "reason": None},
        "knowledge_retention": {"status": "scored", "score": 0.5, "reason": None},
        "conversation_completeness": {"status": "scored", "score": 0.5, "reason": None},
    }
    for schema in ("TurnRelevancyVerdict", "ConversationCompletenessVerdict", "UserIntentions"):
        prompts = [item.prompt for item in judge_requests if item.schema == schema]
        full = [prompt for prompt in prompts if all(content in prompt for content in _TURNS)]
        assert full, f"{schema} must receive the complete original conversation"
        for prompt in full:
            positions = [prompt.index(content) for content in _TURNS]
            assert positions == sorted(positions)
            assert _turns_from_prompt(prompt) == [
                ("user", _TURNS[0]), ("assistant", _TURNS[1]),
                ("user", _TURNS[2]), ("assistant", _TURNS[3]),
            ]
    knowledge_requests = [item for item in judge_requests if item.schema == "Knowledge"]
    assert len(knowledge_requests) == 2
    assert _TURNS[0] in knowledge_requests[0].prompt
    assert _TURNS[2] not in knowledge_requests[0].prompt
    for content in _TURNS[:3]:
        assert content in knowledge_requests[1].prompt
    assert _TURNS[3] not in knowledge_requests[1].prompt
    retention = [item for item in judge_requests if item.schema == "KnowledgeRetentionVerdict"]
    assert len(retention) == 2
    assert _TURNS[1] in retention[0].prompt
    assert _TURNS[3] in retention[1].prompt
    assert all("seventh" in item.prompt for item in retention)
