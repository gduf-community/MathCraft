"""Offline PDF evidence tests with isolated SQL, storage and bounded workers."""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
import json
import os
from threading import Event, Lock

from PIL import Image
import pymupdf
import pytest
from sqlalchemy import update

from app.config import settings
from app.db import SessionLocal
from app.errors import AppError
from app.models import Document, User
from app.models.bank import Bank, BankMember, DocumentChunk
from app.models.base import new_id
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import material_retrieval, pdf_pages
from app.services.rag.material_retrieval import MaterialScope
from test_generation_runs import resources as resources


def make_pdf(path, pages=5):
    with pymupdf.open() as pdf:
        for number in range(1, pages + 1):
            width, height = (3000, 5000) if number == 3 else (180, 240)
            page = pdf.new_page(width=width, height=height)
            page.insert_text((15, 30), f"Original page {number}")
        pdf.save(path)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / "ocr"
    monkeypatch.setattr(settings, "ocr_dir", str(root))
    return root


@pytest.fixture
def evidence(resources, storage, tmp_path):
    path = tmp_path / "source.pdf"
    make_pdf(path)
    identity = pdf_pages.publish_pdf_identity(resources["document_id"], "v1", path)
    scope = MaterialScope(resources["bank_id"], resources["document_id"], "v1", "s1")
    originals = []
    with SessionLocal.begin() as db:
        doc = db.get_one(Document, scope.document_id)
        doc.original_version, doc.simplified_version = "v1", "s1"
        for paragraph, (start, end) in enumerate([(2, 2), (3, 3), (3, 4)], 1):
            chunk = DocumentChunk(
                id=new_id("chunk"), bank_id=scope.bank_id, document_id=scope.document_id,
                source_version="v1", has_original=True, has_simplified=False,
                page=start if start == end else None, paragraph=paragraph,
                original_source_version="v1", original_page_start=start, original_page_end=end,
                chunk_index=paragraph, text=f"OCR paragraph {paragraph}", tokens="", char_count=15,
            )
            db.add(chunk)
            originals.append(chunk.id)
        simplified = DocumentChunk(
            id=new_id("chunk"), bank_id=scope.bank_id, document_id=scope.document_id,
            source_version="s1", has_original=False, has_simplified=True,
            original_source_version="v1", original_paragraph_start=1, original_paragraph_end=2,
            original_page_start=2, original_page_end=3, chunk_index=0,
            text="simplified evidence", tokens="", char_count=19,
        )
        db.add(simplified)
    return dict(scope=scope, owner=resources["owner"], identity=identity, path=path,
                originals=originals, simplified=simplified.id)


def read(evidence, reference=None, start_page=None, page_count=1, **kwargs):
    return pdf_pages.read_pdf_pages(
        evidence["scope"], reference or evidence["originals"][0], start_page, page_count,
        user_id=evidence["owner"], **kwargs,
    )


def change_chunk(chunk_id, **values):
    with SessionLocal.begin() as db:
        db.execute(update(DocumentChunk).where(DocumentChunk.id == chunk_id).values(**values))


def test_publication_is_immutable_atomic_and_does_not_expose_paths(storage, tmp_path):
    path, other = tmp_path / "one.pdf", tmp_path / "other.pdf"
    make_pdf(path)
    make_pdf(other, pages=1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        identities = list(pool.map(
            lambda _: pdf_pages.publish_pdf_identity("document", "v1", path), range(8),
        ))
    assert all(identity == identities[0] for identity in identities)
    manifest = pdf_pages._manifest_path("document", "v1")
    before = manifest.read_bytes()
    with pytest.raises(pdf_pages.PdfIdentityConflict, match="^pdf_identity_conflict$"):
        pdf_pages.publish_pdf_identity("document", "v1", other)
    assert manifest.read_bytes() == before
    content = json.loads(before)
    assert content["page_count"] == 5
    assert "path" not in str(content)
    assert not list(storage.rglob("*.tmp"))


@pytest.mark.parametrize("kind", ["missing", "non-pdf", "broken-pdf", "encrypted"])
def test_bad_pdf_never_publishes_identity(storage, tmp_path, kind):
    path = tmp_path / "invalid.pdf"
    if kind == "non-pdf":
        path.write_text("not a PDF", encoding="utf-8")
    elif kind == "broken-pdf":
        path.write_bytes(b"%PDF-1.7\ninvalid PDF structure")
    elif kind == "encrypted":
        with pymupdf.open() as pdf:
            pdf.new_page()
            pdf.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                     owner_pw="fake-owner", user_pw="fake-user")
    with pytest.raises(pdf_pages.PdfIdentityUnavailable):
        pdf_pages.publish_pdf_identity("document", "v1", path)
    assert not pdf_pages._manifest_path("document", "v1").exists()
    assert not list(storage.rglob("*.tmp"))


