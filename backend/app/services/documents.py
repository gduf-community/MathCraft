"""文档入库管线：解析（扫描件走 MinerU OCR）→ 切片 → jieba 分词 → FTS5/SQLite → bge-m3 → Chroma。

状态机：uploaded → parsing → ocr → chunking → embedding → ready / failed
进度同时写 Redis（ingest:task:{document_id}）与 documents 行，前端轮询文档详情接口。
"""
import hashlib
import json
import logging
import math
import re
import time
from collections import Counter
from pathlib import Path

import httpx
from fastapi import BackgroundTasks
from redis.exceptions import RedisError
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import Session

from app import local_secrets
from app.config import BASE_DIR, settings
from app.db import SessionLocal
from app.deps import refresh_bank_access, require_bank_admin
from app.errors import AppError
from app.models import Bank, Document, DocumentChunk, User
from app.models.bank import RetrievalSource
from app.models.base import new_id
from app.services import cache, knowledge_simplify, mineru, ocr_structure
from app.services.notifications import notify_bank_ingest_done
from app.services.parsing.base import get_parser
from app.services.parsing.markdown import HEADING
from app.services.rag import chapter_material, embeddings, fts, vectorstore
from app.services.rag.chunking import (
    ANSWER_START, SECTION_NO, SOURCE_QUESTION_NO, Chunk, chunk_blocks, source_page_range,
)
from app.services.rag.tokenizer import tokenize
from app.services.rag_runtime import current_snapshot, with_snapshot
from app.services.rag_settings import assert_mutations_allowed

logger = logging.getLogger("app.documents")

# 允许上传的格式（扩展名 → 展示格式）
UPLOAD_FORMATS = {
    ".pdf": "PDF",
    ".docx": "DOCX",
    ".xlsx": "XLSX",
    ".md": "MD",
    ".markdown": "MD",
    ".txt": "TXT",
}


def estimate_eta_minutes(filename: str, content: bytes) -> int:
    """按页数/体积粗估入库耗时（分钟），仅用于提示文案，不承诺精确。"""
    suffix = Path(filename).suffix.lower()
    size_mb = max(len(content) / 1048576, 0.1)
    if suffix == ".pdf":
        try:
            import pymupdf

            with pymupdf.open(stream=content, filetype="pdf") as doc:
                pages = doc.page_count
            # 扫描件走 OCR 后还要按章做 LLM 概括：OCR 约 40 页/分钟，概括约 3 分钟起
            return max(2, math.ceil(pages / 40) + 3)
        except Exception:
            return max(1, math.ceil(size_mb / 2))
    return max(1, math.ceil(size_mb / 4))


SIMPLIFIED_SUFFIX = "_知识点简化版"
SIMPLIFIED_MANIFEST_VERSION = 6
_PARSE_ERROR = "文档处理失败，请检查文件格式与内容后重新解析；仍失败请联系管理员"
_SIMPLIFY_ERROR = "简化知识点文档生成失败，请检查文档结构或模型服务后重新生成简化稿"
_SIMPLIFY_INPUT_ERROR = "无法读取与已发布原文一致的 OCR 缓存，请重新解析原文后再生成简化稿"


def is_scanned_artifact(doc: Document) -> bool:
    """识别扫描件生成的 Markdown，兼容只保留旧产物路径的文档。"""
    if doc.format != "MD":
        return False
    filename = Path(doc.storage_path).name
    return (
        doc.is_scanned
        or doc.text_source == "ocr"
        or filename == f"{doc.id}_simplified.md"
        or filename.startswith(f"{doc.id}_src_")
    )


def original_upload_path(doc: Document) -> dict[str, str] | None:
    """定位扫描件在上传目录中的原始 PDF。"""
    if not is_scanned_artifact(doc):
        return None
    p = settings.upload_path() / doc.bank_id / f"{doc.id}.pdf"
    if not p.is_file():
        return None
    try:
        rel = p.relative_to(BASE_DIR).as_posix()
    except ValueError:
        rel = p.as_posix()
    return {"rel": rel, "name": original_document_name(doc)}


def original_document_name(doc: Document) -> str:
    """返回上传时的文件名，兼容旧扫描件只记录简化稿文件名的情况。"""
    if doc.original_name:
        return doc.original_name
    if is_scanned_artifact(doc):
        return f"{Path(doc.name).stem.removesuffix(SIMPLIFIED_SUFFIX)}.pdf"
    return doc.name


