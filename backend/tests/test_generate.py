"""出题任务、批次落库、题目 CRUD 测试。"""
import json

import pytest
from fastapi.testclient import TestClient

from app.models import Document
from app.models.base import new_id
from app.models.generation_task import GenerationShortage
from app.schemas.question import Difficulty, OriginalAvailability, QuestionType
from app.services import generation
from app.services.rag import llm, question_gen
from conftest import create_bank, upload_markdown

GEN_BODY_TEMPLATE = {
    "bank_id": "",
    "document_id": "",
    "types": [{"type": "single", "count": 2}],
    "difficulty": "中",
    "scope": "导数",
    "source_mode": "new",
    "existing_stems": [],
}


def _setup(client, teacher, db=None):
    bank = create_bank(client, teacher)
    doc = upload_markdown(client, teacher, bank["id"])
    client.put(
        "/api/users/me/model-settings",
        json={"deepseek_api_key": "sk-test-deepseek"},
        headers=teacher,
    )
    return bank, doc


def _body(bank, doc, **overrides):
    body = dict(GEN_BODY_TEMPLATE)
    body["bank_id"] = bank["id"]
    body["document_id"] = doc["document_id"]
    if "source_mode" not in overrides:
        body["allow_knowledge_only"] = True  # The CRUD fixture contains only lesson notes.
    body.update(overrides)
    return body


def test_async_generation_progress_and_persistence(client, teacher):
    bank, doc = _setup(client, teacher)

    resp = client.post("/api/generate/start", json=_body(bank, doc), headers=teacher)
    assert resp.status_code == 202, resp.text
    task_id = resp.json()["task_id"]

    progress = client.get(f"/api/generate/progress/{task_id}", headers=teacher).json()
    assert progress["done"] is True
    assert progress["error"] is None
    assert len(progress["questions"]) == 2
    assert progress["batch_id"].startswith("batch_")

    batch_id = progress["batch_id"]
    listing = client.get(f"/api/questions?batch_id={batch_id}", headers=teacher).json()
    assert listing["total"] == 2
    assert len(listing["items"]) == 2
    assert listing["items"][0]["type"] == "single"
    assert listing["items"][0]["options"]

    latest = client.get(
        f"/api/generate/batches/latest?bank_id={bank['id']}&document_id={doc['document_id']}",
        headers=teacher,
    ).json()
    assert latest["batch_id"] == batch_id
    assert len(latest["questions"]) == 2


def test_question_update_and_delete(client, teacher):
    bank, doc = _setup(client, teacher)
    client.post("/api/generate/start", json=_body(bank, doc), headers=teacher)
    latest = client.get("/api/generate/batches/latest", headers=teacher).json()
    q = latest["questions"][0]

    resp = client.put(
        f"/api/questions/{q['id']}",
        json={"score": 10, "stem": "修改后的题干"},
        headers=teacher,
    )
    assert resp.status_code == 200
    assert resp.json()["score"] == 10
    assert resp.json()["stem"] == "修改后的题干"

    assert client.delete(f"/api/questions/{q['id']}", headers=teacher).status_code == 204
    remaining = client.get("/api/questions", headers=teacher).json()["items"]
    assert all(item["id"] != q["id"] for item in remaining)


def test_batch_delete_questions(client, teacher):
    bank, doc = _setup(client, teacher)
    client.post("/api/generate/start", json=_body(bank, doc), headers=teacher)
    latest = client.get("/api/generate/batches/latest", headers=teacher).json()
    ids = [q["id"] for q in latest["questions"]]
    assert len(ids) == 2

    resp = client.post("/api/questions/batch-delete", json={"question_ids": ids}, headers=teacher)
    assert resp.status_code == 204
    assert client.get("/api/questions", headers=teacher).json()["total"] == 0


def test_generation_requires_deepseek_key(client, teacher, student):
    bank, doc = _setup(client, teacher)
    assert client.post(f"/api/banks/{bank['id']}/members",
                       json={"account": "student", "role": "readonly"},
                       headers=teacher).status_code == 201

    resp = client.post("/api/generate/start", json=_body(bank, doc), headers=student)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "DEEPSEEK_KEY_MISSING"