@pytest.mark.parametrize("document_id", ["../escape", "a/b", "a\\b", "C:drive", "."])
def test_document_id_cannot_escape_its_ocr_directory(storage, tmp_path, document_id):
    with pytest.raises(pdf_pages.PdfIdentityUnavailable, match="^invalid_document_id$"):
        pdf_pages.publish_pdf_identity(document_id, "v1", tmp_path / "unused.pdf")
    assert not storage.exists()


@pytest.mark.parametrize("removal", ["document", "bank"])
def test_existing_delete_cleans_all_pdf_versions_and_cache(
    evidence, storage, client, teacher, removal,
):
    assert read(evidence)["status"] == "ok"
    scope = evidence["scope"]
    root = pdf_pages._store_root(scope.document_id)
    assert root == storage / scope.document_id / "pdf_pages"
    assert {path.name for path in root.iterdir()} == {"identities", "pdf", "rendered"}
    # The same bytes in another document are kept in a separate privacy boundary.
    other = pdf_pages.publish_pdf_identity("doc_other", "v1", evidence["path"])
    assert pdf_pages._blob_path(other) != pdf_pages._blob_path(evidence["identity"])
    pdf_pages.publish_pdf_identity(scope.document_id, "v2", evidence["path"])
    with SessionLocal.begin() as db:
        db.get_one(Document, scope.document_id).storage_path = str(
            settings.upload_path() / scope.bank_id / f"{scope.document_id}.pdf",
        )
    suffix = f"/documents/{scope.document_id}" if removal == "document" else ""
    response = client.delete(f"/api/banks/{scope.bank_id}{suffix}", headers=teacher)
    assert response.status_code == 204, response.text
    assert not root.parent.exists()
    assert pdf_pages._blob_path(other).exists()
    with pytest.raises(AppError):
        read(evidence)


def test_original_and_simplified_use_server_page_mapping(evidence):
    result = read(evidence, evidence["originals"][2], 3, 2)
    assert result["status"] == "ok"
    assert result["document_id"] == evidence["scope"].document_id
    assert result["pdf_sha256"] == evidence["identity"].sha256
    assert result["start_page"] == 3 and result["page_count"] == 2
    assert result["original_text"] == "OCR paragraph 3"
    assert result["original_chunk_ids"] == [evidence["originals"][2]]
    image = Image.open(BytesIO(base64.b64decode(result["images"][0].split(",", 1)[1])))
    assert max(image.size) <= 2400
    simplified = read(evidence, evidence["simplified"], 2, 2)
    assert simplified["status"] == "ok"
    assert simplified["original_version"] == "v1"
    assert simplified["original_text"] == "OCR paragraph 1\n\nOCR paragraph 2"
    assert simplified["original_chunk_ids"] == evidence["originals"][:2]
    image = Image.open(BytesIO(base64.b64decode(simplified["images"][0].split(",", 1)[1])))
    assert image.size == (375, 500)  # 180 x 240 points at 150 DPI


def test_cache_reuse_still_checks_identity_and_database(evidence, monkeypatch):
    first = read(evidence)
    assert first["status"] == "ok"

    def unexpected(*args, **kwargs):
        pytest.fail("A cached page should not be rendered again")

    monkeypatch.setattr(pdf_pages, "_run_pdf_worker", unexpected)
    assert read(evidence) == first
    change_chunk(evidence["originals"][0], has_original=False)
    assert read(evidence)["status"] == "unavailable"