def queue_upload(
    db: Session,
    background: BackgroundTasks,
    bank_id: str,
    uploader_id: str,
    filename: str,
    content: bytes,
    mineru_token: str | None,
    *,
    deepseek_api_key: str | None = None,
    actor: User | None = None,
) -> dict:
    """门禁内重新授权后保存文件与文档；失败回滚并移除未登记原件。"""
    expected_actor = _mutation_actor(db, uploader_id, actor)
    assert_mutations_allowed(db)
    require_bank_admin(refresh_bank_access(db, *expected_actor, bank_id))
    suffix = Path(filename or "").suffix.lower()
    if suffix not in UPLOAD_FORMATS:
        raise AppError(
            "UNSUPPORTED_FORMAT",
            f"不支持的文件格式 {suffix or '(无扩展名)'}，目前支持 PDF/DOCX/XLSX/MD/TXT",
            status_code=400,
        )
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise AppError("DOCUMENT_TOO_LARGE", f"文件超过 {settings.max_upload_mb} MB 上限", status_code=422)
    if not content:
        raise AppError("EMPTY_FILE", "文件内容为空", status_code=400)

    doc_id = new_id("doc")
    store_dir = settings.upload_path() / bank_id
    store_path = store_dir / f"{doc_id}{suffix}"
    # 存路径：位于 backend 目录内时存相对路径，否则存绝对路径（便于整体迁移与自定义目录）
    try:
        rel_path = store_path.relative_to(BASE_DIR).as_posix()
    except ValueError:
        rel_path = store_path.as_posix()

    doc = Document(
        id=doc_id,
        bank_id=bank_id,
        name=filename or f"{doc_id}{suffix}",
        original_name=filename or f"{doc_id}{suffix}",
        original_sha256=hashlib.sha256(content).hexdigest() if suffix == ".pdf" else None,
        format=UPLOAD_FORMATS[suffix],
        size_bytes=len(content),
        storage_path=rel_path,
        status="uploaded",
        stage="已上传，等待解析",
        uploader_id=uploader_id,
    )
    try:
        store_dir.mkdir(parents=True, exist_ok=True)
        store_path.write_bytes(content)
        db.add(doc)
        db.commit()
    except Exception:
        db.rollback()
        store_path.unlink(missing_ok=True)
        raise

    background.add_task(run_ingestion, doc_id, mineru_token, deepseek_api_key=deepseek_api_key)
    return {
        "document_id": doc_id,
        "name": doc.name,
        "status": doc.status,
        "stage": doc.stage,
        "progress": 0,
        "eta_minutes": estimate_eta_minutes(doc.name, content),
    }


def _mutation_actor(db: Session, user_id: str, actor: User | None) -> tuple[str, int]:
    """进入门禁前保留原认证版本，避免刷新账号后接受并发撤销的新版本。"""
    user = actor if actor is not None else db.get(User, user_id)
    if user is None or user.id != user_id:
        raise AppError("SESSION_REVOKED", "认证状态已变更，请重新登录", 401)
    return user.id, user.auth_version


_ACTIVE_INGESTION = ("parsing", "ocr", "chunking", "embedding")


class _IngestionStopped(Exception):
    """文档已移除或已离开当前入库流程。"""


def _active_ingestion(document_id: str):
    return (
        Document.id == document_id,
        Document.status.in_(_ACTIVE_INGESTION),
        select(Bank.id).where(Bank.id == Document.bank_id, Bank.status == "active").exists(),
    )


def _require_ingestion(db: Session, document_id: str, *, lock: bool = False) -> None:
    """提交事务前锁定文档，长时间 I/O 前仅读取持久化状态。"""
    criteria = _active_ingestion(document_id)
    statement = (
        update(Document).where(*criteria).values(updated_at=Document.updated_at)
        .returning(Document.id).execution_options(synchronize_session=False)
        if lock else select(Document.id).where(*criteria)
    )
    with db.no_autoflush:
        if db.execute(statement).scalar_one_or_none() is None:
            raise _IngestionStopped


def _set_stage(db: Session, doc: Document, status: str, stage: str, progress: int, **fields) -> None:
    """SQL 是状态真相；进度缓存不可用时仍允许调度和处理继续。"""
    if status != "uploaded":  # 重新排队已由资料变更门禁持有写锁。
        _require_ingestion(db, doc.id, lock=True)
    doc.status = status
    doc.stage = stage
    doc.progress = max(0, min(100, progress))
    for k, v in fields.items():
        setattr(doc, k, v)
    db.commit()
    try:
        r = cache.get_redis()
        key = cache.PREFIX_INGEST_TASK.format(document_id=doc.id)
        r.hset(key, mapping={"status": status, "stage": stage, "progress": doc.progress})
        r.expire(key, settings.ingest_task_ttl_seconds)
    except RedisError as exc:
        logger.warning("Progress cache failure type=%s code=PROGRESS_CACHE_UNAVAILABLE",
                       type(exc).__name__)


def _fail(db: Session, doc: Document, message: str, ocr_error: str | None = None) -> None:
    if doc.ocr_status == "running":
        doc.ocr_status = "failed"
        doc.ocr_error = ocr_error or message
    has_published = bool(doc.original_version or doc.simplified_version)
    status = "ready" if has_published else "failed"
    stage = ("更新失败，保留已发布内容：" if has_published else "失败：") + message
    _set_stage(db, doc, status, stage, 100, error_message=message)
    try:
        notify_bank_ingest_done(db, doc, ok=False, message=message)
    except Exception:
        pass  # 通知失败不影响状态落库


