"""Replay synthetic QA and generation using DeepEval and mocked OpenAI HTTP."""

import json
import os
from hashlib import sha256
from importlib.util import find_spec

import httpx
import pytest

from app.evaluation.__main__ import main
from app.evaluation.capture import capture_case
from app.evaluation.schema import EvaluationCase, EvaluationDataset
from app.services.rag import material_retrieval, qa


@pytest.mark.skipif(find_spec("deepeval") is None, reason="requires uv run --extra eval")
def test_real_sdk_replays_captured_qa_and_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        material_retrieval.MaterialHits("test-version", [
            {"chunk_id": "public-derivative", "text": "The derivative of x squared is 2x."},
        ]), None,
    ))
    monkeypatch.setattr(qa, "answer_with_sdk", lambda *args, **kwargs: {
        "related": True, "answer": "The derivative is 2x.",
    })
    question = "What is the derivative of x squared?"
    with capture_case(approved_data="public") as capture:
        qa.answer_question("synthetic-bank", "synthetic-doc", question, [])
    case = capture.case("qa-sdk-smoke", "qa", question, expected_output="The derivative is 2x.")
    assert case.qa is not None
    generation = EvaluationCase.model_validate({
        "id": "generation-sdk-smoke", "kind": "generation", "approved_data": "public",
        "input": "Write a derivative exercise.", "expected_output": "The derivative is 2x.",
        "nominations": [{
            "method": "model", "kind": "compute", "difficulty": "中", "attempt": 1,
            "outcome": "produced", "material": [part.model_dump() for part in case.qa.material],
            "candidates": [{"id": "q-nomination", "stem": question, "options": [],
                            "classification": "innovative"}],
        }],
        "delivery": {"questions": [{
            "id": "q-persisted", "candidate_id": "q-nomination", "stem": question, "options": [],
            "classification": "innovative", "answer": "2x", "analysis": "Apply the power rule.",
        }]},
    })
    dataset = tmp_path / "dataset.json"
    output = tmp_path / "report.json"
    dataset.write_text(EvaluationDataset(version=1, cases=[case, generation]).model_dump_json(indent=2),
                       encoding="utf-8")

    monkeypatch.setenv("OPENAI_API_KEY", "test-only-offline-judge")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://offline-eval.invalid/v1")
    requests = []

    def respond(_client: httpx.Client, request: httpx.Request, **_kwargs) -> httpx.Response:
        assert request.url == "https://offline-eval.invalid/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-only-offline-judge"
        assert all(os.environ[key] == "1" for key in (
            "DEEPEVAL_TELEMETRY_OPT_OUT", "DEEPEVAL_DISABLE_DOTENV",
        ))
        body = json.loads(request.content)
        assert body["model"] == "gpt-4o-mini"
        schema = body.get("response_format", {}).get("json_schema", {}).get("schema", {})
        fields = schema.get("properties", {"reason": None, "score": None})
        responses = {
            "statements": ["The derivative is 2x."],
            "truths": ["The derivative of x squared is 2x."],
            "claims": ["The derivative is 2x."],
            "verdicts": [{"verdict": "yes", "reason": "Supported by material."}],
            "reason": "Correct for the synthetic case.",
            "steps": ["Verify the derivative against the power rule."],
            "score": 9,
        }
        requests.append(frozenset(fields))
        content = json.dumps({name: responses[name] for name in fields})
        return httpx.Response(200, request=request, json={
            "id": "chatcmpl-offline", "object": "chat.completion", "created": 0,
            "model": body["model"], "choices": [{
                "index": 0, "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    monkeypatch.setattr(httpx.Client, "send", respond)
    assert main(["--dataset", str(dataset), "--output", str(output), "--judge", "gpt-4o-mini"]) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["dataset"] == {"version": 1, "sha256": sha256(dataset.read_bytes()).hexdigest()}
    qa_report, generation_report = report["cases"]
    scores = qa_report["scores"]
    assert len(requests) >= 4
    assert set(scores) == {
        "answer_relevancy", "faithfulness", "contextual_precision", "contextual_recall",
    }
    assert all(result["status"] == "scored" and result["score"] == 1 for result in scores.values())
    assert requests.count(frozenset({"steps"})) == 3
    delivered, = generation_report["questions"]
    assert delivered["math_verification"]["status"] == "not_run"
    assert delivered["scores"]["question_correctness"]["score"] == 0.9
    assert delivered["scores"]["answer_detailedness"]["score"] == 0.9
    assert delivered["scores"]["material_alignment"]["score"] == 0.9
