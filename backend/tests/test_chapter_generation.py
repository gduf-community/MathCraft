"""Published chapter locations remain usable without a dedicated generation controller."""

import pytest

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
    assert all(
        "附录材料" not in block["text"]
        for material in materials.values() for block in material.original_blocks
    )