def _ocr_failure(exc: Exception) -> tuple[str, str]:
    """仅依据结构化异常分类；MinerU 文本可能含签名 URL，不解析或回显。"""
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, mineru.MinerUError) and (
            cause.operation != "request" or cause.provider_code is not None
            or cause.http_status is not None or cause.reason != "response"
        ):
            code = "OCR_RESPONSE"
            if cause.http_status in (401, 403) or cause.provider_code in ("A0202", "A0211"):
                code = "OCR_AUTHENTICATION"
            elif cause.http_status == 429 or cause.provider_code in ("-60009", "-60018"):
                code = "OCR_RATE_LIMIT"
            elif cause.reason == "timeout" or cause.http_status in (408, 504):
                code = "OCR_TIMEOUT"
            elif cause.reason == "connection":
                code = "OCR_CONNECTION"
            return code, cause.diagnostic()
        if isinstance(cause, PermissionError):
            return "OCR_PERMISSION", "OCR 解析失败：访问权限不足，请联系管理员检查文件与服务权限"
        if isinstance(cause, httpx.HTTPStatusError):
            status = cause.response.status_code
            if status in (401, 403):
                return "OCR_AUTHENTICATION", "OCR 解析失败：鉴权或权限不足，请检查 MinerU Token 与服务权限"
            if status in (408, 504):
                return "OCR_TIMEOUT", "OCR 解析超时，请稍后重新解析或检查文件页数限制"
            if status == 429:
                return "OCR_RATE_LIMIT", "OCR 服务限流，请稍后重新解析并检查服务额度"
            return "OCR_RESPONSE", "OCR 服务返回异常，请稍后重试并检查文件格式、大小与页数限制"
        if isinstance(cause, (httpx.TimeoutException, TimeoutError)):
            return "OCR_TIMEOUT", "OCR 解析超时，请稍后重新解析或检查文件页数限制"
        if isinstance(cause, (httpx.RequestError, ConnectionError)):
            return "OCR_CONNECTION", "无法连接 OCR 服务，请稍后重试或联系管理员检查网络连接"
        cause = cause.__cause__ or (None if cause.__suppress_context__ else cause.__context__)
    return "OCR_FAILED", "OCR 解析失败，请检查 MinerU Token、文件格式、大小与页数限制后重新解析"



def _prepare_requeue(db: Session, doc: Document, *, actor: User | None = None) -> Document:
    """重新校验资料编辑权限并返回当前文档，不改变入库状态。"""
    bank_id, doc_id = doc.bank_id, doc.id
    expected_actor = _mutation_actor(db, actor.id if actor is not None else doc.uploader_id, actor)
    assert_mutations_allowed(db)
    require_bank_admin(refresh_bank_access(db, *expected_actor, bank_id))
    current = db.get(Document, doc_id, populate_existing=True)
    if current is None or current.bank_id != bank_id:
        raise AppError("DOCUMENT_NOT_FOUND", "文档不存在或已被删除", 404)
    if current.status not in ("failed", "ready"):
        raise AppError("BAD_STATE", "仅失败或已完成的文档可重新解析", 400)
    return current


def _mark_requeued(db: Session, doc: Document) -> None:
    _set_stage(
        db, doc, "uploaded", "已重新排队，等待解析", 0,
        error_message=None, ocr_status=None, ocr_error=None, ocr_task_id=None,
    )


def requeue_document(db: Session, doc: Document, *, actor: User | None = None) -> None:
    """重新授权并标记排队，已发布的来源继续可读。"""
    _mark_requeued(db, _prepare_requeue(db, doc, actor=actor))


def queue_reprocess(
    db: Session,
    background: BackgroundTasks,
    doc: Document,
    mineru_token: str | None,
    *,
    deepseek_api_key: str | None = None,
    actor: User | None = None,
    source: RetrievalSource | None = None,
) -> Document:
    """先登记后台任务，再提交排队状态，避免调度失败留下不可重试状态。"""
    current = _prepare_requeue(db, doc, actor=actor)
    if source == "simplified" and not (current.is_scanned and current.original_version):
        raise AppError("BAD_STATE", "生成简化稿需要已发布的扫描件原文", 400)
    background.add_task(
        run_ingestion, current.id, mineru_token, deepseek_api_key=deepseek_api_key, source=source,
    )
    if source == "simplified":
        _set_stage(db, current, "uploaded", "已排队，等待生成简化稿", 0, error_message=None)
    else:
        _mark_requeued(db, current)
    return current


def _ocr_markdown(
    db: Session, doc: Document, file_path: Path, page_count: int, mineru_token: str | None,
) -> tuple[str, Path]:
    result_dir = settings.ocr_path() / doc.id
    markdown = mineru.read_cached_markdown(file_path, result_dir)
    if markdown is None:
        _set_stage(db, doc, "ocr", f"MinerU 正在识别（共 {page_count} 页）", 20,
                   ocr_status="running")
        token = mineru_token or local_secrets.MINERU_DEFAULT_TOKEN
        if not token:
            raise AppError("OCR_TOKEN_MISSING", "未配置 MinerU Token，无法解析扫描版 PDF", 422)

        def progress(done: int, total: int) -> None:
            pct = 20 + int(25 * done / max(1, total))
            _set_stage(db, doc, "ocr", f"MinerU 正在识别（{done}/{total} 片）", pct)

        document_id = doc.id
        markdown, _ = mineru.extract_pdf(
            token, file_path, result_dir, progress,
            cancel_check=lambda: _require_ingestion(db, document_id),
        )
    return markdown, result_dir


_OCR_CHAPTER = re.compile(r"^第\s*[\d零〇一二三四五六七八九十百]+\s*[章篇]")
_OCR_SECTION = re.compile(
    r"^(?:第\s*[\d零〇一二三四五六七八九十百]+\s*节|§\s*\d|"
    r"\d+(?:[.．]\d+)+(?:\s|[^\d.．]))"
)
_OCR_EXERCISES = re.compile(r"^(?:总?习题|练习|思考题|复习题|自测题|参考答案|答案与提示)")


