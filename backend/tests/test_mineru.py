"""通过真实 PDF 与 HTTP 假传输验证 MinerU 分片缓存、错误字段和脱敏出口。"""

import hashlib
import io
import json
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.config import settings
from app.models import Document
from app.services import cache, chat_attachments, mineru
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import vectorstore
from conftest import create_bank


_HTTP_CLIENT = httpx.Client
_FAKE_TOKEN = "fake-mineru-cache-token-only"
_FAKE_BASE_URL = "https://mineru.example.test/api/v4"
_FAKE_PRIVATE_URL = "https://private.example.test/fake-document?signature=fake-signature"
_FAKE_PROVIDER_TEXT = f"Bearer {_FAKE_TOKEN} {_FAKE_PRIVATE_URL} fake-private-response"


def _make_pdf(page_count: int) -> bytes:
    """生成真实空白 PDF，保留扫描检测、页数计算和切分逻辑。"""
    with pymupdf.open() as pdf:
        for _ in range(page_count):
            pdf.new_page()
        return pdf.tobytes()


def _cache_parts(source: Path, result_dir: Path, count: int) -> list[str]:
    """按真实源 PDF 和分片范围发布已完成缓存，包含有效完成清单。"""
    with pymupdf.open(source) as pdf:
        page_count = pdf.page_count
    identity = mineru._cache_identity(source, page_count)
    plan = mineru._plan_parts(page_count)
    contents: list[str] = []
    for index in range(count):
        text = f"# Cached part {index:02d}\n\nFake cached OCR content."
        part_identity = identity | {
            "page_start": plan[index][0], "page_end": plan[index][1], "part_index": index,
        }
        mineru._publish_markdown(result_dir / f"part_{index:02d}", text, part_identity)
        contents.append(text)
    return contents


def _result_markdown(index: int) -> str:
    return f"# Downloaded part {index:02d}\n\nFake newly parsed OCR content."


def _assert_batch_record(result_dir: Path) -> None:
    """仅持久化批次编号，不能写入供应商响应、上传 URL 或凭据。"""
    record = result_dir / "last_batch_id.txt"
    assert record.is_file()
    content = record.read_text(encoding="utf-8")
    assert content == "fake-cache-batch"
    for private in (_FAKE_TOKEN, "https://", "file_urls", "Authorization"):
        assert private not in content


@dataclass
class _MineruServer:
    """假供应商只模拟 HTTP，不替换真实 OCR 服务和错误分类逻辑。"""

    fail_parse: bool = True
    pending_parse: bool = False
    archive_prefix: str = ""
    requests: list[httpx.Request] = field(default_factory=list)
    submitted: list[str] = field(default_factory=list)
    uploads: list[tuple[str, int]] = field(default_factory=list)
    downloaded: list[int] = field(default_factory=list)
    poll_count: int = 0

    def respond(self, request: httpx.Request) -> httpx.Response:
        """模拟申请上传、真实 PDF 上传、轮询失败或成功及 ZIP 下载。"""
        self.requests.append(request)
        if request.method == "POST" and str(request.url) == f"{_FAKE_BASE_URL}/file-urls/batch":
            assert request.headers["Authorization"] == f"Bearer {_FAKE_TOKEN}"
            payload = json.loads(request.content)
            self.submitted = [item["name"] for item in payload["files"]]
            assert all(item["is_ocr"] is True for item in payload["files"])
            return httpx.Response(200, json={"code": 0, "data": {
                "batch_id": "fake-cache-batch",
                "file_urls": [f"https://upload.example.test/{name}" for name in self.submitted],
            }})
        if request.method == "PUT" and request.url.host == "upload.example.test":
            assert "Authorization" not in request.headers
            with pymupdf.open(stream=request.content, filetype="pdf") as pdf:
                self.uploads.append((Path(request.url.path).name, pdf.page_count))
            return httpx.Response(200)
        if request.method == "GET" and str(request.url) == (
            f"{_FAKE_BASE_URL}/extract-results/batch/fake-cache-batch"
        ):
            self.poll_count += 1
            if self.pending_parse:
                items = [{"file_name": name, "state": "running"} for name in self.submitted]
            elif self.fail_parse:
                items = [{
                    "file_name": self.submitted[0], "state": "failed",
                    "err_code": -60007, "err_msg": _FAKE_PROVIDER_TEXT,
                }]
            else:
                # 供应商逆序返回，合并结果仍应按 PDF 原始页序排列。
                items = [{
                    "file_name": name, "state": "done",
                    "full_zip_url": f"https://download.example.test/{Path(name).stem}.zip",
                } for name in reversed(self.submitted)]
            return httpx.Response(200, json={"code": 0, "data": {"extract_result": items}})
        if request.method == "GET" and request.url.host == "download.example.test":
            stem = Path(request.url.path).stem
            index = 0 if stem == "fake-scan" else int(stem.removeprefix("part_"))
            self.downloaded.append(index)
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as result:
                result.writestr(f"{self.archive_prefix}full.md", _result_markdown(index))
                result.writestr(f"{self.archive_prefix}fake_content_list.json", json.dumps([
                    {"type": "text", "text": f"Downloaded part {index:02d}", "text_level": 1,
                     "page_idx": 0},
                    {"type": "text", "text": "Fake newly parsed OCR content.", "page_idx": 0},
                    {"type": "text", "text": "Unknown paragraph.", "page_idx": 0},
                ]))
            return httpx.Response(200, content=archive.getvalue())
        pytest.fail(f"意外的假服务请求：{request.method} {request.url.host} {request.url.path}")


