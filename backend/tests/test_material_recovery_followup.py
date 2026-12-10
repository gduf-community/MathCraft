"""资料删除、题目写入及派生 OCR 文件的真实故障恢复回归。"""
import asyncio
import hashlib
import json
from pathlib import Path
from threading import Event

import httpx
import pymupdf
import pytest

from app.db import SessionLocal
from app.models import DeletionOperation, Document, Question, User
from app.services import banks, documents, mineru
from conftest import make_questions
from test_deletion_retry_acid import _fail_unlink, material


def test_bank_delete_finishes_or_reports_pending_child_files(
    client, teacher, db, material, monkeypatch,
):
    """单资料 SQL 已删除时，整库 DELETE 仍须等到该资料原件也清理成功。"""
    bank_id, doc_id, path = material
    original = _fail_unlink(monkeypatch, path)
    assert client.delete(f"/api/banks/{bank_id}/documents/{doc_id}",
                         headers=teacher).status_code == 503
    assert client.delete(f"/api/banks/{bank_id}", headers=teacher).status_code == 503
    assert path.exists()
    monkeypatch.setattr(Path, "unlink", original)
    assert client.delete(f"/api/banks/{bank_id}", headers=teacher).status_code == 204
    assert not path.exists()
    db.expire_all()
    assert all(op.status == "completed" for op in db.query(DeletionOperation).all())


@pytest.mark.parametrize("scope", ["bank", "document"])
def test_pending_delete_remains_in_owner_list_only(
    client, teacher, student, db, material, monkeypatch, scope,
):
    bank_id, doc_id, path = material
    suffix = "" if scope == "bank" else f"/documents/{doc_id}"
    _fail_unlink(monkeypatch, path)
    assert client.delete(f"/api/banks/{bank_id}{suffix}", headers=teacher).status_code == 503
    if scope == "bank":
        rows = client.get("/api/banks?scope=owned", headers=teacher).json()
        assert len(rows) == 1
        assert rows[0]["id"] == bank_id
        assert rows[0]["status"] == "deleting"
        assert rows[0]["source"] == "owned"
        assert rows[0]["can_delete_bank"]
        assert not rows[0]["can_upload_document"]
        assert not rows[0]["can_edit_bank"]
        assert client.get("/api/banks", headers=student).json() == []
    else:
        rows = client.get(f"/api/banks/{bank_id}/documents", headers=teacher).json()
        assert len(rows) == 1
        assert rows[0]["id"] == doc_id
        assert rows[0]["name"] == path.name
        assert rows[0]["status"] == "deleting"
        assert rows[0]["format"] == "MD"
        assert rows[0]["size_bytes"] == path.stat().st_size
        assert rows[0]["stage"]
        assert "storage_path" not in rows[0]
        assert client.get(f"/api/banks/{bank_id}/documents", headers=student).status_code == 404


def _material_question(db, bank_id, doc_id):
    owner = db.query(User).filter_by(account="teacher").one()
    question_id = make_questions(db, owner.id, [("single", "A", 5)])[0]
    question = db.get(Question, question_id)
    from app.models import GenerationBatch

    batch = db.get(GenerationBatch, question.batch_id)
    batch.bank_id, batch.document_id = bank_id, doc_id
    question.bank_id, question.document_id = bank_id, doc_id
    db.commit()
    return question_id, batch.id, owner.id


@pytest.mark.parametrize("scope", ["bank", "document"])
@pytest.mark.parametrize("action", ["update", "delete", "batch-delete"])
def test_question_mutation_refuses_material_already_deleting(
    client, teacher, db, material, scope, action,
):
    bank_id, doc_id, _ = material
    question_id, _, _ = _material_question(db, bank_id, doc_id)
    banks._prepare_deletion(db, scope, bank_id if scope == "bank" else doc_id, bank_id, None)
    if action == "update":
        response = client.put(f"/api/questions/{question_id}", headers=teacher,
                              json={"stem": "must not acknowledge this edit"})
    elif action == "delete":
        response = client.delete(f"/api/questions/{question_id}", headers=teacher)
    else:
        response = client.post("/api/questions/batch-delete", headers=teacher,
                               json={"question_ids": [question_id]})
    assert response.status_code == 409
    db.expire_all()
    assert db.get(Question, question_id).stem == "测试题目 1"


