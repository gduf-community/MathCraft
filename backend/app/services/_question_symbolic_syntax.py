"""Pure syntax shared by the verifier and its isolated SymPy worker."""
from __future__ import annotations

import re

_VAR = r"[a-z]"
_IGNORED_LATEX = re.compile(r"\\(?:left|right|quad|qquad)(?![A-Za-z])|\\[,;! ]")
_FULL_WIDTH = str.maketrans({chr(code): chr(code - 0xFEE0) for code in range(0xFF01, 0xFF5F)})
_SUPERSCRIPT = str.maketrans("⁺⁻⁰¹²³⁴⁵⁶⁷⁸⁹", "+-0123456789")


class Unsupported(ValueError):
    """The operation or its full domain is outside the supported grammar."""


def _matrix_latex(match: re.Match[str]) -> str:
    rows = [row.split("&") for row in match[2].split("\\\\")]
    return "[" + ",".join("[" + ",".join(row) + "]" for row in rows) + "]"


def _mixed_number(match: re.Match[str]) -> str:
    whole, numerator, denominator = match.groups()
    prefix = match.string[:match.start()].rstrip()
    if prefix.endswith(("^", "_")):
        return match[0]
    if prefix.endswith((".", "/")) or max(map(len, match.groups())) > 24:
        raise Unsupported
    if not numerator.isdigit() or not denominator.isdigit():
        raise Unsupported
    if not int(whole) or not 0 < int(numerator) < int(denominator):
        raise Unsupported
    return f"({whole}+({numerator}/{denominator}))"


def normalize(text: str) -> str:
    """Normalize the supported LaTeX and Unicode forms to plain notation."""
    text = text.translate(_FULL_WIDTH).strip().removesuffix("。").strip()
    text = re.sub(r"[⁺⁻⁰¹²³⁴⁵⁶⁷⁸⁹]+", lambda m: "^{" + m[0].translate(_SUPERSCRIPT) + "}", text)
    text = re.sub(r"\$\$([^$]+)\$\$|\$([^$]+)\$", lambda m: m[1] or m[2], text)
    text = re.sub(r"\\\((.*?)\\\)|\\\[(.*?)\\\]", lambda m: m[1] or m[2] or "", text)
    text = re.sub(r"\\begin\{([bp]?matrix)\}(.*?)\\end\{\1\}", _matrix_latex, text, flags=re.S)
    text = _IGNORED_LATEX.sub(" ", text)
    text = re.sub(r"\\(?:mathrm|text)\{d\}", "d", text)
    text = re.sub(r"\\(?:cdot|times)(?![A-Za-z])|[×·]", "*", text)
    text = re.sub(r"\\div(?![A-Za-z])|÷", "/", text)
    text = re.sub(r"\\(?:to|rightarrow)(?![A-Za-z])|→", "->", text)
    text = re.sub(r"\\infty(?![A-Za-z])|∞", "oo", text)
    text = re.sub(r"\\(lim|int|pi|sin|cos|exp)(?![A-Za-z])", r"\1", text)
    text = re.sub(r"\\pm(?![A-Za-z])", "±", text)
    text = re.sub(r"\\([{}])", r"\1", text)
    text = text.replace("−", "-").replace("√", "sqrt").replace("π", "pi")
    text = re.sub(r"\\(?:dfrac|tfrac)(?![A-Za-z])", lambda _: r"\frac", text)
    text = re.sub(r"\^\{\s*([+-]?[0-9]+)\s*\}", r"^(\1)", text)
    text = re.sub(
        r"(?<![0-9])([0-9]+)\s*\\frac\s*\{\s*([+-]?[0-9]+)\s*\}\s*"
        r"\{\s*([+-]?[0-9]+)\s*\}",
        _mixed_number, text,
    )
    for _ in range(8):
        changed = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"((\1)/(\2))", text)
        changed = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"sqrt(\1)", changed)
        if changed == text:
            break
        text = changed
    return " ".join(text.split())


_FUNCTION_STEM = re.compile(
    rf"(?:求(?:函数)?\s*)?(?:f\(({_VAR})\)|y)\s*=\s*(.*?)"
    rf"(?:\s*在\s*({_VAR})\s*=\s*(.*?)\s*处)?\s*的(导数(?:值)?|(?:函?数)?值)"
)
_INTEGRAL_STEM = re.compile(
    rf"int\s*(?:_\s*(\{{[^{{}}]+\}}|[0-9])\s*"
    rf"\^\s*(\{{[^{{}}]+\}}|\([+-]?[0-9]+\)|[0-9](?![0-9.])))?\s*(.+?)\s*d\s*({_VAR})"
)
_MATRIX_OPERATIONS = {
    "行列式": "det", "秩": "rank", "逆矩阵": "inverse", "转置": "transpose",
}


