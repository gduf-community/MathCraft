"""题库、成员、文档、检索测试的请求模型。"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


from app.models.bank import RetrievalSource


class BankCreatorResponse(BaseModel):
    """题库创建者的列表展示信息。"""

    id: str
    display_name: str


class BankResponse(BaseModel):
    """现有题库列表契约；删除中仅所有者可见并允许继续 DELETE。"""

    id: str
    name: str
    code: str
    creator: BankCreatorResponse | None
    member_count: int
    capacity: int
    status: Literal["active", "deleting"]
    stage: str | None
    error_message: str | None
    source: Literal["owned", "joined"]
    quitted: bool
    my_role: str | None
    can_upload_document: bool
    can_download_document: bool
    can_delete_document: bool
    can_manage_members: bool
    can_edit_bank: bool
    can_transfer_bank: bool
    can_delete_bank: bool


class DocumentResponse(BaseModel):
    """文档列表及删除恢复占位记录；不向客户端暴露本地文件路径。"""

    id: str
    bank_id: str
    name: str
    format: str
    size_bytes: int
    page_count: int | None
    is_scanned: bool
    status: Literal[
        "uploaded", "parsing", "ocr", "chunking", "embedding", "ready", "failed", "deleting",
    ]
    stage: str | None
    progress: int
    chunk_count: int
    ocr_status: str | None
    error_message: str | None
    created_at: datetime
    original_status: Literal["ready", "unavailable"] = "unavailable"
    simplified_status: Literal["ready", "unavailable"] = "unavailable"
    original_version: str | None = None
    simplified_version: str | None = None
    original_error: str | None = None
    simplified_error: str | None = None


class BankCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class BankUpdateBody(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)


class BankJoinBody(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class MemberAddBody(BaseModel):
    account: str = Field(min_length=1, max_length=64)
    role: str = Field(default="readonly", pattern="^(editor|readonly)$")


class MemberRoleBody(BaseModel):
    role: str = Field(pattern="^(editor|readonly)$")


class TransferBody(BaseModel):
    target_user_id: str = Field(min_length=1, max_length=40)


class SearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=512)
    top_k: int = Field(default=6, ge=1, le=50)
    document_id: str | None = None
    source: RetrievalSource = "simplified"
    mode: str = Field(
        default="hybrid_rerank",
        pattern="^(dense|sparse|hybrid|hybrid_rerank)$",
        description="检索当前发布版本；hybrid 融合向量与稀疏结果，hybrid_rerank 额外调用重排",
    )


class DocumentReprocessBody(BaseModel):
    """指定独立处理的文档来源。"""

    source: RetrievalSource = Field(
        description="original 重新解析原文，simplified 复用已发布原文生成简化稿",
    )


class DocumentRenameBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class SearchHit(BaseModel):
    """发布切片及其出处，排序字段由检索阶段决定。"""

    chunk_id: str
    text: str
    chunk_type: str
    section: str
    document_id: str
    doc_name: str
    chunk_index: int
    source: RetrievalSource
    source_version: str
    page: int | None
    paragraph: int | None
    original_source_version: str | None = None
    original_paragraph_start: int | None = None
    original_paragraph_end: int | None = None
    original_page_start: int | None = None
    original_page_end: int | None = None
    doc_id: str | None = None
    distance: float | None = None
    bm25: float | None = None
    rrf: float | None = None
    score: float | None = None


class SingleModeSearchResponse(BaseModel):
    """单路检索响应。"""

    mode: Literal["dense", "sparse"]
    results: list[SearchHit]


class HybridSearchResponse(BaseModel):
    """融合检索响应，保留各阶段的候选。"""

    hyde: str | None
    dense: list[SearchHit]
    sparse: list[SearchHit]
    fused: list[SearchHit]
    reranked: list[SearchHit]