def _ocr_heading_level(level: int, title: str, headings: list[tuple[int, str]]) -> int:
    """用章、节和习题语义恢复 MinerU 同级标题的层次。"""
    if _OCR_CHAPTER.match(title):
        return 1
    if _OCR_SECTION.match(title):
        return 2
    if _OCR_EXERCISES.match(title):
        return 3
    if headings and headings[0][0] == 1 and _OCR_CHAPTER.match(headings[0][1]):
        return max(3, level)
    return level


def _ordered_markdown_chunks(
    markdown: str, pages: dict[str, int] | None = None, *, ocr: bool = False,
    chapter_starts: dict[int, str] | None = None,
    paragraph_pages: dict[int, tuple[int, int]] | None = None,
) -> list[Chunk]:
    """按 Markdown 正文顺序保存段落和标题，只有明确对应的段落补充页码。"""
    chunks: list[Chunk] = []
    headings: list[tuple[int, str]] = []
    chunk_type = "general"
    in_contents = False
    blocks = knowledge_simplify.markdown_paragraphs(markdown)
    occurrences = Counter(" ".join(block.split()) for block in blocks)
    body_starts: set[int] = set()
    if ocr:
        has_chapter_body = has_section_body = False
        for index in range(len(blocks) - 1, -1, -1):
            block = blocks[index]
            has_body = knowledge_simplify.has_effective_content(block)
            has_chapter_body |= has_body
            has_section_body |= has_body
            heading = HEADING.match(block.partition("\n")[0])
            if not heading:
                continue
            level, title = len(heading[1]), heading[2]
            is_section = bool(_OCR_SECTION.match(title))
            if _OCR_CHAPTER.match(title) or (
                level <= 2 and not (is_section or _OCR_EXERCISES.match(title))
            ):
                if has_chapter_body:
                    body_starts.add(index + 1)
                has_chapter_body = False
            elif is_section and has_section_body and not knowledge_simplify.has_toc_page(title):
                body_starts.add(index + 1)
            has_section_body = False
    for paragraph, block in enumerate(blocks, 1):
        lines = block.splitlines()
        if ocr and chapter_starts and paragraph in chapter_starts:
            headings = [(1, chapter_starts[paragraph])]
            in_contents = False
        if heading := HEADING.match(lines[0]):
            level, title = len(heading[1]), heading[2].strip()
            if ocr:
                if knowledge_simplify.is_contents_title(title):
                    in_contents = True
                    continue
                level = _ocr_heading_level(level, title, headings)
                if in_contents:
                    if paragraph not in body_starts:
                        continue
                    in_contents = False
            headings = [(depth, text) for depth, text in headings if depth < level]
            headings.append((level, title))
            chunk_type = "general"
        if in_contents:
            continue
        if ANSWER_START.match(lines[0]):
            chunk_type = "answer"
        elif SECTION_NO.match(lines[0]) or SOURCE_QUESTION_NO.match(lines[0]):
            chunk_type = "question"
        key = " ".join(block.split())
        if paragraph_pages is not None:
            location = paragraph_pages.get(paragraph)
            bounds = source_page_range({
                "original_page_start": location[0], "original_page_end": location[1],
            }) if location is not None else None
            page = bounds[0] if bounds and bounds[0] == bounds[1] else None
        else:
            page = pages.get(key) if pages and occurrences[key] == 1 else None
            bounds = source_page_range({"page": page})
        meta = {
            "section": (" / " if ocr else " > ").join(title for _, title in headings),
            "paragraph": paragraph,
            "page": page,
            "chunk_type": chunk_type,
        }
        if bounds is not None:
            meta.update(original_page_start=bounds[0], original_page_end=bounds[1])
        chunks.append(Chunk(block.strip(), meta))
    return chunks


def _prepare_pdf_identity(doc: Document, version: str) -> None:
    """在获取 SQLite 写锁之前完成原文快照和一致性校验。"""
    original = original_upload_path(doc)
    pdf_path = BASE_DIR / (original["rel"] if original else doc.storage_path)
    if pdf_path.suffix.lower() == ".pdf" and pdf_path.is_file():
        from app.services.rag.pdf_pages import (
            PdfIdentityConflict, PdfIdentityUnavailable, publish_pdf_identity,
        )

        if not doc.original_sha256:
            raise PdfIdentityUnavailable("Parsed PDF identity is unavailable")
        snapshot = publish_pdf_identity(doc.id, version, pdf_path)
        if snapshot.sha256 != doc.original_sha256:
            raise PdfIdentityConflict("Parsed PDF digest does not match snapshot")
        if doc.page_count is not None and snapshot.page_count != doc.page_count:
            raise PdfIdentityConflict("Parsed PDF page count does not match snapshot")


