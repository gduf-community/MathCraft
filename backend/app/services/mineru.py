"""MinerU OCR 客户端（v4 API）：扫描版 PDF 上传 → 轮询 → 下载 zip → 取 full.md。

限制：文件 ≤ 200 MB，页数 ≤ 200 页（上传前由调用方校验）。
Token 优先取用户配置，默认用 local_secrets 中的系统 Token。
"""
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlsplit
from urllib.request import getproxies, getproxies_environment, proxy_bypass

import httpx
import pymupdf as fitz

from app.config import settings
from app.services.generation_cancellation import check_cancellation, run_checked
from app.services.ocr_structure import OcrContentBlock, locate_paragraph_pages


BASE_URL = "https://mineru.net/api/v4"
MODEL_VERSION = "vlm"
MAX_FILE_MB = 200
MAX_PAGES = 200
POLL_INTERVAL = 5
POLL_TIMEOUT = 600  # 单次轮询上限 10 分钟
_CANCEL_CHECK_INTERVAL = 0.25
# 分片策略：首片固定 15 页用于提取目录，其余按需均分；总片数控制在 20 以内
TOC_PAGES = 15
MAX_PARTS = 16
logger = logging.getLogger("app.mineru")


class MinerUError(RuntimeError):
    """OCR 错误；只允许受限诊断字段进入日志、状态和通知。"""

    def __init__(self, message: str, *, operation: str = "request",
                 provider_code: object = None, http_status: int | None = None,
                 part_index: int | None = None, reason: str = "response",
                 attempts: int | None = None, exception_type: str | None = None) -> None:
        super().__init__(message)
        self.operation = operation if operation in _OPERATIONS else "request"
        self.provider_code = _safe_code(provider_code)
        self.http_status = http_status if type(http_status) is int else None
        self.part_index = part_index if type(part_index) is int and part_index >= 0 else None
        self.reason = reason if reason in _REASONS else "response"
        self.attempts = attempts
        self.exception_type = exception_type

    def diagnostic(self) -> str:
        """返回可公开的诊断，不使用供应商错误原文。"""
        fields = [_OPERATIONS[self.operation], _REASONS[self.reason]]
        if self.part_index is not None:
            fields.append(f"分片 part_{self.part_index:02d}")
        if self.attempts is not None:
            fields.append(f"尝试 {self.attempts} 次")
        if self.exception_type is not None:
            fields.append(f"异常类型 {self.exception_type}")
        if self.http_status is not None:
            fields.append(f"HTTP {self.http_status}")
        if self.provider_code is not None:
            fields.append(f"业务码 {self.provider_code}")
            if self.provider_code in _CODE_REASONS:
                fields.append(_CODE_REASONS[self.provider_code])
        return "OCR 解析失败：" + "；".join(fields)


_OPERATIONS = {
    "request": "MinerU 请求", "submit": "申请上传链接", "upload": "上传文件",
    "poll": "查询任务", "parse": "云端解析", "download": "下载解析结果",
    "result": "读取解析结果", "probe": "连接测试",
}
_REASONS = {
    "response": "服务返回异常", "business": "服务拒绝请求", "task": "任务失败",
    "protocol": "响应格式异常", "timeout": "服务超时", "connection": "网络连接失败",
    "missing": "结果文件缺失",
    "task_retry": "云端返回解析失败，建议稍后重试",
    "credential": "Token 格式错误",
    "proxy_config": "代理地址无效，请检查 MINERU_PROXY_URL",
}
_CODE_REASONS = {
    "A0202": "Token 错误", "A0211": "Token 已过期",
    "-60003": "文件读取失败", "-60004": "空文件",
    "-60005": "文件大小超限", "-60006": "文件页数超限",
    "-60007": "模型服务暂时不可用", "-60008": "文件读取超时",
    "-60009": "任务提交队列已满", "-60010": "解析失败",
    "-60011": "获取有效文件失败", "-60012": "找不到任务",
    "-60013": "无权访问该任务", "-60018": "每日解析任务数量已达上限",
}


def _safe_code(value: object) -> str | None:
    """仅接收 API 定义的短错误码，拒绝任意供应商文本。"""
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and re.fullmatch(r"(?:A[0-9]{4}|-?[0-9]{1,6})", value):
        return value
    return None