def test_question_update_rechecks_after_another_session_starts_delete(
    client, teacher, db, material, monkeypatch,
):
    """依赖已鉴权之后、写门禁之前启动的删除，不能仍确认编辑成功。"""
    from app.api import questions

    bank_id, doc_id, _ = material
    question_id, _, _ = _material_question(db, bank_id, doc_id)
    gate = questions.assert_mutations_allowed

    def begin_delete(session):
        with SessionLocal() as other:
            banks._prepare_deletion(other, "document", doc_id, bank_id, None)
        return gate(session)

    monkeypatch.setattr(questions, "assert_mutations_allowed", begin_delete)
    response = client.put(f"/api/questions/{question_id}", headers=teacher, json={"stem": "lost"})
    assert response.status_code == 409
    db.expire_all()
    assert db.get(Question, question_id).stem == "测试题目 1"


@pytest.fixture()
def scanned_material(client, teacher, db, material, monkeypatch):
    bank_id, doc_id, path = material
    source = path.with_suffix(".pdf")
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(source)
    doc = db.get(Document, doc_id)
    doc.name, doc.format, doc.storage_path = "textbook.pdf", "PDF", source.as_posix()
    doc.status = "uploaded"
    db.commit()
    monkeypatch.setattr(mineru, "detect_scanned_pdf", lambda path: (True, 1))
    monkeypatch.setattr(mineru, "read_cached_markdown", lambda *args: "完整 OCR 数学原文。")
    monkeypatch.setattr(documents.vectorstore, "add_chunks", lambda *args, **kwargs: None)
    monkeypatch.setattr(documents, "notify_bank_ingest_done", lambda *args, **kwargs: None)
    return bank_id, doc_id, source


@pytest.mark.parametrize("identity_error", ["conflict", "unavailable"])
@pytest.mark.parametrize("published", [False, True])
def test_pdf_identity_failure_stops_simplification_and_preserves_published_sources(
    db, scanned_material, monkeypatch, identity_error: str, published: bool,
) -> None:
    """An unverified PDF cannot produce a summary or replace any visible source version."""
    from app.models import DocumentChunk
    from app.services.rag import pdf_pages

    _, doc_id, source = scanned_material

    def simplify(*args, source_ranges, **kwargs):
        source_ranges[4] = (1, 1)
        return "# 《教材》知识点简化版\n\n---\n\n## 章节\n\n完整数学讲解。", {}

    monkeypatch.setattr(documents.knowledge_simplify, "build_simplified_markdown", simplify)
    if published:
        documents.run_ingestion(doc_id)
    db.expire_all()
    doc = db.get(Document, doc_id)
    assert doc is not None
    if published:
        assert doc.original_version and doc.simplified_version
    versions = doc.original_version, doc.simplified_version
    original_chunks = {
        row.id for row in db.query(DocumentChunk).filter_by(document_id=doc_id).all()
    }
    doc.name, doc.format, doc.storage_path = "textbook.pdf", "PDF", source.as_posix()
    doc.status = "uploaded"
    db.commit()
    staged_vectors: set[str] = set()

    def stage(*args, chunk_ids, **kwargs):
        staged_vectors.update(chunk_ids)

    def cleanup(bank_id, chunk_ids):
        staged_vectors.difference_update(chunk_ids)

    error_type = (pdf_pages.PdfIdentityConflict if identity_error == "conflict"
                  else pdf_pages.PdfIdentityUnavailable)
    rejected = []

    def reject(*args):
        assert staged_vectors
        rejected.append(True)
        raise error_type("test PDF identity rejection")

    def unexpected(*args, **kwargs):
        pytest.fail("Identity rejection must stop before simplified cache or generation")

    monkeypatch.setattr(documents.vectorstore, "add_chunks", stage)
    monkeypatch.setattr(documents.vectorstore, "delete_chunks", cleanup)
    monkeypatch.setattr(pdf_pages, "publish_pdf_identity", reject)
    monkeypatch.setattr(documents, "_publish_simplified_source", unexpected)
    documents.run_ingestion(doc_id)

    db.expire_all()
    doc = db.get(Document, doc_id)
    assert doc is not None
    assert (doc.original_version, doc.simplified_version) == versions
    assert doc.status == ("ready" if published else "failed")
    assert doc.original_error and doc.simplified_error
    assert rejected == [True]
    assert not staged_vectors
    assert {
        row.id for row in db.query(DocumentChunk).filter_by(document_id=doc_id).all()
    } == original_chunks


