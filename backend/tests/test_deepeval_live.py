"""Verify live evaluation exercises the existing ingestion, search and chat routes."""

import asyncio
import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app.config import settings
from app.evaluation import live
from app.evaluation.capture import capture_delivery
from app.evaluation.live_app import _capture, replay
from app.evaluation.live_manifest import LiveManifest
from app.evaluation.run_summary import summarize_run, summarize_stages
from app.evaluation.schema import EvaluationDataset
from app.evaluation.scoring import evaluate
from app.schemas.question import Question


@pytest.fixture
def live_cli(tmp_path, monkeypatch):
    paper = tmp_path / "paper.md"
    paper.write_text("数学", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "version": 1, "approved_data": "public", "documents": {"paper": paper.name},
        "cases": [{"id": "search", "kind": "retrieval", "document": "paper", "message": "数学"}],
    }), encoding="utf-8")
    env = {
        "MATHCRAFT_EVAL_REDIS_URL": "redis://redis.invalid/0",
        "MATHCRAFT_EVAL_SILICONFLOW_API_KEY": "fake-eval-key",
        "DEEPSEEK_BASE_URL": "https://ordinary.invalid",
        "DeepSeek_Base_URL": "https://mixed.invalid",
        "siliconflow_base_url": "https://ordinary.invalid/v1",
    }
    monkeypatch.setattr(live, "os", SimpleNamespace(environ=env))
    monkeypatch.setattr(live, "sys", SimpleNamespace(modules={}))
    monkeypatch.setattr(live, "app", SimpleNamespace())
    return env, ["--manifest", str(manifest), "--output-dir", str(tmp_path / "run"),
                 "--capture-only"]


@pytest.mark.parametrize(("overrides", "deepseek", "siliconflow"), [
    ({}, "https://api.deepseek.com", "https://api.siliconflow.cn/v1"),
    ({"MATHCRAFT_EVAL_DEEPSEEK_BASE_URL": "https://chat.invalid:8443/v1/"},
     "https://chat.invalid:8443/v1", "https://api.siliconflow.cn/v1"),
    ({"MATHCRAFT_EVAL_SILICONFLOW_BASE_URL": "https://embedding.invalid/api/"},
     "https://api.deepseek.com", "https://embedding.invalid/api"),
])
def test_live_urls_are_isolated_before_migrations(
    live_cli, monkeypatch, overrides, deepseek, siliconflow,
):
    env, args = live_cli
    env.update(overrides)

    def stop_at_migration(*args):
        assert env["DEEPSEEK_BASE_URL"] == deepseek
        assert env["SILICONFLOW_BASE_URL"] == siliconflow
        assert "DeepSeek_Base_URL" not in env and "siliconflow_base_url" not in env
        raise SystemExit(77)

    monkeypatch.setattr(live.command, "upgrade", stop_at_migration)
    with pytest.raises(SystemExit) as exc:
        live.main(args)
    assert exc.value.code == 77


@pytest.mark.parametrize("provider", ["DEEPSEEK", "SILICONFLOW"])
@pytest.mark.parametrize("invalid", [
    "", "relative", "ftp://fake.invalid", "https://fake.invalid:70000",
    "https://user:fake@fake.invalid", "https://fake.invalid/?private", "https://fake.invalid/#x",
    "https://fake.invalid:0", "https://bad host.invalid", "https://fake.invalid\\path",
])
def test_live_rejects_invalid_url_before_setup(
    live_cli, monkeypatch, tmp_path, capsys, provider, invalid,
):
    env, args = live_cli
    name = f"MATHCRAFT_EVAL_{provider}_BASE_URL"
    env[name] = invalid
    initialize = Mock()
    monkeypatch.setattr(live, "_initialize", initialize)
    with pytest.raises(SystemExit) as exc:
        live.main(args)
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert name in error and (not invalid or invalid not in error)
    initialize.assert_not_called()
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("delivery_turn", [1, 2])
def test_generation_capture_input_contains_only_sent_messages(delivery_turn, isolated_redis):
    manifest = LiveManifest.model_validate({
        "version": 1, "approved_data": "public", "documents": {"paper": "paper.md"},
        "cases": [{
            "id": "generation", "kind": "generation", "document": "paper",
            "message": "根据文档出一道填空题", "followups": ["难度你随机决定", "未发送的追问"],
        }],
    })
    spec, = manifest.cases
    sent_messages = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat/sessions":
            return httpx.Response(201, json={"session_id": "eval-session"})
        assert request.url.path == "/api/chat/sessions/eval-session/messages"
        sent_messages.append(json.loads(request.content)["message"])
        delivered = len(sent_messages) == delivery_turn
        if delivered:
            capture_delivery([None], [Question.model_validate({
                "id": "eval-question", "type": "blank", "stem": "计算 $1+1$。",
                "answer": "$2$", "analysis": "将两个单位相加得到两个单位。",
            })])
        return httpx.Response(200, json={
            "reply": "已交付" if delivered else "请选择难度",
            "questions": [], "done": delivered, "batch_id": "eval-batch" if delivered else None,
            "slot_state": {}, "kind": "reply", "mode": "generate", "mode_changed": False,
            "suggested_template": None, "confirm": None,
        })

    async def capture():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://mathcraft-eval.local",
        ) as client:
            return await _capture(client, manifest, spec, "eval-bank", "eval-document")

    captured = asyncio.run(capture())
    expected_messages = [spec.message, *spec.followups][:delivery_turn]
    assert sent_messages == expected_messages
    assert captured.input == "\n".join(expected_messages)
    assert "未发送的追问" not in captured.input


