"""Published chapter locations remain usable without a dedicated generation controller."""

import pytest

from app.schemas.question import TemporaryChapterRange
from app.services.rag import chapter_material, material_retrieval
from conftest import create_bank


@pytest.mark.parametrize("missing_chapter", [False, True])
def test_native_publication_keeps_contents_for_whole_book_checks(client, teacher, missing_chapter):
    bank_id = create_bank(client, teacher)["id"]
    contents = "- 第一章 导数\n- 第二章 积分\n"
    if missing_chapter:
        contents += "- 第三章 级数\n"
    source = f"""## 目录

{contents}

## 第一章 导数

导数表示函数在一点的瞬时变化率。

## 第二章 积分

定积分用于计算曲线下的净面积。

## 附录A常用公式

这里的附录材料不属于积分章。
"""
    response = client.post(
        f"/api/banks/{bank_id}/documents", headers=teacher,
        files={"file": ("textbook.md", source.encode("utf-8"), "text/markdown")},
    )
    assert response.status_code == 202, response.text
    scope = material_retrieval.pin_material(bank_id, response.json()["document_id"])
    assert scope.original_version
    catalog, materials = chapter_material.load_snapshot(scope)
    assert catalog.complete is not missing_chapter, catalog.reason
    assert [chapter.title for chapter in catalog.chapters] == ["第一章 导数", "第二章 积分"]
    assert [chapter.order for chapter in catalog.chapters] == [1, 2]
    assert all(
        "附录材料" not in block["text"]
        for material in materials.values() for block in material.original_blocks
    )


def _row(index, text, section=""):
    return {"chunk_id": f"raw-{index}", "chunk_index": index, "paragraph": index + 1,
            "page": index + 1, "section": section, "text": text, "source": "original"}


def _temporary(**changes):
    data = {"bank_id": "bank", "document_id": "doc", "original_version": "v1",
            "title": "第二章 行列式", "start_paragraph": 2, "end_paragraph": 3,
            "start_anchor": "2.1 行列式的定义", "end_anchor": "行列式可按一行展开。",
            "basis": "第二页出现2.1小节，后续第三章标题界定章末。"}
    return TemporaryChapterRange.model_validate({**data, **changes})


def _raw_source():
    return [
        _row(0, "## 第一章 多项式\n多项式由变量和系数组成。"),
        _row(1, "### 2.1 行列式的定义\n行列式是方阵对应的标量。", "第一章 多项式"),
        _row(2, "行列式可按一行展开。", "第一章 多项式"),
        _row(3, "## 第三章 矩阵\n矩阵可以相乘。"),
    ]


def test_recovered_row_section_opens_chapter_without_rewinding_after_explicit_heading():
    rows = [
        _row(0, "- 第一章 多项式\n- 第二章 行列式", "目录"),
        _row(1, "[第2页] 多项式由变量和系数组成。\n"
             "## 第二章 行列式\n行列式是方阵对应的标量。", "第一章 多项式"),
        _row(2, "行列式可按一行展开。", "第二章 行列式"),
        _row(3, "附录的公式不属于行列式章。", "附录A 公式"),
    ]
    spans, _issues = chapter_material._scan_original(rows, None)
    assert [span.title for span in spans] == ["第一章 多项式", "第二章 行列式"]
    first_text = "\n".join(block["text"] for block in spans[0].original)
    second_text = "\n".join(block["text"] for block in spans[1].original)
    assert "多项式由" in first_text and "行列式是" not in first_text
    assert "行列式是" in second_text and "行列式可" in second_text
    assert "附录的公式" not in first_text + second_text


@pytest.mark.parametrize("title", ["第二章 行列式", "行列式"])
def test_temporary_range_recrops_coarse_official_tail_and_rewrites_only_copied_section(
    monkeypatch, title,
):
    rows = _raw_source()
    monkeypatch.setattr(chapter_material.retrieval, "ordered_blocks", lambda *_a, **_kw: rows)
    scope = material_retrieval.MaterialScope("bank", "doc", "v1")
    item = _temporary(title=title)
    catalog, materials = chapter_material.load_snapshot(scope, temporary_chapters=[item])
    assert not catalog.complete
    assert [chapter.title for chapter in catalog.chapters] == [
        "第一章 多项式", title, "第三章 矩阵",
    ]
    temporary = materials[item.reference.id]
    assert [block["paragraph"] for block in temporary.original_blocks] == [2, 3]
    assert {block["section"] for block in temporary.original_blocks} == {item.title}
    assert rows[1]["section"] == "第一章 多项式"
    assert len({block["chunk_id"] for material in materials.values()
                for block in material.original_blocks}) == len(rows)
    first = materials[catalog.chapters[0].id]
    assert [block["paragraph"] for block in first.original_blocks] == [1]
    assert first.original_blocks[-1]["source_boundary"]
    restored = TemporaryChapterRange.model_validate_json(item.model_dump_json())
    assert restored.reference == item.reference
    _, again = chapter_material.load_snapshot(scope, temporary_chapters=[restored])
    assert again[item.reference.id] == temporary


