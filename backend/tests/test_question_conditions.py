"""Exercise exact solutions and the final-text evidence boundary without external services."""

from copy import deepcopy
from unittest import TestCase

from app.services.question_conditions import verify_conditions


def fact(kind, quote, **fields):
    return {"kind": kind, "quote": quote, **fields}


def solve(rows, target, options=(), extra=""):
    stem = "，".join(row["quote"] for row in [*rows, target]) + "？" + extra
    return verify_conditions(stem, options, {"conditions": rows, "target": target})


class TestQuestionConditions(TestCase):
    def test_signed_mixed_fractions_in_terms_and_options(self):
        target = fact("term", "求第2项的值", index=2)
        for sign in ("", "-", "+"):
            expected = "-3/2" if sign == "-" else "3/2"
            rows = [fact("progression", "等差数列"),
                    fact("term", "首项为$" + sign + r"1\frac{1}{2}$", index=1, value=expected),
                    fact("difference", "公差为0", value=0)]
            options = ("$" + sign + r"1\dfrac{1}{2}$", "11/2", "-11/2")
            result = solve(rows, target, options)
            self.assertEqual((result.status, result.answer, result.indices),
                             ("solved", expected, (0,)))

    def test_invalid_mixed_fractions_do_not_merge_digits(self):
        target = fact("term", "求第2项的值", index=2)
        rows = [fact("progression", "等差数列"),
                fact("sum", "前3项的和为33/2", index=3, value="33/2")]
        self.assertEqual(solve(rows, target, (r"$\frac{11}{2}$",)).status, "solved")
        for option in (r"$1\frac{2}{2}$", r"$1\dfrac{-1}{2}$", r"1$\frac{1}{2}$",
                       r"$1\frac{1}{0}$", r"$1\frac{0}{2}$", r"$1\frac{3}{2}$"):
            self.assertEqual(solve(rows, target, (option,)).status, "unsupported")
        rows[1] = fact("sum", r"$S_{3}=3\frac{1}{2}$", index=3, value="31/2")
        self.assertEqual(solve(rows, target).status, "unsupported")

    def test_theater_and_all_option_interpretations(self):
        stem = ("某剧场呈阶梯式座位排列，从第一排起各排座位数构成等差数列。"
                "已知第 $3$ 排有 $26$ 个座位，第 $8$ 排有 $51$ 个座位。"
                "若某排恰好有 $71$ 个座位，则该排是第几排？（　　）")
        payload = {
            "conditions": [
                fact("progression", "从第一排起各排座位数构成等差数列"),
                fact("term", "第 $3$ 排有 $26$ 个座位", index=3, value=26),
                fact("term", "第 $8$ 排有 $51$ 个座位", index=8, value=51),
            ],
            "target": fact("index_of_term", "若某排恰好有 $71$ 个座位，则该排是第几排", value=71),
        }
        for options, indices in [((), None), (("12",), (0,)),
                                 (("第11排", "第10排", "第12排", "第13排"), (2,))]:
            result = verify_conditions(stem, options, payload)
            self.assertEqual((result.status, result.answer, result.indices), ("solved", "12", indices))
        for options in [("11",), ("12", "12.0")]:
            result = verify_conditions(stem, options, payload)
            self.assertEqual((result.status, result.answer, result.indices), ("invalid_options", "12", None))
        for options in [("12", "6+6"), ("12", "无法确定"), ("12个座位",)]:
            self.assertEqual(verify_conditions(stem, options, payload).status, "unsupported")

        for change in [{"value": 72}, {"kind": "index_of_sum"}, {"unit": "层"}]:
            modified = deepcopy(payload)
            modified["target"].update(change)
            self.assertEqual(verify_conditions(stem, (), modified).status, "unsupported")
        missing = deepcopy(payload)
        missing["conditions"].pop()
        self.assertEqual(verify_conditions(stem, (), missing).status, "unsupported")
        self.assertEqual(verify_conditions(stem + "只考虑奇数排。", (), payload).status, "unsupported")

    def test_finite_stack_last_layer_and_invalid_row_number(self):
        stem = ("某仓库将一批钢管堆成梯形垛：最上层放 $3$ 根，以下每一层都比上一层多 $2$ 根，"
                "最底层放 $21$ 根。已知这批钢管恰好全部堆完，没有剩余也没有不足，"
                "则这堆钢管共有多少层（　　）")
        rows = [fact("term", "最上层放 $3$ 根", index=1, value=3),
                fact("difference", "以下每一层都比上一层多 $2$ 根", value=2),
                fact("last_term", "最底层放 $21$ 根", value=21)]
        target = fact("length", "这堆钢管共有多少层")
        result = verify_conditions(stem, ("9", "10", "11"), {"conditions": rows, "target": target})
        self.assertEqual((result.answer, result.indices), ("10", (1,)))
        for n in [2, 20]:
            rows[-1] = fact("last_term", f"最底层放{n}根", value=n)
            self.assertEqual(solve(rows, target).status, "contradictory")
        rows[-1] = fact("last_term", "最底层放21根", value=21)
        rows.append(fact("limit", "共有8层", value=8))
        self.assertEqual(solve(rows, target).status, "contradictory")

    def test_rational_terms_prefix_sums_and_rank_one_unique_target(self):
        sequence = fact("progression", "等差数列")
        rows = [sequence, fact("sum", r"$S_{3}=\frac{3}{2}$", index=3, value="3/2")]
        term = fact("term", "求第2项的值", index=2)
        self.assertEqual(solve(rows, term).answer, "1/2")
        self.assertEqual(solve(rows, fact("difference", "求公差")).status, "insufficient")
        rows.append(fact("difference", "公差为-1/4", value="-1/4"))
        result = solve(rows, fact("sum", "求前4项的和", index=4), (r"$\frac{3}{2}$",))
        self.assertEqual((result.status, result.answer, result.indices), ("solved", "3/2", (0,)))
        rows.append(fact("term", "首项为1/4", index=1, value="1/4"))
        self.assertEqual(solve(rows, term).status, "contradictory")

    def test_inverse_prefix_sum_two_roots_and_explicit_bound(self):
        rows = [fact("difference", "公差为-2", value=-2),
                fact("term", "首项为3", index=1, value=3)]
        target = fact("index_of_sum", "前几项的和为3", value=3)
        self.assertEqual(solve(rows, target).status, "insufficient")
        rows.append(fact("limit", "共有2项", value=2))
        self.assertEqual(solve(rows, target).answer, "1")
        self.assertEqual(solve(rows, fact("index_of_sum", "前几项的和为5", value=5)).status,
                         "contradictory")

    def test_assumptions_must_come_from_the_stem(self):
        rows = [fact("term", "首项为3", index=1, value=3), fact("difference", "d=2", value=2)]
        target = fact("term", "求第3项的值", index=3)
        self.assertEqual(solve(rows, target).status, "unsupported")
        rows.insert(0, fact("progression", "等差数列"))
        self.assertEqual(solve(rows, target).answer, "7")
        for extra in ["公差还必须为奇数", "只考虑前2项", "或取另一个数列"]:
            self.assertEqual(solve(rows, target, extra=extra).status, "unsupported")
        rows[1]["index"] = 2
        self.assertEqual(solve(rows, target).status, "unsupported")
        rows[1] = fact("sum", "首项为3", index=1, value=3)
        self.assertEqual(solve(rows, target).status, "unsupported")

    def test_latex_sequence_and_abbreviated_quotes(self):
        stem = (r"在等差数列 $\left\{a_{n}\right\}$ 中，已知 $a_{2}=0.25$，"
                r"且 $a_{4}=1.25$，若 $a_{n}=2.25$，求 $n$ 的值。")
        rows = [fact("progression", r"等差数列 $\left\{a_{n}\right\}$"),
                fact("term", "a_{2}=0.25", index=2, value="1/4"),
                fact("term", "a_{4}=1.25", index=4, value="5/4")]
        target = fact("index_of_term", r"$a_{n}=2.25$，求 $n$ 的值", value="9/4")
        payload = {"conditions": rows, "target": target}
        self.assertEqual(verify_conditions(stem, (), payload).answer, "6")
        self.assertEqual(verify_conditions(stem.replace("且", "或者"), (), payload).status,
                         "unsupported")

    def test_chinese_rows_and_different_sum_question(self):
        rows = [fact("progression", "某礼堂内各排的座位数量依次组成一个等差数列"),
                fact("term", "第三排的座位数为18个", index=3, value=18),
                fact("difference", "从第二排起每排比前一排多3个座位", value=3)]
        result = solve(rows, fact("sum", "前十排的座位总数是多少", index=10), ("255个座位",))
        self.assertEqual((result.status, result.indices), ("solved", (0,)))

    def test_sum_over_stated_number_of_layers(self):
        stem = ("某书店把新到的图书在橱窗里堆成阶梯状展示：最上层摆放若干本，"
                "往下每一层都比上一层多摆放相同数量的书，共摆放 $12$ 层。"
                "已知第 $3$ 层摆放 $20$ 本，第 $8$ 层摆放 $45$ 本，则这堆图书的总本数为（　　）")
        rows = [fact("increasing", "每一层都比上一层多摆放相同数量的书"),
                fact("term", "第 $3$ 层摆放 $20$ 本", index=3, value=20),
                fact("term", "第 $8$ 层摆放 $45$ 本", index=8, value=45),
                fact("limit", "共摆放 $12$ 层", value=12)]
        payload = {"conditions": rows, "target": fact("total", "这堆图书的总本数为")}
        result = verify_conditions(stem, ("450本", "445本", "455本"), payload)
        self.assertEqual((result.status, result.answer, result.indices), ("solved", "450", (0,)))
        short = "已知第3层20本、第8层45本、共12层、等差，求总本数。"
        short_rows = [fact("term", "第3层20本", index=3, value=20),
                      fact("term", "第8层45本", index=8, value=45),
                      fact("limit", "共12层", value=12), fact("progression", "等差")]
        self.assertEqual(verify_conditions(short, (), {
            "conditions": short_rows, "target": fact("total", "总本数"),
        }).answer, "450")
        rows[0] = fact("difference", rows[0]["quote"], value=5)
        self.assertEqual(verify_conditions(stem, (), payload).status, "unsupported")

    def test_difference_of_prefix_sums_preserves_both_ranges(self):
        stem = ("某剧场呈扇形阶梯座席，第一排有若干座位，往后每一排都比前一排多相同数目的座位。"
                "已知前 $5$ 排共有 $85$ 个座位，前 $10$ 排共有 $270$ 个座位。"
                r"若把座位数逐排记为数列 $\{a_n\}$，则前 $15$ 排的座位总数比前 $10$ 排的座位总数多（　　）")
        rows = [fact("increasing", "每一排都比前一排多相同数目的座位"),
                fact("sum", "前 $5$ 排共有 $85$ 个座位", index=5, value=85),
                fact("sum", "前 $10$ 排共有 $270$ 个座位", index=10, value=270)]
        quote = "前 $15$ 排的座位总数比前 $10$ 排的座位总数多"
        target = fact("sum_difference", quote, index=15, subtract_index=10)
        result = verify_conditions(stem, ("555", "285个座位"), {"conditions": rows, "target": target})
        self.assertEqual((result.status, result.answer, result.indices), ("solved", "285", (1,)))
        rows_short = [fact("progression", "等差"), fact("sum", "前5排共85座位", index=5, value=85),
                      fact("sum", "前10排共270", index=10, value=270)]
        self.assertEqual(solve(rows_short, fact("sum_difference", "前15排总数减前10排总数",
                                                index=15, subtract_index=10)).answer, "285")
        for wrong in [fact("sum", quote, index=15),
                      fact("sum_difference", quote, index=10, subtract_index=15)]:
            self.assertEqual(verify_conditions(stem, (), {"conditions": rows, "target": wrong}).status,
                             "unsupported")