def test_old_snapshot_survives_source_overwrite_and_current_version_advance(evidence):
    evidence["path"].write_bytes(b"replacement upload is not the old PDF")
    with SessionLocal.begin() as db:
        db.get_one(Document, evidence["scope"].document_id).original_version = "v2"
    result = read(evidence)
    assert result["status"] == "ok" and result["original_version"] == "v1"
    assert result["original_text"] == "OCR paragraph 1"


@pytest.mark.parametrize("damage", ["image", "dimensions", "digest"])
def test_corrupt_render_cache_is_regenerated(evidence, monkeypatch, storage, damage):
    first = read(evidence)
    assert first["status"] == "ok"
    cache, = list((pdf_pages._store_root(evidence["scope"].document_id)
                   / "rendered").rglob("*.json"))
    content = json.loads(cache.read_bytes())
    if damage == "image":
        content["image"] = "data:image/png;base64,broken"
    elif damage == "dimensions":
        content["width"] += 1
    else:
        content["sha256"] = "0" * 64
    cache.write_text(json.dumps(content), encoding="utf-8")
    original = pdf_pages._run_pdf_worker
    rendered = []

    def render(*args, **kwargs):
        rendered.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(pdf_pages, "_run_pdf_worker", render)
    assert read(evidence) == first
    assert rendered == [True]


def test_open_cache_reader_does_not_discard_successfully_rendered_page(evidence, storage):
    first = read(evidence)
    assert first["status"] == "ok"
    cache, = list((pdf_pages._store_root(evidence["scope"].document_id)
                   / "rendered").rglob("*.json"))
    cache.write_text("broken cache", encoding="utf-8")
    # Another process may still hold an old read handle when this reader repairs
    # the cache. Windows forbids replacing its path until that handle closes.
    with cache.open("rb"):
        result = read(evidence)
    assert result["status"] == "ok", result
    assert result["images"] == first["images"]


def test_original_text_is_trusted_ocr_and_capped_at_12000(evidence):
    text = "可信扫描原文" * 3000
    change_chunk(evidence["originals"][0], text=text)
    assert read(evidence)["original_text"] == text[:12000]
    assert read(evidence, evidence["simplified"])["original_text"] == text[:12000]


@pytest.mark.parametrize("damage", ["manifest", "blob", "digest", "invalid-manifest"])
def test_missing_or_damaged_identity_never_falls_back_to_upload(evidence, damage):
    assert read(evidence)["status"] == "ok"  # Includes the cached-image path.
    if damage == "manifest":
        pdf_pages._manifest_path(evidence["scope"].document_id, "v1").unlink()
    elif damage == "invalid-manifest":
        pdf_pages._manifest_path(evidence["scope"].document_id, "v1").write_text(
            '{"sha256":"../../source.pdf"}', encoding="utf-8",
        )
    elif damage == "blob":
        pdf_pages._blob_path(evidence["identity"]).unlink()
    else:
        pdf_pages._blob_path(evidence["identity"]).write_bytes(b"tampered")
    result = read(evidence)
    assert result["status"] == "unavailable"
    assert set(result) == {"status", "reason"}
    assert str(evidence["path"].parent) not in result["reason"]


@pytest.mark.parametrize("start,count", [(0, 1), (4, 1), (2, 3), (True, 1), (2, True)])
def test_limit_and_trusted_neighbor_range(evidence, start, count):
    assert read(evidence, start_page=start, page_count=count) == {
        "status": "unavailable", "reason": "invalid_page_range",
    }


def test_neighboring_pages_and_single_page_legacy_mapping(evidence):
    combined = read(evidence, start_page=1, page_count=2)
    assert combined["original_text"] == "OCR paragraph 1"
    neighbor = read(evidence, start_page=3)
    assert neighbor["status"] == "ok" and neighbor["images"]
    assert neighbor["original_text"] == "" and neighbor["original_chunk_ids"] == []
    change_chunk(evidence["originals"][0], original_page_start=None, original_page_end=None)
    assert read(evidence)["status"] == "ok"