def _publish_source(
    db: Session, doc: Document, chunks: list[Chunk], source: RetrievalSource,
    *, shared: bool = False, artifact: str | None = None,
    chapter_contents: list[str] | None = None,
) -> str:
    if not chunks:
        raise ValueError("index source has no chunks")
    version = new_id("src")
    rows = [
        DocumentChunk(
            id=new_id("chunk"), bank_id=doc.bank_id, document_id=doc.id,
            chunk_index=index, source_version=version,
            has_original=shared or source == "original",
            has_simplified=shared or source == "simplified",
            section=chunk.meta.get("section", ""),
            page=chunk.meta.get("page"), paragraph=chunk.meta.get("paragraph"),
            original_source_version=chunk.meta.get("original_source_version"),
            original_paragraph_start=chunk.meta.get("original_paragraph_start"),
            original_paragraph_end=chunk.meta.get("original_paragraph_end"),
            original_page_start=chunk.meta.get("original_page_start"),
            original_page_end=chunk.meta.get("original_page_end"),
            chunk_type=chunk.meta.get("chunk_type", "general"),
            text=chunk.text, tokens=tokenize(chunk.text), char_count=len(chunk.text),
        )
        for index, chunk in enumerate(chunks)
    ]

    if source == "simplified" or shared:
        display_name = doc.name
    else:
        display_name = original_document_name(doc)

    model = current_snapshot().config.embedding_model
    _set_stage(db, doc, "embedding", f"正在向量化（{model}，共 {len(chunks)} 块）",
               80 if source == "simplified" else 60)
    chunk_ids = [row.id for row in rows]
    for row, chunk in zip(rows, chunks, strict=True):
        chunk.meta.update(source_version=version, has_original=row.has_original,
                          has_simplified=row.has_simplified)
    bank_id, document_id = doc.bank_id, doc.id
    artifact_path: Path | None = None
    vector_write_started = False
    try:
        vectors = embeddings.embed_texts([chunk.text for chunk in chunks])
        if len(vectors) != len(chunks) or any(not vector for vector in vectors):
            raise ValueError("embedding count or dimensions invalid")
        _require_ingestion(db, document_id)
        vector_write_started = True
        vectorstore.add_chunks(bank_id, document_id, display_name, chunks, vectors,
                               chunk_ids=chunk_ids)
        if shared or source == "original":
            _require_ingestion(db, document_id)
            _prepare_pdf_identity(doc, version)
        _require_ingestion(db, document_id, lock=True)
        if artifact is not None:
            path = settings.upload_path() / doc.bank_id / f"{doc.id}_{version}.md"
            artifact_path = path
            mineru._atomic_write(path, artifact.encode("utf-8"))
            try:
                doc.storage_path = path.relative_to(BASE_DIR).as_posix()
            except ValueError:
                doc.storage_path = path.as_posix()
            base_name = Path(original_document_name(doc)).stem
            doc.name = f"{base_name}{SIMPLIFIED_SUFFIX}.md"
            doc.format = "MD"
            doc.size_bytes = path.stat().st_size

        db.add_all(rows)
        fts.insert_rows(db, [{
            "chunk_id": row.id, "bank_id": row.bank_id, "document_id": row.document_id,
            "tokens": row.tokens,
        } for row in rows])
        if shared or source == "original":
            doc.original_version = version
            doc.chapter_contents_json = (
                json.dumps(chapter_contents, ensure_ascii=False) if chapter_contents else None
            )
            doc.original_error = None
        if shared or source == "simplified":
            doc.simplified_version = version
            doc.simplified_error = None
        db.flush()
        doc.chunk_count = db.query(func.count(DocumentChunk.id)).filter(
            DocumentChunk.document_id == doc.id,
            DocumentChunk.source_version.in_(
                tuple(v for v in (doc.original_version, doc.simplified_version) if v),
            ),
        ).scalar() or 0
        db.commit()
        return version
    except Exception:
        db.rollback()
        if artifact_path is not None:
            try:
                artifact_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to remove unpublished artifact for document=%s", document_id)
        if vector_write_started:
            try:
                vectorstore.delete_chunks(bank_id, chunk_ids)
            except vectorstore.VectorStoreError:
                logger.warning("Failed to remove unpublished vectors for document=%s", document_id)
        raise


def _simplified_chunks(
    markdown: str, ranges: dict[int, tuple[int, int]],
    original: list[Chunk], original_version: str | None, paragraph_count: int,
) -> list[Chunk]:
    """为简化正文附加原文段落范围及可验证的物理页码。"""
    pages = {chunk.meta["paragraph"]: source_page_range(chunk.meta) for chunk in original}
    effective = {
        chunk.meta["paragraph"] for chunk in original
        if knowledge_simplify.has_effective_content(chunk.text)
    }
    chunks = _ordered_markdown_chunks(markdown)
    body = False
    result = []
    for chunk in chunks:
        if chunk.text == "---":
            body = True
            continue
        paragraph = chunk.meta["paragraph"]
        location = ranges.get(paragraph)
        if location is None:
            if body and knowledge_simplify.has_effective_content(chunk.text):
                raise knowledge_simplify.SimplifyContentError("summary source range missing")
            continue
        start, end = location
        if not (
            body and 1 <= start <= end <= paragraph_count
            and any(i in effective for i in range(start, end + 1))
        ):
            raise knowledge_simplify.SimplifyContentError("summary source range invalid")
        located_pages = [
            bounds for i in range(start, end + 1) if (bounds := pages.get(i)) is not None
        ]
        if len(located_pages) == end - start + 1:
            chunk.meta["original_page_start"] = min(bounds[0] for bounds in located_pages)
            chunk.meta["original_page_end"] = max(bounds[1] for bounds in located_pages)
        chunk.meta.update(
            original_source_version=original_version,
            original_paragraph_start=start, original_paragraph_end=end,
        )
        result.append(chunk)
    if not result or len(result) != len(ranges) or not any(
        knowledge_simplify.has_effective_content(chunk.text) for chunk in result
    ):
        raise knowledge_simplify.SimplifyContentError("summary contains no linked content")
    return result


