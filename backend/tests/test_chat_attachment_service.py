"""使用真实样例验证对话附件的格式、限制与原件保存。"""

from io import BytesIO

import pymupdf
import pytest
from docx import Document
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from starlette.datastructures import UploadFile

from app.config import settings
from app.services import chat_attachments as attachments
from app.services import mineru
from app.services.parsing import base


@pytest.fixture(autouse=True)
def attachment_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "chat_attachment_dir", str(tmp_path))


def test_mixed_attachments_extract_in_order_and_preserve_originals():
    markdown = "# 公式\r\n\r\n`$x^2$`\r\n".encode()
    docx = BytesIO()
    word = Document()
    word.add_paragraph("正文与公式")
    word.add_table(rows=1, cols=1).cell(0, 0).text = "表格单元格"
    word.save(docx)
    with pymupdf.open() as pdf_document:
        pdf_document.new_page()
        pdf_document.new_page().insert_text((72, 72), "Page two")
        pdf = pdf_document.tobytes()
    image = BytesIO()
    Image.new("RGB", (3, 3)).save(image, format="PNG")
    sources = [
        ("题目.markdown", markdown), ("练习.docx", docx.getvalue()),
        ("索引.pdf", pdf), ("图.png", image.getvalue()),
    ]

    files = [UploadFile(BytesIO(content), filename=name) for name, content in sources]
    with attachments.prepare_attachments(files) as prepared:
        assert [entry.extracted_blocks_json for entry in prepared] == [
            [{"text": markdown.decode()}],
            [{"text": "正文与公式"}, {"text": "表格单元格"}],
            [{"text": "Page two", "page": 2, "pdf_page_count": 2}],
            [],
        ]
        rows = attachments.promote_attachments(prepared, "session_a", "message_a")
        assert [(row.position, row.filename, row.kind) for row in rows] == [
            (0, "题目.markdown", "document"), (1, "练习.docx", "document"),
            (2, "索引.pdf", "document"), (3, "图.png", "image"),
        ]
        for row, (_, content) in zip(rows, sources, strict=True):
            assert attachments.open_path(row.session_id, row.id).read_bytes() == content
        attachments.remove_promoted_files(prepared, "session_a")
        assert all(not attachments.open_path(row.session_id, row.id).exists() for row in rows)


@pytest.mark.parametrize(("name", "content", "code"), [
    ("blank.md", b" \n \t", "attachment_no_text"),
    ("fake.png", b"plain text", "attachment_format"),
    ("broken.pdf", b"%PDF-1.7\nbroken", "attachment_format"),
    ("image.md", b"PNG\r\n\x1a\n\x00", "attachment_format"),
    ("empty.docx", b"", "attachment_empty"),
    ("previous.doc", b"old Word document", "attachment_format"),
    ("../unsafe.md", b"# chapter", "attachment_filename"),
])
def test_invalid_attachment_fails_before_promotion(name, content, code):
    upload = UploadFile(BytesIO(content), filename=name)
    with pytest.raises(attachments.AttachmentError) as error:
        with attachments.prepare_attachments([upload]):
            pytest.fail("The invalid file reached promotion")
    assert error.value.code == code
    assert list((settings.chat_attachment_path() / ".staging").iterdir()) == []


def test_shared_text_budget_marks_truncation_and_rejects_a_later_document():
    source = b"x" * (attachments.MAX_EXTRACTED_CHARS + 1)
    first = UploadFile(BytesIO(source), filename="excerpt.md")
    with attachments.prepare_attachments([first]) as prepared:
        assert prepared[0].truncated
        assert prepared[0].extracted_blocks_json == [{"text": source[:-1].decode()}]
    second = UploadFile(BytesIO(b"more"), filename="later.md")
    with pytest.raises(attachments.AttachmentError, match="later.md"):
        with attachments.prepare_attachments([first, second]):
            pytest.fail("The document without remaining extraction budget was accepted")


def test_failed_promotion_removes_files_already_moved():
    files = [
        UploadFile(BytesIO(b"# first"), filename="first.md"),
        UploadFile(BytesIO(b"# second"), filename="second.md"),
    ]
    with attachments.prepare_attachments(files) as prepared:
        prepared[1].path.unlink()
        with pytest.raises(FileNotFoundError):
            attachments.promote_attachments(prepared, "session_a", "message_a")
        assert not attachments.open_path("session_a", prepared[0].id).exists()


def test_attachment_chunks_keep_chapters_pages_and_original_offsets():
    blocks = [
        {"text": "# 第一章\n" + "前言" * 2500, "page": 2},
        {"text": "# 第二章 积分\n" + "正文" * 2500 + "换元积分唯一结论", "page": 7},
    ]
    chunks = list(attachments.iter_attachment_chunks(blocks))
    assert len(chunks) > 6
    assert all(len(chunk.text) <= 1600 for chunk in chunks)
    for chunk in chunks:
        source = blocks[chunk.block - 1]
        assert chunk.text == source["text"][chunk.start_offset:chunk.end_offset]
        assert chunk.page == source["page"]
    found = attachments.search_attachment_chunks(
        blocks, "换元积分唯一结论", chapter="第二章", start_page=7, end_page=7, count=1,
    )
    assert len(found) == 1
    assert "换元积分唯一结论" in found[0].text
    assert found[0].chapter == "第二章 积分"
    assert found[0].start_offset > 1600
    assert not attachments.search_attachment_chunks(blocks, "积分", start_page=3, end_page=6)