def test_page_receipt_only_includes_completely_viewed_originals(evidence):
    partial = read(evidence, evidence["originals"][2], 3)
    assert partial["images"] and not partial["original_text"] and not partial["original_chunk_ids"]
    summary = read(evidence, evidence["simplified"], 3)
    assert summary["original_text"] == "OCR paragraph 2"
    assert summary["original_chunk_ids"] == [evidence["originals"][1]]


@pytest.mark.parametrize("values", [
    {"original_source_version": "v2"},
    {"original_paragraph_start": None},
    {"original_paragraph_end": 99},
    {"original_page_end": 4},
    {"original_page_start": None},
])
def test_simplified_requires_complete_consistent_original_backlinks(evidence, values):
    change_chunk(evidence["simplified"], **values)
    assert read(evidence, evidence["simplified"])["status"] == "unavailable"


def test_missing_original_backlink_row_and_out_of_scope_chunk_are_rejected(evidence):
    change_chunk(evidence["originals"][1], has_original=False)
    assert read(evidence, evidence["simplified"])["status"] == "unavailable"
    change_chunk(evidence["originals"][0], bank_id="another-bank")
    assert read(evidence)["reason"] == "reference_unavailable"
    assert read(evidence, "../../arbitrary.pdf")["reason"] == "reference_unavailable"


def test_orphan_identity_and_version_mismatch_are_not_visible(evidence):
    scope = evidence["scope"]
    pdf_pages.publish_pdf_identity(scope.document_id, "unpublished", evidence["path"])
    evidence["scope"] = replace(scope, original_version="unpublished")
    assert read(evidence)["status"] == "unavailable"
    evidence["scope"] = replace(scope, simplified_version="other-simplified")
    assert read(evidence, evidence["simplified"])["status"] == "unavailable"


@pytest.mark.parametrize("revocation", ["member", "document", "user", "bank"])
def test_cached_evidence_revalidates_permissions(evidence, revocation):
    assert read(evidence)["status"] == "ok"
    scope = evidence["scope"]
    with SessionLocal.begin() as db:
        if revocation == "member":
            db.execute(update(BankMember).where(
                BankMember.bank_id == scope.bank_id, BankMember.user_id == evidence["owner"],
            ).values(status="quit"))
        elif revocation == "document":
            db.get_one(Document, scope.document_id).status = "deleting"
        elif revocation == "user":
            db.get_one(User, evidence["owner"]).status = "disabled"
        else:
            db.get_one(Bank, scope.bank_id).status = "deleted"
    with pytest.raises(AppError):
        read(evidence)


def test_revocation_during_render_is_checked_before_return(evidence, monkeypatch):
    render = pdf_pages._render_page

    def revoke(*args):
        result = render(*args)
        with SessionLocal.begin() as db:
            db.get_one(Document, evidence["scope"].document_id).status = "deleting"
        return result

    monkeypatch.setattr(pdf_pages, "_render_page", revoke)
    with pytest.raises(AppError):
        read(evidence)


def test_missing_optional_renderer_returns_safe_unavailable(evidence, monkeypatch):
    def unavailable(*args):
        raise pdf_pages.PdfIdentityUnavailable("renderer_unavailable")

    monkeypatch.setattr(pdf_pages, "_run_pdf_worker", unavailable)
    assert read(evidence) == {"status": "unavailable", "reason": "renderer_unavailable"}