@contextmanager
def _at_stage(
    operation: str, part_index: int | None = None, attempts: int | None = None,
) -> Iterator[None]:
    """为网络异常添加本地阶段与片号，保留异常链而不回显 URL。"""
    try:
        yield
    except MinerUError as exc:
        if exc.part_index is None:
            exc.part_index = part_index
        exc.attempts = attempts or exc.attempts
        raise
    except httpx.HTTPError as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        reason = "response"
        if isinstance(exc, httpx.TimeoutException):
            reason = "timeout"
        elif isinstance(exc, httpx.RequestError):
            reason = "connection"
        raise MinerUError("MinerU 网络请求失败", operation=operation, http_status=status,
                          part_index=part_index, reason=reason, attempts=attempts,
                          exception_type=type(exc).__name__) from exc


def detect_scanned_pdf(file_path: Path) -> tuple[bool, int]:
    """判定 PDF 是否为扫描件（无可提取文本层）。返回 (is_scanned, page_count)。"""
    with fitz.open(file_path) as doc:
        pages = [page.get_textpage(flags=fitz.TEXTFLAGS_TEXT).extractText().strip() for page in doc]
    page_count = len(pages)
    if page_count == 0:
        return False, 0
    total_chars = sum(len(t) for t in pages)
    # 全文可提取字符过少，或平均每页低于 30 字符 → 扫描版
    is_scanned = total_chars < 50 or total_chars / page_count < 30
    return is_scanned, page_count


class _WindowsProxyTransport(httpx.HTTPTransport):
    """使用系统代理排除列表决定每个请求的路由。"""

    def __init__(self, proxy: str, direct: httpx.HTTPTransport) -> None:
        super().__init__(proxy=proxy)
        self._direct = direct

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if proxy_bypass(request.url.netloc.decode("ascii")):
            return self._direct.handle_request(request)
        return super().handle_request(request)


def _windows_system_client(timeout: float) -> httpx.Client | None:
    if sys.platform != "win32" or getproxies_environment():
        return None
    proxies = getproxies()
    routes = {
        f"{scheme}://": proxies[scheme]
        for scheme in ("http", "https", "all")
        if proxies.get(scheme)
    }
    if not routes:
        return None
    direct = httpx.HTTPTransport()
    mounts = {
        route: _WindowsProxyTransport(proxy if "://" in proxy else f"http://{proxy}", direct)
        for route, proxy in routes.items()
    }
    return httpx.Client(timeout=timeout, transport=direct, mounts=mounts)


def _http_client(timeout: float, operation: str) -> httpx.Client:
    proxy = settings.mineru_proxy_url.get_secret_value().strip()
    try:
        if proxy:
            parsed = urlsplit(proxy)
            port = parsed.port
            if (
                parsed.scheme not in ("http", "https") or not parsed.hostname
                or port == 0 or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or any(char.isspace() for char in proxy)
            ):
                raise ValueError("invalid proxy origin")
        else:
            windows_client = _windows_system_client(timeout)
            if windows_client is not None:
                return windows_client
        return httpx.Client(timeout=timeout, proxy=proxy or None, trust_env=True)
    except (httpx.InvalidURL, ValueError):
        raise MinerUError(
            "MinerU 代理配置无效", operation=operation, reason="proxy_config",
        ) from None


def ping_token(token: str) -> tuple[bool, str]:
    """只读验证连接及鉴权；找不到探测任务不代表文件解析成功。"""
    try:
        headers = _authorization(token, "probe")
        with _at_stage("probe"), _http_client(30.0, "probe") as client:
            resp = client.get(
                f"{BASE_URL}/extract-results/batch/00000000-0000-0000-0000-000000000000",
                headers=headers,
            )
            _check_code(resp, operation="probe", allow_missing_task=True)
        return True, "MinerU 连接及鉴权通过；未验证实际解析，仍受额度、文件和任务结果影响"
    except MinerUError as exc:
        return False, exc.diagnostic()


