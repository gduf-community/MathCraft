"""Chapter eligibility and publication pins apply before both recall limits."""

from dataclasses import replace

import chromadb
import pytest
from chromadb.config import Settings

from app.models import Bank, Document, DocumentChunk
from app.schemas.question import ChapterReference, GenerateParams
from app.services.generation_cancellation import GenerationCanceled
from app.services.question_turn import _ChapterEvidence
from app.services.rag import chapter_material
from app.services.rag import embeddings, fts, material_retrieval, rerank, retrieval, vectorstore
from app.services.rag_runtime import current_snapshot, use_snapshot
from conftest import create_bank


@pytest.fixture
def pinned_book(client, teacher, db, monkeypatch, tmp_path):
    bank = create_bank(client, teacher)["id"]
    doc = Document(
        id="book", bank_id=bank, name="book.md", format="MD", size_bytes=1,
        storage_path="unused", status="ready", original_version="new",
        uploader_id=db.get(Bank, bank).creator_id,
    )
    db.add(doc)
    db.flush()
    native = chromadb.PersistentClient(
        path=str(tmp_path / "vectors"), settings=Settings(anonymized_telemetry=False),
    )
    monkeypatch.setattr(vectorstore, "_client", native)
    monkeypatch.setattr(embeddings, "embed_one", lambda query: [1.0, 0.0])
    monkeypatch.setattr(retrieval.settings, "dense_top_k", 1)
    monkeypatch.setattr(retrieval.settings, "sparse_top_k", 1)

    for index, (cid, version, vector, tokens) in enumerate((
        ("outside", "old", [1.0, 0.0], "limit " * 12),
        ("dense", "old", [0.7, 0.7], "derivative"),
        ("sparse", "old", [0.0, 1.0], "limit " + "background " * 20),
        ("replacement", "new", [1.0, 0.0], "limit " * 12),
    )):
        db.add(DocumentChunk(
            id=cid, document_id=doc.id, bank_id=bank, source_version=version,
            has_original=True, chunk_index=index, text=cid, tokens=tokens, char_count=len(cid),
        ))
        fts.insert_rows(db, [
            {"chunk_id": cid, "bank_id": bank, "document_id": doc.id, "tokens": tokens},
        ])
        vectorstore.get_collection(bank).add(
            ids=[cid], embeddings=[vector], documents=[cid],
            metadatas=[{"chunk_id": cid, "doc_id": doc.id, "source_version": version}],
        )
    db.commit()
    return material_retrieval.MaterialScope(bank, doc.id, original_version="old")


def test_pinned_chapter_reranks_dense_and_sparse_candidates(pinned_book, monkeypatch) -> None:
    def sparse_first(query, texts, top_n):
        assert set(texts) == {"dense", "sparse"}
        return [{"index": texts.index("sparse"), "score": 1.0}]

    monkeypatch.setattr(rerank, "rerank", sparse_first)
    result = material_retrieval.search_pinned(
        pinned_book, "limit", source="original", cancel_check=lambda: None,
        allowed_chunk_ids={"dense", "sparse", "replacement"},
    )
    assert result.version == "old" and not result.incomplete
    assert [(hit["chunk_id"], hit["source_version"]) for hit in result.chunks] == [
        ("sparse", "old"),
    ]
    empty = material_retrieval.search_pinned(
        pinned_book, "limit", source="original", cancel_check=lambda: None, allowed_chunk_ids=(),
    )
    assert empty == material_retrieval.MaterialHits("old", [])


def test_turn_retries_degraded_chapter_search_and_rechecks_cached_access(
    pinned_book, monkeypatch, db,
) -> None:
    chapter = chapter_material.Chapter("ch1", "第一章", 0, True, False)
    scope = pinned_book
    material = chapter_material.ChapterMaterial(
        chapter, scope.document_id, scope.original_version, None, [
            {"chunk_id": "outside", "text": "本章裁剪片段", "chapter_indexable": False},
            {"chunk_id": "dense", "text": "dense", "chapter_indexable": True},
            {"chunk_id": "sparse", "text": "sparse", "chapter_indexable": True},
        ], [], (),
    )
    params = GenerateParams(
        kb_id=scope.bank_id, doc_id=scope.document_id, original_version=scope.original_version,
        target_chapter=ChapterReference(id=chapter.id, title=chapter.title), types=[],
    )
    evidence = _ChapterEvidence({chapter.id: material})
    embeds = []
    reranks = []

    def embed(query):
        embeds.append(query)
        if len(embeds) == 1:
            raise embeddings.EmbeddingError("synthetic failure")
        return [1.0, 0.0]

    def rank(query, texts, top_n):
        reranks.append(query)
        if len(reranks) == 2:
            raise rerank.RerankError("synthetic failure")
        return [{"index": texts.index("sparse") if "sparse" in texts else 0, "score": 1.0}]

    def cancel():
        raise GenerationCanceled()

    monkeypatch.setattr(embeddings, "embed_one", embed)
    monkeypatch.setattr(rerank, "rerank", rank)
    for _ in range(2):
        assert evidence.retrieve(params, "limit", lambda: None, set())
    hits = evidence.retrieve(params, "limit", lambda: None, set())
    assert [hit["text"] for hit in hits] == ["本章裁剪片段", "sparse", "dense"]
    hits[0]["text"] = "调用方修改"
    with pytest.raises(GenerationCanceled):
        evidence.retrieve(params, "limit", cancel, set())
    assert evidence.retrieve(params, "limit", lambda: None, set())[0]["text"] == "本章裁剪片段"
    assert embeds == reranks == ["limit"] * 3

    selected = evidence.retrieve(params, "limit", lambda: None, {"dense"})
    assert [hit["chunk_id"] for hit in selected] == ["dense"]
    _ChapterEvidence({chapter.id: material}).retrieve(params, "limit", lambda: None, set())
    assert embeds == reranks == ["limit"] * 5

    evidence.retrieve(params, "derivative", lambda: None, set())
    snapshot = current_snapshot()
    with use_snapshot(replace(snapshot, generation="other-index")):
        evidence.retrieve(params, "limit", lambda: None, set())
    assert embeds == reranks == ["limit"] * 5 + ["derivative", "limit"]

    document = db.get(Document, scope.document_id)
    document.status = "deleting"
    db.commit()
    assert evidence.retrieve(params, "limit", lambda: None, set()) == []
    assert embeds == reranks == ["limit"] * 5 + ["derivative", "limit"]