def _cached_simplified(
    folder: Path, identity: dict[str, object], manifest_name: str,
) -> tuple[str, dict[int, tuple[int, int]]] | None:
    cached = mineru._read_markdown_cache(folder, identity, manifest_name=manifest_name)
    if cached is None:
        return None
    markdown, _, manifest = cached
    ranges = manifest.get("paragraph_ranges")
    if (
        not isinstance(ranges, dict)
        or mineru.paragraph_ranges_hash(ranges) != manifest.get("paragraph_ranges_sha256")
    ):
        return None
    result: dict[int, tuple[int, int]] = {}
    for paragraph, bounds in ranges.items():
        if (
            not re.fullmatch(r"[1-9]\d{0,8}", paragraph)
            or not isinstance(bounds, list) or len(bounds) != 2
            or any(type(bound) is not int for bound in bounds)
        ):
            return None
        result[int(paragraph)] = bounds[0], bounds[1]
    return markdown, result


def _publish_scanned_sources(
    db: Session, doc: Document, markdown: str, pages: dict[str, int], deepseek_api_key: str | None,
    *, original_only: bool, chapter_starts: dict[int, str] | None = None,
    paragraph_pages: dict[int, tuple[int, int]] | None = None,
) -> None:
    from app.services.rag.pdf_pages import PdfIdentityConflict, PdfIdentityUnavailable

    original = _ordered_markdown_chunks(
        markdown, pages, ocr=True, chapter_starts=chapter_starts, paragraph_pages=paragraph_pages,
    )
    previous_original_error = doc.original_error
    original_version = None
    try:
        if not any(knowledge_simplify.has_effective_content(chunk.text) for chunk in original):
            raise knowledge_simplify.SimplifyContentError("OCR contains no effective content")
        contents = chapter_material.capture_chapter_contents(
            (paragraph, "") for paragraph in knowledge_simplify.markdown_paragraphs(markdown)
        )
        original_version = _publish_source(
            db, doc, original, "original", chapter_contents=contents,
        )
    except (_IngestionStopped, PdfIdentityConflict, PdfIdentityUnavailable):
        raise
    except Exception as exc:
        _require_ingestion(db, doc.id, lock=True)
        logger.warning("Original ingestion failed document=%s type=%s", doc.id, type(exc).__name__)
        doc.original_error = _source_failure_message(exc, _PARSE_ERROR)
        db.commit()

    if original_only:
        # 完整入库可将原文失败写入两处。原文修好后清除这条继发错误。
        if original_version and doc.simplified_error == previous_original_error:
            doc.simplified_error = None
        return
    _publish_simplified_source(
        db, doc, markdown, original, original_version, deepseek_api_key,
        chapter_starts=chapter_starts,
    )


