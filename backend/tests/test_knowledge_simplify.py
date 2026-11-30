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