@pytest.mark.parametrize("damage", ["unmarked", "truncated", "same-length", "source", "none"])
def test_ingestion_does_not_reuse_incomplete_simplified_file(
    db, scanned_material, monkeypatch, damage,
):
    bank_id, doc_id, source = scanned_material
    from app.config import settings

    destination = settings.upload_path() / bank_id / f"{doc_id}_simplified.md"
    destination.parent.mkdir(parents=True, exist_ok=True)
    complete = "# 《教材》知识点简化版\n\n---\n\n## 完整章节\n\n完整数学讲解。\n"
    calls = []

    def build(*args, source_ranges, **kwargs):
        calls.append(True)
        source_ranges[4] = (1, 1)
        return complete, {}

    monkeypatch.setattr(documents.knowledge_simplify, "build_simplified_markdown", build)
    documents.run_ingestion(doc_id)
    if damage == "unmarked":
        for manifest in destination.parent.glob("*.manifest.json"):
            manifest.unlink()
    elif damage == "truncated":
        destination.write_text("# 《教材》知识点简化版\n", encoding="utf-8")
    elif damage == "same-length":
        data = destination.read_bytes()
        destination.write_bytes(data[:-4] + b"xxxx")
    elif damage == "source":
        monkeypatch.setattr(mineru, "read_cached_markdown", lambda *args: "修改后的 OCR 数学原文。")
    with SessionLocal() as session:
        doc = session.get(Document, doc_id)
        doc.format, doc.name = "PDF", "textbook.pdf"
        doc.storage_path = source.as_posix()
        doc.status = "uploaded"
        session.commit()
    documents.run_ingestion(doc_id)
    assert len(calls) == (1 if damage == "none" else 2)
    assert destination.read_text(encoding="utf-8") == complete


