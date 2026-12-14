"""校验、提取和保存用户对话附件。"""

import base64
import logging
import os
import re
import shutil
import warnings
from binascii import Error as Base64Error
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from zipfile import BadZipFile, ZipFile

from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.config import settings
from app.db import SessionLocal
from app.models import ChatAttachment
from app.models.base import new_id
from app.models.chat import ChatAttachmentKind

MAX_ATTACHMENTS = 4
MAX_IMAGE_BYTES = 5 * 1024**2
MAX_DOCUMENT_BYTES = 20 * 1024**2
MAX_TOTAL_BYTES = 25 * 1024**2
MAX_EXTRACTED_CHARS = 150_000
_MAX_DOCX_EXPANDED_BYTES = 100 * 1024**2
_MAX_DOCX_ENTRIES = 8_000
_MAX_STAGING_AGE_SECONDS = 86_400
_IO_CHUNK_BYTES = 1024**2
_MARKDOWN_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
_IMAGE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
_IMAGE_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
_MIME_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    **{suffix: mime for mime, suffix in _IMAGE_SUFFIXES.items()},
    ".jpeg": "image/jpeg",
}
logger = logging.getLogger(__name__)
_CHAPTER_HEADING = re.compile(
    r"(?m)^[ \t]*(?:#{1,6}[ \t]+[^\r\n]+|"
    r"第[零〇一二三四五六七八九十百千万\d]+[章节篇部][^\r\n]*|"
    r"(?:Chapter|Section)[ \t]+[\dIVXLC]+[^\r\n]*)\r?$", re.IGNORECASE,
)
_CHUNK_CHARS = 1600
_CHUNK_OVERLAP = 160


@dataclass(frozen=True, slots=True)
class AttachmentChunk:
    """可回读的附件分片；偏移对应已保存原片段，页码只采用提取时的记录。"""

    block: int
    start_offset: int
    end_offset: int
    text: str
    page: int | None
    chapter: str | None


def iter_attachment_chunks(
    blocks: Sequence[Mapping[str, object]],
) -> Iterable[AttachmentChunk]:
    """按章节和有重叠的窗口切分已提取文本，兼容未分片的历史附件。"""
    chapter: str | None = None
    chapter_stack: dict[int, str] = {}
    for number, block in enumerate(blocks, 1):
        body = block.get("text")
        if not isinstance(body, str) or not body.strip():
            continue
        saved_chapter = block.get("chapter")
        if isinstance(saved_chapter, str) and saved_chapter.strip():
            chapter = saved_chapter.strip()[:200]
        page = block.get("page")
        page = page if type(page) is int and page >= 1 else None
        headings = list(_CHAPTER_HEADING.finditer(body))
        boundaries = sorted({0, len(body), *(match.start() for match in headings)})
        titles = {match.start(): match.group().strip() for match in headings}
        for left, right in zip(boundaries, boundaries[1:]):
            heading = titles.get(left)
            if heading:
                depth = len(heading) - len(heading.lstrip("#")) if heading.startswith("#") else (
                    2 if re.match(r"(?:第.+节|Section\b)", heading, re.IGNORECASE) else 1
                )
                chapter_stack = {level: title for level, title in chapter_stack.items()
                                 if level < depth}
                chapter_stack[depth] = heading.lstrip("#").strip()[:200]
                chapter = " / ".join(chapter_stack.values())[:200]
            start = left
            while start < right:
                end = min(start + _CHUNK_CHARS, right)
                yield AttachmentChunk(number, start, end, body[start:end], page, chapter)
                if end == right:
                    break
                start = end - _CHUNK_OVERLAP