@pytest.fixture
def mineru_server(monkeypatch: pytest.MonkeyPatch) -> _MineruServer:
    """所有 HTTP 经过 MockTransport；配置与凭据全部使用明确假值。"""
    server = _MineruServer()
    transport = httpx.MockTransport(server.respond)

    def make_client(**kwargs: object) -> httpx.Client:
        return _HTTP_CLIENT(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "Client", make_client)
    monkeypatch.setattr(mineru, "BASE_URL", _FAKE_BASE_URL)
    monkeypatch.setattr(mineru, "POLL_INTERVAL", 0)
    return server


@pytest.mark.parametrize("page_count,total_parts", [(201, 8), (322, 12)])
def test_extract_pdf_cached_parts_preserve_failed_part_identity(
    tmp_path: Path, mineru_server: _MineruServer, page_count: int, total_parts: int,
) -> None:
    """复用四个成功缓存后，首个待解析分片的错误仍应指向 part_04。"""
    source = tmp_path / "fake-scan.pdf"
    source.write_bytes(_make_pdf(page_count))
    result_dir = tmp_path / "ocr"
    cached = _cache_parts(source, result_dir, 4)
    progress: list[tuple[int, int]] = []

    with pytest.raises(mineru.MinerUError) as error:
        mineru.extract_pdf(
            _FAKE_TOKEN, source, result_dir, lambda done, total: progress.append((done, total)),
        )

    assert mineru_server.submitted == [f"part_{index:02d}.pdf" for index in range(4, total_parts)]
    assert [name for name, _ in mineru_server.uploads] == mineru_server.submitted
    assert mineru_server.poll_count == 1
    assert mineru_server.downloaded == []
    assert progress == [(4, total_parts)]
    failure = error.value
    assert failure.operation == "parse"
    assert failure.part_index == 4
    assert failure.provider_code == "-60007"
    diagnostic = failure.diagnostic()
    assert "part_04" in diagnostic
    assert "-60007" in diagnostic
    for private in (_FAKE_TOKEN, _FAKE_PRIVATE_URL, "Bearer", "fake-private-response"):
        assert private not in diagnostic + str(failure)
    assert not (result_dir / "full.md").exists()
    _assert_batch_record(result_dir)
    for index, content in enumerate(cached):
        assert (result_dir / f"part_{index:02d}" / "full.md").read_text("utf-8") == content


