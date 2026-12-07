"""Chroma 持久化封装。一个题库一个 collection，chunk 元数据记录在 metadata。"""
from collections.abc import Collection as IdCollection
from collections.abc import Iterator
from contextlib import contextmanager
import logging
import re
from typing import Literal, overload

import chromadb
from chromadb.api import ClientAPI
from chromadb.api.models.Collection import Collection
from chromadb.api.types import PyEmbedding, Where
from chromadb.errors import NotFoundError

from app.config import settings
from app.services.rag.chunking import Chunk
from app.services.rag_runtime import current_snapshot

_client: ClientAPI | None = None
logger = logging.getLogger(__name__)
Operation = Literal["init", "access", "write", "query", "read", "delete", "health"]
_MESSAGES: dict[Operation, str] = {
    "init": "向量存储初始化失败，请联系管理员检查部署状态",
    "access": "向量集合访问失败，请联系管理员检查部署状态",
    "write": "向量写入失败，请联系管理员检查存储后重新解析",
    "query": "向量检索失败，请稍后重试或联系管理员",
    "read": "向量读取失败，请稍后重试或联系管理员",
    "delete": "向量删除失败，请联系管理员检查存储后重试",
    "health": "向量存储健康检查失败，请联系管理员检查部署状态",
}


class VectorStoreError(RuntimeError):
    """向量边界错误；对外只携带安全消息与受限诊断字段。"""

    def __init__(self, operation: Operation, error_type: str, native_code: int | None = None):
        self.operation = operation
        self.error_type = error_type
        self.native_code = native_code
        message = _MESSAGES[operation]
        if native_code == 14:
            prefix = message.split("，", 1)[0]
            message = f"{prefix}：无法打开向量数据库，请联系管理员检查存储路径与临时目录权限（code 14）"
        super().__init__(message)


@contextmanager
def _operation(operation: Operation) -> Iterator[None]:
    """将底层错误归类，只记录异常类型和数值错误码，不记录原始异常。"""
    try:
        yield
    except VectorStoreError:
        raise
    except Exception as exc:
        match = re.search(r"\bcode\s*[:=]\s*(\d{1,5})\b", str(exc), re.IGNORECASE)
        native_code = int(match.group(1)) if match else None
        error = VectorStoreError(operation, type(exc).__name__, native_code)
        logger.warning("Chroma failure operation=%s type=%s native_code=%s",
                       operation, error.error_type, native_code)
        raise error from exc


def get_client() -> ClientAPI:
    """惰性初始化持久客户端，初始化失败后允许后续重试。"""
    global _client
    if _client is None:
        with _operation("init"):
            _client = chromadb.PersistentClient(path=str(settings.chroma_path()))
    return _client


def check_health() -> None:
    """检查原生存储可用性，健康检查故障沿用安全错误边界。"""
    with _operation("health"):
        get_client().heartbeat()


def _collection_base(bank_id: str) -> str:
    name = re.sub(r"[^a-zA-Z0-9_-]", "_", bank_id)[:50] or "default"
    return f"kb_{name}"


def safe_collection(bank_id: str) -> str:
    base = _collection_base(bank_id)
    generation = current_snapshot().generation
    return f"{base}_{generation}" if generation else base


@overload
def get_collection(bank_id: str, create: Literal[True] = True) -> Collection: ...


@overload
def get_collection(bank_id: str, create: Literal[False]) -> Collection | None: ...


def get_collection(bank_id: str, create: bool = True) -> Collection | None:
    """取得集合；只有只读查找的原生 NotFound 表示集合不存在。"""
    client = get_client()
    name = safe_collection(bank_id)
    with _operation("access"):
        if create:
            return client.get_or_create_collection(name=name, metadata={"hnsw:space": "cosine"})
        try:
            return client.get_collection(name=name)
        except NotFoundError:
            return None


def add_chunks(
    bank_id: str,
    doc_id: str,
    doc_name: str,
    chunks: list[Chunk],
    embeddings: list[list[float]],
    chunk_ids: list[str] | None = None,
) -> None:
    """写入切片及业务标识，向量或元数据写入失败时上抛安全错误。"""
    if not chunks:
        return
    col = get_collection(bank_id)
    ids = chunk_ids or [f"{doc_id}_{i}" for i in range(len(chunks))]
    vectors: list[PyEmbedding] = [vector for vector in embeddings]
    with _operation("write"):
        if len(ids) != len(chunks) or len(vectors) != len(chunks):
            raise ValueError("vector batch fields must have the same length")
        if len(set(ids)) != len(ids):
            raise ValueError("vector chunk IDs must be unique")
        batch_size = get_client().get_max_batch_size()
        for start in range(0, len(chunks), batch_size):
            stop = start + batch_size
            batch_ids = ids[start:stop]
            batch_chunks = chunks[start:stop]
            col.add(
                ids=batch_ids,
                documents=[chunk.text for chunk in batch_chunks],
                embeddings=vectors[start:stop],
                metadatas=[
                    {
                        "chunk_id": chunk_id,
                        "bank_id": bank_id,
                        "doc_id": doc_id,
                        "doc_name": doc_name,
                        "chunk_index": chunk.meta.get("chunk_index", index),
                        "chunk_type": chunk.meta.get("chunk_type", "general"),
                        "section": chunk.meta.get("section", ""),
                        "source_version": chunk.meta.get("source_version", "legacy"),
                        "has_original": chunk.meta.get("has_original", True),
                        "has_simplified": chunk.meta.get("has_simplified", True),
                    }
                    for index, (chunk_id, chunk) in enumerate(
                        zip(batch_ids, batch_chunks, strict=True), start=start,
                    )
                ],
            )


