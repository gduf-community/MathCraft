"""扫描教材简化的章节覆盖回归。"""

import re

from app.services import knowledge_simplify as simplify


def test_simplify_keeps_end_of_long_section_and_source_order(monkeypatch):
    """长小节的结尾仍进入简化稿，小节保持原书顺序。"""
    chapter = "第一章 函数"
    first = "第一节 函数定义"
    second = "第二节 反函数"
    body = "原文对函数的说明。\n\n" * 2500
    source = (
        f"# 目录\n## {chapter}\n### {first} …… 1\n### {second} …… 2\n\n"
        f"## {chapter}\n\n### {first}\n\n定义标记。\n\n"
        f"{body}步骤标记。\n\n### {second}\n\n结论标记。\n"
    )
    toc = {"chapters": [{"title": chapter, "sections": [{"title": first}, {"title": second}]}]}
    monkeypatch.setattr(simplify, "_chat_json", lambda *args, **kwargs: (toc, {}))

    def summarize(messages, **kwargs):
        prompt_body = messages[-1]["content"].split("\n\n正文：\n", 1)[1]
        results = []
        for block in re.split(r"^## 节：", prompt_body, flags=re.M)[1:]:
            title, _, section_body = block.partition("\n")
            facts = [
                marker for marker in ("定义标记", "步骤标记", "结论标记")
                if marker in section_body
            ]
            if facts:
                results.append(f"### {title}\n\n{'、'.join(facts)}")
        return "\n\n".join(reversed(results)), {}

    monkeypatch.setattr(simplify, "_chat_text", summarize)
    markdown, _ = simplify.build_simplified_markdown(source)
    assert markdown.count(f"### {first}\n") == 1
    assert f"### {first}\n\n定义标记\n\n步骤标记\n\n### {second}\n\n结论标记" in markdown



def test_simplify_locates_chapters_when_ocr_keeps_only_body_section_headings(monkeypatch):
    """正文缺章标题时，目录与各章近邻仍不会串入概括。"""
    sections = {
        "§ 1 数域": "四则封闭标记。",
        "§ 2 一元多项式": "有限幂和标记。",
        "§ 1 引言": "面积计算标记。",
    }
    source = "\n\n".join((
        "## 目录\n第一章 多项式 …… 1\n§ 1 数域 …… 1\n§ 2 一元多项式 …… 2\n"
        "第二章 行列式 …… 3\n§ 1 引言 …… 3",
        *(f"## {title}\n\n{body}" for title, body in sections.items()),
    ))
    toc = {"chapters": [
        {"title": "第一章 多项式", "sections": [
            {"title": "§ 1 数域"}, {"title": "§ 2 一元多项式"},
        ]},
        {"title": "第二章 行列式", "sections": [{"title": "§ 1 引言"}]},
    ]}
    monkeypatch.setattr(simplify, "_chat_json", lambda *args, **kwargs: (toc, {}))

    def summarize(messages, **kwargs):
        prompt_body = messages[-1]["content"].split("\n\n正文：\n", 1)[1]
        results = []
        for block in re.split(r"^## 节：", prompt_body, flags=re.M)[1:]:
            title, _, body = block.partition("\n")
            assert "……" not in body
            assert [fact for fact in sections.values() if fact in body] == [sections[title]]
            results.append(f"### {title}\n\n{sections[title]}")
        return "\n\n".join(results), {}

    monkeypatch.setattr(simplify, "_chat_text", summarize)
    source_ranges: dict[int, tuple[int, int]] = {}
    markdown, _ = simplify.build_simplified_markdown(source, source_ranges=source_ranges)

    assert all(f"### {title}\n\n{body}" in markdown for title, body in sections.items())
    assert set(source_ranges.values()) == {(2, 3), (4, 5), (6, 7)}


def test_missing_ocr_section_preserves_other_linked_summaries(monkeypatch):
    """目录存在但正文缺节时，简化稿仍保留相邻小节的原文定位。"""
    from app.services import documents

    chapter = "第七章 线性变换"
    titles = ["§ 5 对角矩阵", "§ 6 线性变换的值域与核", "§ 7 不变子空间"]
    toc = {"chapters": [{"title": chapter, "sections": [{"title": t} for t in titles]}]}
    monkeypatch.setattr(simplify, "_chat_json", lambda *args, **kwargs: (toc, {}))
    source = (
        f"## 目录\n{chapter} …… 185\n"
        + "\n".join(f"{title} …… {203 + i}" for i, title in enumerate(titles))
        + f"\n\n### {titles[0]}\n\n对角矩阵定义。"
        + f"\n\n### {titles[2]}\n\n不变子空间定义。"
    )

    def summarize(messages, **kwargs):
        assert titles[1] not in messages[-1]["content"]
        return (
            f"### {titles[0]}\n\n对角矩阵定义。\n\n### {titles[2]}\n\n不变子空间定义。",
            {},
        )

    monkeypatch.setattr(simplify, "_chat_text", summarize)
    ranges: dict[int, tuple[int, int]] = {}
    markdown, _ = simplify.build_simplified_markdown(source, source_ranges=ranges)

    assert f"### {titles[1]}\n\n（本节未检索到原文片段）\n\n### {titles[2]}" in markdown
    chunks = documents._simplified_chunks(
        markdown, ranges, documents._ordered_markdown_chunks(source, ocr=True),
        "original-v1", len(simplify.markdown_paragraphs(source)),
    )
    assert [chunk.text for chunk in chunks] == ["对角矩阵定义。", "不变子空间定义。"]
    assert [chunk.meta["original_paragraph_start"] for chunk in chunks] == [2, 4]
