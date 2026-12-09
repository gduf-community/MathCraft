"""扫描教材简化的章节覆盖回归。"""

import re

import pytest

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


def test_chapter_exercises_end_last_section_without_cutting_nested_content(monkeypatch):
    """章末习题不进入概括或回链，节内标题之后的正文仍被概括。"""
    chapter = "第二章 行列式"
    following_chapter = "第三章 线性方程组"
    first, last, following = "§ 7 克拉默法则", "§ 8 拉普拉斯定理", "§ 1 消元法"
    toc = {"chapters": [
        {"title": chapter, "sections": [
            {"title": first}, {"title": last}, {"title": "习题"}, {"title": "补充题"},
        ]},
        {"title": following_chapter, "sections": [{"title": following}]},
    ]}
    monkeypatch.setattr(simplify, "_chat_json", lambda *args, **kwargs: (toc, {}))
    source = "\n\n".join((
        f"## {chapter}", f"### {first}", "法则条件。",
        f"### {last}", "定理条件。", "#### 复习题", "节内例题。", "定理后续结论。",
        "### 习题", "章末题目。" * 5000, "### 补充题", "章末补充题目。",
        f"## {following_chapter}", f"### {following}", "消元步骤。",
    ))
    expected = {
        first: ("法则条件。",),
        last: ("定理条件。", "定理后续结论。"),
        following: ("消元步骤。",),
    }

    def summarize(messages, **kwargs):
        prompt_body = messages[-1]["content"].split("\n\n正文：\n", 1)[1]
        assert "章末题目" not in prompt_body
        assert "章末补充题目" not in prompt_body
        results = []
        for block in re.split(r"^## 节：", prompt_body, flags=re.M)[1:]:
            title, _, body = block.partition("\n")
            assert all(fact in body for fact in expected[title])
            results.append(f"### {title}\n\n" + " ".join(expected[title]))
        return "\n\n".join(results), {}

    monkeypatch.setattr(simplify, "_chat_text", summarize)
    ranges: dict[int, tuple[int, int]] = {}
    markdown, _ = simplify.build_simplified_markdown(source, source_ranges=ranges)

    assert "定理后续结论。" in markdown
    assert "### 习题" not in markdown
    assert set(ranges.values()) == {(2, 3), (4, 8), (14, 15)}


@pytest.mark.parametrize("last_chapter_has_heading", [False, True])
def test_recovered_chapter_starts_separate_repeated_sections_and_keep_source_ranges(
    monkeypatch, last_chapter_has_heading,
):
    """缺章名且首节同名时，恢复边界隔开各章，清洗空段不改变回链编号。"""
    chapters = ["第一章 多项式", "第二章 行列式", "第三章 线性方程组"]
    title = "§ 1 引言"
    facts = ["多项式有限幂和定义。", "行列式面积计算定义。", "线性方程组消元步骤。"]
    paragraphs = [
        "## 目录\n" + "\n".join(f"{chapter} …… 1\n{title} …… 1" for chapter in chapters),
        "![](before-first.png)", f"## {title}", facts[0], f"## {title}", facts[1],
        "![](before-third.png)",
    ]
    if last_chapter_has_heading:
        paragraphs.append(f"## {chapters[2]}")
    paragraphs.extend([f"## {title}", facts[2]])
    source = "\n\n".join(paragraphs)
    toc = {"chapters": [
        {"title": chapter, "sections": [{"title": title}]} for chapter in chapters
    ]}
    monkeypatch.setattr(simplify, "_chat_json", lambda *args, **kwargs: (toc, {}))

    def summarize(messages, **kwargs):
        prompt_body = messages[-1]["content"].split("\n\n正文：\n", 1)[1]
        assert "……" not in prompt_body
        present = [fact for fact in facts if fact in prompt_body]
        assert len(present) == 1
        return f"### {title}\n\n{present[0]}", {}

    monkeypatch.setattr(simplify, "_chat_text", summarize)
    chapter_starts = {
        3: " 第一章  多项式 ", 5: chapters[1],
        0: chapters[0], len(paragraphs) + 1: chapters[2], True: chapters[0],
        4: "不存在的章名",
    }
    if not last_chapter_has_heading:
        chapter_starts[8] = chapters[2]
    ranges: dict[int, tuple[int, int]] = {}
    markdown, _ = simplify.build_simplified_markdown(
        source, source_ranges=ranges, chapter_starts=chapter_starts,
    )

    output = simplify.markdown_paragraphs(markdown)
    expected_ranges = [(3, 4), (5, 7), (len(paragraphs) - 1, len(paragraphs))]
    for chapter, fact, bounds in zip(chapters, facts, expected_ranges):
        assert f"## {chapter}\n\n### {title}\n\n{fact}" in markdown
        assert ranges[output.index(fact) + 1] == bounds
    assert len(ranges) == 3
    assert simplify.markdown_paragraphs(source) == paragraphs


def test_recovered_chapter_start_ignores_ambiguous_normalized_toc_title():
    """标准化后重名的目录章不能用恢复章名猜测归属。"""
    title = "§ 1 引言"
    toc = {"chapters": [
        {"title": chapter, "sections": [{"title": title}]}
        for chapter in ("第一章 多项式", "第一章  多项式")
    ]}
    corpus = f"\n## {title}\n\n多项式定义。\n\n## {title}\n\n另一章定义。"

    simplify._attach_section_slices(
        toc, corpus, explicit_chapter_starts={1: "第一章 多项式"},
    )

    assert all(chapter["sections"][0]["_slice"] is None for chapter in toc["chapters"])


@pytest.mark.parametrize("starts", [
    {1: "第一章 多项式", 10: "第一章 多项式"},
    {10: "第一章 多项式", 1: "第二章 行列式"},
])
def test_recovered_chapter_starts_reject_conflicting_boundaries(starts):
    """同章多起点或反向章序均明确拒绝，避免生成错误跨章切片。"""
    toc = {"chapters": [
        {"title": chapter, "sections": [{"title": "§ 1 引言"}]}
        for chapter in ("第一章 多项式", "第二章 行列式")
    ]}

    with pytest.raises(simplify.SimplifyContentError, match="explicit"):
        simplify._attach_section_slices(
            toc, "\n## § 1 引言\n\n多项式定义。\n\n## § 1 引言\n\n行列式定义。",
            explicit_chapter_starts=starts,
        )