def _check_code(resp: httpx.Response, *, operation: str = "request",
                allow_missing_task: bool = False) -> dict:
    """校验 HTTP 与业务状态，拒绝缺失状态及非对象响应。"""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not resp.is_success:
        code = body.get("code") if isinstance(body, dict) else None
        raise MinerUError("MinerU HTTP 请求失败", operation=operation,
                          http_status=resp.status_code, provider_code=code)
    if not isinstance(body, dict):
        raise MinerUError("MinerU 响应不是对象", operation=operation, reason="protocol",
                          http_status=resp.status_code)
    code = body.get("code")
    if allow_missing_task and resp.status_code == 200 and _safe_code(code) == "-60012":
        return {}
    if type(code) is not int or code != 0:
        raise MinerUError("MinerU 业务请求失败", operation=operation,
                          provider_code=code, reason="business", http_status=resp.status_code)
    data = body.get("data")
    if not isinstance(data, dict):
        raise MinerUError("MinerU 缺少数据对象", operation=operation, reason="protocol",
                          http_status=resp.status_code)
    return data


def _authorization(token: str, operation: str = "submit") -> dict[str, str]:
    """在构造请求头前拒绝非 ASCII、空白及控制字符，避免异常泄漏凭据。"""
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        raise MinerUError("MinerU Token 格式错误", operation=operation, reason="credential")
    return {"Authorization": f"Bearer {token}"}


