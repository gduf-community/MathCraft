"""PDF page evidence survives splitting, OCR alignment and simplification without guessing."""

import hashlib
import json
import sqlite3
import tracemalloc
from contextlib import closing
from pathlib import Path

import pymupdf as fitz
import pytest

from app.services import documents, knowledge_simplify, mineru, ocr_structure
from app.services.parsing.base import ParsedBlock
from app.services.rag import chunking


def test_native_pdf_retains_repeated_pages_and_empty_page_numbers(tmp_path: Path) -> None:
    """Identical text on pages 1 and 3 is traced from extraction, not searched by text."""
    source = tmp_path / "native.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Repeated mathematical definition. " * 3)
        pdf.new_page()
        pdf.new_page().insert_text((72, 72), "Repeated mathematical definition. " * 3)
        pdf.save(source)

    chunks, _ = documents._native_chunks(source)

    assert len(chunks) == 1
    assert "[第1页]" in chunks[0].text and "[第3页]" in chunks[0].text
    assert chunking.source_page_range(chunks[0].meta) == (1, 3)
    assert chunks[0].meta.get("page") is None


@pytest.mark.parametrize("mode", ["exam", "headings", "generic"])
def test_native_chunk_modes_preserve_cross_page_sources(mode: str, monkeypatch) -> None:
    """Question, heading and generic aggregation retain every contributing page."""
    monkeypatch.setattr(chunking.settings, "chunk_size", 2000)
    if mode == "exam":
        first = "1. Prove this mathematical statement with full conditions."
        following = "\n".join(f"{i}. Compute a different expression." for i in range(2, 7))
    elif mode == "headings":
        first = "## First section\nA mathematical definition."
        following = "### Next section\nA separate mathematical definition."
    else:
        first, following = "A mathematical definition.", "A separate mathematical definition."
    chunks = chunking.chunk_blocks([
        ParsedBlock(first, {"page": 2}),
        ParsedBlock("Continuation on the next physical page.\n" + following, {"page": 3}),
    ])

    assert "Continuation on the next physical page." in chunks[0].text
    assert chunking.source_page_range(chunks[0].meta) == (2, 3)
    assert chunks[0].meta.get("page") is None
    if mode != "generic":
        assert chunking.source_page_range(chunks[-1].meta) == (3, 3)
        assert chunks[-1].meta["page"] == 3


def test_native_overlapping_windows_only_keep_intersecting_page_sources(monkeypatch) -> None:
    """Windows confined to a single page do not inherit the whole section's page range."""
    monkeypatch.setattr(chunking.settings, "chunk_size", 60)
    monkeypatch.setattr(chunking.settings, "chunk_overlap", 20)
    chunks = chunking.chunk_blocks([
        ParsedBlock("## Chapter\n### Section\n" + "A" * 100, {"page": 1}),
        ParsedBlock("B" * 120, {"page": 2}),
    ])

    assert chunking.source_page_range(chunks[0].meta) == (1, 1)
    assert any(chunking.source_page_range(chunk.meta) == (1, 2) for chunk in chunks)
    assert chunking.source_page_range(chunks[-1].meta) == (2, 2)
    assert all(chunk.meta.get("page") is None for chunk in chunks
               if "A" in chunk.text and "B" in chunk.text)


def test_native_generic_overlap_keeps_previous_page_and_unknown_sources(monkeypatch) -> None:
    """An overlap carries its page; adding unlocated text must remove a complete range."""
    monkeypatch.setattr(chunking.settings, "chunk_size", 50)
    monkeypatch.setattr(chunking.settings, "chunk_overlap", 10)
    chunks = chunking.chunk_blocks([
        ParsedBlock("A" * 40, {"page": 4}),
        ParsedBlock("B" * 40, {"page": 5}),
        ParsedBlock("Unlocated mathematical continuation.", {}),
    ])

    assert chunking.source_page_range(chunks[0].meta) == (4, 4)
    assert chunking.source_page_range(chunks[1].meta) == (4, 5)
    assert chunks[1].text.startswith("A" * 10)
    assert chunking.source_page_range(chunks[-1].meta) is None


