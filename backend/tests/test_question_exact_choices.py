"""Final-form verification and abstention for numeric linear algebra choices."""

import unittest

from app.services.question_exact_choices import verify_linear_algebra_choices

QUERY = "，下列结论中正确的是（　　）"
MATRIX = r"已知矩阵 $B=\begin{bmatrix}0&\frac{1}{3}\\1.5&-2\end{bmatrix}$"
OPTIONS = (r"$\det B=-1/2$", "$r(B)=1$", "$B$ 可逆", "$|B|>0$")


class ExactChoicesTest(unittest.TestCase):
    def test_pivot_swap_and_rational_determinant(self):
        for order, indices in ((OPTIONS, (0, 2)), (OPTIONS[::-1], (1, 3))):
            result = verify_linear_algebra_choices(MATRIX + QUERY, order)
            assert result and result.true_option_indices == indices
            self.assertEqual(len(result.evidence), len(order))
            self.assertIn("-1/2", result.evidence[order.index(OPTIONS[0])])

    def test_explicit_determinant_and_no_true_options(self):
        stem = r"设 $D=\begin{vmatrix}1&2&3\\2&4&6\\3&1&0\end{vmatrix}$" + QUERY
        for options, expected in ((("D=0", "D≤0", "D>0"), (0, 1)),
                                  (("D=1", "D<0"), ())):
            result = verify_linear_algebra_choices(stem, options)
            assert result and result.true_option_indices == expected

    def test_system_solution_count_and_substitution(self):
        for second, expected in ((r"2x+2y=2", (0, 1, 4)),
                                 (r"2x+2y=3", (2,)), (r"x-y=1", (1, 3))):
            stem = r"已知线性方程组 $\begin{cases}x+y=1\\" + second + r"\end{cases}$" + QUERY
            options = ("该方程组有无穷多组解", "y=0，x=1 是方程组的一个解",
                       "方程组无解", "方程组有唯一解", "增广矩阵的秩等于1")
            result = verify_linear_algebra_choices(stem, options)
            assert result and result.true_option_indices == expected

    def test_entire_stem_and_every_option_required(self):
        for stem, options in (
            (MATRIX + "，另设实数参数 t" + QUERY, OPTIONS),
            (MATRIX + QUERY.replace("正确", "不正确"), OPTIONS),
            (MATRIX.replace("-2", "t") + QUERY, OPTIONS),
            (MATRIX.replace("1.5&-2", "1.5") + QUERY, OPTIONS),
            (MATRIX.replace("1.5", "1/0") + QUERY, OPTIONS),
            (MATRIX.replace("1.5", "1234567") + QUERY, OPTIONS),
            (MATRIX.replace("1.5", "1&2&3&4&5&6") + QUERY, OPTIONS),
            (MATRIX + QUERY, (*OPTIONS[:-1], "若 B 可逆，则其特征值均为正")),
            (MATRIX + QUERY, (*OPTIONS[:-1], "r(B)=2 且 B 正定")),
            (MATRIX + QUERY, (*OPTIONS[:-1], "r(B)=1 0")),
            (MATRIX + QUERY, (*OPTIONS[:-1], "|A|=0")),
            (r"设方程组\begin{cases}x+y=3\\xy=2\end{cases}" + QUERY, ("方程组有解", "方程组无解")),
            (r"设方程组\begin{cases}1/2x=1\end{cases}" + QUERY, ("方程组有解", "方程组无解")),
            (r"设方程组\begin{cases}x+y=3\end{cases}" + QUERY, ("方程组有解", "x=1 是方程组的解")),
            (r"设A=\begin{pmatrix}1&2\end{pmatrix}" + QUERY, ("r(A)=1", "A不可逆")),
        ):
            with self.subTest(stem=stem, options=options):
                self.assertIsNone(verify_linear_algebra_choices(stem, options))