def test_render_concurrency_never_exceeds_two(evidence, monkeypatch):
    two_entered, release = Event(), Event()
    mutex = Lock()
    active = maximum = 0
    errors = []
    child_pids = []
    render = pdf_pages._render_page
    worker = pdf_pages._run_pdf_worker

    def tracked_worker(*args):
        result = worker(*args)
        with mutex:
            child_pids.append(result.pid)
        return result

    def slow(*args):
        nonlocal active, maximum
        with mutex:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                two_entered.set()
        try:
            assert release.wait(5)
            return render(*args)
        except Exception as exc:
            with mutex:
                errors.append((type(exc).__name__, getattr(exc, "winerror", None), str(exc)))
            raise
        finally:
            with mutex:
                active -= 1

    monkeypatch.setattr(pdf_pages, "_render_page", slow)
    monkeypatch.setattr(pdf_pages, "_run_pdf_worker", tracked_worker)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(read, evidence) for _ in range(4)]
        try:
            assert two_entered.wait(5)
        finally:
            release.set()
        results = [future.result(timeout=5) for future in futures]
        summaries = [{key: result[key] for key in ("status", "reason") if key in result}
                     for result in results]
        assert all(result["status"] == "ok" for result in results), (summaries, errors)
    assert maximum == 2
    assert len(child_pids) == 1, child_pids  # All four callers reuse one rendering.
    assert child_pids[0] != os.getpid()


def test_different_pages_use_separate_native_processes(evidence, monkeypatch):
    worker = pdf_pages._run_pdf_worker
    child_pids = []

    def tracked_worker(*args):
        result = worker(*args)
        child_pids.append(result.pid)
        return result

    monkeypatch.setattr(pdf_pages, "_run_pdf_worker", tracked_worker)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(read, evidence, reference) for reference in evidence["originals"][:2]]
        results = [future.result(timeout=10) for future in futures]
    assert all(result["status"] == "ok" for result in results), [
        result.get("reason") for result in results
    ]
    assert len(set(child_pids)) == 2 and os.getpid() not in child_pids
    assert results[0]["images"] != results[1]["images"]


def test_timeout_terminates_native_child_and_releases_render_slot(evidence, monkeypatch):
    processes = []
    finished = Event()
    popen = pdf_pages.subprocess.Popen

    def tracked_popen(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(pdf_pages.subprocess, "Popen", tracked_popen)
    monkeypatch.setattr(pdf_pages, "_PDF_WORKER", "import time; time.sleep(10)")

    def operation(check):
        try:
            return read(evidence, cancel_check=check)
        finally:
            finished.set()

    with pytest.raises(TimeoutError):
        asyncio.run(material_retrieval.run_bounded(operation, timeout=0.2, cancel_check=None))
    assert finished.wait(5)
    assert len(processes) == 1 and processes[0].poll() is not None
    for _ in range(2):
        assert pdf_pages._render_slots.acquire(blocking=False)
    for _ in range(2):
        pdf_pages._render_slots.release()


@pytest.mark.parametrize("canceled", [False, True], ids=["timeout", "cancel"])
def test_bounded_wait_propagates_timeout_and_cancel_without_leaking_slots(evidence, canceled):
    entered = Event()
    for _ in range(2):
        assert pdf_pages._render_slots.acquire(blocking=False)

    def cancel():
        if canceled and entered.is_set():
            raise GenerationCanceled()

    def operation(check):
        entered.set()
        return read(evidence, cancel_check=check)

    try:
        with pytest.raises(GenerationCanceled if canceled else TimeoutError):
            asyncio.run(material_retrieval.run_bounded(
                operation, timeout=0.15, cancel_check=cancel,
            ))
    finally:
        for _ in range(2):
            pdf_pages._render_slots.release()
    assert read(evidence)["status"] == "ok"


def test_native_render_keeps_its_slot_after_caller_timeout(evidence, monkeypatch):
    entered, release, finished = Event(), Event(), Event()
    render = pdf_pages._render_page

    def blocked(*args):
        entered.set()
        try:
            assert release.wait(5)
            return render(*args)
        finally:
            finished.set()

    monkeypatch.setattr(pdf_pages, "_render_page", blocked)
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(material_retrieval.run_bounded(
                lambda check: read(evidence, cancel_check=check), timeout=0.2, cancel_check=None,
            ))
        assert entered.is_set()
        assert pdf_pages._render_slots.acquire(blocking=False)
        try:
            assert not pdf_pages._render_slots.acquire(blocking=False)
        finally:
            pdf_pages._render_slots.release()
    finally:
        release.set()
    assert finished.wait(5)