def test_attachment_chunk_search_supports_legacy_markdown_and_block_ranges():
    blocks = [{"text": "# 第一章\n代数\n# 第二章\n积分"}, {"text": "积分续文"}]
    found = attachments.search_attachment_chunks(blocks, chapter="第二章", start_block=2)
    assert [(chunk.block, chunk.chapter, chunk.page) for chunk in found] == [(2, "第二章", None)]
    assert not attachments.search_attachment_chunks(blocks, "不存在的术语")
    with pytest.raises(ValueError):
        attachments.search_attachment_chunks(blocks, start_page=3, end_page=2)


def test_docx_heading_styles_are_available_to_attachment_search():
    stream = BytesIO()
    document = Document()
    document.add_heading("Integration", level=1)
    document.add_paragraph("Substitution target")
    document.save(stream)
    upload = UploadFile(BytesIO(stream.getvalue()), filename="lecture.docx")
    with attachments.prepare_attachments([upload]) as prepared:
        hits = attachments.search_attachment_chunks(
            prepared[0].extracted_blocks_json, "Substitution", chapter="Integration",
        )
    assert len(hits) == 1
    assert hits[0].text == "Substitution target"
    assert hits[0].chapter == "Integration"
    assert hits[0].page is None


def test_chapter_filter_includes_subsections_in_windows_markdown():
    blocks = [{"text": "# 第一章\r\n## 1.1\r\n代数\r\n# 第二章\r\n## 2.1\r\n换元积分"}]
    hits = attachments.search_attachment_chunks(blocks, "换元积分", chapter="第二章")
    assert any("换元积分" in chunk.text for chunk in hits)
    assert all("第一章" not in (chunk.chapter or "") for chunk in hits)
    assert hits[0].chapter == "第二章 / 2.1"


def _png_bytes(size: int) -> bytes:
    def encode(padding: str) -> bytes:
        data = BytesIO()
        metadata = PngInfo()
        metadata.add_text("Padding", padding)
        with Image.new("RGB", (1, 1)) as image:
            image.save(data, format="PNG", pnginfo=metadata)
        return data.getvalue()

    return encode("x" * (size - len(encode(""))))


@pytest.mark.parametrize("extra", [0, 1])
@pytest.mark.parametrize("limit", ["image", "document", "total"])
def test_actual_bytes_at_and_above_size_limits(limit, extra):
    mib = 1024**2
    if limit == "image":
        sizes = [("picture.png", _png_bytes(5 * mib + extra))]
    elif limit == "document":
        sizes = [("text.md", b"x" * (20 * mib + extra))]
    else:
        sizes = [("text.md", b"x" * (20 * mib)), ("picture.png", _png_bytes(5 * mib))]
        if extra:
            sizes.append(("extra.md", b"x"))

    files = [UploadFile(BytesIO(content), filename=name) for name, content in sizes]
    if extra:
        with pytest.raises(attachments.AttachmentError) as error:
            with attachments.prepare_attachments(files):
                pytest.fail("The oversized upload was accepted")
        assert error.value.code == (
            "attachment_total_size" if limit == "total" else "attachment_size"
        )
    else:
        with attachments.prepare_attachments(files) as prepared:
            assert [entry.size_bytes for entry in prepared] == [len(content) for _, content in sizes]


def test_scanned_pdf_uses_configured_ocr_and_reports_unavailable(monkeypatch):
    with pymupdf.open() as document:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 4, 4), False)
        pixmap.clear_with(255)
        page = document.new_page()
        page.insert_image(page.rect, pixmap=pixmap)
        scan = document.tobytes()
    upload = UploadFile(BytesIO(scan), filename="scan.pdf")
    calls = []

    def fake_ocr(token, path, result_dir, *, cancel_check):
        assert token == "fake-ocr-token"
        assert path.read_bytes() == scan
        calls.append(token)
        cancel_check()
        return "## OCR 识别结果", result_dir

    monkeypatch.setattr(mineru, "extract_pdf", fake_ocr)
    monkeypatch.setattr(base, "ocr_engine", base.OCRNotConfigured())
    with attachments.prepare_attachments([upload], "fake-ocr-token") as prepared:
        assert prepared[0].extracted_blocks_json == [{"text": "## OCR 识别结果"}]
    with pytest.raises(attachments.AttachmentError) as error:
        with attachments.prepare_attachments([upload]):
            pytest.fail("The scan should require an OCR configuration")
    assert error.value.code == "attachment_ocr_unavailable"
    assert "scan.pdf" in error.value.message
    assert calls == ["fake-ocr-token"]