def _publish_simplified_source(
    db: Session, doc: Document, markdown: str, original: list[Chunk],
    original_version: str | None, deepseek_api_key: str | None,
    *, chapter_starts: dict[int, str] | None = None,
) -> None:
    paragraph_count = len(knowledge_simplify.markdown_paragraphs(markdown))
    try:
        simplified_path = settings.upload_path() / doc.bank_id / f"{doc.id}_simplified.md"
        manifest_name = simplified_path.with_suffix(".manifest.json").name
        identity: dict[str, object] = {
            "version": SIMPLIFIED_MANIFEST_VERSION, "kind": "knowledge_simplified",
            "ocr_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        }
        if chapter_starts:
            identity["chapter_starts_sha256"] = hashlib.sha256(
                json.dumps(chapter_starts, sort_keys=True, ensure_ascii=False).encode("utf-8"),
            ).hexdigest()
        cached = _cached_simplified(simplified_path.parent, identity, manifest_name)
        if cached is not None:
            try:
                simplified, ranges = cached
                chunks = _simplified_chunks(
                    simplified, ranges, original, original_version, paragraph_count,
                )
            except knowledge_simplify.SimplifyContentError:
                logger.warning("Simplified cache rejected document=%s type=InvalidSourceRange",
                               doc.id)
                cached = None
        if cached is None:
            def progress(done: int, total: int) -> None:
                _set_stage(db, doc, "chunking", f"正在概括知识点（{done}/{total} 章）",
                           65 + int(10 * done / max(1, total)))

            ranges = {}
            simplified, _ = knowledge_simplify.build_simplified_markdown(
                markdown, original_document_name(doc), progress, api_key=deepseek_api_key,
                source_ranges=ranges,
                chapter_starts=chapter_starts,
            )
            chunks = _simplified_chunks(
                simplified, ranges, original, original_version, paragraph_count,
            )
            _require_ingestion(db, doc.id, lock=True)
            mineru._publish_markdown(
                simplified_path.parent, simplified, identity, relative=Path(simplified_path.name),
                manifest_name=manifest_name, paragraph_ranges=ranges,
            )
            db.commit()
        _publish_source(db, doc, chunks, "simplified", artifact=simplified)
    except _IngestionStopped:
        raise
    except Exception as exc:
        db.rollback()
        _require_ingestion(db, doc.id, lock=True)
        logger.warning("Simplified ingestion failed document=%s type=%s", doc.id,
                       type(exc).__name__)
        doc.simplified_error = _source_failure_message(exc, _SIMPLIFY_ERROR)
        db.commit()


def _read_document_ocr_cache(
    doc: Document,
    *, content_blocks: list[ocr_structure.OcrContentBlock] | None = None,
    paragraph_pages: dict[int, tuple[int, int]] | None = None,
) -> tuple[Path, tuple[str, int, dict[str, int]] | None]:
    ocr_root = settings.ocr_path().resolve()
    result_dir = ocr_root / doc.id
    if result_dir.parent != ocr_root or result_dir.resolve() != result_dir:
        return result_dir, None
    return result_dir, mineru.read_cached_without_pdf(
        result_dir, page_count=doc.page_count, source_sha256=doc.original_sha256,
        content_blocks=content_blocks, paragraph_pages=paragraph_pages,
    )


def _retry_simplified(db: Session, doc: Document, deepseek_api_key: str | None) -> None:
    _set_stage(db, doc, "chunking", "正在读取已发布原文", 45)
    original_version = doc.original_version
    content_blocks: list[ocr_structure.OcrContentBlock] = []
    _, cached = _read_document_ocr_cache(doc, content_blocks=content_blocks)
    if not original_version or cached is None:
        raise AppError("SIMPLIFY_INPUT_UNAVAILABLE", _SIMPLIFY_INPUT_ERROR, 409)
    markdown, _, _ = cached
    chapter_starts = ocr_structure.recover_chapter_starts(
        knowledge_simplify.markdown_paragraphs(markdown), content_blocks,
    )
    original = _ordered_markdown_chunks(markdown, ocr=True, chapter_starts=chapter_starts)
    published = db.execute(
        select(DocumentChunk.paragraph, DocumentChunk.text, DocumentChunk.page,
               DocumentChunk.original_page_start, DocumentChunk.original_page_end)
        .where(
            DocumentChunk.document_id == doc.id,
            DocumentChunk.source_version == original_version,
            DocumentChunk.has_original.is_(True),
        )
        .order_by(DocumentChunk.chunk_index)
    ).all()
    if [(chunk.meta["paragraph"], chunk.text) for chunk in original] != [
        (row.paragraph, row.text) for row in published
    ]:
        raise AppError("SIMPLIFY_INPUT_UNAVAILABLE", _SIMPLIFY_INPUT_ERROR, 409)
    for chunk, row in zip(original, published, strict=True):
        chunk.meta["page"] = row.page
        chunk.meta.update(original_page_start=row.original_page_start,
                          original_page_end=row.original_page_end)
    _publish_simplified_source(
        db, doc, markdown, original, original_version, deepseek_api_key,
        chapter_starts=chapter_starts,
    )


def _source_failure_message(exc: Exception, fallback: str) -> str:
    if isinstance(exc, (embeddings.EmbeddingError, vectorstore.VectorStoreError)):
        return str(exc)
    return fallback


def _native_chunks(file_path: Path) -> tuple[list[Chunk], list[str] | None]:
    blocks = get_parser(file_path).parse(file_path)
    contents = chapter_material.capture_chapter_contents(
        (block.text, block.meta.get("section", "")) for block in blocks
    )
    chunks = chunk_blocks(blocks)
    suffix = file_path.suffix.lower()
    if suffix in (".docx", ".txt", ".md", ".markdown"):
        for paragraph, chunk in enumerate(chunks, start=1):
            chunk.meta.setdefault("paragraph", paragraph)
    return chunks, contents


@with_snapshot
def run_ingestion(
    document_id: str, mineru_token: str | None = None, *, deepseek_api_key: str | None = None,
    source: RetrievalSource | None = None,
) -> None:
    """处理指定来源，独立发布 SQL、FTS 和向量版本。"""
    t0 = time.monotonic()
    with SessionLocal() as db:
        claimed = db.execute(
            update(Document).where(Document.id == document_id, Document.status == "uploaded")
            .values(
                status="parsing",
                stage="准备生成简化稿" if source == "simplified" else "正在解析文档",
                progress=10,
            )
            .returning(Document.id)
        ).scalar_one_or_none()
        db.commit()
        if claimed is None:
            return
        doc = db.get(Document, document_id)
        if doc is None:
            return
        try:
            _require_ingestion(db, document_id)
            if source == "simplified":
                _retry_simplified(db, doc, deepseek_api_key)
            else:
                _ingest_original(
                    db, doc, mineru_token, deepseek_api_key, original_only=source == "original",
                )

            message = "；".join(dict.fromkeys(
                error for error in (doc.original_error, doc.simplified_error) if error
            ))
            if not doc.original_version and not doc.simplified_version:
                _fail(db, doc, message or _PARSE_ERROR)
                return
            stage = "入库完成" if not message else "部分来源更新失败，保留已发布内容"
            _set_stage(db, doc, "ready", stage, 100, error_message=message or None)
            logger.info("Ingestion complete document=%s seconds=%.0f", doc.id, time.monotonic() - t0)
            try:
                notify_bank_ingest_done(db, doc, ok=True, message=message)
            except Exception as exc:
                logger.warning("Ingestion notification failed type=%s", type(exc).__name__)
        except _IngestionStopped:
            db.rollback()
        except Exception as exc:
            db.rollback()
            try:
                _require_ingestion(db, document_id, lock=True)
            except _IngestionStopped:
                return
            if source == "simplified":
                code = "SIMPLIFY_RETRY_FAILED"
                message = (
                    _SIMPLIFY_INPUT_ERROR
                    if isinstance(exc, AppError) and exc.code == "SIMPLIFY_INPUT_UNAVAILABLE"
                    else _source_failure_message(exc, _SIMPLIFY_ERROR)
                )
            elif isinstance(exc, AppError) and exc.code == "SOURCE_FILE_UNAVAILABLE":
                code, message = exc.code, exc.message
            elif isinstance(exc, AppError) and exc.code == "OCR_TOKEN_MISSING":
                code = exc.code
                message = "未配置 MinerU Token，无法解析扫描版 PDF"
            elif doc.ocr_status == "running":
                code, message = _ocr_failure(exc)
            else:
                code = "INGEST_FAILED"
                message = _source_failure_message(exc, _PARSE_ERROR)
            logger.warning("Ingestion failed document=%s type=%s code=%s", document_id,
                           type(exc).__name__, code)
            if source != "simplified":
                doc.original_error = message
            if source != "original":
                doc.simplified_error = message
            _fail(db, doc, message)


def _ingest_original(
    db: Session, doc: Document, mineru_token: str | None, deepseek_api_key: str | None,
    *, original_only: bool,
) -> None:
    content_blocks: list[ocr_structure.OcrContentBlock] = []
    paragraph_pages: dict[int, tuple[int, int]] = {}
    original = original_upload_path(doc)
    file_path = BASE_DIR / (original["rel"] if original else doc.storage_path)
    missing_pdf = (original is None and is_scanned_artifact(doc)) or (
        file_path.suffix.lower() == ".pdf" and not file_path.is_file()
        and (doc.is_scanned or doc.text_source == "ocr")
    )
    if missing_pdf:
        result_dir, cached = _read_document_ocr_cache(
            doc, content_blocks=content_blocks, paragraph_pages=paragraph_pages,
        )
        if cached is None:
            raise AppError(
                "SOURCE_FILE_UNAVAILABLE", "原始 PDF 已不存在，且没有通过校验的全文 OCR 缓存",
                409,
            )
        markdown, doc.page_count, pages = cached
        doc.is_scanned = True
    elif not file_path.is_file():
        raise AppError("SOURCE_FILE_UNAVAILABLE", "源文件不存在", 409)
    elif file_path.suffix.lower() == ".pdf":
        from app.services.rag.pdf_pages import PdfIdentityConflict

        with file_path.open("rb") as pdf:
            source_sha256 = hashlib.file_digest(pdf, "sha256").hexdigest()
        if doc.original_sha256 and source_sha256 != doc.original_sha256:
            raise PdfIdentityConflict("Source PDF digest does not match uploaded PDF")
        doc.original_sha256 = source_sha256
        doc.is_scanned, doc.page_count = mineru.detect_scanned_pdf(file_path)
    else:
        doc.is_scanned, doc.page_count = False, None
    if doc.is_scanned:
        if not missing_pdf:
            markdown, result_dir = _ocr_markdown(db, doc, file_path, doc.page_count or 0,
                                                 mineru_token)
            pages = mineru.markdown_page_lookup(
                file_path, result_dir, doc.page_count or 0, content_blocks=content_blocks,
                paragraph_pages=paragraph_pages,
            )
        doc.original_name = original_document_name(doc)
        _set_stage(db, doc, "chunking", "OCR 完成，正在整理原文", 45, ocr_status="done",
                   text_source="ocr", ocr_result_path=str(result_dir), ocr_task_id="local")
        _publish_scanned_sources(
            db, doc, markdown, pages, deepseek_api_key, original_only=original_only,
            chapter_starts=ocr_structure.recover_chapter_starts(
                knowledge_simplify.markdown_paragraphs(markdown), content_blocks,
            ),
            paragraph_pages=paragraph_pages,
        )
    else:
        _set_stage(db, doc, "chunking", "解析完成，正在切片", 40, text_source="native",
                   ocr_status="not_needed")
        chunks, contents = _native_chunks(file_path)
        _publish_source(db, doc, chunks, "original", shared=True, chapter_contents=contents)


def recover_interrupted_ingestions() -> None:
    """报告重启中断，已有发布来源的资料恢复为可用于出题和重建的状态。"""
    with SessionLocal() as db:
        published = or_(
            Document.original_version.is_not(None), Document.simplified_version.is_not(None),
        )
        ocr_running = Document.ocr_status == "running"
        message = "服务重启导致任务中断，请重新解析"
        db.execute(
            update(Document).where(Document.status.in_(("uploaded", *_ACTIVE_INGESTION)))
            .values(
                status=case((published, "ready"), else_="failed"),
                stage=case((published, "服务重启，已保留发布版本"), else_="服务重启，任务已中断"),
                progress=100,
                error_message=message,
                ocr_status=case((ocr_running, "failed"), else_=Document.ocr_status),
                ocr_error=case((ocr_running, message), else_=Document.ocr_error),
            )
        )
        db.commit()