def search_attachment_chunks(
    blocks: Sequence[Mapping[str, object]], query: str = "", *, chapter: str | None = None,
    start_page: int | None = None, end_page: int | None = None,
    start_block: int | None = None, count: int = 5,
) -> list[AttachmentChunk]:
    """在提取结果中检索章节、页码及原片段，返回有界且可定位的真实文本。"""
    if not 1 <= count <= 8 or (start_block is not None and start_block < 1):
        raise ValueError("片段从 1 计，每次返回 1 至 8 个分片")
    if ((start_page is not None and start_page < 1)
            or (end_page is not None and (start_page is None or end_page < start_page))):
        raise ValueError("页码须为正数且范围顺序有效")
    folded = query.strip().casefold()
    words = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", folded)
    terms: set[str] = set()
    for word in words:
        if re.fullmatch(r"[\u3400-\u9fff]+", word) and len(word) > 2:
            terms.update(word[index:index + 2] for index in range(len(word) - 1))
        else:
            terms.add(word)
    terms = set(sorted(terms)[:128])
    ranked: list[tuple[int, AttachmentChunk]] = []
    for chunk in iter_attachment_chunks(blocks):
        if chapter and chapter.casefold() not in (chunk.chapter or "").casefold():
            continue
        if start_page is not None and (
            chunk.page is None or not start_page <= chunk.page <= (end_page or start_page)
        ):
            continue
        if start_block is not None and chunk.block < start_block:
            continue
        body = chunk.text.casefold()
        title = (chunk.chapter or "").casefold()
        score = sum(1 for term in terms if term in body)
        score += sum(3 for term in terms if term in title)
        if folded and folded in body:
            score += 20
        if folded and not score:
            continue
        ranked.append((score, chunk))
    ranked.sort(key=lambda item: (-item[0], item[1].block, item[1].start_offset))
    return [chunk for _, chunk in ranked[:count]]