def test_live_evaluation_ingests_searches_generates_and_retains_case_failures(
    client, isolated_redis, sdk_model, monkeypatch, tmp_path,
):
    monkeypatch.setattr(settings, "deepseek_api_key", "fake-key-for-isolated-eval")
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "single", "count": 1}], "scope": "方程", "difficulty": "中",
        "source_mode": "original",
    }})
    text = "求方程 $x+1=19$ 的解"
    paper = tmp_path / "paper.md"
    paper.write_text(
        f"# 方程\n## 选择题\n1. {text}\nA. $18$\nB. $2$\nC. $10$\nD. $20$\n",
        encoding="utf-8",
    )
    manifest = LiveManifest.model_validate({
        "version": 1, "approved_data": "public", "documents": {"paper": "paper.md"},
        "cases": [
            {"id": "missing", "kind": "retrieval", "document": "paper",
             "message": "求方程的解", "relevant_text": ["另一本书的内容"]},
            {"id": "search", "kind": "retrieval", "document": "paper",
             "message": "求方程的解", "relevant_text": [text]},
            {"id": "generate", "kind": "generation", "document": "paper",
             "message": "从文档原样提取一道中等难度的选择题，范围是方程", "source_mode": "original"},
        ],
    })
    stages = StringIO()
    captured, runs = [], []
    asyncio.run(replay(manifest, {"paper": paper}, stages, captured, runs))
    assert [(row["id"], row["code"]) for row in runs] == [
        ("missing", "RETRIEVAL_LABEL_MISSING"), ("search", None), ("generate", None),
    ]
    search, generated = captured
    assert search.relevant_chunk_ids == search.retrieval[0].reranked
    question, = generated.delivery.questions
    assert question.candidate_id and question.id != question.candidate_id
    assert question.type == "single"
    assert generated.trajectory and generated.nominations
    stage_events = [json.loads(line) for line in stages.getvalue().splitlines()]
    assert any(row["case_id"] == "generate" and row["stage_event"]["stage"] == "summary"
               for row in stage_events)
    assert text not in stages.getvalue()
    stage_file = tmp_path / "stages.jsonl"
    stage_file.write_text(stages.getvalue(), encoding="utf-8")
    stage_report = summarize_stages(stage_file)
    assert stage_report["decisions"]["summary"]["committed"] == 1
    assert stage_report["stage_duration_ms"]["run"]["calls"] >= 1

    report = evaluate(EvaluationDataset(version=1, cases=captured), None, None)
    summary = summarize_run(report, runs)
    assert summary["workflow"]["failed_by_code"] == {"RETRIEVAL_LABEL_MISSING": 1}
    assert summary["retrieval"]["reranked"]["mean_recall"] == 1.0
    assert summary["delivery"]["groups"][0]["delivered"] == 1
    assert summary["deepeval"]["question_correctness"]["skipped"] == 1
    assert summary["deepeval"]["answer_detailedness"]["skipped"] == 1