def search(
    bank_id: str,
    query_embedding: list[float],
    top_k: int,
    doc_id: str | None = None,
    *,
    source_version: str | None = None,
    chunk_ids: IdCollection[str] | None = None,
) -> list[dict]:
    """在候选 ID 范围内查询文档切片；不存在的集合返回空列表。"""
    if chunk_ids is not None and not chunk_ids:
        return []
    col = get_collection(bank_id, create=False)
    if col is None:
        return []
    filters: list[Where] = []
    if doc_id:
        filters.append({"doc_id": doc_id})
    if source_version is not None:
        filters.append({"source_version": source_version})
    if chunk_ids is not None:
        filters.append({"chunk_id": {"$in": list(chunk_ids)}})
    where: Where | None = None
    if filters:
        where = filters[0] if len(filters) == 1 else {"$and": filters}
    with _operation("query"):
        res = col.query(query_embeddings=[query_embedding], n_results=top_k, where=where)
        metadata, documents, distances = res["metadatas"], res["documents"], res["distances"]
        if metadata is None or documents is None:
            raise ValueError("missing query fields")
        hits: list[dict] = []
        for i in range(len(res["ids"][0])):
            meta = metadata[0][i]
            hits.append(
                {
                    "chunk_id": meta.get("chunk_id", res["ids"][0][i]),
                    "text": documents[0][i],
                    "doc_id": meta.get("doc_id", ""),
                    "doc_name": meta.get("doc_name", ""),
                    "chunk_index": meta.get("chunk_index", -1),
                    "chunk_type": meta.get("chunk_type", "general"),
                    "section": meta.get("section", ""),
                    "distance": distances[0][i] if distances is not None else None,
                }
            )
        return hits



def delete_chunks(bank_id: str, chunk_ids: list[str]) -> None:
    """撤销未发布的向量写入，保留文档中其他版本。"""
    col = get_collection(bank_id, create=False)
    if col is not None and chunk_ids:
        with _operation("delete"):
            batch_size = get_client().get_max_batch_size()
            for start in range(0, len(chunk_ids), batch_size):
                col.delete(ids=chunk_ids[start:start + batch_size])


def _deletion_collections(client: ClientAPI, bank_id: str) -> list[str]:
    active = safe_collection(bank_id)
    base = _collection_base(bank_id)
    # Rebuild IDs are 16 lowercase hex characters; a prefix alone can match another bank.
    rebuilt = re.compile(rf"{re.escape(base)}_[0-9a-f]{{16}}")
    names = {collection.name for collection in client.list_collections()
             if collection.name == base or rebuilt.fullmatch(collection.name)}
    return [active, *sorted(names - {active})]


def delete_document_chunks(bank_id: str, doc_id: str) -> None:
    """Delete the document from every retained generation of its bank's index."""
    client = get_client()
    with _operation("delete"):
        for name in _deletion_collections(client, bank_id):
            try:
                client.get_collection(name=name).delete(where={"doc_id": doc_id})
            except NotFoundError:
                continue


def delete_bank_collection(bank_id: str) -> None:
    """Delete the bank's collections across all retained generations."""
    client = get_client()
    with _operation("delete"):
        for name in _deletion_collections(client, bank_id):
            try:
                client.delete_collection(name=name)
            except NotFoundError:
                continue


def count_question_chunks(bank_id: str, doc_id: str) -> list[dict]:
    """返回文档中所有题目 chunk 的元信息，供原题数量统计。

    返回 [{section, text}]；空列表表示材料没有题号结构（无法统计）。
    """
    col = get_collection(bank_id, create=False)
    if col is None:
        return []
    with _operation("read"):
        data = col.get(where={"doc_id": doc_id}, include=["metadatas", "documents"])
        metadata, documents = data["metadatas"], data["documents"]
        if metadata is None or documents is None:
            raise ValueError("missing document fields")
        out: list[dict] = []
        for meta, doc_text in zip(metadata, documents, strict=True):
            if meta.get("chunk_type") == "question":
                out.append({"section": meta.get("section", ""), "text": doc_text})
        return out