def split_arguments(text: str, separators: str = ",") -> list[str]:
    """Split operands outside balanced delimiters."""
    parts = []
    openings = []
    pairs = {")": "(", "]": "[", "}": "{"}
    start = 0
    for index, char in enumerate(text):
        if char in "([{":
            openings.append(char)
        elif char in pairs:
            if not openings or openings.pop() != pairs[char]:
                raise Unsupported
        elif char in separators and not openings:
            parts.append(text[start:index].strip())
            start = index + 1
    if openings:
        raise Unsupported
    parts.append(text[start:].strip())
    if any(not part for part in parts):
        raise Unsupported
    return parts


def parse_stem(stem: str) -> tuple[str, list[str]]:
    """Extract the operation and normalized operands without evaluating any mathematics."""
    text = normalize(stem)
    if match := re.fullmatch(r"下列(?:哪些(?:选项)?|哪一项)是方程\s*(.+?)\s*的(?:实数)?解[?]?", text):
        return "select_roots", [match[1]]
    if match := re.fullmatch(r"select_roots\((.+)\)", text):
        return "select_roots", [match[1]]
    if match := re.fullmatch(r"(?:化简\s*|[Ss]implify\s+)(.+)", text):
        return "simplify", [match[1]]
    if match := _FUNCTION_STEM.fullmatch(text):
        variable, expr, point_variable, point, operation = match.groups()
        if operation == "导数值" and not point:
            raise Unsupported
        if variable is not None and point_variable is not None and variable != point_variable:
            raise Unsupported
        if not point and not operation.startswith("导数"):
            raise Unsupported
        args = [expr, variable or point_variable or "x"]
        if point:
            args.append(point)
        return ("diff" if operation.startswith("导数") else "value"), args
    if match := re.fullmatch(rf"已知\s*f\(({_VAR})\)\s*=\s*(.*?),\s*求\s*f\((.*)\)\s*的值", text):
        return "value", [match[2], match[1], match[3]]
    text = re.sub(r"^(?:计算|求(?:解)?|Calculate\s+|Find\s+)\s*", "", text)
    if match := re.fullmatch(
        r"(diff|value|limit|integral|det|rank|transpose|inverse|matadd|matmul)\((.*)\)", text,
    ):
        return match[1], split_arguments(match[2])
    limit = re.fullmatch(
        rf"lim_\{{\s*({_VAR})\s*->\s*((?:[^{{}}]|\{{[+-]\}})+)\}}\s*(.+)",
        re.sub(r"^极限\s*", "", text),
    )
    if limit:
        point = re.fullmatch(r"(.*?)\s*\^\{?([+-])\}?", limit[2])
        if point:
            return "limit", [limit[3], limit[1], point[1], point[2]]
        return "limit", [limit[3], limit[1], limit[2]]
    integral_text = re.sub(r"^(?:定积分|不定积分|积分)\s*", "", text)
    if match := _INTEGRAL_STEM.fullmatch(integral_text):
        lower, upper, expr, variable = match.groups()
        if (text.startswith("不定积分") and lower is not None
                or text.startswith("定积分") and lower is None):
            raise Unsupported
        bounds = () if lower is None else (lower.strip("{}"), upper.strip("{}"))
        return "integral", [expr, variable, *bounds]
    if match := re.fullmatch(r"矩阵\s*(\[.*\])\s*的(行列式|秩|逆矩阵|转置)", text):
        return _MATRIX_OPERATIONS[match[2]], [match[1]]
    if "=" in text:
        equation = re.sub(r"^(?:方程\s*|solve\s+)", "", text)
        equation = re.sub(r"\s*的(?:实数)?(?:解|解集)$", "", equation)
        return "equation", [equation]
    return "scalar", [re.sub(r"\s*的值$", "", text)]


# Operands have already lost the natural-language wrappers and LaTeX commands.
# Algebraic validity, domain checks and resource limits belong to the worker.
_OPERAND_WORD = re.compile(r"[A-Za-z]+")
_OPERAND_CHARS = re.compile(r"[A-Za-z0-9\s.+*/^()=,\[\]{}\-]+")
_OPERAND_NAMES = {"pi", "sqrt", "sin", "cos", "exp", "oo"}


def may_solve(stem: str) -> bool:
    """Reject residual prose while admitting every token the evaluator can consume."""
    try:
        _, operands = parse_stem(stem)
    except Unsupported:
        return False
    return all(
        _OPERAND_CHARS.fullmatch(operand)
        and all(len(word) == 1 or word in _OPERAND_NAMES for word in _OPERAND_WORD.findall(operand))
        for operand in operands
    )
