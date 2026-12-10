"""Chapter eligibility and publication pins apply before both recall limits."""

import chromadb
from chromadb.config import Settings

from app.models import Bank, Document, DocumentChunk
from app.services.rag import embeddings, fts, material_retrieval, rerank, retrieval, vectorstore
from conftest import create_bank


def test_pinned_chapter_reranks_dense_and_sparse_candidates(
    client, teacher, db, monkeypatch, tmp_path,
) -> None:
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

    def sparse_first(query, texts, top_n):
        assert set(texts) == {"dense", "sparse"}
        return [{"index": texts.index("sparse"), "score": 1.0}]

    monkeypatch.setattr(rerank, "rerank", sparse_first)
    scope = material_retrieval.MaterialScope(bank, doc.id, original_version="old")
    result = material_retrieval.search_pinned(
        scope, "limit", source="original", cancel_check=lambda: None,
        allowed_chunk_ids={"dense", "sparse", "replacement"},
    )
    assert result.version == "old" and not result.incomplete
    assert [(hit["chunk_id"], hit["source_version"]) for hit in result.chunks] == [
        ("sparse", "old"),
    ]
    empty = material_retrieval.search_pinned(
        scope, "limit", source="original", cancel_check=lambda: None, allowed_chunk_ids=(),
    )
    assert empty == material_retrieval.MaterialHits("old", [])