def test_reprocess_regenerates_legacy_simplified_cache_once(
    client, teacher, db, scanned_material, monkeypatch,
):
    from app.config import settings

    bank_id, doc_id, source = scanned_material
    destination = settings.upload_path() / bank_id / f"{doc_id}_simplified.md"
    manifest = destination.with_suffix(".manifest.json")
    ocr_markdown = "完整 OCR 数学原文。"
    legacy = "# 《教材》知识点简化版\n\n## 旧章节\n\n缺少前几节。\n"
    regenerated = "# 《教材》知识点简化版\n\n---\n\n## 恢复的章节\n\n完整数学讲解。\n"
    mineru._publish_markdown(
        destination.parent,
        legacy,
        {
            "version": 1,
            "kind": "knowledge_simplified",
            "ocr_sha256": hashlib.sha256(ocr_markdown.encode("utf-8")).hexdigest(),
        },
        relative=Path(destination.name),
        manifest_name=manifest.name,
    )
    pdf = destination.with_name(f"{doc_id}.pdf")
    pdf.write_bytes(source.read_bytes())
    doc = db.get(Document, doc_id)
    doc.name = "textbook_知识点简化版.md"
    doc.format = "MD"
    doc.storage_path = destination.as_posix()
    doc.size_bytes = destination.stat().st_size
    doc.status = "ready"
    db.commit()

    ocr_reads: list[Path] = []
    build_inputs: list[str] = []

    def read_ocr(path: Path, _result_dir: Path) -> str:
        ocr_reads.append(path)
        return ocr_markdown

    def build(markdown: str, *args, source_ranges, **kwargs) -> tuple[str, dict[str, int]]:
        build_inputs.append(markdown)
        source_ranges[4] = (1, 1)
        return regenerated, {}

    monkeypatch.setattr(mineru, "read_cached_markdown", read_ocr)
    monkeypatch.setattr(
        mineru, "extract_pdf", lambda *args, **kwargs: pytest.fail("unexpected cloud OCR"),
    )
    monkeypatch.setattr(documents.knowledge_simplify, "build_simplified_markdown", build)
    url = f"/api/banks/{bank_id}/documents/{doc_id}/reprocess"

    assert client.post(url, headers=teacher).status_code == 202
    assert build_inputs == [ocr_markdown]
    assert destination.read_text(encoding="utf-8") == regenerated
    version = json.loads(manifest.read_bytes())["identity"]["version"]
    assert version == documents.SIMPLIFIED_MANIFEST_VERSION

    assert client.post(url, headers=teacher).status_code == 202
    assert ocr_reads == [pdf, pdf]
    assert build_inputs == [ocr_markdown]
    assert destination.read_text(encoding="utf-8") == regenerated
    db.expire_all()
    assert db.get(Document, doc_id).status == "ready"


def test_simplified_publish_failure_preserves_previous_complete_file(
    db, scanned_material, monkeypatch,
):
    import os
    from app.config import settings

    bank_id, doc_id, _ = scanned_material
    destination = settings.upload_path() / bank_id / f"{doc_id}_simplified.md"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("previous complete download", encoding="utf-8")
    def summarize(*args, source_ranges, **kwargs):
        source_ranges[3] = (1, 1)
        return "# 《教材》知识点简化版\n\n---\n\n完整正文", {}

    monkeypatch.setattr(documents.knowledge_simplify, "build_simplified_markdown", summarize)
    original = os.replace

    def fail_replace(source, target):
        if Path(target) == destination:
            raise OSError("injected replacement failure")
        original(source, target)

    monkeypatch.setattr(os, "replace", fail_replace)
    documents.run_ingestion(doc_id)
    assert destination.read_text(encoding="utf-8") == "previous complete download"
    assert not list(destination.parent.glob("*.tmp"))
    db.expire_all()
    doc = db.get(Document, doc_id)
    assert doc.status == "ready"
    assert doc.original_status == "ready"
    assert doc.simplified_status == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("create", [False, True])
async def test_upload_database_gate_does_not_block_event_loop(
    client, teacher, material, monkeypatch, create,
):
    """同步写门禁等待期间，ASGI 事件循环仍能调度其他工作。"""
    from app.api import banks as bank_api
    from app.main import app

    bank_id, _, _ = material
    entered, pulse = Event(), Event()
    responsive = []
    gate = documents.assert_mutations_allowed

    def slow_gate(session):
        entered.set()
        responsive.append(pulse.wait(3))
        return gate(session)

    monkeypatch.setattr(documents, "assert_mutations_allowed", slow_gate)
    monkeypatch.setattr(bank_api, "assert_mutations_allowed", slow_gate)
    monkeypatch.setattr(documents, "run_ingestion", lambda *args, **kwargs: None)
    url = "/api/banks/with-document" if create else f"/api/banks/{bank_id}/documents"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as async_client:
        upload = asyncio.create_task(async_client.post(
            url, headers=teacher, data={"name": "new material"} if create else {},
            files={"file": ("notes.md", b"# fake material", "text/markdown")},
        ))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            pulse.set()
            response = await upload
        finally:
            pulse.set()
            if not upload.done():
                await upload
    assert response.status_code == (201 if create else 202)
    assert responsive and all(responsive)
