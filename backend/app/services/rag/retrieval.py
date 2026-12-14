"""混合检索：稠密（bge-m3，可用 HyDE 文本）+ 稀疏（FTS5 BM25，原始查询）→ RRF 融合 → 重排。

流程与默认参数见 v2 文档 6.5：
  dense_top_k=20, sparse_top_k=20, fused_top_k=12, rerank_top_k=6, rrf_k=60
重排失败降级为融合顺序；稀疏为空只走向量；稠密为空只走稀疏；双空返回空。
"""
import json
import re
from collections.abc import Callable, Collection
from typing import TypedDict

from sqlalchemy import bindparam, text as sql_text
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.evaluation.capture import capture_enabled, record
from app.evaluation.question_trace import trace_stage
from app.evaluation.schema import RerankOutcome, Retrieval
from app.models.bank import LEGACY_SOURCE_VERSION, RetrievalSource
from app.services.generation_cancellation import (
    GenerationCanceled,
    cancellation_kwargs,
    check_cancellation,
)
from app.services.rag import embeddings, fts, rerank, vectorstore
from app.services.rag.chunking import ANSWER_START, SECTION_NO, SOURCE_QUESTION_NO
from app.services.rag_runtime import with_snapshot
from app.services.run_events import question_stage

_CHUNK_LOOKUP_BATCH_SIZE = 500
_MARKDOWN_HEADING = re.compile(r"^#{1,6}[ \t]+\S")


class _CandidateScope(TypedDict, total=False):
    chunk_ids: Collection[str]


class _VectorFilters(_CandidateScope, total=False):
    source_version: str