def test_generation_requires_ready_document(client, teacher, db):
    bank = create_bank(client, teacher)
    doc = Document(
        id=new_id("doc"),
        bank_id=bank["id"],
        name="未完成.pdf",
        format="PDF",
        size_bytes=1,
        storage_path="data/uploads/x.pdf",
        status="parsing",
        uploader_id=client.get("/api/auth/me", headers=teacher).json()["user"]["id"],
    )
    db.add(doc)
    db.commit()

    client.put(
        "/api/users/me/model-settings",
        json={"deepseek_api_key": "sk-test-deepseek"},
        headers=teacher,
    )
    resp = client.post(
        "/api/generate/start",
        json=_body(bank, {"document_id": doc.id}),
        headers=teacher,
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "DOCUMENT_NOT_READY"


def test_generation_busy(client, teacher, db, isolated_redis, monkeypatch):
    """已提交的 queued 任务即使丢失 Redis 租约，也必须阻止同用户重复受理。"""
    from app.models.generation_task import GenerationTask

    bank = create_bank(client, teacher)
    user_id = client.get("/api/auth/me", headers=teacher).json()["user"]["id"]
    doc = Document(
        id=new_id("doc"), bank_id=bank["id"], name="任务门禁.md", format="MD",
        size_bytes=1, storage_path="fake-generation-gate.md", status="ready",
        uploader_id=user_id,
    )
    db.add(doc)
    db.commit()
    client.put("/api/users/me/model-settings", headers=teacher,
               json={"deepseek_api_key": "fake-generation-gate-key"})
    monkeypatch.setattr(generation, "run_generation_task", lambda *args, **kwargs: None)
    body = _body(bank, {"document_id": doc.id})
    accepted = client.post("/api/generate/start", json=body, headers=teacher)
    assert accepted.status_code == 202, accepted.text
    task_id = accepted.json()["task_id"]
    db.expire_all()
    task = db.get(GenerationTask, task_id)
    assert task is not None and task.user_id == user_id and task.status == "queued"

    isolated_redis.flushall()
    resp = client.post("/api/generate/start", json=body, headers=teacher)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "GENERATION_BUSY"
    db.expire_all()
    assert db.query(GenerationTask).filter_by(user_id=user_id).count() == 1
    assert db.get(GenerationTask, task_id).status == "queued"


def test_sync_generation(client, teacher):
    bank, doc = _setup(client, teacher)
    resp = client.post("/api/generate", json=_body(bank, doc), headers=teacher)
    assert resp.status_code == 200, resp.text
    questions = resp.json()
    assert len(questions) == 2
    assert questions[0]["type"] == "single"


def test_sync_generation_non_member(client, teacher, student):
    bank, doc = _setup(client, teacher)
    resp = client.post("/api/generate", json=_body(bank, doc), headers=student)
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "BANK_NOT_FOUND"


def test_sync_shortage_confirmation_is_bound_to_the_original_parameters(
    client, teacher, db, monkeypatch,
):
    bank, doc = _setup(client, teacher)
    body = _body(
        bank, doc, source_mode="original", difficulty=Difficulty.high.value,
        types=[{"type": "single", "count": 2, "difficulty": Difficulty.high.value}],
    )
    calls = []

    def generate(*_args, **_kwargs):
        calls.append("generated")
        raise question_gen.NeedConfirmError.from_groups(body["scope"], [
            OriginalAvailability(type=QuestionType.single, difficulty=Difficulty.high,
                                 requested=2, available=0, reasons={"库存不足": 2}, items=[]),
        ])

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    first = client.post("/api/generate", json=body, headers=teacher)
    assert first.status_code == 422, first.text
    reference = first.json()["detail"]["original_shortage_request_id"]
    saved = db.get(GenerationShortage, reference)
    assert saved is not None
    legacy_params = json.loads(saved.params_json)
    legacy_tier = "地狱"
    legacy_params["difficulty"] = legacy_tier
    legacy_params["types"][0]["difficulty"] = legacy_tier
    saved.params_json = json.dumps(legacy_params, sort_keys=True)
    db.commit()
    continuation = dict(body, original_shortage_choice="original_only",
                        original_shortage_request_id=reference)
    mismatched = client.post(
        "/api/generate", json=dict(continuation, scope="another"), headers=teacher,
    )
    assert mismatched.status_code == 409
    approved = client.post("/api/generate", json=continuation, headers=teacher)
    assert approved.status_code == 200, approved.text
    assert approved.json() == []
    replayed = client.post("/api/generate", json=continuation, headers=teacher)
    assert replayed.status_code == 409
    assert calls == ["generated"]


@pytest.mark.parametrize("error_type", [RuntimeError, llm.LLMError])
def test_generation_progress_redacts_non_sdk_errors(
    client: TestClient, teacher: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, error_type: type[Exception],
) -> None:
    """模型生成后其他阶段的未知异常也必须经过公开错误过滤。"""
    bank, doc = _setup(client, teacher)
    marker = "FAKE_PRIVATE_GENERATION_REVIEW_EXCEPTION"

    def fail(*args, **kwargs):
        raise error_type(marker)

    monkeypatch.setattr(generation.question_review, "review_questions", fail)
    started = client.post("/api/generate/start", headers=teacher, json=_body(bank, doc))
    assert started.status_code == 202

    response = client.get(
        f"/api/generate/progress/{started.json()['task_id']}", headers=teacher,
    )

    assert response.status_code == 200
    assert response.json()["done"] is True
    assert response.json()["error"] == {"message": "模型调用失败，请稍后重试"}
    assert marker not in response.text + caplog.text


def test_generation_confirmation_preserves_counts_without_exception_text(
    client: TestClient, teacher: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """原题不足保留确认契约，但不信任异常 args 中的任意文本。"""
    bank, doc = _setup(client, teacher)
    marker = "FAKE_PRIVATE_CONFIRMATION_EXCEPTION"

    def fail(*args, **kwargs):
        error = question_gen.NeedConfirmError("单选题", 1, 2)
        error.args = (marker,)
        raise error

    monkeypatch.setattr(question_gen, "generate_questions", fail)
    started = client.post("/api/generate/start", headers=teacher, json=_body(bank, doc))
    assert started.status_code == 202

    response = client.get(
        f"/api/generate/progress/{started.json()['task_id']}", headers=teacher,
    )

    assert response.status_code == 200
    error = response.json()["error"]
    assert error["kind"] == "need_confirm"
    assert error["available"] == 1
    assert error["requested"] == 2
    assert error["message"]
    assert marker not in response.text + caplog.text



def test_sync_generation_reports_structured_shortage_from_delivery(client, teacher, monkeypatch):
    bank, doc = _setup(client, teacher)

    def fail(*args, **kwargs):
        raise question_gen.NeedConfirmError.from_groups("导数", [
            OriginalAvailability(
                type=QuestionType.single, difficulty=Difficulty.mid, requested=2,
                available=1, items=[], reasons={"题设不足": 1},
            ),
        ])

    monkeypatch.setattr(question_gen, "generate_questions", lambda *args, **kwargs: [])
    monkeypatch.setattr(generation, "review_generated_questions", fail)
    response = client.post("/api/generate", headers=teacher, json=_body(bank, doc))
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "NEED_CONFIRM"
    assert detail["original_shortage"]["scope"] == "导数"
    assert detail["original_shortage"]["groups"][0]["reasons"] == {"题设不足": 1}


@pytest.mark.parametrize("simplified", [None, "v-guide"])
def test_new_task_passes_verifiable_parent(client, teacher, db, monkeypatch, simplified):
    bank, doc = _setup(client, teacher)
    doc_id = doc["document_id"]
    row = db.get(Document, doc_id)
    row.status, row.original_version, row.simplified_version = "parsing", "v-original", simplified
    db.commit()
    parent = "已知蓄水池水量随时间变化，求其瞬时变化率。"

    def ordered(bank_id, document_id, *, source, source_version):
        assert (bank_id, document_id, source, source_version) == (
            bank["id"], doc_id, "original", "v-original",
        )
        return [{"source": source, "source_version": source_version, "document_id": doc_id,
                 "chunk_id": "c7", "page": 7, "text": f"# 第一章 导数\n## 计算题\n1. {parent}"}]

    prompts = []
    stream = llm.chat_stream

    def capture(messages, **kwargs):
        prompts.append(messages[-1]["content"])
        return stream(messages, **kwargs)

    def locate(bank_id, query, document_id, hyde_text, *, source, source_version):
        assert simplified is not None and (source, source_version) == ("simplified", simplified)
        return [{"text": "知识点定位标记"}]

    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", ordered)
    monkeypatch.setattr(question_gen.retrieval, "retrieve_for_generation", locate)
    monkeypatch.setattr(llm, "chat_stream", capture)
    response = client.post("/api/generate/start", headers=teacher, json=_body(
        bank, doc, source_mode="new", scope="第一章", types=[{"type": "compute", "count": 1}],
    ))
    assert response.status_code == 202, response.text
    progress = client.get("/api/generate/progress/" + response.json()["task_id"], headers=teacher).json()
    assert progress["error"] is None, progress
    question, = progress["questions"]
    assert any(parent in prompt for prompt in prompts)
    assert any("知识点定位标记" in prompt for prompt in prompts) == bool(simplified)
    assert question["classification"] == "innovative"
    assert question["provenance"]["source_version"] == "v-original"
    assert question["provenance"]["page"] == 7


@pytest.mark.parametrize(("original_available", "mode"), [
    (True, "new"), (False, "new"), (True, "variant_data"), (False, "variant_context"),
])
def test_parameter_parent_confirmation_and_explicit_retry(client, teacher, db, original_available, mode):
    bank, doc = _setup(client, teacher)
    if not original_available:
        db.get(Document, doc["document_id"]).original_version = None
        db.commit()
    body = _body(bank, doc, source_mode=mode, types=[{"type": "compute", "count": 1}])
    sync = client.post("/api/generate", headers=teacher, json=body)
    assert sync.status_code == 422, sync.text
    assert sync.json()["detail"]["code"] == "PARENT_REQUIRED"
    failed = client.post("/api/generate/start", headers=teacher, json=body)
    assert failed.status_code == 202, failed.text
    result = client.get("/api/generate/progress/" + failed.json()["task_id"], headers=teacher).json()
    assert result["batch_id"] is None and not result["questions"]
    assert result["error"]["kind"] == "parent_required"
    assert ("没有可核验" if original_available else "原文尚不可用") in result["error"]["message"]
    allowed = client.post("/api/generate", headers=teacher, json={**body, "allow_knowledge_only": True})
    assert allowed.status_code == 200, allowed.text
    question, = allowed.json()
    assert question["classification"] == "innovative" and question["provenance"] is None