def test_latency_counts_time_spent_on_failed_generation():
    report = {"cases": [{"id": "batch", "kind": "generation", "questions": [{}, {}]}]}
    runs = [
        {"id": "batch", "kind": "generation", "status": "captured", "elapsed_ms": 120_000},
        {"id": "empty", "kind": "generation", "status": "failed", "elapsed_ms": 60_001},
        {"id": "qa", "kind": "qa", "status": "captured", "elapsed_ms": 10_000},
    ]
    latency = summarize_run(report, runs)["generation_latency"]
    assert latency["seconds_per_question"] == 90.0005
    assert latency["within_target"] is False
    assert latency["zero_delivery_cases"] == 1
    assert summarize_run(None, runs)["generation_latency"]["within_target"] is None


def test_delivery_audit_checks_chapter_counts_sources_types_and_answers():
    chapter = {"id": "chapter-1", "title": "第一章"}
    question_types = ["blank", "single", "compute", "proof", "single"]
    report = {"cases": [{
        "kind": "generation", "id": "generation",
        "groups": [{
            "type": question_type, "difficulty": "中", "requested": 1, "delivered": 1,
            "missing": 0, "rejected": 0, "target_chapter": chapter,
        } for question_type in question_types],
        "questions": [{
            "type": question_type, "target_chapter": chapter,
            "classification": "original" if index == 0 else "variant",
            "has_answer": True, "has_analysis": True,
        } for index, question_type in enumerate(question_types)],
    }]}

    audit, = summarize_run(report, [])["delivery"]["case_audits"]
    chapter_audit, = audit["chapters"]
    assert chapter_audit["delivered"] == 5
    assert chapter_audit["original_ratio"] == 0.2
    assert chapter_audit["minimum_five_pass"] is True
    assert chapter_audit["original_ratio_pass"] is True
    assert audit["all_required_types_covered"] is True
    assert audit["all_answers_and_analyses_present"] is True

    report["cases"][0]["questions"][1]["classification"] = "original"
    audit, = summarize_run(report, [])["delivery"]["case_audits"]
    assert audit["chapters"][0]["original_ratio_pass"] is False


def test_delivery_audit_does_not_infer_compliance_from_missing_evidence():
    chapter = {"id": "chapter-1", "title": "第一章"}
    questions = [{
        "type": "compute", "target_chapter": chapter,
        "classification": "variant", "has_answer": True, "has_analysis": True,
    } for _ in range(5)]
    questions.append({"classification": None})
    report = {"cases": [{"id": "legacy", "kind": "generation", "questions": questions}]}

    audit, = summarize_run(report, [])["delivery"]["case_audits"]
    assert audit["minimum_five_per_chapter_pass"] is None
    assert audit["original_ratio_per_chapter_pass"] is None
    assert audit["original_ratio"] is None
    assert audit["required_type_coverage"]["计算"] is True
    assert audit["required_type_coverage"]["证明"] is None
    assert audit["all_required_types_covered"] is None
    assert audit["all_answers_and_analyses_present"] is None

    questions[-1].update({"type": "compute", "has_answer": False, "has_analysis": True})
    audit, = summarize_run(report, [])["delivery"]["case_audits"]
    assert audit["all_required_types_covered"] is False
    assert audit["all_answers_and_analyses_present"] is False


@pytest.mark.parametrize("cancel", [True, False])
def test_interrupted_capture_is_failed(client, isolated_redis, tmp_path, monkeypatch, cancel):
    paper = tmp_path / "paper.md"
    paper.write_text("# 方程\n求方程 x=1 的解", encoding="utf-8")
    manifest = LiveManifest.model_validate({
        "version": 1, "approved_data": "public", "documents": {"paper": paper.name},
        "cases": [{"id": "search", "kind": "retrieval", "document": "paper", "message": "方程"}],
    })
    captures, runs = [], []

    async def exercise():
        entered = asyncio.Event()

        async def interrupt(*args):
            entered.set()
            if cancel:
                await asyncio.Future()
            raise LookupError("capture interrupted")

        monkeypatch.setattr("app.evaluation.live_app._capture", interrupt)
        task = asyncio.create_task(replay(manifest, {"paper": paper}, StringIO(), captures, runs))
        if cancel:
            await asyncio.wait_for(entered.wait(), timeout=10)
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else LookupError):
            await task

    asyncio.run(exercise())
    assert captures == []
    assert [(row["status"], row["code"]) for row in runs] == [("failed", "CASE_EXECUTION_ERROR")]
