"""Regression tests for exact witnesses and conservative proof review fallback."""

import unittest
from unittest.mock import patch

from app.services.question_counterexample import proof_counterexample


class ProofCounterexampleTests(unittest.TestCase):
    def test_witness_reports_exact_values(self) -> None:
        for stem, expected in (
            ("证明：对于任意实数 x，(x+1)^2=x^2+1。", "取 x=1，左边为 4，右边为 2"),
            (r"对任意 $t\in\mathbb{R}$，等式 $(t-1)^{2}=t^{2}-1$ 恒成立。",
             "取 t=0，左边为 1，右边为 -1"),
            (r"求证：\(\forall y\in\mathbb{R},-y^2=y^2\)", "取 y=1，左边为 -1，右边为 1"),
            ("对任意实数 x，x(x-1)=0", None),  # Function-like juxtaposition is outside the grammar.
            ("对任意实数 x，x*(x-1)=0", "取 x=-1，左边为 2，右边为 0"),
        ):
            with self.subTest(stem=stem):
                witness = proof_counterexample(stem)
                if expected is None:
                    self.assertIsNone(witness)
                else:
                    self.assertIn(expected, witness or "")

    def test_no_witness_does_not_certify_a_proof(self) -> None:
        for stem in (
            r"对任意实数 $x$，$(x+1)^2=x^2+2\cdot x+1$。",
            "对任意实数 x，x*(x-1)*(x+1)*(x-2)*(x+2)*(x-3)*(x+3)=0",
        ):
            with self.subTest(stem=stem):
                self.assertIsNone(proof_counterexample(stem))

    def test_domain_conditions_notation_and_resource_limits(self) -> None:
        for stem in (
            "证明：x^2=x", "对任意整数 x，x^2=x", "对任意实数 x∈[0,1]，x^2=x",
            "若 x=1，对任意实数 x，x^2=x", "对任意实数 x，若 x=1，则 x^2=x",
            "对任意实数 x，x^2=x（其中 x=1）", "对任意实数 x，x^2=x 或 x^2≠x",
            "对任意实数 x，x^2=x。再讨论反例", "对任意实数 x，x^2=x=1",
            "对任意实数 x，x+y=0", "对任意实数 x，x/x=0", "对任意实数 x，x^0=2",
            r"对任意实数 x，$\frac{x}{x}=0$", r"对任意实数 x，$\text{若 x=0} x=1$",
            r"对任意实数 x，\(x^2=x\]", r"对任意实数 $x，x^2=x$",
            r"\forallx\in\mathbb{R},x=0", "对任意实数 x，x^{2+1}=1",
            "对任意实数 x，x^12=x", "对任意实数 x，x^2^3=x", "对任意实数 x，x**99999=0",
            "对任意实数 x，((9999^9)^9)^9=x", "对任意实数 x，" + "x+" * 130 + "x=1",
            "对任意实数 x，__import__('os')=x",
        ):
            with self.subTest(stem=stem):
                self.assertIsNone(proof_counterexample(stem))

    def test_review_rejects_only_with_a_witness(self) -> None:
        from app.schemas.question import Question, QuestionType
        from app.services import question_review as review

        question = Question(type=QuestionType.proof, stem="对任意实数 x，x^2=x")
        with patch.object(review, "_ask_answer") as ask, patch.object(
            review, "_symbolic_solve", return_value=(None, None),
        ), patch.object(review, "_accept_candidate", return_value=None) as accept:
            finding = review._check_candidate(question, "", None, None, repaired=False)
            self.assertIsNotNone(finding)
            assert finding is not None
            self.assertIn("x=-1", finding.evidence)
            ask.assert_not_called()
            accept.assert_not_called()

            question.stem = "对任意实数 x，(x+1)^2=x^2+2x+1"
            question.answer = "展开平方即可。"
            ask.return_value.status = review.SolveStatus.SOLVED
            self.assertIsNone(review._check_candidate(question, "", None, None, repaired=False))
            ask.assert_called_once()
            accept.assert_called_once()


if __name__ == "__main__":
    unittest.main()