@pytest.mark.parametrize("page_count,total_parts", [(201, 8), (322, 12)])
def test_extract_pdf_merges_cached_and_downloaded_parts_in_page_order(
    tmp_path: Path, mineru_server: _MineruServer, page_count: int, total_parts: int,
) -> None:
    """只上传缺失分片，逆序返回的 ZIP 与缓存按原页序合并，再次调用完全复用缓存。"""
    source = tmp_path / "fake-scan.pdf"
    source.write_bytes(_make_pdf(page_count))
    result_dir = tmp_path / "ocr"
    cached = _cache_parts(source, result_dir, 4)
    mineru_server.fail_parse = False
    progress: list[tuple[int, int]] = []

    markdown, returned_dir = mineru.extract_pdf(
        _FAKE_TOKEN, source, result_dir, lambda done, total: progress.append((done, total)),
    )

    expected = "\n\n".join(cached + [_result_markdown(i) for i in range(4, total_parts)])
    assert returned_dir == result_dir
    assert markdown == expected
    assert (result_dir / "full.md").read_text("utf-8") == expected
    _assert_batch_record(result_dir)
    assert mineru_server.submitted == [f"part_{index:02d}.pdf" for index in range(4, total_parts)]
    assert [name for name, _ in mineru_server.uploads] == mineru_server.submitted
    expected_uploaded_pages = [30, 30, 30, 6] if page_count == 201 else [30] * 7 + [7]
    assert [pages for _, pages in mineru_server.uploads] == expected_uploaded_pages
    assert mineru_server.downloaded == list(reversed(range(4, total_parts)))
    assert mineru_server.poll_count == 1
    pages = mineru.markdown_page_lookup(source, result_dir, page_count)
    plan = mineru._plan_parts(page_count)
    assert pages["# Downloaded part 04"] == plan[4][0] + 1
    assert "Fake newly parsed OCR content." not in pages
    assert progress == [(done, total_parts) for done in range(4, total_parts + 1)]
    for index, content in enumerate(cached):
        assert (result_dir / f"part_{index:02d}" / "full.md").read_text("utf-8") == content

    requests_before_retry = len(mineru_server.requests)
    assert mineru.extract_pdf(_FAKE_TOKEN, source, result_dir) == (expected, result_dir)
    assert len(mineru_server.requests) == requests_before_retry
    _assert_batch_record(result_dir)

    # A later part can have a valid manifest while the previously merged OCR is still active.
    part_dir = result_dir / "part_04"
    part_manifest = json.loads((part_dir / "full.manifest.json").read_bytes())
    mineru._publish_markdown(
        part_dir, _result_markdown(4) + "\n\nNew OCR output.",
        part_manifest["identity"], structured_content=part_manifest["structured_content"],
    )
    assert mineru.read_cached_markdown(source, result_dir) == expected
    assert mineru.markdown_page_lookup(source, result_dir, page_count) == {}


def test_extract_pdf_single_page_uploads_and_downloads_nested_zip(
    tmp_path: Path, mineru_server: _MineruServer,
) -> None:
    """单文件走真实上传与共享 ZIP 下载逻辑，正确返回压缩包内子目录的 Markdown。"""
    source = tmp_path / "fake-scan.pdf"
    source.write_bytes(_make_pdf(1))
    result_dir = tmp_path / "ocr"
    mineru_server.fail_parse = False
    mineru_server.archive_prefix = "fake-result/"

    markdown, returned_dir = mineru.extract_pdf(_FAKE_TOKEN, source, result_dir)

    assert markdown == _result_markdown(0)
    assert mineru.markdown_page_lookup(source, result_dir, 1) == {
        "# Downloaded part 00": 1,
        "Fake newly parsed OCR content.": 1,
    }
    assert returned_dir == result_dir / "fake-result"
    assert (returned_dir / "full.md").read_text(encoding="utf-8") == markdown
    assert mineru_server.submitted == ["fake-scan.pdf"]
    assert mineru_server.uploads == [("fake-scan.pdf", 1)]
    assert mineru_server.downloaded == [0]
    assert mineru_server.poll_count == 1
    assert [request.method for request in mineru_server.requests] == ["POST", "PUT", "GET", "GET"]
    for request in mineru_server.requests:
        if request.url.host == "mineru.example.test":
            assert request.headers["Authorization"] == f"Bearer {_FAKE_TOKEN}"
        else:
            assert "Authorization" not in request.headers
    _assert_batch_record(result_dir)


def test_historical_ocr_cache_reuses_markdown_without_unbound_page_numbers(
    tmp_path: Path, mineru_server: _MineruServer,
) -> None:
    """旧缓存同目录的内容列表即使匹配正文，也无法证明页码属于该次识别。"""
    source = tmp_path / "fake-scan.pdf"
    source.write_bytes(_make_pdf(2))
    result_dir = tmp_path / "ocr"
    relative = Path("historical-result/full.md")
    markdown = "# Exercises\n\nSolve the equation."
    mineru._publish_markdown(result_dir, markdown, mineru._cache_identity(source, 2), relative)
    sidecar = result_dir / relative.parent / "fake_content_list.json"
    sidecar.write_text(
        json.dumps([{"type": "text", "text": "Solve the equation.", "page_idx": 1}]),
        encoding="utf-8",
    )

    assert mineru.extract_pdf(_FAKE_TOKEN, source, result_dir) == (
        markdown, result_dir / relative.parent,
    )
    assert mineru.markdown_page_lookup(source, result_dir, 2) == {}
    assert mineru_server.requests == []