@pytest.mark.parametrize("paragraphs,blocks,expected", [
    (["same", "same"], [("same", 1), ("same", 2)], {1: (1, 1), 2: (2, 2)}),
    (["same", "same"], [("same", 0), ("same", 2)], {2: (2, 2)}),
    (["same"], [("same", 0), ("same", 2)], {}),
    (["start unknown end"], [("start", 1), ("unknown", 0), ("end", 2)], {}),
    (["same"], [("same", 1), ("same", 2)], {}),
    (["left", "a b", "right"],
     [("a b", 1), ("left", 2), ("a", 2), ("b", 3), ("right", 3), ("a b", 4)],
     {1: (2, 2), 2: (2, 3), 3: (3, 3)}),
    (["before", "same", "after"],
     [("before", 1), ("same", 1), ("after", 2), ("same", 3)],
     {1: (1, 1), 2: (1, 1), 3: (2, 2)}),
    (["same", "same"], [("same", 1)], {}),
    (["before", "same", "same", "after"],
     [("before", 1), ("same", 2), ("after", 3)], {1: (1, 1), 4: (3, 3)}),
    (["start end", "unknown", "last"],
     [("start", 2), ("end", 3), ("last", 4)], {1: (2, 3), 3: (4, 4)}),
    (["first", "last"], [("first", 3), ("last", 2)], {}),
])
def test_ocr_page_mapping_requires_unambiguous_ordered_evidence(paragraphs, blocks, expected):
    """Repeated, missing, reordered and cross-page material is resolved without nearest matches."""
    structured = [ocr_structure.OcrContentBlock("text", text, page) for text, page in blocks]
    assert ocr_structure.locate_paragraph_pages(paragraphs, structured) == expected


def test_ocr_ten_thousand_repeated_paragraphs_share_candidate_storage() -> None:
    """A complete repeated sequence has one alignment and must fit a modest memory budget."""
    count = 10_000
    paragraphs = ["重复段落"] * count
    blocks = [
        ocr_structure.OcrContentBlock("text", text, page)
        for page, text in enumerate(paragraphs, 1)
    ]
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        _, previous_peak = tracemalloc.get_traced_memory()
        located = ocr_structure.locate_paragraph_pages(paragraphs, blocks)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not tracing:
            tracemalloc.stop()

    assert peak - previous_peak < 64 * 1024**2
    assert located == {page: (page, page) for page in range(1, count + 1)}


