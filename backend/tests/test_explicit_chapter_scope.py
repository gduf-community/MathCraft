"""Regression coverage for numbered chapter requests against a Markdown excerpt."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.schemas.question import QuestionPlan
from app.services.question_planning import finalize_plan, prepare_planning_context
from app.services.rag import chapter_material as material
from app.services.rag.material_retrieval import MaterialScope


class ExplicitChapterTests(unittest.TestCase):
    titles = ("第二章 行列式", "第三章 线性方程组", "第四章 矩阵")

    def test_overlapping_markdown_paths_own_their_body(self):
        rows = []
        previous = ""
        for i, title in enumerate(self.titles):
            path = f"教材 > {title} > 定义"
            for j in range(2):
                body = f"[{path}] {title}的第{j}段正文包含足够长的独立知识点。"
                text = previous[-16:] + "\n" + body if previous else body
                section = self.titles[i + 1] if j and i < 2 else title
                rows.append(dict(chunk_index=len(rows), text=text, section=section))
                previous = text
        spans, issues = material._scan_original(rows, None)
        self.assertEqual([span.title for span in spans], list(self.titles))
        self.assertTrue(issues)  # An excerpt cannot certify a whole book.
        for span in spans:
            for block in span.original:
                for other in set(self.titles) - {span.title}:
                    self.assertNotIn(other, block["text"])
            self.assertEqual(sum("独立知识点" in b["text"] for b in span.original), 2)

    def context(self, message, state):
        ctx = SimpleNamespace(message=message, slot_state=state, check_access=None,
                              session=SimpleNamespace(bank_id="b", document_id="d"),
                              cancel_check=lambda: False)
        catalog = material.ChapterCatalog(tuple(
            material.Chapter(f"ch_{i}", title, i, True, True)
            for i, title in enumerate(self.titles, 2)
        ), ("摘录",))
        with patch.object(material, "load_snapshot", return_value=(catalog, {})):
            return prepare_planning_context(
                ctx, pinned_scope=MaterialScope("b", "d", "v1", "v1"), force_catalog=True,
            )

    def test_explicit_selection_survives_model_omission_and_unrelated_followup(self):
        message = "请按第二章行列式、第三章线性方程组、第四章矩阵出题，允许按知识点创新。"
        facts = self.context(message, {})
        self.assertEqual(facts["requested_chapter_numbers"], [2, 3, 4])
        state = {"question_requirements": {"scope": "知识点"}}
        row = dict(type="single", difficulty="中", count=1)
        plan = QuestionPlan.model_validate(dict(requirements={}, reason="章节练习", allocations=[row]))
        with self.assertRaisesRegex(ValueError, "章节"):
            finalize_plan(state, plan, facts)
        with self.assertRaisesRegex(ValueError, "第3章"):
            finalize_plan(state, plan, {**facts, "catalog": facts["catalog"][::2]})
        bound = QuestionPlan.model_validate(dict(
            requirements={}, reason="章节练习",
            allocations=[dict(row, target_chapter=ref) for ref in facts["catalog"]],
        ))
        self.assertEqual(len(finalize_plan(state, bound, facts).requirements.chapters), 3)
        pending = dict(state, _planning_context=facts, planning_clarification="是否改按知识点？")
        for reply in ("继续", "改按难度排序", "不同意改按知识点", "同意。",
                      "同意，解析改成一种解法。", "同意，就按你建议的范围吗？"):
            self.assertEqual(self.context(reply, pending)["requested_chapter_numbers"], [2, 3, 4])
        self.assertNotIn("requested_chapter_numbers", self.context("就按你建议的范围", pending))
        reply = "同意，就按你建议的范围，解析改成一种解法。"
        self.assertNotIn("requested_chapter_numbers", self.context(reply, pending))
        self.assertEqual(self.context(reply, dict(state, _planning_context=facts))[
            "requested_chapter_numbers"], [2, 3, 4])
        self.assertEqual(self.context("请按第2至4章出题", {})["requested_chapter_numbers"], [2, 3, 4])

    def test_parenthesized_chapter_list_does_not_narrow_whole_book(self):
        message = "依据当前文档的全部章节（第二章行列式、第三章线性方程组、第四章矩阵），每章至少一题。"
        self.assertEqual(material.explicit_chapter_numbers(message), [2, 3, 4])
        self.assertNotIn("requested_chapter_numbers", self.context(message, {}))
