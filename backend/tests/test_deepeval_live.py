"""Verify live evaluation exercises the existing ingestion, search and chat routes."""

import asyncio
import json
from io import StringIO

from app.config import settings
from app.evaluation.live_app import replay
from app.evaluation.live_manifest import LiveManifest
from app.evaluation.run_summary import summarize_run, summarize_stages
from app.evaluation.schema import EvaluationDataset
from app.evaluation.scoring import evaluate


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
    assert generated.trajectory and generated.nominations
    stage_events = [json.loads(line) for line in stages.getvalue().splitlines()]
    assert any(row["case_id"] == "generate" and row["stage_event"]["stage"] == "summary"
               for row in stage_events)
    assert text not in stages.getvalue()
    stage_file = tmp_path / "stages.jsonl"
    stage_file.write_text(stages.getvalue(), encoding="utf-8")
    assert summarize_stages(stage_file)["decisions"]["summary"]["committed"] == 1

    report = evaluate(EvaluationDataset(version=1, cases=captured), None, None)
    summary = summarize_run(report, runs)
    assert summary["workflow"]["failed_by_code"] == {"RETRIEVAL_LABEL_MISSING": 1}
    assert summary["retrieval"]["reranked"]["mean_recall"] == 1.0
    assert summary["delivery"]["groups"][0]["delivered"] == 1
    assert summary["deepeval"]["question_correctness"]["skipped"] == 1