@pytest.mark.parametrize("damage", ["none", "range", "hash", "full", "upload_hash"])
def test_missing_pdf_requires_validated_full_content_and_parts(tmp_path, monkeypatch, damage):
    """只有完整分片范围、源身份及正文哈希一致时才可离线恢复。"""
    monkeypatch.setattr(mineru, "MAX_PAGES", 15)
    source = tmp_path / "scan.pdf"
    source.write_bytes(_make_pdf(16))
    result_dir = tmp_path / "ocr"
    identity = mineru._cache_identity(source, 16)
    first, second = "第一片：函数定义。", "第二片：求函数的导数。"
    mineru._publish_markdown(
        result_dir / "part_00", first,
        identity | {"page_start": 0, "page_end": 15, "part_index": 0},
    )
    second_dir = result_dir / "part_01"
    sidecar = "[{\"type\":\"text\",\"text\":\"第二片：求函数的导数。\",\"page_idx\":0}]".encode()
    second_dir.mkdir()
    (second_dir / "structured.json").write_bytes(sidecar)
    mineru._publish_markdown(
        second_dir, second,
        identity | {"page_start": 14 if damage == "range" else 15, "page_end": 16, "part_index": 1},
        structured_content={"path": "structured.json", "sha256": hashlib.sha256(sidecar).hexdigest()},
    )
    full = f"{first}\n\n{second}"
    mineru._publish_markdown(result_dir, "不同全文" if damage == "full" else full, identity)
    if damage == "hash":
        (second_dir / "full.md").write_text("第二片：求函数的积分。", encoding="utf-8")
    source.unlink()
    upload_hash = "0" * 64 if damage == "upload_hash" else identity["source_sha256"]
    cached = mineru.read_cached_without_pdf(result_dir, page_count=16, source_sha256=upload_hash)
    assert cached == ((full, 16, {second: 16}) if damage == "none" else None)


@pytest.mark.parametrize(("page_count", "cancel_during_wait"), [(1, False), (1, True), (16, False)])
def test_chat_scan_cancellation_stops_pending_mineru_polling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mineru_server: _MineruServer,
    page_count: int,
    cancel_during_wait: bool,
) -> None:
    """真实扫描附件经假 HTTP 进入 OCR，取消后清理文件并结束本地轮询。"""
    monkeypatch.setattr(settings, "chat_attachment_dir", str(tmp_path))
    monkeypatch.setattr(mineru, "MAX_PAGES", 15)
    monkeypatch.setattr(mineru, "POLL_INTERVAL", 5)
    mineru_server.pending_parse = True
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        if not cancel_during_wait or sleeps or seconds > 0.5:
            pytest.fail(f"OCR polling did not stop promptly after cancellation: {seconds=}")
        sleeps.append(seconds)

    def cancel_check() -> None:
        if mineru_server.poll_count and (not cancel_during_wait or sleeps):
            raise GenerationCanceled

    monkeypatch.setattr(mineru, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleep))
    scan = UploadFile(io.BytesIO(_make_pdf(page_count)), filename="fake-scan.pdf")
    with pytest.raises(GenerationCanceled):
        with chat_attachments.prepare_attachments([scan], _FAKE_TOKEN, cancel_check):
            pytest.fail("The canceled attachment reached promotion")

    assert mineru_server.poll_count == 1
    assert len(mineru_server.uploads) == (2 if page_count > 15 else 1)
    assert mineru_server.downloaded == []
    assert list((tmp_path / ".staging").iterdir()) == []


@pytest.mark.parametrize(
    "status_code,code,expected_provider_code",
    [(403, "A0211", "A0211"), (200, -60018, "-60018")],
    ids=["http-403-expired-token", "http-200-daily-quota"],
)
def test_check_code_preserves_http_and_provider_status(
    status_code: int, code: int | str, expected_provider_code: str,
) -> None:
    """HTTP 状态与供应商业务码同时保留，诊断不能丢失任一维度。"""
    response = httpx.Response(
        status_code, json={"code": code, "msg": _FAKE_PROVIDER_TEXT},
        request=httpx.Request("GET", _FAKE_PRIVATE_URL),
    )

    with pytest.raises(mineru.MinerUError) as error:
        mineru._check_code(response, operation="poll")

    failure = error.value
    assert failure.operation == "poll"
    assert failure.http_status == status_code
    assert failure.provider_code == expected_provider_code
    diagnostic = failure.diagnostic()
    assert f"HTTP {status_code}" in diagnostic
    assert expected_provider_code in diagnostic
    for private in (_FAKE_TOKEN, _FAKE_PRIVATE_URL, "Bearer", "fake-private-response"):
        assert private not in diagnostic + str(failure)


