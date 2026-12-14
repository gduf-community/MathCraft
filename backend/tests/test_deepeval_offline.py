"""Offline evaluator regressions using real RAG control flow and isolated fake models."""

import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.evaluation import __main__ as cli
from app.evaluation.capture import capture_case, capture_delivery
from app.evaluation.schema import EvaluationDataset
from app.evaluation.scoring import evaluate
from app.models import Document, Question
from app.models.base import new_id
from app.schemas.question import Question as CandidateQuestion
from app.services.rag import material_retrieval, qa, question_gen, retrieval
from conftest import create_bank


def test_qa_scores_only_context_that_reached_the_model(client, monkeypatch):
    chunks = {
        f"chunk-{n}": {"chunk_id": f"chunk-{n}", "text": f"材料 {n}"} for n in range(8)
    }
    dense_ids = [*chunks, "hidden"]
    monkeypatch.setattr(material_retrieval, "pin_material", lambda *a, **kw: (
        material_retrieval.MaterialScope("bank", "doc", simplified_version="test-version")
    ))
    monkeypatch.setattr(retrieval, "dense_search", lambda *a, **kw: [
        {"chunk_id": key, "score": 1.0} for key in dense_ids
    ])
    monkeypatch.setattr(retrieval.fts, "search", lambda *a, **kw: [("chunk-7", 1.0)])
    monkeypatch.setattr(retrieval, "_fetch_chunks", lambda ids, *a, **kw: {
        key: chunks[key] for key in ids if key in chunks
    })
    monkeypatch.setattr(retrieval.settings, "rerank_top_k", 8)
    monkeypatch.setattr(retrieval.rerank, "rerank", Mock(side_effect=retrieval.rerank.RerankError))
    model = Mock(return_value={"related": True, "answer": "差商的极限。"})
    monkeypatch.setattr(qa, "answer_with_sdk", model)

    with capture_case(approved_data="public") as capture:
        answer = qa.answer_question("bank", "doc", "什么是导数？", [], attachment_context="附件例题")
    case = capture.case(
        "qa-1", "qa", "什么是导数？", expected_output="差商的极限", relevant_chunk_ids=["chunk-7"],
    )
    payload = model.call_args.args[0][-1]["content"]
    assert case.qa is not None and case.qa.answer == answer
    stage, = case.retrieval
    assert stage.rerank == "fallback" and "hidden" not in stage.dense
    assert stage.reranked == stage.fused and len(stage.reranked) == 8
    assert [part.chunk_id for part in case.qa.material] == [*stage.reranked[:6], None]
    assert all(part.text in payload for part in case.qa.material)
    for key in stage.reranked[6:]:
        assert chunks[key]["text"] not in payload
    judge = Mock()
    judge.score.return_value = 0.75
    report = evaluate(EvaluationDataset(version=1, cases=[case]), judge, "fake-judge")
    assert judge.score.call_count == 4
    assert all(
        call.args[1].context == tuple(part.text for part in case.qa.material)
        for call in judge.score.call_args_list
    )
    assert "附件例题" not in json.dumps(report, ensure_ascii=False)


def test_qa_refusal_is_an_outcome_without_an_answer_score(monkeypatch):
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        material_retrieval.MaterialHits("test-version", [{
            "chunk_id": "public-1", "text": "导数的定义",
        }]), None,
    ))
    monkeypatch.setattr(qa, "answer_with_sdk", lambda *a, **kw: {"related": False})
    with capture_case(approved_data="public") as capture:
        answer = qa.answer_question("bank", "doc", "什么是拓扑？", [])
    case = capture.case("qa-2", "qa", "什么是拓扑？", expected_outcome="refused")
    judge = Mock()
    report = evaluate(EvaluationDataset(version=1, cases=[case]), judge, "fake-judge")
    assert case.qa is not None and case.qa.outcome == "refused" and case.qa.answer == answer
    assert '"outcome_matches": true' in json.dumps(report)
    judge.score.assert_not_called()