def _batch_request(
    client: httpx.Client, headers: dict[str, str], *,
    files: list[dict] | None = None, batch_id: str = "",
    cancel_check: Callable[[], None] | None = None,
) -> dict:
    """提交或查询批次，并记录异常发生的安全阶段。"""
    operation = "submit" if files is not None else "poll"
    with _at_stage(operation):
        if files is not None:
            response = run_checked(
                cancel_check, client.post, f"{BASE_URL}/file-urls/batch", headers=headers,
                json={
                    "enable_formula": True, "enable_table": True, "language": "ch",
                    "model_version": MODEL_VERSION, "files": files,
                },
            )
        else:
            response = run_checked(
                cancel_check, client.get, f"{BASE_URL}/extract-results/batch/{batch_id}",
                headers=headers,
            )
        data = _check_code(response, operation=operation)
        if files is not None:
            batch = data.get("batch_id")
            urls = data.get("file_urls")
            valid = (
                isinstance(batch, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", batch)
                and isinstance(urls, list) and len(urls) == len(files)
                and all(isinstance(url, str) and url.startswith(("https://", "http://"))
                        for url in urls)
            )
        else:
            results = data.get("extract_result", [])
            valid = isinstance(results, list) and all(isinstance(item, dict) for item in results)
        if not valid:
            raise MinerUError("MinerU 批次字段异常", operation=operation, reason="protocol",
                              http_status=response.status_code)
        return data


def _task_failure(item: dict, part_index: int | None = None) -> MinerUError:
    """任务 err_msg 仅识别已知码，不保存供应商自由文本。"""
    code = _safe_code(item.get("err_code"))
    if code is None:
        # 部分响应只在 err_msg 中给出错误码，白名单以外的正文一律丢弃。
        for known in _CODE_REASONS:
            if re.search(r"(?<![\w-])" + re.escape(known) + r"(?!\w)",
                         str(item.get("err_msg", ""))):
                code = known
                break
    reason = "task"
    if item.get("err_msg") == "parsing failed, please try again later":
        reason = "task_retry"
    return MinerUError("MinerU 云端解析失败", operation="parse", provider_code=code,
                       part_index=part_index, reason=reason)


def _record_batch(result_dir: Path, batch_id: str) -> None:
    """保留最近批次编号供失败后只读核查，不保存上传地址或凭据。"""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", batch_id):
        try:
            result_dir.mkdir(parents=True, exist_ok=True)
            (result_dir / "last_batch_id.txt").write_text(batch_id, encoding="utf-8")
        except OSError as exc:
            # 辅助诊断文件被锁定或只读时，不阻断实际上传与解析。
            logger.warning("MinerU diagnostic persistence failure type=%s "
                           "code=OCR_BATCH_RECORD_UNAVAILABLE", type(exc).__name__)


def _cache_identity(file_path: Path, page_count: int) -> dict[str, object]:
    """绑定源文件内容、OCR 参数和整本页范围，不保存路径或凭据。"""
    digest = hashlib.sha256()
    size = 0
    with file_path.open("rb") as source:
        while data := source.read(1024 * 1024):
            digest.update(data)
            size += len(data)
    return _full_identity(digest.hexdigest(), size, page_count)


def _full_identity(digest: str, size: int, page_count: int) -> dict[str, object]:
    return {
        "version": 1, "source_sha256": digest, "source_bytes": size,
        "page_start": 0, "page_end": page_count, "part_index": None,
        "model_version": MODEL_VERSION, "language": "ch", "is_ocr": True,
        "enable_formula": True, "enable_table": True,
    }


def _read_markdown_cache(
    result_dir: Path, identity: dict[str, object],
    *, manifest_name: str = "full.manifest.json",
) -> tuple[str, Path, dict[str, object]] | None:
    """只信任已发布且内容及来源均匹配的完成清单；中断产物作为缓存未命中。"""
    try:
        manifest_path = result_dir / manifest_name
        if not manifest_path.resolve().is_relative_to(result_dir.resolve()):
            return None
        manifest = json.loads(manifest_path.read_bytes())
        if not isinstance(manifest, dict) or manifest.get("identity") != identity:
            return None
        relative = manifest.get("markdown_path")
        if not isinstance(relative, str):
            return None
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            return None
        md_path = result_dir / path
        if not md_path.resolve().is_relative_to(result_dir.resolve()):
            return None
        content = md_path.read_bytes()
        if (manifest.get("content_bytes") != len(content)
                or manifest.get("content_sha256") != hashlib.sha256(content).hexdigest()):
            return None
        return content.decode("utf-8"), md_path.parent, manifest
    except (OSError, RuntimeError, ValueError):
        return None


def _read_cached_markdown(
    result_dir: Path, identity: dict[str, object],
    *, manifest_name: str = "full.manifest.json",
) -> tuple[str, Path] | None:
    cached = _read_markdown_cache(result_dir, identity, manifest_name=manifest_name)
    return (cached[0], cached[1]) if cached is not None else None


def read_cached_markdown(file_path: Path, result_dir: Path) -> str | None:
    """校验整本 OCR 缓存的完成清单及源 PDF，供入库流程安全复用。"""
    with fitz.open(file_path) as pdf:
        identity = _cache_identity(file_path, pdf.page_count)
    cached = _read_cached_markdown(result_dir, identity)
    return cached[0] if cached is not None else None


def read_cached_without_pdf(
    result_dir: Path, *, page_count: int | None, source_sha256: str | None,
    content_blocks: list[OcrContentBlock] | None = None,
    paragraph_pages: dict[int, tuple[int, int]] | None = None,
) -> tuple[str, int, dict[str, int]] | None:
    """恢复由调用方限定在本文档目录内的整本 OCR 缓存。"""
    try:
        manifest_path = result_dir / "full.manifest.json"
        if manifest_path.resolve() != manifest_path.absolute():
            return None
        manifest = json.loads(manifest_path.read_bytes())
        recorded = manifest["identity"]
        digest = recorded["source_sha256"]
        size = recorded["source_bytes"]
        pages = recorded["page_end"]
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return None
    if (
        not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or source_sha256 is not None and source_sha256 != digest
        or type(size) is not int or size < 1 or size > MAX_FILE_MB * 1024 * 1024
        or type(pages) is not int or not 0 < pages <= MAX_PAGES * MAX_PARTS
        or page_count is not None and page_count != pages
    ):
        return None
    identity = _full_identity(digest, size, pages)
    complete = _read_markdown_cache(result_dir, identity)
    if complete is None:
        return None
    parts = _checked_parts(result_dir, identity, pages, complete)
    if not parts:
        return None
    return complete[0], pages, _page_lookup(
        parts, content_blocks=content_blocks, paragraph_pages=paragraph_pages,
    )


def markdown_page_lookup(
    file_path: Path, result_dir: Path, page_count: int,
    *, content_blocks: list[OcrContentBlock] | None = None,
    paragraph_pages: dict[int, tuple[int, int]] | None = None,
) -> dict[str, int]:
    """返回可核验的一基页号，缺少可信页码的段落仍可使用章节和段落定位。

    旧清单只校验正文，无法将同目录的内容列表绑定到该次 OCR。此时继续复用正文。
    """
    identity = _cache_identity(file_path, page_count)
    complete = _read_markdown_cache(result_dir, identity)
    if complete is None:
        return {}

    return _page_lookup(
        _checked_parts(result_dir, identity, page_count, complete), content_blocks=content_blocks,
        paragraph_pages=paragraph_pages,
    )


_CachedPart = tuple[Path, int, int, str, dict[str, object]]


def _checked_parts(
    result_dir: Path, identity: dict[str, object], page_count: int,
    complete: tuple[str, Path, dict[str, object]],
) -> list[_CachedPart]:
    plan = _plan_parts(page_count)
    parts = []
    for index, (start, end) in enumerate(plan):
        target = result_dir
        cached = complete
        if len(plan) > 1:
            target = result_dir / f"part_{index:02d}"
            if not target.resolve().is_relative_to(result_dir.resolve()):
                return []
            source = identity | {"page_start": start, "page_end": end, "part_index": index}
            cached = _read_markdown_cache(target, source)
            if cached is None:
                return []
        parts.append((target, start, end, cached[0], cached[2]))

    if len(plan) > 1 and "\n\n".join(markdown for _, _, _, markdown, _ in parts) != complete[0]:
        return []
    return parts


def _structured_blocks(
    part: _CachedPart, *, include_unlocated: bool = False,
) -> list[OcrContentBlock]:
    """Read digest-bound blocks, optionally keeping unlocated text as a page-zero barrier."""
    target, start, end, _, manifest = part
    try:
        structured = manifest.get("structured_content")
        if not isinstance(structured, dict):
            return []
        relative = Path(structured["path"])
        if relative.is_absolute() or ".." in relative.parts:
            return []
        sidecar = (target / relative).resolve()
        if not sidecar.is_relative_to(target.resolve()):
            return []
        data = sidecar.read_bytes()
        if hashlib.sha256(data).hexdigest() != structured["sha256"]:
            return []
        items = json.loads(data)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return []
    if not isinstance(items, list):
        return []
    blocks = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text, page = item.get("text"), item.get("page_idx")
        if not isinstance(text, str):
            continue
        absolute_page = start + page + 1 if type(page) is int and 0 <= page < end - start else 0
        if absolute_page == 0 and not include_unlocated:
            continue
        level = item.get("text_level")
        level = level if type(level) is int and 1 <= level <= 6 else None
        kind = item.get("type")
        blocks.append(OcrContentBlock(
            kind if isinstance(kind, str) else "", text, absolute_page, level,
        ))
    return blocks


def _page_lookup(
    parts: list[_CachedPart], *, content_blocks: list[OcrContentBlock] | None = None,
    paragraph_pages: dict[int, tuple[int, int]] | None = None,
) -> dict[str, int]:
    matches: dict[str, set[int]] = {}
    paragraph_offset = 0
    for part in parts:
        _, _, _, markdown, _ = part
        paragraphs = [block.strip() for block in re.split(r"\n[ \t]*\n", markdown.strip())
                      if block.strip()]
        blocks = {" ".join(block.split()) for block in paragraphs}
        structured = _structured_blocks(part, include_unlocated=True)
        if paragraph_pages is not None:
            paragraph_pages.update({
                number + paragraph_offset: bounds
                for number, bounds in locate_paragraph_pages(paragraphs, structured).items()
            })
        paragraph_offset += len(paragraphs)
        structured = [block for block in structured if block.page > 0]
        if content_blocks is not None:
            content_blocks.extend(structured)
        for block in structured:
            key = " ".join(block.markdown.split())
            if key and key in blocks:
                matches.setdefault(key, set()).add(block.page)
    return {text: next(iter(pages)) for text, pages in matches.items() if len(pages) == 1}


def _atomic_write(path: Path, content: bytes) -> None:
    """先将同目录临时文件刷盘，再替换最终文件；失败时清理本次临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _publish_markdown(
    result_dir: Path, markdown: str, identity: dict[str, object],
    relative: Path = Path("full.md"),
    *, manifest_name: str = "full.manifest.json",
    structured_content: dict[str, str] | None = None,
    paragraph_ranges: dict[int, tuple[int, int]] | None = None,
) -> None:
    """先原子发布正文，最后发布完成清单；两次替换间中断会被哈希校验拒绝。"""
    content = markdown.encode("utf-8")
    manifest: dict[str, object] = {
        "identity": identity, "markdown_path": relative.as_posix(),
        "content_bytes": len(content), "content_sha256": hashlib.sha256(content).hexdigest(),
    }
    if structured_content is not None:
        manifest["structured_content"] = structured_content
    if paragraph_ranges is not None:
        manifest["paragraph_ranges"] = paragraph_ranges
        manifest["paragraph_ranges_sha256"] = paragraph_ranges_hash(paragraph_ranges)
    _atomic_write(result_dir / relative, content)
    _atomic_write(result_dir / manifest_name, json.dumps(manifest).encode("utf-8"))


def paragraph_ranges_hash(ranges: dict) -> str:
    """对简化稿段落回链生成与 JSON 字段顺序无关的校验值。"""
    normalized = {str(key): bounds for key, bounds in ranges.items()}
    return hashlib.sha256(json.dumps(normalized, sort_keys=True).encode("utf-8")).hexdigest()


def _wait_with_cancellation(seconds: float, cancel_check: Callable[[], None] | None) -> None:
    if cancel_check is None:
        time.sleep(seconds)
        return
    while seconds > 0:
        check_cancellation(cancel_check)
        interval = min(seconds, _CANCEL_CHECK_INTERVAL)
        time.sleep(interval)
        seconds -= interval
    check_cancellation(cancel_check)


def extract_pdf(
    token: str, file_path: Path, result_dir: Path,
    on_progress: Callable[[int, int], None] | None = None,
    *, cancel_check: Callable[[], None] | None = None,
) -> tuple[str, Path]:
    """完整 OCR 流程：申请上传 URL → PUT 文件 → 轮询 → 下载解压 → 读 full.md。

    返回 (markdown 文本, 结果目录)。超过 MAX_PAGES 的 PDF 自动切分批量识别后合并。
    on_progress(已完成片数, 总片数) 用于向上层汇报切分识别进度。
    cancel_check 可在 HTTP 调用和等待期间的检查点中抛出取消异常。
    """
    check_cancellation(cancel_check)
    if file_path.stat().st_size > MAX_FILE_MB * 1024 * 1024:
        raise MinerUError(f"文件超过 {MAX_FILE_MB} MB 上限")
    with fitz.open(file_path) as doc:
        page_count = doc.page_count
    if page_count > MAX_PAGES:
        return _extract_pdf_in_parts(token, file_path, result_dir, on_progress, cancel_check)

    identity = _cache_identity(file_path, page_count)
    cached = _read_cached_markdown(result_dir, identity)
    check_cancellation(cancel_check)
    if cached is not None:
        return cached

    headers = _authorization(token)
    with _http_client(120.0, "submit") as client:
        # 1. 申请上传链接
        data = _batch_request(
            client, headers, files=[{"name": file_path.name, "is_ocr": True}],
            cancel_check=cancel_check,
        )
        batch_id = data.get("batch_id")
        upload_url = (data.get("file_urls") or [None])[0]
        if not batch_id or not upload_url:
            raise MinerUError("MinerU 缺少上传链接", operation="submit", reason="protocol")
        _record_batch(result_dir, batch_id)

        # 2. PUT 上传文件（预签名 URL，不带鉴权头）
        _upload_part(client, upload_url, file_path, cancel_check=cancel_check)

        # 3. 轮询批次结果
        deadline = time.monotonic() + POLL_TIMEOUT
        result = None
        while time.monotonic() < deadline:
            data = _batch_request(client, headers, batch_id=batch_id, cancel_check=cancel_check)
            results = data.get("extract_result") or []
            if results:
                state = results[0].get("state")
                if state == "done":
                    result = results[0]
                    break
                if state == "failed":
                    raise _task_failure(results[0])
            _wait_with_cancellation(POLL_INTERVAL, cancel_check)
        check_cancellation(cancel_check)
        if result is None:
            raise MinerUError("MinerU 任务超时", operation="poll", reason="timeout")

        zip_url = result.get("full_zip_url")
        if not isinstance(zip_url, str) or not zip_url:
            raise MinerUError("MinerU 未返回结果链接", operation="download", reason="protocol")

        # 4. 下载 zip 并解压
        return _download_part_md(client, zip_url, result_dir, identity, cancel_check=cancel_check)


def _plan_parts(page_count: int) -> list[tuple[int, int]]:
    """分片计划：首片固定前 15 页（用于目录提取），其余按页均分，总片数不超过 MAX_PARTS。

    返回左闭右开区间列表，区间按页码顺序排列。
    """
    if page_count <= MAX_PAGES:
        return [(0, page_count)]
    first_end = min(TOC_PAGES, page_count)
    rest = page_count - first_end
    size = max(30, math.ceil(rest / (MAX_PARTS - 1)))
    plan = [(0, first_end)]
    start = first_end
    while start < page_count:
        plan.append((start, min(start + size, page_count)))
        start += size
    return plan


def _split_pdf(
    file_path: Path, result_dir: Path, plan: list[tuple[int, int]],
    cancel_check: Callable[[], None] | None,
) -> list[Path]:
    """按分片计划切分 PDF，返回分片文件路径列表（顺序与计划一致）。"""
    parts_dir = result_dir / "parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    with fitz.open(file_path) as doc:
        for idx, (start, end) in enumerate(plan):
            check_cancellation(cancel_check)
            part_path = parts_dir / f"part_{idx:02d}.pdf"
            with fitz.open() as part:
                part.insert_pdf(doc, from_page=start, to_page=end - 1)
                part.save(str(part_path))
            parts.append(part_path)
    return parts


def _download_part_md(
    client: httpx.Client, zip_url: str, target_dir: Path, identity: dict[str, object],
    part_index: int | None = None, *, cancel_check: Callable[[], None] | None = None,
) -> tuple[str, Path]:
    """下载单个分片的结果压缩包，解压后返回其 full.md 文本（网络抖动重试三次）。"""
    resp = None
    for attempt in range(3):
        try:
            resp = run_checked(cancel_check, client.get, zip_url)
            resp.raise_for_status()
            break
        except httpx.HTTPError:
            if attempt == 2:
                with _at_stage("download", part_index, attempt + 1):
                    raise
            _wait_with_cancellation(5 * (attempt + 1), cancel_check)
    target_dir.mkdir(parents=True, exist_ok=True)
    assert resp is not None  # 三次均失败时已在上方抛出；成功分支一定持有响应。
    with tempfile.TemporaryDirectory(dir=target_dir) as staging:
        staging_dir = Path(staging)
        try:
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                zf.extractall(staging_dir)
        except zipfile.BadZipFile as exc:
            raise MinerUError("MinerU 结果不是 ZIP", operation="download",
                              part_index=part_index, reason="protocol", attempts=attempt + 1,
                              exception_type=type(exc).__name__) from exc
        md_path = staging_dir / "full.md"
        if not md_path.exists():
            candidates = sorted(staging_dir.rglob("full.md"))
            if not candidates:
                raise MinerUError("MinerU 结果缺少 full.md", operation="result",
                                  part_index=part_index, reason="missing", attempts=attempt + 1)
            md_path = candidates[0]
        markdown = md_path.read_text(encoding="utf-8")
        relative = md_path.relative_to(staging_dir)
        # 保留图片等附件及嵌套目录行为，任何 full.md 都不能由 extractall 直接发布。
        for asset in staging_dir.rglob("*"):
            check_cancellation(cancel_check)
            if asset.is_file() and asset.name not in {"full.md", "full.manifest.json"}:
                _atomic_write(target_dir / asset.relative_to(staging_dir), asset.read_bytes())
        check_cancellation(cancel_check)
        candidates = sorted(md_path.parent.glob("*_content_list.json"))
        structured_content = None
        if len(candidates) == 1:
            asset = candidates[0]
            structured_content = {
                "path": asset.relative_to(staging_dir).as_posix(),
                "sha256": hashlib.sha256(asset.read_bytes()).hexdigest(),
            }
        _publish_markdown(
            target_dir, markdown, identity, relative, structured_content=structured_content,
        )
        return markdown, (target_dir / relative).parent


def _upload_part(
    client: httpx.Client, url: str, part: Path, part_index: int | None = None,
    *, cancel_check: Callable[[], None] | None = None,
) -> None:
    """预签名地址 PUT 上传；存储侧 5xx 视为可重试。"""
    last: Exception | None = None
    for attempt in range(3):
        try:
            with open(part, "rb") as f:
                put = run_checked(cancel_check, client.put, url, content=f.read())
            if put.status_code < 300:
                return
            last = MinerUError("MinerU 上传失败", operation="upload",
                               part_index=part_index, http_status=put.status_code)
            if put.status_code < 500:
                break
        except httpx.HTTPError as exc:
            last = exc
        _wait_with_cancellation(5 * (attempt + 1), cancel_check)
    with _at_stage("upload", part_index, attempt + 1):
        raise last or MinerUError("MinerU 上传失败", operation="upload")


def _extract_pdf_in_parts(
    token: str, file_path: Path, result_dir: Path,
    on_progress: Callable[[int, int], None] | None, cancel_check: Callable[[], None] | None,
) -> tuple[str, Path]:
    """超过 MAX_PAGES 的扫描件：首片 15 页 + 其余分片，同一批次提交并行识别，按序合并。"""
    with fitz.open(file_path) as doc:
        page_count = doc.page_count
    plan = _plan_parts(page_count)
    identity = _cache_identity(file_path, page_count)
    parts = _split_pdf(file_path, result_dir, plan, cancel_check)
    total = len(parts)

    # 断点复用：已完成分片的结果直接读盘，重试不重复消耗 MinerU 额度
    merged: dict[int, str] = {}
    for idx in range(total):
        check_cancellation(cancel_check)
        part_identity = identity | {
            "page_start": plan[idx][0], "page_end": plan[idx][1], "part_index": idx,
        }
        cached = _read_cached_markdown(result_dir / f"part_{idx:02d}", part_identity)
        if cached is not None:
            merged[idx] = cached[0]
    if on_progress:
        on_progress(len(merged), total)

    pending = [idx for idx in range(total) if idx not in merged]
    if pending:
        names = {parts[idx].name: idx for idx in pending}
        headers = _authorization(token)
        with _http_client(180.0, "submit") as client:
            data = _batch_request(
                client, headers, files=[{"name": name, "is_ocr": True} for name in names],
                cancel_check=cancel_check,
            )
            batch_id = data.get("batch_id")
            urls = data.get("file_urls") or []
            if not batch_id or len(urls) != len(pending):
                raise MinerUError("MinerU 缺少上传链接", operation="submit", reason="protocol")
            _record_batch(result_dir, batch_id)
            for idx, url in zip(pending, urls):
                _upload_part(client, url, parts[idx], idx, cancel_check=cancel_check)

            deadline = time.monotonic() + min(3600, max(POLL_TIMEOUT, 240 * len(pending)))
            while time.monotonic() < deadline and len(merged) < total:
                data = _batch_request(
                    client, headers, batch_id=batch_id, cancel_check=cancel_check,
                )
                for item in data.get("extract_result") or []:
                    name = item.get("file_name") or ""
                    idx = names.get(name)
                    if idx is None or idx in merged:
                        continue
                    if item.get("state") == "done":
                        zip_url = item.get("full_zip_url")
                        if not isinstance(zip_url, str) or not zip_url:
                            raise MinerUError("MinerU 缺少结果链接", operation="download",
                                              part_index=idx, reason="protocol")
                        part_identity = identity | {
                            "page_start": plan[idx][0], "page_end": plan[idx][1],
                            "part_index": idx,
                        }
                        merged[idx], _ = _download_part_md(
                            client, zip_url, result_dir / f"part_{idx:02d}", part_identity, idx,
                            cancel_check=cancel_check,
                        )
                        if on_progress:
                            on_progress(len(merged), total)
                    elif item.get("state") == "failed":
                        raise _task_failure(item, idx)
                _wait_with_cancellation(POLL_INTERVAL, cancel_check)
            check_cancellation(cancel_check)
            if len(merged) < total:
                raise MinerUError("MinerU 分片识别超时", operation="poll", reason="timeout")

    merged_md = "\n\n".join(merged[i] for i in range(total))
    check_cancellation(cancel_check)
    _publish_markdown(result_dir, merged_md, identity)
    return merged_md, result_dir