def _publish_part(path: Path, markdown: str, identity: dict, blocks: list[dict]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    content = json.dumps(blocks, ensure_ascii=False).encode("utf-8")
    (path / "content.json").write_bytes(content)
    mineru._publish_markdown(path, markdown, identity, structured_content={
        "path": "content.json", "sha256": hashlib.sha256(content).hexdigest(),
    })


@pytest.mark.parametrize("damage", [None, "sidecar", "source", "page_idx"])
def test_ocr_cached_parts_keep_original_paragraph_numbers_and_checked_page_ranges(
    tmp_path: Path, monkeypatch, damage: str | None,
) -> None:
    """Verified part offsets survive omitted images, repeated text and cross-page paragraphs."""
    source = tmp_path / "source.pdf"
    with fitz.open() as pdf:
        for _ in range(4):
            pdf.new_page()
        pdf.save(source)
    monkeypatch.setattr(mineru, "_plan_parts", lambda _: [(0, 2), (2, 4)])
    identity = mineru._cache_identity(source, 4)
    root = tmp_path / "ocr"
    texts = ["same\n\n![](image.png)\n\nsame", "same\n\nstart end\n\n$$ x=1 $$"]
    blocks = [
        [{"type": "text", "text": "same", "page_idx": page} for page in (0, 1)],
        [{"type": "text", "text": "same", "page_idx": 0},
         {"type": "text", "text": "start", "page_idx": 0},
         {"type": "text", "text": "end", "page_idx": 1},
         {"type": "equation", "text": "$$ x=1 $$", "page_idx": 1}],
    ]
    for index in range(2):
        _publish_part(root / f"part_{index:02d}", texts[index],
                      identity | {"page_start": index * 2, "page_end": index * 2 + 2,
                                  "part_index": index}, blocks[index])
    full = "\n\n".join(texts)
    mineru._publish_markdown(root, full, identity)
    if damage == "sidecar":
        (root / "part_00/content.json").write_text("[]", encoding="utf-8")
    elif damage == "page_idx":
        blocks[0][0]["page_idx"] = 99
        _publish_part(root / "part_00", texts[0],
                      identity | {"page_start": 0, "page_end": 2, "part_index": 0}, blocks[0])
    elif damage == "source":
        source.write_bytes(source.read_bytes() + b"\nchanged source identity")
    ranges: dict[int, tuple[int, int]] = {}
    mineru.markdown_page_lookup(source, root, 4, paragraph_pages=ranges)
    expected = {4: (3, 3), 5: (3, 4), 6: (4, 4)}
    if damage is None:
        expected |= {1: (1, 1), 3: (2, 2)}
    elif damage == "page_idx":
        expected[3] = (2, 2)
    elif damage == "source":
        expected = {}
    assert ranges == expected
    chunks = documents._ordered_markdown_chunks(
        full, {"same": 99}, ocr=True, paragraph_pages=ranges,
    )
    assert [chunk.text for chunk in chunks] == knowledge_simplify.markdown_paragraphs(full)
    assert [chunk.meta["paragraph"] for chunk in chunks] == list(range(1, 7))
    assert chunks[1].meta["page"] is None
    assert chunks[4].meta["page"] is None
    assert chunking.source_page_range(chunks[4].meta) == expected.get(5)
    assert all(chunk.meta["page"] != 99 for chunk in chunks)


@pytest.mark.parametrize("missing", [False, True])
def test_summary_page_range_requires_complete_source_paragraph_ranges(missing: bool) -> None:
    """A single cross-page source paragraph contributes its full range; unknowns stay unknown."""
    original = [
        chunking.Chunk("First mathematical source paragraph.", {
            "paragraph": 1, "original_page_start": 4, "original_page_end": 5,
        }),
        chunking.Chunk("Second mathematical source paragraph.", {
            "paragraph": 2, "page": None if missing else 6,
        }),
    ]
    chunks = documents._simplified_chunks(
        "# Summary\n\n---\n\nSummarized mathematical definition.", {3: (1, 2)},
        original, "original-version", 2,
    )
    assert len(chunks) == 1
    assert chunking.source_page_range(chunks[0].meta) == (None if missing else (4, 6))
    assert chunks[0].meta["original_paragraph_start"] == 1
    assert chunks[0].meta["original_paragraph_end"] == 2
    assert chunks[0].meta["original_source_version"] == "original-version"


@pytest.mark.parametrize("reject_identity", [None, "unavailable", "digest", "page_count"])
def test_original_publication_binds_the_actual_upload_pdf(
    client, teacher, monkeypatch, db, reject_identity: str | None,
) -> None:
    """The new source version is bound to the PDF bytes that produced the published chunks."""
    from app.models import DocumentChunk
    from app.services.rag import pdf_pages, retrieval
    from conftest import create_bank

    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "A precise mathematical definition. " * 6)
        content = pdf.tobytes()
    calls = []

    def publish(document_id, original_version, pdf_path):
        assert pdf_path.suffix == ".pdf"
        assert pdf_path.read_bytes() == content
        if reject_identity is None:
            database = db.get_bind().url.database
            assert database and database != ":memory:"
            with closing(sqlite3.connect(database, timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.rollback()
        calls.append((document_id, original_version))
        if reject_identity == "unavailable":
            raise pdf_pages.PdfIdentityUnavailable("test identity failure")
        return pdf_pages.PdfIdentity(
            document_id, original_version,
            "0" * 64 if reject_identity == "digest" else hashlib.sha256(content).hexdigest(),
            2 if reject_identity == "page_count" else 1,
        )

    monkeypatch.setattr(pdf_pages, "publish_pdf_identity", publish)
    bank = create_bank(client, teacher)
    response = client.post(
        f"/api/banks/{bank['id']}/documents", headers=teacher,
        files={"file": ("native.pdf", content, "application/pdf")},
    )
    assert response.status_code == 202
    document_id = response.json()["document_id"]
    status = client.get(
        f"/api/banks/{bank['id']}/documents/{document_id}", headers=teacher,
    ).json()
    if reject_identity:
        assert status["status"] == "failed"
        assert status["original_version"] is None
        assert status["simplified_version"] is None
        assert len(calls) == 1
        assert db.query(DocumentChunk).filter_by(document_id=document_id).count() == 0
        return
    assert status["status"] == "ready"
    assert calls == [(document_id, status["original_version"])]
    hits = retrieval.ordered_blocks(
        bank["id"], document_id, source="original", version=status["original_version"],
    )
    assert hits
    assert all(hit["page"] == hit["original_page_start"] == hit["original_page_end"] == 1
               for hit in hits)


@pytest.mark.parametrize("replace_source", [False, True])
def test_legacy_pdf_captures_digest_before_parsing(
    client, teacher, monkeypatch, db, replace_source: bool,
) -> None:
    """A legacy upload is accepted only if its PDF still matches the pre-parse bytes."""
    from app.models import Document, DocumentChunk
    from conftest import create_bank

    ingest_original = documents._ingest_original
    native_chunks = documents._native_chunks

    def ingest(db, doc, *args, **kwargs):
        doc.original_sha256 = None
        return ingest_original(db, doc, *args, **kwargs)

    def parse(path):
        chunks = native_chunks(path)
        if replace_source:
            with fitz.open() as pdf:
                pdf.new_page().insert_text((72, 72), "An entirely different source. " * 6)
                path.write_bytes(pdf.tobytes())
        return chunks

    monkeypatch.setattr(documents, "_ingest_original", ingest)
    monkeypatch.setattr(documents, "_native_chunks", parse)
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "The original mathematical definition. " * 6)
        content = pdf.tobytes()
    digest = hashlib.sha256(content).hexdigest()
    bank = create_bank(client, teacher)
    response = client.post(
        f"/api/banks/{bank['id']}/documents", headers=teacher,
        files={"file": ("legacy.pdf", content, "application/pdf")},
    )
    assert response.status_code == 202
    document_id = response.json()["document_id"]
    doc = db.get(Document, document_id)
    assert doc is not None and doc.original_sha256 == digest
    assert doc.status == ("failed" if replace_source else "ready")
    if replace_source:
        assert doc.original_version is None and doc.simplified_version is None
        assert db.query(DocumentChunk).filter_by(document_id=document_id).count() == 0
    else:
        assert doc.original_version and doc.simplified_version


def test_ocr_publication_and_summary_retry_preserve_cross_page_backlinks(
    client, teacher, monkeypatch,
) -> None:
    """Published OCR ranges survive a cache-only summary retry after removal of the upload."""
    from app.services.rag import retrieval
    from conftest import create_bank

    repeated = "Repeated mathematical paragraph."
    source_text = f"{repeated}\n\nStart of theorem. End of theorem.\n\n{repeated}"
    structured = [
        {"type": "text", "text": repeated, "page_idx": 0},
        {"type": "text", "text": "Start of theorem.", "page_idx": 0},
        {"type": "text", "text": "End of theorem.", "page_idx": 1},
        {"type": "text", "text": repeated, "page_idx": 1},
    ]

    def extract(token, file_path, result_dir, on_progress=None, *, cancel_check=None):
        _publish_part(result_dir, source_text, mineru._cache_identity(file_path, 2), structured)
        return source_text, result_dir

    def simplify(markdown, *args, source_ranges, **kwargs):
        assert markdown == source_text
        source_ranges[5] = (1, 3)
        return "# Summary\n\n---\n\n## Chapter\n\n### Section\n\nA mathematical theorem.", {}

    monkeypatch.setattr(mineru, "extract_pdf", extract)
    monkeypatch.setattr(knowledge_simplify, "build_simplified_markdown", simplify)
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.new_page()
        content = pdf.tobytes()
    bank = create_bank(client, teacher)
    response = client.post(
        f"/api/banks/{bank['id']}/documents", headers=teacher,
        files={"file": ("scan.pdf", content, "application/pdf")},
    )
    assert response.status_code == 202
    document_id = response.json()["document_id"]
    url = f"/api/banks/{bank['id']}/documents/{document_id}"
    status = client.get(url, headers=teacher).json()
    assert status["status"] == "ready"
    original = retrieval.ordered_blocks(
        bank["id"], document_id, source="original", version=status["original_version"],
    )
    assert [hit["paragraph"] for hit in original] == [1, 2, 3]
    assert [hit["text"] for hit in original] == knowledge_simplify.markdown_paragraphs(source_text)
    assert [(hit["original_page_start"], hit["original_page_end"]) for hit in original] == [
        (1, 1), (1, 2), (2, 2),
    ]
    assert [hit["page"] for hit in original] == [1, None, 2]
    (documents.settings.upload_path() / bank["id"] / f"{document_id}.pdf").unlink()
    assert client.post(url + "/reprocess", headers=teacher,
                       json={"source": "simplified"}).status_code == 202
    updated = client.get(url, headers=teacher).json()
    assert updated["original_version"] == status["original_version"]
    assert updated["simplified_version"] != status["simplified_version"]
    summary = retrieval.ordered_blocks(
        bank["id"], document_id, source="simplified", version=updated["simplified_version"],
    )
    assert len(summary) == 1
    assert summary[0]["original_source_version"] == status["original_version"]
    assert (summary[0]["original_page_start"], summary[0]["original_page_end"]) == (1, 2)
