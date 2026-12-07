"""FTS5 BM25 稀疏检索。tokens 由 jieba 预分词写入；查询侧同样分词后按 OR 组合。"""
import json
from collections.abc import Collection

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models.bank import RetrievalSource
from app.services.rag.tokenizer import terms


def insert_rows(db: Session, rows: list[dict]) -> None:
    """rows: [{"chunk_id","bank_id","document_id","tokens"}]，与 chunk 写入同一事务调用。"""
    for r in rows:
        db.execute(
            text(
                "INSERT INTO document_chunks_fts (chunk_id, bank_id, document_id, tokens) "
                "VALUES (:chunk_id, :bank_id, :document_id, :tokens)"
            ),
            r,
        )


def delete_document(db: Session, document_id: str) -> None:
    db.execute(
        text("DELETE FROM document_chunks_fts WHERE document_id = :d"),
        {"d": document_id},
    )


def delete_bank(db: Session, bank_id: str) -> None:
    db.execute(
        text("DELETE FROM document_chunks_fts WHERE bank_id = :b"),
        {"b": bank_id},
    )


def _match_expr(query: str) -> str | None:
    ts = terms(query)
    if not ts:
        return None
    # 词项用双引号包裹成短语，避免被当作 FTS5 操作符
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in ts)


def source_visibility(source: RetrievalSource, version: str | None) -> str:
    """SQL 谓词使用固定的 c/d 别名，版本参数由调用者绑定。"""
    field = {"original": "original", "simplified": "simplified"}[source]
    active = (
        f"d.status != 'deleting' AND c.has_{field} = 1 AND EXISTS ("
        "SELECT 1 FROM banks b WHERE b.id = d.bank_id AND b.status = 'active')"
    )
    if source == "original":
        active += (
            " AND (c.source_version != 'legacy' OR c.page IS NOT NULL"
            " OR c.paragraph IS NOT NULL OR (d.is_scanned = 0 AND COALESCE(d.text_source, '') != 'ocr'))"
        )
    if version is not None:
        return active + " AND c.source_version = :version"
    return (
        active + " AND ("
        f"c.source_version = d.{field}_version OR ("
        "c.source_version = 'legacy' AND d.status = 'ready' "
        "AND d.original_version IS NULL AND d.simplified_version IS NULL))"
    )


def search(
    bank_id: str,
    query: str,
    top_k: int,
    document_id: str | None = None,
    db: Session | None = None,
    *,
    source: RetrievalSource = "simplified",
    version: str | None = None,
    chunk_ids: Collection[str] | None = None,
) -> list[tuple[str, float]]:
    """仅检索已发布的指定来源切片，返回按相关性降序的 [(chunk_id, 正向得分)]。"""
    if chunk_ids is not None and not chunk_ids:
        return []
    match = _match_expr(query)
    if not match:
        return []
    own = db is None
    session = db or SessionLocal()
    try:
        sql = (
            "SELECT document_chunks_fts.chunk_id, bm25(document_chunks_fts) AS s "
            "FROM document_chunks_fts "
            "JOIN document_chunks c ON c.id = document_chunks_fts.chunk_id "
            "AND c.document_id = document_chunks_fts.document_id "
            "AND c.bank_id = document_chunks_fts.bank_id "
            "JOIN documents d ON d.id = c.document_id AND d.bank_id = c.bank_id "
            "WHERE document_chunks_fts MATCH :m AND document_chunks_fts.bank_id = :b "
            "AND " + source_visibility(source, version)
        )
        params: dict = {"m": match, "b": bank_id}
        if version is not None:
            params["version"] = version
        if document_id:
            sql += " AND d.id = :d"
            params["d"] = document_id
        if chunk_ids is not None:
            sql += " AND c.id IN (SELECT value FROM json_each(:chunk_ids))"
            params["chunk_ids"] = json.dumps(list(chunk_ids))
        sql += " ORDER BY s LIMIT :k"
        params["k"] = top_k
        rows = session.execute(text(sql), params).fetchall()
        # bm25() 返回负值（越小越相关），翻转为正向得分
        return [(r[0], -float(r[1])) for r in rows]
    finally:
        if own:
            session.close()