def _rrf_fuse(dense_hits: list[dict], sparse_hits: list[tuple[str, float]]) -> list[dict]:
    """RRF：score = Σ 1/(k + rank)，按 chunk_id 去重累加。"""
    k = settings.rrf_k
    scores: dict[str, float] = {}
    for rank, hit in enumerate(dense_hits, 1):
        cid = hit["chunk_id"]
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    for rank, (cid, _bm25) in enumerate(sparse_hits, 1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    return [
        {"chunk_id": cid, "rrf": s}
        for cid, s in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    ][: settings.fused_top_k]


_CHUNK_SELECT = (
    "SELECT c.id AS chunk_id, c.text, COALESCE(c.chunk_type, 'general') AS chunk_type, "
    "COALESCE(c.section, '') AS section, c.document_id, "
    "CASE WHEN :source = 'original' THEN COALESCE(d.original_name, d.name) "
    "ELSE d.name END AS doc_name, "
    "c.chunk_index, c.source_version, c.page, "
    "CASE WHEN c.paragraph IS NULL AND c.page > 0 AND d.format = 'PDF' "
    "AND c.has_original = 1 AND c.has_simplified = 1 AND d.is_scanned = 0 "
    "AND COALESCE(d.text_source, 'native') = 'native' THEN c.chunk_index + 1 "
    "ELSE c.paragraph END AS paragraph, :source AS source, "
    "c.original_source_version, c.original_paragraph_start, c.original_paragraph_end, "
    "c.original_page_start, c.original_page_end "
    "FROM document_chunks c JOIN documents d ON d.id = c.document_id "
    "AND d.bank_id = c.bank_id WHERE c.bank_id = :bank_id AND "
)


def get_published_source_version(
    db: Session, bank_id: str, document_id: str, *, source: RetrievalSource,
) -> str | None:
    """返回同库资料当前可读版本，适用于受理时固定出题来源。"""
    query = (
        "SELECT c.source_version FROM document_chunks c JOIN documents d ON d.id = c.document_id"
        " AND d.bank_id = c.bank_id WHERE c.bank_id = :bank_id AND c.document_id = :document_id"
        " AND " + fts.source_visibility(source, None) + " LIMIT 1"
    )
    return db.execute(sql_text(query), {
        "bank_id": bank_id, "document_id": document_id,
    }).scalar_one_or_none()


def _fetch_chunks(
    chunk_ids: list[str], bank_id: str, document_id: str | None = None, *,
    source: RetrievalSource = "simplified", version: str | None = None,
) -> dict[str, dict]:
    """读取当前来源切片或已发布的固定版本，保留检索排序所需的切片 ID。"""
    unique_ids = list(dict.fromkeys(chunk_ids))
    if not unique_ids:
        return {}
    query = _CHUNK_SELECT + fts.source_visibility(source, version) + " AND c.id IN :chunk_ids"
    if document_id is not None:
        query += " AND c.document_id = :document_id"
    statement = sql_text(query).bindparams(bindparam("chunk_ids", expanding=True))
    params = dict(bank_id=bank_id, source=source, version=version, document_id=document_id)
    chunks: dict[str, dict] = {}
    with SessionLocal() as db:
        for start in range(0, len(unique_ids), _CHUNK_LOOKUP_BATCH_SIZE):
            batch = unique_ids[start:start + _CHUNK_LOOKUP_BATCH_SIZE]
            rows = db.execute(statement, {**params, "chunk_ids": batch}).mappings()
            chunks.update((row["chunk_id"], dict(row)) for row in rows)
    return chunks


def visible_chunk_ids(
    bank_id: str, document_id: str, chunk_ids: Collection[str], *,
    source: RetrievalSource, version: str | None,
) -> set[str]:
    """按当前 SQL 可见性复核快照中的切片，包括章界上已裁剪的切片。"""
    if not chunk_ids:
        return set()
    query = (
        "SELECT c.id FROM document_chunks c JOIN documents d ON d.id = c.document_id "
        "AND d.bank_id = c.bank_id WHERE c.bank_id = :bank_id AND d.id = :document_id "
        "AND c.id IN (SELECT value FROM json_each(:chunk_ids)) AND "
        + fts.source_visibility(source, version)
    )
    with SessionLocal() as db:
        return set(db.execute(sql_text(query), {
            "bank_id": bank_id, "document_id": document_id, "version": version,
            "chunk_ids": json.dumps(list(chunk_ids)),
        }).scalars())


def ordered_blocks(
    bank_id: str, document_id: str, *, source: RetrievalSource, version: str | None = None,
    source_version: str | None = None,
) -> list[dict]:
    """按文档顺序返回来源切片，供组装相邻段落或固定版本阅读。"""
    version = source_version if source_version is not None else version
    query = _CHUNK_SELECT + fts.source_visibility(source, version)
    query += " AND c.document_id = :document_id ORDER BY c.chunk_index"
    with SessionLocal() as db:
        rows = db.execute(sql_text(query), {
            "bank_id": bank_id, "document_id": document_id, "source": source, "version": version,
        }).mappings()
        return [dict(row) for row in rows]


def _has_source_overlap(current_text: str, next_text: str) -> bool:
    """检查切片时保留的重叠文本，兼容历史切片长度和边缘空白差异。"""
    tail = " ".join(current_text.split())
    head = " ".join(next_text.split())
    prefix = head[:2]
    if len(prefix) < 2:
        return False
    start = tail.rfind(prefix)
    while start != -1:
        if head.startswith(tail[start:]):
            return True
        start = tail.rfind(prefix, 0, start + 1)
    return False


def annotate_source_boundaries(
    hits: list[dict], bank_id: str, *, source_version: str | None = None,
) -> list[dict]:
    """按已发布的同库切片顺序，为每条召回结果标注末题边界。"""
    annotated = [dict(hit, source_boundary=False) for hit in hits]
    chunk_ids = list(dict.fromkeys(
        chunk_id for hit in hits if isinstance(chunk_id := hit.get("chunk_id"), str)
    ))
    if not chunk_ids:
        return annotated

    simplified = fts.source_visibility("simplified", source_version)
    original = fts.source_visibility("original", source_version)
    query = sql_text(
        "SELECT c.id, c.document_id, c.text, c.chunk_type, n.chunk_index AS next_index, "
        "CASE WHEN n.bank_id = c.bank_id THEN n.text END AS next_text "
        "FROM document_chunks c JOIN documents d ON d.id = c.document_id "
        "AND d.bank_id = c.bank_id "
        "LEFT JOIN document_chunks n ON n.document_id = c.document_id "
        "AND n.source_version = c.source_version "
        "AND n.chunk_index = ("
        "    SELECT MIN(s.chunk_index) FROM document_chunks s "
        "    WHERE s.document_id = c.document_id AND s.source_version = c.source_version "
        "    AND s.chunk_index > c.chunk_index"
        ") "
        f"WHERE c.id IN :chunk_ids AND c.bank_id = :bank_id AND ({simplified} OR {original})"
    ).bindparams(bindparam("chunk_ids", expanding=True))

    boundaries: dict[str, tuple[str, str]] = {}
    with SessionLocal() as db:
        for start in range(0, len(chunk_ids), _CHUNK_LOOKUP_BATCH_SIZE):
            batch = chunk_ids[start:start + _CHUNK_LOOKUP_BATCH_SIZE]
            rows = db.execute(query, {
                "chunk_ids": batch, "bank_id": bank_id, "version": source_version,
            })
            for chunk_id, document_id, text, chunk_type, next_index, next_text in rows:
                if next_index is None:
                    boundaries[chunk_id] = (document_id, text)
                elif next_text and next_text.strip():
                    head = next_text.lstrip().splitlines()[0]
                    section_start = (
                        SECTION_NO.match(head) or ANSWER_START.match(head)
                        or _MARKDOWN_HEADING.match(head)
                    )
                    question_start = chunk_type == "question" and SOURCE_QUESTION_NO.match(head)
                    if (section_start or question_start) and not _has_source_overlap(
                        text, next_text,
                    ):
                        boundaries[chunk_id] = (document_id, text)

    for hit in annotated:
        chunk_id = hit.get("chunk_id")
        if isinstance(chunk_id, str) and chunk_id in boundaries:
            document_id, text = boundaries[chunk_id]
            hit["source_boundary"] = (
                hit.get("document_id", document_id) == document_id
                and hit.get("text", text) == text
            )
    return annotated


def dense_search(
    bank_id: str,
    query_embedding: list[float],
    top_k: int,
    document_id: str | None = None,
    *,
    source: RetrievalSource = "simplified",
    version: str | None = None,
    source_version: str | None = None,
    chunk_ids: Collection[str] | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> list[dict]:
    """校验 SQL 发布状态并补召回，避免未发布或孤立向量占用 top_k。"""
    version = source_version if source_version is not None else version
    if top_k <= 0 or chunk_ids is not None and not chunk_ids:
        return []
    vector_filter: _VectorFilters = {}
    if version not in (None, LEGACY_SOURCE_VERSION):
        vector_filter["source_version"] = version
    scope = set(chunk_ids) if chunk_ids is not None else None
    if scope is not None:
        vector_filter["chunk_ids"] = scope
    candidate_k = top_k
    while True:
        check_cancellation(cancel_check)
        candidates = vectorstore.search(
            bank_id, query_embedding, top_k=candidate_k, doc_id=document_id,
            **vector_filter,
        )
        check_cancellation(cancel_check)
        candidate_ids = [
            hit["chunk_id"] for hit in candidates if scope is None or hit["chunk_id"] in scope
        ]
        visible = _fetch_chunks(
            candidate_ids, bank_id, document_id,
            source=source, version=version,
        )
        hits = [
            {**hit, **visible[hit["chunk_id"]]} for hit in candidates if hit["chunk_id"] in visible
        ]
        if len(hits) >= top_k or len(candidates) < candidate_k:
            return hits[:top_k]
        candidate_k *= 2


@with_snapshot
def hybrid_retrieve(
    bank_id: str,
    query: str,
    document_id: str | None = None,
    hyde_text: str | None = None,
    dense_top_k: int | None = None,
    sparse_top_k: int | None = None,
    fused_top_k: int | None = None,
    rerank_top_k: int | None = None,
    *,
    skip_rerank: bool = False,
    source: RetrievalSource = "simplified",
    version: str | None = None,
    source_version: str | None = None,
    chunk_ids: Collection[str] | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> dict:
    """仅召回指定来源的已发布切片；默认执行重排，skip_rerank 显式跳过重排服务调用。"""
    version = source_version if source_version is not None else version
    dense_k = dense_top_k or settings.dense_top_k
    sparse_k = sparse_top_k or settings.sparse_top_k
    fused_k = fused_top_k or settings.fused_top_k
    rerank_k = rerank_top_k or settings.rerank_top_k

    eligible_ids = frozenset(chunk_ids) if chunk_ids is not None else None
    scope_kwargs: _CandidateScope = {"chunk_ids": eligible_ids} if eligible_ids is not None else {}
    with question_stage("retrieval") as observation, trace_stage("retrieval.hybrid") as details:
        check_cancellation(cancel_check)
        # 稠密：HyDE 假设段落优先（v2 6.4），无 HyDE 用原始查询
        dense_query = hyde_text or query
        dense_hits: list[dict] = []
        dense_failed = False
        try:
            if eligible_ids is None or eligible_ids:
                vec = embeddings.embed_one(dense_query)
                check_cancellation(cancel_check)
                dense_hits = dense_search(
                    bank_id, vec, top_k=dense_k, document_id=document_id,
                    source=source, version=version, **scope_kwargs,
                    **cancellation_kwargs(cancel_check),
                )
        except embeddings.EmbeddingError:
            dense_failed = True

        check_cancellation(cancel_check)
        # 稀疏：BM25，始终用原始查询
        sparse_hits: list[tuple[str, float]] = []
        sparse_failed = False
        try:
            sparse_hits = fts.search(
                bank_id, query, top_k=sparse_k, document_id=document_id,
                source=source, version=version, **scope_kwargs,
            )
        except GenerationCanceled:
            raise
        except Exception:
            sparse_failed = True

        check_cancellation(cancel_check)
        # 融合前再次核对全部候选，四段响应都不得保留已失效的 hit。
        chunk_map = _fetch_chunks(
            [hit["chunk_id"] for hit in dense_hits] + [cid for cid, _ in sparse_hits],
            bank_id, document_id, source=source, version=version,
        )
        dense_hits = [hit for hit in dense_hits if hit["chunk_id"] in chunk_map]
        sparse_hits = [(cid, score) for cid, score in sparse_hits if cid in chunk_map]
        fused = _rrf_fuse(dense_hits, sparse_hits)[:fused_k]

        check_cancellation(cancel_check)
        reranked: list[dict] = []
        rerank_state: RerankOutcome = "skipped" if skip_rerank else "empty"
        if fused and not skip_rerank:
            rerank_state = "applied"
            ordered = [chunk_map.get(f["chunk_id"]) for f in fused]
            ordered = [c for c in ordered if c]
            try:
                rr = rerank.rerank(query, [c["text"] for c in ordered], top_n=rerank_k)
                for item in rr:
                    c = dict(ordered[item["index"]])
                    c["score"] = item["score"]
                    reranked.append(c)
            except rerank.RerankError:
                rerank_state = "fallback"
                reranked = [dict(c) for c in ordered[:rerank_k]]

        check_cancellation(cancel_check)
        observation.retrieval_counts(
            dense=len(dense_hits), sparse=len(sparse_hits), fused=len(fused), reranked=len(reranked),
        )
        if not fused:
            observation.decision("skipped", "no_candidates")
        elif rerank_state == "fallback":
            observation.decision("passed", "rerank_fallback")
        elif skip_rerank:
            observation.decision("skipped", "rerank_skipped")
        else:
            observation.decision("passed")
        details.update(dense_count=len(dense_hits), sparse_count=len(sparse_hits),
                       fused_count=len(fused), reranked_count=len(reranked),
                       dense_failed=dense_failed, sparse_failed=sparse_failed,
                       rerank=rerank_state, source=source)
        if capture_enabled():
            record(Retrieval(
                source=source, source_version=version, used_hyde=bool(hyde_text),
                dense_failed=dense_failed, sparse_failed=sparse_failed, rerank=rerank_state,
                dense=[hit["chunk_id"] for hit in dense_hits],
                sparse=[cid for cid, _ in sparse_hits], fused=[hit["chunk_id"] for hit in fused],
                reranked=[hit["chunk_id"] for hit in reranked],
            ))
        return {
            "hyde": hyde_text,
            "dense": dense_hits,
            "sparse": [{"chunk_id": cid, "bm25": s, **chunk_map.get(cid, {})} for cid, s in sparse_hits],
            "fused": [{**chunk_map.get(f["chunk_id"], {}), "rrf": f["rrf"]} for f in fused if f["chunk_id"] in chunk_map],
            "reranked": reranked,
            "rerank_outcome": rerank_state,
            "recall_incomplete": dense_failed or sparse_failed or bool(
                fused and not skip_rerank and not reranked
            ),
        }


def retrieve_for_generation(
    bank_id: str, query: str, document_id: str | None, hyde_text: str | None, *,
    source: RetrievalSource = "simplified", version: str | None = None,
    source_version: str | None = None,
    chunk_ids: Collection[str] | None = None,
) -> list[dict]:
    """返回特定来源和候选切片范围内的重排结果。"""
    scope_kwargs: _CandidateScope = {"chunk_ids": chunk_ids} if chunk_ids is not None else {}
    result = hybrid_retrieve(
        bank_id, query, document_id=document_id, hyde_text=hyde_text,
        source=source, version=version, source_version=source_version,
        **scope_kwargs,
    )
    return result["reranked"]


def sparse_search(
    bank_id: str, query: str, top_k: int, document_id: str | None = None, *,
    source: RetrievalSource = "simplified", version: str | None = None,
    source_version: str | None = None,
    chunk_ids: Collection[str] | None = None,
) -> list[dict]:
    """为 BM25 命中补充已发布切片的出处。"""
    version = source_version if source_version is not None else version
    scope_kwargs: _CandidateScope = {"chunk_ids": chunk_ids} if chunk_ids is not None else {}
    sparse_hits = fts.search(
        bank_id, query, top_k, document_id, source=source, version=version,
        **scope_kwargs,
    )
    visible = _fetch_chunks(
        [chunk_id for chunk_id, _ in sparse_hits], bank_id, document_id,
        source=source, version=version,
    )
    return [
        {**visible[chunk_id], "bm25": score}
        for chunk_id, score in sparse_hits if chunk_id in visible
    ]