class AttachmentError(ValueError):
    """可向客户端报告的附件错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class AttachmentInput:
    """已经解码的旧版 JSON 图片。"""

    filename: str
    data: bytes


@dataclass(frozen=True, slots=True)
class PreparedAttachment:
    """在准备上下文内可用的原件及其提取结果。"""

    id: str
    path: Path
    filename: str
    kind: ChatAttachmentKind
    mime_type: str
    size_bytes: int
    extracted_blocks_json: list[dict[str, str | int]]
    truncated: bool


def legacy_image_inputs(images: Sequence[str]) -> list[AttachmentInput]:
    """解码兼容入口的 data URL，并给图片分配显示文件名。"""
    if len(images) > MAX_ATTACHMENTS:
        raise AttachmentError("attachment_count", "一条消息最多添加 4 个附件")
    files: list[AttachmentInput] = []
    for index, value in enumerate(images, start=1):
        header, _, payload = value.partition(",")
        mime_type, _, encoding = header.removeprefix("data:").partition(";")
        suffix = _IMAGE_SUFFIXES.get(mime_type)
        if not header.startswith("data:") or encoding != "base64" or suffix is None:
            raise AttachmentError("attachment_format", f"第 {index} 张图片的 data URL 格式无效")
        if len(payload) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
            raise AttachmentError("attachment_size", f"第 {index} 张图片超过 5 MiB")
        try:
            data = base64.b64decode(payload, validate=True)
        except Base64Error as exc:
            raise AttachmentError("attachment_format", f"第 {index} 张图片编码无效") from exc
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise AttachmentError("attachment_size", f"第 {index} 张图片为空或超过 5 MiB")
        files.append(AttachmentInput(f"image-{index}{suffix}", data))
    return files


def _source_details(file: UploadFile | AttachmentInput) -> tuple[str, str, ChatAttachmentKind]:
    filename = file.filename or ""
    if (
        not filename or len(filename) > 255 or "/" in filename or "\\" in filename
        or any(ord(char) < 32 or ord(char) == 127 for char in filename)
    ):
        raise AttachmentError("attachment_filename", "附件文件名无效")
    suffix = Path(filename).suffix.lower()
    if suffix == ".doc":
        raise AttachmentError("attachment_format", f"「{filename}」请转换为 DOCX 后重新上传")
    if suffix not in _MIME_TYPES:
        raise AttachmentError("attachment_format", f"「{filename}」的附件格式不受支持")
    kind: ChatAttachmentKind = "image" if suffix in _IMAGE_FORMATS else "document"
    return filename, suffix, kind


def _stage_file(
    file: UploadFile | AttachmentInput, path: Path, filename: str, kind: ChatAttachmentKind,
    remaining: int, cancel_check: Callable[[], None],
) -> int:
    maximum = MAX_IMAGE_BYTES if kind == "image" else MAX_DOCUMENT_BYTES
    source = BytesIO(file.data) if isinstance(file, AttachmentInput) else file.file
    source.seek(0)
    size = 0
    with path.open("xb") as target:
        while True:
            cancel_check()
            chunk = source.read(min(_IO_CHUNK_BYTES, min(maximum, remaining) + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > maximum:
                size_limit = maximum // 1024**2
                raise AttachmentError("attachment_size", f"「{filename}」超过 {size_limit} MiB")
            if size > remaining:
                raise AttachmentError("attachment_total_size", f"「{filename}」使附件合计超过 25 MiB")
            target.write(chunk)
    if not size:
        raise AttachmentError("attachment_empty", f"「{filename}」为空文件")
    return size


def _verify_image(path: Path, suffix: str, filename: str, *, legacy: bool) -> None:
    from PIL import Image

    image_format = _IMAGE_FORMATS[suffix]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            if not legacy:
                with Image.open(path, formats=[image_format]) as image:
                    image.verify()
            with Image.open(path, formats=[image_format]) as image:
                image.load()
    except (
        Image.DecompressionBombError, Image.DecompressionBombWarning,
        OSError, SyntaxError, ValueError,
    ) as exc:
        raise AttachmentError(
            "attachment_format", f"「{filename}」不是有效的 {image_format} 图片",
        ) from exc


def _pdf_blocks(
    path: Path, filename: str, mineru_token: str, cancel_check: Callable[[], None],
) -> Generator[dict[str, str | int], None, None]:
    import pymupdf

    pdf_bytes = path.read_bytes()
    if not pdf_bytes[:1024].lstrip().startswith(b"%PDF-"):
        raise AttachmentError("attachment_format", f"「{filename}」不是有效的 PDF")
    has_text = False
    try:
        document = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except RuntimeError as exc:
        raise AttachmentError("attachment_format", f"「{filename}」不是有效的 PDF") from exc
    with document:
        if not document.is_pdf or not document.page_count:
            raise AttachmentError("attachment_format", f"「{filename}」不是有效的 PDF")
        if document.needs_pass:
            raise AttachmentError("attachment_format", f"「{filename}」已加密，请解密后重新上传")
        for index in range(document.page_count):
            cancel_check()
            try:
                page = document.load_page(index)
                page_text = page.get_textpage(flags=pymupdf.TEXTFLAGS_TEXT).extractText().strip()
            except RuntimeError as exc:
                raise AttachmentError("attachment_format", f"「{filename}」的 PDF 页面无法读取") from exc
            if page_text:
                block: dict[str, str | int] = {"text": page_text, "page": index + 1}
                if not has_text:
                    block["pdf_page_count"] = document.page_count
                has_text = True
                yield block
    if has_text:
        return

    if mineru_token:
        from app.services import mineru

        try:
            markdown, _ = mineru.extract_pdf(
                mineru_token, path, path.with_suffix(".ocr"), cancel_check=cancel_check,
            )
        except mineru.MinerUError as exc:
            raise AttachmentError(
                "attachment_ocr_failed", f"「{filename}」的扫描件 OCR 识别失败",
            ) from exc
        cancel_check()
        if markdown.strip():
            yield {"text": markdown}
        return

    from app.services.parsing import base

    if isinstance(base.ocr_engine, base.OCRNotConfigured):
        raise AttachmentError(
            "attachment_ocr_unavailable", f"「{filename}」无文本层，当前没有可用的 OCR",
        )
    try:
        pages = base.ocr_engine.recognize(path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise AttachmentError("attachment_ocr_failed", f"「{filename}」的扫描件 OCR 识别失败") from exc
    for page_number, page_text in enumerate(pages, start=1):
        cancel_check()
        if page_text.strip():
            yield {"text": page_text, "page": page_number}


def _docx_blocks(path: Path, filename: str) -> Generator[dict[str, str | int], None, None]:
    from docx import Document

    from app.services.parsing.docx import DocxParser

    with ZipFile(path) as archive:
        entries = archive.infolist()
        if (
            len(entries) > _MAX_DOCX_ENTRIES
            or sum(entry.file_size for entry in entries) > _MAX_DOCX_EXPANDED_BYTES
        ):
            raise AttachmentError("attachment_size", f"「{filename}」的 DOCX 解压内容超过处理限制")
        if "[Content_Types].xml" not in archive.namelist():
            raise AttachmentError("attachment_format", f"「{filename}」不是有效的 DOCX")
    try:
        blocks = DocxParser().parse(path)
        headings = {}
        for paragraph in Document(str(path)).paragraphs:
            if paragraph.style is not None and (match := re.fullmatch(
                r"(?:Heading|标题)\s*(\d+)", paragraph.style.name or "", re.IGNORECASE,
            )):
                headings[paragraph.text.strip()] = int(match[1])
    except RuntimeError as exc:
        raise AttachmentError("attachment_format", f"「{filename}」不是有效的 DOCX") from exc
    chapter = ""
    chapter_stack: dict[int, str] = {}
    for block in blocks:
        if block.text in headings:
            depth = headings[block.text]
            chapter_stack = {level: title for level, title in chapter_stack.items() if level < depth}
            chapter_stack[depth] = block.text[:200]
            chapter = " / ".join(chapter_stack.values())[:200]
        yield {"text": block.text, **({"chapter": chapter} if chapter else {})}


def _extract_document(
    path: Path, suffix: str, filename: str, mineru_token: str, cancel_check: Callable[[], None],
) -> Generator[dict[str, str | int], None, None]:
    from lxml.etree import LxmlError

    try:
        if suffix == ".pdf":
            yield from _pdf_blocks(path, filename, mineru_token, cancel_check)
        elif suffix == ".docx":
            yield from _docx_blocks(path, filename)
        else:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                markdown = stream.read()
            if _MARKDOWN_CONTROL.search(markdown):
                raise AttachmentError("attachment_format", f"「{filename}」包含无效的 Markdown 字符")
            if markdown.strip():
                yield {"text": markdown}
    except AttachmentError:
        raise
    except (BadZipFile, KeyError, LxmlError, OSError, ValueError) as exc:
        raise AttachmentError("attachment_format", f"「{filename}」格式无效或无法读取") from exc


def _take_blocks(
    blocks: Generator[dict[str, str | int], None, None],
    filename: str,
    remaining: int,
    cancel_check: Callable[[], None],
) -> tuple[list[dict[str, str | int]], int, bool]:
    if remaining == 0:
        raise AttachmentError("attachment_text_limit", f"提取额度不足，无法保留「{filename}」的文字")
    extracted: list[dict[str, str | int]] = []
    with closing(blocks):
        for block in blocks:
            cancel_check()
            content = str(block["text"])
            if len(content) > remaining:
                preview = content[:remaining]
                if preview.strip():
                    extracted.append({**block, "text": preview})
                if not extracted:
                    raise AttachmentError(
                        "attachment_text_limit", f"提取额度不足，无法保留「{filename}」的文字",
                    )
                return extracted, 0, True
            extracted.append(block)
            remaining -= len(content)
    if not extracted:
        raise AttachmentError("attachment_no_text", f"「{filename}」没有可用文本")
    return extracted, remaining, False


@contextmanager
def prepare_attachments(
    files: Sequence[UploadFile | AttachmentInput],
    mineru_token: str = "",
    cancel_check: Callable[[], None] | None = None,
) -> Generator[list[PreparedAttachment], None, None]:
    """按序暂存、校验并提取附件，退出时清理准备目录。"""
    if len(files) > MAX_ATTACHMENTS:
        raise AttachmentError("attachment_count", "一条消息最多添加 4 个附件")
    if not files:
        yield []
        return

    def checkpoint() -> None:
        if cancel_check is not None:
            cancel_check()

    staging = _storage_root() / ".staging"
    if staging.resolve() != staging:
        raise OSError("Invalid chat attachment staging directory")
    staging.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=staging) as directory:
        prepared: list[PreparedAttachment] = []
        remaining_bytes = MAX_TOTAL_BYTES
        remaining_chars = MAX_EXTRACTED_CHARS
        for index, file in enumerate(files):
            filename, suffix, kind = _source_details(file)
            path = Path(directory) / f"{index}{suffix}"
            size = _stage_file(file, path, filename, kind, remaining_bytes, checkpoint)
            remaining_bytes -= size
            prepared.append(PreparedAttachment(
                new_id("att"), path, filename, kind, _MIME_TYPES[suffix], size, [], False,
            ))
        validated: list[PreparedAttachment] = []
        for file, entry in zip(files, prepared, strict=True):
            checkpoint()
            suffix = entry.path.suffix
            if entry.kind == "image":
                _verify_image(
                    entry.path, suffix, entry.filename, legacy=isinstance(file, AttachmentInput),
                )
                validated.append(entry)
                continue
            extracted, remaining_chars, truncated = _take_blocks(
                _extract_document(entry.path, suffix, entry.filename, mineru_token, checkpoint),
                entry.filename, remaining_chars, checkpoint,
            )
            validated.append(replace(entry, extracted_blocks_json=extracted, truncated=truncated))
        checkpoint()
        yield validated


def _storage_root() -> Path:
    return settings.chat_attachment_path().resolve()


def _safe_child(directory: Path, identifier: str) -> Path:
    if not _SAFE_ID.fullmatch(identifier):
        raise ValueError("Invalid chat attachment identifier")
    path = directory / os.path.basename(identifier)
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Invalid chat attachment path")
    return path


def open_path(session_id: str, attachment_id: str) -> Path:
    """返回已授权附件原件的受限绝对路径。"""
    return _safe_child(_safe_child(_storage_root(), session_id), attachment_id)


def promote_attachments(
    prepared: Sequence[PreparedAttachment], session_id: str, message_id: str,
) -> list[ChatAttachment]:
    """在调用方持有数据库写锁时移动原件，并返回待保存的行。"""
    rows: list[ChatAttachment] = []
    try:
        for position, entry in enumerate(prepared):
            attachment_id = entry.id
            target = open_path(session_id, attachment_id)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise FileExistsError("Chat attachment ID already in use")
            row = ChatAttachment(
                id=attachment_id,
                session_id=session_id,
                message_id=message_id,
                position=position,
                kind=entry.kind,
                filename=entry.filename,
                mime_type=entry.mime_type,
                size_bytes=entry.size_bytes,
                storage_path=f"{session_id}/{attachment_id}",
                extracted_blocks_json=entry.extracted_blocks_json,
                truncated=entry.truncated,
            )
            entry.path.rename(target)
            rows.append(row)
    except (OSError, ValueError):
        cleanup_attachments(rows)
        raise
    return rows


def cleanup_attachments(rows: Sequence[ChatAttachment]) -> None:
    """数据库写入失败后清理已移动的原件，失败项留给启动回收。"""
    for row in rows:
        _remove_attachment_file(row.session_id, row.id)


def remove_promoted_files(prepared: Sequence[PreparedAttachment], session_id: str) -> None:
    """清理本次准备的原件，供数据库确认消息未提交后回滚。"""
    for entry in prepared:
        if not entry.path.exists():
            _remove_attachment_file(session_id, entry.id)


def _remove_attachment_file(session_id: str, attachment_id: str) -> None:
    try:
        open_path(session_id, attachment_id).unlink(missing_ok=True)
    except (OSError, ValueError):
        logger.warning("Could not remove uncommitted chat attachment %s", attachment_id)


def remove_session_files(session_id: str) -> None:
    """会话删除提交后清理对应附件目录。"""
    directory = _safe_child(_storage_root(), session_id)
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        pass


def recover_orphan_files() -> None:
    """启动时回收没有数据库记录的原件及过期的准备目录。"""
    root = _storage_root()
    if not root.is_dir():
        return
    with SessionLocal() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        for directory in root.iterdir():
            if (
                not _SAFE_ID.fullmatch(directory.name) or directory.resolve() != directory
                or not directory.is_dir()
            ):
                continue
            attached_ids = set(db.scalars(
                select(ChatAttachment.id).where(ChatAttachment.session_id == directory.name)
            ))
            for path in directory.iterdir():
                if path.name not in attached_ids and (path.is_file() or path.is_symlink()):
                    path.unlink(missing_ok=True)
            if not any(directory.iterdir()):
                directory.rmdir()

    staging = root / ".staging"
    if staging.resolve() == staging and staging.is_dir():
        cutoff = time() - _MAX_STAGING_AGE_SECONDS
        for directory in staging.iterdir():
            if directory.resolve() == directory and directory.is_dir():
                try:
                    if directory.stat().st_mtime < cutoff:
                        shutil.rmtree(directory)
                except FileNotFoundError:
                    pass


def load_named_message_images(
    db: Session, session_id: str, message_id: str, ids: set[str] | None = None,
) -> list[tuple[str, str]]:
    """按上传顺序返回本轮图片的原始文件名和 data URL。"""
    rows = db.scalars(select(ChatAttachment).where(
        ChatAttachment.session_id == session_id,
        ChatAttachment.message_id == message_id,
        ChatAttachment.kind == "image",
    ).order_by(ChatAttachment.position))
    return [
        (row.filename, f"data:{row.mime_type};base64,"
         + base64.b64encode(open_path(row.session_id, row.id).read_bytes()).decode("ascii"))
        for row in rows if ids is None or row.id in ids
    ]


def load_message_images(db: Session, session_id: str, message_id: str) -> list[str]:
    """按上传顺序从本轮原件重建多模态图片。"""
    return [url for _, url in load_named_message_images(db, session_id, message_id)]