def test_original_generation_capture_follows_review_and_committed_id(
    client, teacher, monkeypatch, sdk_model,
):
    bank = create_bank(client, teacher)
    owner = client.get("/api/auth/me", headers=teacher).json()["user"]["id"]
    doc_id = new_id("doc")
    with SessionLocal.begin() as db:
        db.add(Document(
            id=doc_id, bank_id=bank["id"], name="public.md", format="MD", size_bytes=1,
            storage_path="synthetic-unused.md", status="ready", uploader_id=owner, original_version="public-v1",
        ))
    client.put("/api/users/me/model-settings", headers=teacher,
               json={"deepseek_api_key": "fake-key-for-offline-evaluation-tests"})
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *a, **kw: [{
        "chunk_id": "public-1", "chunk_index": 0, "source": "original", "document_id": doc_id,
        "doc_name": "public.md", "source_version": "public-v1", "page": 2,
        "section": "方程",
        "text": "# 方程\n## 选择题\n1. 求方程 $x+1=19$ 的解\nA. $18$\nB. $2$\nC. $10$\nD. $20$",
    }])
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "single", "count": 1}],
        "scope": "方程", "difficulty": "中", "source_mode": "original",
    }})
    session = client.post("/api/chat/sessions", headers=teacher, json={
        "bank_id": bank["id"], "document_id": doc_id,
    })
    assert session.status_code == 201, session.text
    session_id = session.json()["session_id"]
    with capture_case(approved_data="public") as capture:
        response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher, json={
            "message": "从教材原样提取一道中等难度的选择题，范围是方程",
            "mode": "generate", "source_mode": "original",
        })
    assert response.status_code == 200, response.text
    case = capture.case("original-1", "generation", "从教材提取一道原题")
    assert case.delivery is not None
    attempt, = case.nominations
    candidate, = attempt.candidates
    delivered, = case.delivery.questions
    assert candidate.id.startswith("q-src-") and delivered.candidate_id == candidate.id
    assert delivered.id != candidate.id and delivered.id == response.json()["questions"][0]["id"]
    assert delivered.answer and delivered.analysis
    assert delivered.provenance == candidate.provenance == attempt.source_provenance
    assert delivered.provenance is not None and delivered.provenance.chunk_ids == ["public-1"]
    with SessionLocal() as db:
        assert db.scalar(select(Question.id).where(Question.id == delivered.id)) == delivered.id


def test_cli_rejects_unapproved_data_before_constructing_judge(tmp_path, monkeypatch):
    dataset = tmp_path / "dataset.json"
    output = tmp_path / "report.json"
    dataset.write_text(json.dumps({"version": 1, "cases": [{
        "id": "private-case", "kind": "qa", "approved_data": "private", "input": "private data",
        "qa": {"outcome": "no_context"},
    }]}), encoding="utf-8")
    judge = Mock()
    monkeypatch.setattr(cli, "DeepEvalJudge", judge)
    args = ["--dataset", str(dataset), "--output", str(output), "--judge", "fake-judge"]
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    judge.assert_not_called()
    assert not output.exists()

    dataset.write_text(json.dumps({"version": 1, "cases": [{
        "id": "public-case", "kind": "qa", "approved_data": "public", "input": "public data",
        "qa": {"outcome": "no_context"},
    }]}), encoding="utf-8")
    assert cli.main(args) == 0
    judge.assert_called_once_with("fake-judge")
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["cases"][0]["outcome"] == "no_context"


@pytest.mark.parametrize("bad_mapping", ["length", "validation"])
def test_post_commit_capture_error_surfaces_only_when_building_dataset(bad_mapping):
    candidate_ids = [] if bad_mapping == "length" else ["q-candidate"]
    question = CandidateQuestion(type="single", stem="求导数", id="q-persisted")
    if bad_mapping == "validation":
        question.stem = None  # type: ignore[assignment]
    with capture_case(approved_data="public") as capture:
        capture_delivery(candidate_ids, [question])
    with pytest.raises(ValueError, match="delivery_capture_failed"):
        capture.case("generation-error", "generation", "出题")


@pytest.mark.parametrize("failed", [True, False])
def test_cli_distinguishes_judge_failure_from_zero_score(tmp_path, monkeypatch, failed):
    dataset = tmp_path / "dataset.json"
    output = tmp_path / "report.json"
    dataset.write_text(json.dumps({"version": 1, "cases": [{
        "id": "public-case", "kind": "qa", "approved_data": "public", "input": "1+1?",
        "qa": {"outcome": "answered", "answer": "3"},
    }]}), encoding="utf-8")
    judge = Mock()
    judge.score.return_value = 0.0
    if failed:
        judge.score.side_effect = RuntimeError("synthetic failure")
    monkeypatch.setattr(cli, "DeepEvalJudge", lambda model: judge)
    code = cli.main(["--dataset", str(dataset), "--output", str(output), "--judge", "fake"])
    assert judge.score.called
    assert code == (1 if failed else 0)
    report = json.loads(output.read_text(encoding="utf-8"))
    assert ("judge_failed" in json.dumps(report["cases"])) == failed
