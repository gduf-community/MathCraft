"""Missing OCR chapter headings recover only from bound, unambiguous source evidence."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from app.services import documents, knowledge_simplify, mineru, ocr_structure
from app.services.rag import retrieval
from conftest import create_bank
from test_mineru import _make_pdf


_SOURCE = "\n\n".join((
    "## 目录", "第一章 多项式 …… 1", "§ 1 数域 …… 1",
    "第二章 行列式 …… 3", "§ 1 引言 …… 3",
    "## § 1 数 域", "本章介绍多项式，先讨论数域的四则运算封闭性。",
    "## § 2 一元多项式", "多项式是有限幂和。",
    "## 第二章 行列式", "## § 1 引言", "行列式用于计算面积。",
))


def _cached_structure(tmp_path: Path) -> tuple[Path, Path, dict[str, object]]:
    source = tmp_path / "source.pdf"
    source.write_bytes(_make_pdf(16))
    result = tmp_path / "ocr"
    result.mkdir()
    identity = mineru._cache_identity(source, 16)
    blocks = [
        {"type": "text", "text": "§ 1 数 域", "text_level": 2, "page_idx": 12},
        {"type": "text", "text": "本章介绍多项式，先讨论数域的四则运算封闭性。", "page_idx": 12},
        {"type": "header", "text": "第一章", "page_idx": 12},
        {"type": "header", "text": "多项式", "page_idx": 12},
        {"type": "header", "text": "第一章 多项式", "page_idx": 13},
        {"type": "text", "text": "§ 2 一元多项式", "text_level": 2, "page_idx": 13},
        {"type": "text", "text": "多项式是有限幂和。", "page_idx": 13},
    ]
    content = json.dumps(blocks, ensure_ascii=False).encode("utf-8")
    (result / "content.json").write_bytes(content)
    mineru._publish_markdown(result, _SOURCE, identity, structured_content={
        "path": "content.json", "sha256": hashlib.sha256(content).hexdigest(),
    })
    return source, result, identity


def test_missing_chapter_recovers_from_cached_headers_without_source_pdf(tmp_path: Path) -> None:
    """A cache-only rebuild restores section and page without shifting citation paragraphs."""
    source, result, identity = _cached_structure(tmp_path)
    source.unlink()
    blocks: list[ocr_structure.OcrContentBlock] = []
    cached = mineru.read_cached_without_pdf(
        result, page_count=16, source_sha256=str(identity["source_sha256"]), content_blocks=blocks,
    )
    assert cached is not None
    markdown, _, pages = cached
    starts = ocr_structure.recover_chapter_starts(
        knowledge_simplify.markdown_paragraphs(markdown), blocks,
    )
    assert starts == {6: "第一章 多项式"}
    previous = documents._ordered_markdown_chunks(markdown, pages, ocr=True)
    restored = documents._ordered_markdown_chunks(
        markdown, pages, ocr=True, chapter_starts=starts,
    )
    assert [(c.meta["paragraph"], c.text) for c in restored] == [
        (c.meta["paragraph"], c.text) for c in previous
    ]
    first = next(c for c in restored if c.meta["paragraph"] == 6)
    introduction = next(c for c in restored if c.meta["paragraph"] == 7)
    assert first.meta["section"] == "第一章 多项式 / § 1 数 域"
    assert first.meta["page"] == introduction.meta["page"] == 13
    assert introduction.meta["section"] == first.meta["section"]
    assert restored[-1].meta["section"] == "第二章 行列式 / § 1 引言"
    assert (result / "full.md").read_text(encoding="utf-8") == _SOURCE


@pytest.mark.parametrize("damage", ["unbound", "digest", "outside-page"])
def test_untrusted_header_never_restores_a_chapter(tmp_path: Path, damage: str) -> None:
    """Headers must retain cache identity, content digest and valid physical page bounds."""
    source, result, _ = _cached_structure(tmp_path)
    if damage == "unbound":
        manifest = result / "full.manifest.json"
        metadata = json.loads(manifest.read_bytes())
        metadata.pop("structured_content")
        manifest.write_text(json.dumps(metadata), encoding="utf-8")
    elif damage == "digest":
        (result / "content.json").write_text("[]", encoding="utf-8")
    else:
        content = (result / "content.json").read_bytes().replace(
            b'"page_idx": 12', b'"page_idx": 99',
        )
        (result / "content.json").write_bytes(content)
        mineru._publish_markdown(result, _SOURCE, mineru._cache_identity(source, 16),
                                 structured_content={
                                     "path": "content.json",
                                     "sha256": hashlib.sha256(content).hexdigest(),
                                 })
    blocks: list[ocr_structure.OcrContentBlock] = []
    mineru.markdown_page_lookup(source, result, 16, content_blocks=blocks)
    assert ocr_structure.recover_chapter_starts(
        knowledge_simplify.markdown_paragraphs(_SOURCE), blocks,
    ) == {}


@pytest.mark.parametrize("mismatch", ["title", "body", "ambiguous"])
def test_header_requires_matching_contents_and_unique_adjacent_body(mismatch: str) -> None:
    """A plausible header alone cannot relocate a chapter or choose among duplicate passages."""
    source = _SOURCE
    header = "第一章 多项式" if mismatch != "title" else "第三章 矩阵"
    body = "本章介绍多项式，先讨论数域的四则运算封闭性。"
    if mismatch == "body":
        body = "这段不在原文中。"
    if mismatch == "ambiguous":
        source += "\n\n## § 1 数 域\n\n" + body
    blocks = [
        ocr_structure.OcrContentBlock("header", header, 13),
        ocr_structure.OcrContentBlock("text", "§ 1 数 域", 13, 2),
        ocr_structure.OcrContentBlock("text", body, 13),
    ]
    assert ocr_structure.recover_chapter_starts(
        knowledge_simplify.markdown_paragraphs(source), blocks,
    ) == {}


def test_reprocess_and_simplified_retry_share_restored_chapters_and_reject_old_summary(
    tmp_path, client, teacher, monkeypatch,
):
    """Cache-only original reprocessing and summary retries retain the same chapter evidence."""
    source, template, _ = _cached_structure(tmp_path)
    published = json.loads((template / "full.manifest.json").read_bytes())
    extraction_calls = []
    summaries = []

    def extract(token, file_path, result_dir, on_progress=None, *, cancel_check=None):
        extraction_calls.append(True)
        shutil.copytree(template, result_dir, dirs_exist_ok=True)
        legacy = {key: value for key, value in published.items() if key != "structured_content"}
        (result_dir / "full.manifest.json").write_text(json.dumps(legacy), encoding="utf-8")
        return _SOURCE, result_dir

    def simplify(markdown, *args, source_ranges, chapter_starts=None, **kwargs):
        summaries.append(chapter_starts)
        source_ranges[5] = (7, 7)
        return (
            "# 简化稿\n\n---\n\n## 第一章 多项式\n\n### § 1 数域\n\n数域对四则运算封闭。",
            {},
        )

    monkeypatch.setattr(mineru, "extract_pdf", extract)
    monkeypatch.setattr(knowledge_simplify, "build_simplified_markdown", simplify)
    bank = create_bank(client, teacher)
    response = client.post(
        f"/api/banks/{bank['id']}/documents", headers=teacher,
        files={"file": ("source.pdf", source.read_bytes(), "application/pdf")},
    )
    assert response.status_code == 202
    document_id = response.json()["document_id"]
    url = f"/api/banks/{bank['id']}/documents/{document_id}"
    before = client.get(url, headers=teacher).json()
    assert before["original_version"] and before["simplified_version"]
    assert summaries == [{}]

    result = documents.settings.ocr_path() / document_id
    (result / "full.manifest.json").write_text(json.dumps(published), encoding="utf-8")
    assert client.post(
        url + "/reprocess", headers=teacher, json={"source": "original"},
    ).status_code == 202
    original = client.get(url, headers=teacher).json()
    assert original["original_version"] != before["original_version"]
    assert original["simplified_version"] == before["simplified_version"]
    rows = retrieval.ordered_blocks(
        bank["id"], document_id, source="original", version=original["original_version"],
    )
    first = next(row for row in rows if row["paragraph"] == 6)
    assert first["section"] == "第一章 多项式 / § 1 数 域"
    assert first["page"] == 13

    assert client.post(
        url + "/reprocess", headers=teacher, json={"source": "simplified"},
    ).status_code == 202
    final = client.get(url, headers=teacher).json()
    assert final["original_version"] == original["original_version"]
    assert final["simplified_version"] != before["simplified_version"]
    assert summaries == [{}, {6: "第一章 多项式"}]
    assert extraction_calls == [True]
    summary = retrieval.ordered_blocks(
        bank["id"], document_id, source="simplified", version=final["simplified_version"],
    )[0]
    assert summary["original_source_version"] == original["original_version"]
    assert summary["original_paragraph_start"] == summary["original_paragraph_end"] == 7
    assert summary["original_page_start"] == summary["original_page_end"] == 13