@pytest.mark.parametrize("page_count", [1, 201])
def test_locked_batch_record_does_not_block_ocr(
    tmp_path: Path, mineru_server: _MineruServer, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, page_count: int,
) -> None:
    """辅助诊断文件只读或被锁定时，单文件及分片仍应上传、解析并保存正文。"""
    source = tmp_path / "fake-scan.pdf"
    source.write_bytes(_make_pdf(page_count))
    result_dir = tmp_path / "ocr"
    mineru_server.fail_parse = False
    original_write = Path.write_text

    def write(path: Path, text: str, *, encoding: str | None = None) -> int:
        if path.name == "last_batch_id.txt":
            raise PermissionError(_FAKE_PROVIDER_TEXT)
        return original_write(path, text, encoding=encoding)

    monkeypatch.setattr(Path, "write_text", write)
    markdown, returned_dir = mineru.extract_pdf(_FAKE_TOKEN, source, result_dir)

    assert markdown
    assert returned_dir == result_dir
    assert (result_dir / "full.md").read_text("utf-8") == markdown
    assert mineru_server.uploads
    assert mineru_server.downloaded
    assert "OCR_BATCH_RECORD_UNAVAILABLE" in caplog.text
    for private in (_FAKE_TOKEN, _FAKE_PRIVATE_URL, "Bearer", "fake-private-response"):
        assert private not in caplog.text


@pytest.mark.parametrize(
    "message,expected_reason",
    [
        pytest.param("parsing failed, please try again later", "task_retry", id="exact-message"),
        pytest.param(
            f"parsing failed, please try again later {_FAKE_PROVIDER_TEXT}",
            "task", id="message-with-private-suffix",
        ),
    ],
)
def test_task_failure_retry_message_is_exact_and_does_not_invent_code(
    message: str, expected_reason: str,
) -> None:
    """仅精确已知消息给出安全重试建议；无业务码时不猜码、不回显供应商原文。"""
    failure = mineru._task_failure({"state": "failed", "err_msg": message}, part_index=4)

    assert failure.operation == "parse"
    assert failure.part_index == 4
    assert failure.reason == expected_reason
    assert failure.provider_code is None
    assert failure.http_status is None
    diagnostic = failure.diagnostic()
    assert "part_04" in diagnostic
    if expected_reason == "task_retry":
        assert "稍后重试" in diagnostic
    assert "业务码" not in diagnostic
    for private in (
        "parsing failed", _FAKE_TOKEN, _FAKE_PRIVATE_URL, "Bearer", "fake-private-response",
    ):
        assert private not in diagnostic + str(failure)


def test_document_ingestion_preserves_mineru_error_fields_without_private_text(
    client: TestClient, teacher: dict[str, str], db: Session,
    monkeypatch: pytest.MonkeyPatch, mineru_server: _MineruServer,
    isolated_redis: Redis, caplog: pytest.LogCaptureFixture,
) -> None:
    """真实上传、切分、HTTP 失败和入库流程保留阶段片号业务码，所有出口均脱敏。"""
    monkeypatch.setattr(vectorstore, "delete_document_chunks", lambda *args, **kwargs: None)
    saved = client.put(
        "/api/users/me/model-settings", headers=teacher, json={"mineru_token": _FAKE_TOKEN},
    )
    assert saved.status_code == 200
    bank = create_bank(client, teacher)
    uploaded = client.post(
        f"/api/banks/{bank['id']}/documents", headers=teacher,
        files={"file": ("fake-scan.pdf", _make_pdf(201), "application/pdf")},
    )
    assert uploaded.status_code == 202
    document_id = uploaded.json()["document_id"]
    response = client.get(f"/api/banks/{bank['id']}/documents/{document_id}", headers=teacher)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["ocr_status"] == "failed"
    assert mineru_server.poll_count == 1
    doc = db.get(Document, document_id)
    assert doc is not None
    assert doc.ocr_error
    for diagnostic in (payload["error_message"], doc.ocr_error):
        assert "part_00" in diagnostic
        assert "-60007" in diagnostic
        assert "云端解析" in diagnostic
    notices = client.get("/api/notifications", headers=teacher)
    assert notices.status_code == 200
    assert notices.json()["items"]
    cached = isolated_redis.hgetall(cache.PREFIX_INGEST_TASK.format(document_id=document_id))
    assert cached
    exposed = response.text + doc.ocr_error + notices.text + json.dumps(cached) + caplog.text
    for private in (_FAKE_TOKEN, _FAKE_PRIVATE_URL, "Bearer", "fake-private-response"):
        assert private not in exposed
    assert "code=OCR_RESPONSE" in caplog.text
