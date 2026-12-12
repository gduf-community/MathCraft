"""Regression coverage for cleanup of retained Chroma and OCR copies."""
import json

import chromadb
import pytest
from chromadb.errors import InternalError

from app.config import settings
from app.models import Bank, DeletionOperation, Document, RagSetting, User
from app.services import banks
from app.services.rag import vectorstore
from app.services.rag.chunking import Chunk
from app.services.rag_runtime import RuntimeConfig, RuntimeSnapshot, use_snapshot
from conftest import create_bank


@pytest.mark.parametrize("scope", ["document", "bank"])
def test_delete_removes_retained_generations_and_partial_ocr(
    client, teacher, db, monkeypatch, scope, tmp_path,
):
    bank_id = create_bank(client, teacher)["id"]
    other_bank_id = create_bank(client, teacher)["id"]
    owner = db.query(User).filter_by(account="teacher").one()
    doc_id = "doc_0123456789abcdef"
    sibling_id = "doc_fedcba9876543210"
    monkeypatch.setattr(type(settings), "ocr_path", lambda self: tmp_path / "ocr")
    paths = []
    for material_id in (doc_id, sibling_id):
        upload_dir = settings.upload_path() / bank_id
        upload_dir.mkdir(exist_ok=True)
        original = upload_dir / f"{material_id}.pdf"
        original.write_bytes(b"fake PDF")
        ocr_dir = settings.ocr_path() / material_id
        (ocr_dir / "part_01").mkdir(parents=True)
        (ocr_dir / "part_01" / "full.md").write_text("partially written OCR")
        db.add(Document(
            id=material_id, bank_id=bank_id, uploader_id=owner.id, name=original.name,
            format="PDF", status="failed", size_bytes=8,
            storage_path=f"data/uploads/{bank_id}/{original.name}",
        ))
        paths.append((original, ocr_dir))

    generations = ("", "1111111111111111", "2222222222222222")
    db.add(RagSetting(id=1, generation=generations[-1]))
    db.commit()
    chroma = chromadb.PersistentClient(path=str(tmp_path / "chroma"))
    monkeypatch.setattr(vectorstore, "_client", chroma)
    for generation in generations:
        with use_snapshot(RuntimeSnapshot(RuntimeConfig(), generation)):
            vectorstore.add_chunks(bank_id, doc_id, "source", [Chunk("OCR source")], [[1.0]])
            vectorstore.add_chunks(bank_id, sibling_id, "sibling", [Chunk("sibling")], [[1.0]])
            vectorstore.add_chunks(other_bank_id, "other_doc", "other", [Chunk("other")], [[1.0]])
    unrelated = chroma.create_collection(f"kb_{bank_id}_unrelated")
    unrelated.add(ids=["keep"], embeddings=[[1.0]])

    suffix = f"/documents/{doc_id}" if scope == "document" else ""
    url = f"/api/banks/{bank_id}{suffix}"
    if scope == "document":
        active_name = f"kb_{bank_id}_{generations[-1]}"
        historical_name = f"kb_{bank_id}_{generations[1]}"
        native_get = chroma.get_collection

        def fail_historical(name, **kwargs):
            if name == historical_name:
                raise InternalError("synthetic historical index error")
            return native_get(name, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(chroma, "get_collection", fail_historical)
            assert client.delete(url, headers=teacher).status_code == 503
        assert db.query(DeletionOperation).one().status == "pending"
        assert db.get(Document, doc_id).status == "deleting"
        assert native_get(active_name).get(include=[])["ids"] == [f"{sibling_id}_0"]
        assert len(native_get(historical_name).get(include=[])["ids"]) == 2
        assert all(path.exists() for path in paths[0])

        native_rmtree = banks.shutil.rmtree

        def fail_ocr(path, *args, **kwargs):
            if path == paths[0][1]:
                raise PermissionError("synthetic OCR sharing violation")
            return native_rmtree(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(banks.shutil, "rmtree", fail_ocr)
            assert banks.recover_pending_deletions(db) == 0
        db.expire_all()
        assert db.query(DeletionOperation).one().status == "sql_deleted"
        assert db.get(Document, doc_id) is None
        assert not paths[0][0].exists()
        assert paths[0][1].exists()

        def unavailable():
            pytest.fail("file-stage recovery accessed Chroma")

        with monkeypatch.context() as fault:
            fault.setattr(vectorstore, "get_client", unavailable)
            assert banks.recover_pending_deletions(db) == 1
    assert client.delete(url, headers=teacher).status_code == 204
    assert db.query(DeletionOperation).one().status == "completed"
    assert all(not path.exists() for path in paths[0])
    assert all(path.exists() is (scope == "document") for path in paths[1])
    assert unrelated.count() == 1
    for generation in generations:
        with use_snapshot(RuntimeSnapshot(RuntimeConfig(), generation)):
            collection = vectorstore.get_collection(bank_id, create=False)
            if scope == "bank":
                assert collection is None
            else:
                assert collection is not None
                assert collection.get(include=[])["ids"] == [f"{sibling_id}_0"]
            assert vectorstore.get_collection(other_bank_id).count() == 1



@pytest.mark.parametrize("relative_path", [False, True])
def test_legacy_bank_file_stage_recovers_ocr_and_historical_vectors(
    client, teacher, db, monkeypatch, tmp_path, relative_path,
):
    bank_id = create_bank(client, teacher)["id"]
    doc_id = "doc_0123456789abcdef"
    monkeypatch.setattr(type(settings), "ocr_path", lambda self: tmp_path / "ocr")
    ocr_dir = settings.ocr_path() / doc_id
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "full.md").write_text("old OCR")
    outside = tmp_path / f"{doc_id}.pdf"
    outside.write_bytes(b"outside configured upload directory")
    bank_dir = settings.upload_path() / bank_id
    bank_dir.mkdir()
    upload = bank_dir / outside.name
    upload.write_bytes(b"old PDF")

    chroma = chromadb.PersistentClient(path=str(tmp_path / "chroma"))
    monkeypatch.setattr(vectorstore, "_client", chroma)
    old_name = f"kb_{bank_id}_1111111111111111"
    chroma.create_collection(old_name).add(ids=["retained"], embeddings=[[1.0]])
    operation = DeletionOperation(
        id="legacy_delete", resource_type="bank", bank_id=bank_id, resource_id=bank_id,
        status="sql_deleted", generation="2222222222222222",
        paths_json=json.dumps([str(upload), str(outside)]),
    )
    db.add(operation)
    db.commit()

    assert banks.recover_pending_deletions(db) == 0
    assert db.get(DeletionOperation, "legacy_delete").status == "sql_deleted"
    assert {collection.name for collection in chroma.list_collections()} == set()
    assert all(path.exists() for path in (upload, outside, ocr_dir))

    stored_path = f"data/uploads/{bank_id}/{upload.name}" if relative_path else str(upload)
    operation.paths_json = json.dumps({"paths": [stored_path], "all_vectors_deleted": True})
    db.commit()
    assert banks.recover_pending_deletions(db) == 1
    assert not ocr_dir.exists()
    assert not upload.exists()
    assert outside.exists()


@pytest.mark.parametrize("scope", ["document", "bank"])
def test_repeat_delete_reopens_legacy_completion_and_preserves_ownership(
    client, teacher, student, db, monkeypatch, tmp_path, scope,
):
    bank_id = create_bank(client, teacher)["id"]
    other_bank_id = create_bank(client, teacher)["id"]
    doc_id = "doc_1123456789abcdef"
    resource_id = doc_id if scope == "document" else bank_id
    upload_dir = settings.upload_path() / bank_id
    monkeypatch.setattr(type(settings), "ocr_path", lambda self: tmp_path / "ocr")
    ocr_dir = settings.ocr_path() / doc_id
    ocr_dir.mkdir(parents=True)
    (ocr_dir / "full.md").write_text("legacy OCR", encoding="utf-8")

    operation = DeletionOperation(
        id="completed_legacy_delete", resource_type=scope, resource_id=resource_id,
        bank_id=bank_id, status="completed", generation="2222222222222222",
        paths_json=json.dumps([str(upload_dir / f"{doc_id}.pdf")]),
    )
    if scope == "bank":
        db.get(Bank, bank_id).status = "deleted"
    db.add(operation)
    db.commit()

    chroma = chromadb.PersistentClient(path=str(tmp_path / "chroma"))
    monkeypatch.setattr(vectorstore, "_client", chroma)
    with use_snapshot(RuntimeSnapshot(RuntimeConfig(), "1111111111111111")):
        vectorstore.add_chunks(bank_id, doc_id, "legacy", [Chunk("retained OCR")], [[1.0]])
        vectorstore.add_chunks(other_bank_id, doc_id, "other", [Chunk("keep")], [[1.0]])
    target_name = f"kb_{bank_id}_1111111111111111"
    other_name = f"kb_{other_bank_id}_1111111111111111"
    suffix = f"/documents/{doc_id}" if scope == "document" else ""
    url = f"/api/banks/{bank_id}{suffix}"

    assert banks.recover_pending_deletions(db) == 0
    assert client.delete(url, headers=student).status_code == 404
    if scope == "document":
        wrong_bank_url = f"/api/banks/{other_bank_id}{suffix}"
        assert client.delete(wrong_bank_url, headers=teacher).status_code == 404
    assert chroma.get_collection(target_name).count() == 1
    assert ocr_dir.exists()

    children = []
    if scope == "bank":
        upload_dir.mkdir(exist_ok=True)
        for index, status in enumerate(("completed", "sql_deleted")):
            child_id = f"doc_{index:016x}"
            child_dir = settings.ocr_path() / child_id
            child_dir.mkdir()
            child_upload = upload_dir / f"{child_id}.md"
            if status == "sql_deleted":
                child_upload.write_text("retained upload", encoding="utf-8")
            child = DeletionOperation(
                id=f"child_{index}", resource_type="document", resource_id=child_id,
                bank_id=bank_id, status=status, paths_json=json.dumps([str(child_upload)]),
            )
            db.add(child)
            children.append((child, status, child_dir, child_upload))
        db.commit()

    native_rmtree = banks.shutil.rmtree

    def fail_target(path, *args, **kwargs):
        if path == ocr_dir:
            raise PermissionError("synthetic OCR sharing violation")
        return native_rmtree(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(banks.shutil, "rmtree", fail_target)
        assert client.delete(url, headers=teacher).status_code == 503
    db.expire_all()
    assert operation.status == "sql_deleted"
    assert ocr_dir.exists()
    assert all(child.status == status for child, status, _, _ in children)
    names = {collection.name for collection in chroma.list_collections()}
    if scope == "bank":
        assert target_name not in names
    else:
        assert chroma.get_collection(target_name).count() == 0
    assert chroma.get_collection(other_name).count() == 1

    def unavailable():
        pytest.fail("repeat DELETE accessed Chroma after its cleanup was recorded")

    monkeypatch.setattr(vectorstore, "get_client", unavailable)
    assert client.delete(url, headers=teacher).status_code == 204
    assert client.delete(url, headers=teacher).status_code == 204
    db.expire_all()
    assert operation.status == "completed"
    assert not ocr_dir.exists()
    for child, _, child_dir, child_upload in children:
        assert child.status == "completed"
        assert not child_dir.exists()
        assert not child_upload.exists()
        child_url = f"{url}/documents/{child.resource_id}"
        assert client.delete(child_url, headers=teacher).status_code == 204