@pytest.mark.parametrize("changes,error", [
    ({"end_paragraph": 5}, "越界"),
    ({"end_paragraph": 4, "end_anchor": "矩阵可以相乘"}, "其他章节"),
    ({"original_version": "v2"}, "固定原文版本"),
    ({"bank_id": "other-bank"}, "授权教材"),
    ({"start_anchor": "没有这个锚点"}, "锚点"),
    ({"start_paragraph": 3, "start_anchor": "行列式可按一行展开。"}, "标题"),
    ({"title": "第一章 行列式"}, "章号"),
])
def test_temporary_range_rejects_unverifiable_boundaries(monkeypatch, changes, error):
    monkeypatch.setattr(chapter_material.retrieval, "ordered_blocks",
                        lambda *_a, **_kw: _raw_source())
    with pytest.raises(ValueError, match=error):
        chapter_material.load_snapshot(material_retrieval.MaterialScope("bank", "doc", "v1"),
                                       temporary_chapters=[_temporary(**changes)])


def test_temporary_ranges_cannot_overlap_and_outline_reads_in_paragraph_order(monkeypatch):
    rows = _raw_source()
    monkeypatch.setattr(chapter_material.retrieval, "ordered_blocks", lambda *_a, **_kw: rows)
    scope = material_retrieval.MaterialScope("bank", "doc", "v1")
    page = chapter_material.read_original_paragraphs(scope, 2, 2)
    assert [row["paragraph"] for row in page["paragraphs"]] == [2, 3]
    assert page["next_paragraph"] == 4 and page["paragraphs"][0]["pages"] == [2]
    with pytest.raises(ValueError, match="重叠"):
        chapter_material.load_snapshot(scope, temporary_chapters=[_temporary(), _temporary()])


def test_temporary_range_protects_section_only_chapter_start(monkeypatch):
    rows = _raw_source()
    rows[1]["section"] = "第三章 矩阵"
    monkeypatch.setattr(chapter_material.retrieval, "ordered_blocks", lambda *_a, **_kw: rows)
    with pytest.raises(ValueError, match="明确章首"):
        chapter_material.load_snapshot(material_retrieval.MaterialScope("bank", "doc", "v1"),
                                       temporary_chapters=[_temporary()])


def test_temporary_first_chapter_replaces_coarse_span_without_claiming_its_tail(monkeypatch):
    rows = _raw_source()
    monkeypatch.setattr(chapter_material.retrieval, "ordered_blocks", lambda *_a, **_kw: rows)
    item = _temporary(title="第一章 多项式", start_paragraph=1, end_paragraph=1,
                      start_anchor="第一章 多项式", end_anchor="多项式由变量和系数组成。")
    catalog, materials = chapter_material.load_snapshot(
        material_retrieval.MaterialScope("bank", "doc", "v1"), temporary_chapters=[item],
    )
    assert not catalog.complete
    assert [chapter.order for chapter in catalog.chapters] == [1, 2]
    assert [chapter.title for chapter in catalog.chapters] == ["第一章 多项式", "第三章 矩阵"]
    assert [block["paragraph"] for material in materials.values()
            for block in material.original_blocks] == [1, 4]


def test_unrelated_existing_duplicate_chapters_do_not_block_temporary_registration(monkeypatch):
    rows = [*_raw_source(), _row(4, "## 第三章 重复标题\n这是重复编号的真实正文。")]
    monkeypatch.setattr(chapter_material.retrieval, "ordered_blocks", lambda *_a, **_kw: rows)
    item = _temporary()
    catalog, materials = chapter_material.load_snapshot(
        material_retrieval.MaterialScope("bank", "doc", "v1"), temporary_chapters=[item],
    )
    assert item.reference.id in materials and not catalog.complete
    assert any("重复章号" in issue for issue in catalog.issues)
