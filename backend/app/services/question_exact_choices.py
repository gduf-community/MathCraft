"""Exact multiple-choice verification for bounded, explicit linear algebra problems."""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass
from fractions import Fraction

_INT = r"[0-9]{1,6}"
_UNSIGNED = rf"(?:\\frac\{{{_INT}\}}\{{{_INT}\}}|{_INT}(?:/{_INT}|\.[0-9]{{1,6}})?)"
_NUMBER = rf"[+-]?{_UNSIGNED}"
_QUERY = (
    r"(?:则\s*)?(?:下列|以下)\s*(?:说法|结论|选项|判断)(?:中)?\s*"
    r"(?:正确|成立)的(?:是|有)(?:\s*[（(]\s*[）)])?\s*[。？?：:]?"
)
_MATRIX = re.compile(
    r"(?:设|给定|已知)?\s*(?P<kind>矩阵|行列式)?\s*(?P<name>[A-Z])\s*=\s*"
    r"\\begin\{(?P<env>pmatrix|bmatrix|vmatrix)\}(?P<body>.*?)\\end\{(?P=env)\}",
    re.DOTALL,
)
_SYSTEM = re.compile(
    r"(?:设|给定|已知)?\s*(?:线性)?方程组\s*[:：]?\s*"
    r"\\begin\{cases\}(.*?)\\end\{cases\}", re.DOTALL,
)
_RELATIONS = {"=": operator.eq, "≠": operator.ne, ">": operator.gt, "<": operator.lt,
              "≥": operator.ge, "≤": operator.le}


@dataclass(frozen=True, slots=True)
class ExactChoiceResult:
    """Zero-based true indices and independently computed evidence for every option."""

    true_option_indices: tuple[int, ...]
    evidence: tuple[str, ...]


def _plain(text: str) -> str:
    # Keep token boundaries when removing paired inline math delimiters.
    text = re.sub(r"\$([^$]+)\$", r" \1 ", text)
    text = re.sub(r"\\\(((?:(?!\\[()]).)*)\\\)", r" \1 ", text, flags=re.DOTALL)
    return text.replace("−", "-").strip()


def _number(text: str) -> Fraction:
    if not re.fullmatch(_NUMBER, text):
        raise ValueError
    frac = re.fullmatch(rf"([+-]?)\\frac\{{({_INT})\}}\{{({_INT})\}}", text)
    if frac:
        return Fraction(int(frac[1] + frac[2]), int(frac[3]))
    return Fraction(text)


def _rank_det(rows: list[list[Fraction]]) -> tuple[int, Fraction | None]:
    """Eliminate over the rationals; signed pivot product gives the square determinant."""
    work = [row.copy() for row in rows]
    rank = 0
    product = Fraction(1)
    width = len(work[0])
    for col in range(width):
        pivot = next((i for i in range(rank, len(work)) if work[i][col]), None)
        if pivot is None:
            continue
        if pivot != rank:
            work[rank], work[pivot] = work[pivot], work[rank]
            product = -product
        basis = work[rank]
        product *= basis[col]
        for row in work[rank + 1:]:
            factor = row[col] / basis[col]
            for j in range(col, width):
                row[j] -= factor * basis[j]
        rank += 1
    det = product if rank == width else Fraction(0)
    return rank, det if width == len(work) else None


def _equations(body: str) -> tuple[list[list[Fraction]], list[Fraction], list[str]]:
    lines = body.strip().split(r"\\")
    if not 1 <= len(lines) <= 5:
        raise ValueError
    equations: list[dict[str, Fraction]] = []
    rhs: list[Fraction] = []
    term = re.compile(rf"\s*([+-]?)\s*({_UNSIGNED})?\s*([xyz])")
    for line in lines:
        left, sep, right = line.strip().partition("=")
        if not sep:
            raise ValueError
        rhs.append(_number(right.strip()))
        terms: dict[str, Fraction] = {}
        pos = 0
        left = left.strip()
        while pos < len(left):
            part = term.match(left, pos)
            if not part or (pos and not part[1]):
                raise ValueError
            if "/" in (part[2] or ""):
                # A slash followed by juxtaposition, e.g. 1/2x, has ambiguous grouping.
                raise ValueError
            variable = part[3]
            coefficient = _number(part[2] or "1")
            terms[variable] = terms.get(variable, Fraction(0)) + (
                -coefficient if part[1] == "-" else coefficient
            )
            pos = part.end()
        if not terms:
            raise ValueError
        equations.append(terms)
    names = sorted(set().union(*(row.keys() for row in equations)))
    rows = [[row.get(var, Fraction(0)) for var in names] for row in equations]
    return rows, rhs, names


@dataclass
class _Facts:
    quantities: dict[str, Fraction]
    statements: dict[str, bool]
    basis: str
    system: tuple[list[list[Fraction]], list[Fraction], list[str]] | None = None


def _facts(declaration: str) -> _Facts:
    quantities: dict[str, Fraction] = {}
    statements: dict[str, bool] = {}
    matrix = _MATRIX.fullmatch(declaration)
    if matrix:
        name, env = matrix["name"], matrix["env"]
        is_det = env == "vmatrix"
        if matrix["kind"] and matrix["kind"] != ("行列式" if is_det else "矩阵"):
            raise ValueError
        lines = [line.split("&") for line in matrix["body"].split(r"\\")]
        width = len(lines[0])
        if not (1 <= len(lines) <= 5 and 1 <= width <= 5 and
                all(len(line) == width for line in lines)):
            raise ValueError
        rows = [[_number(cell.strip()) for cell in line] for line in lines]
        rank, det = _rank_det(rows)
        if is_det:
            if det is None:
                raise ValueError
            return _Facts({name: det}, {}, f"{name}={det}")
        for form in (f"r({name})", f"rank({name})", f"{name}的秩"):
            quantities[form] = Fraction(rank)
        basis = f"rank({name})={rank}"
        if det is not None:
            for form in (f"det({name})", f"det{name}", f"|{name}|", f"{name}的行列式"):
                quantities[form] = det
            statements[f"{name}可逆"] = bool(det)
            statements[f"{name}不可逆"] = not det
            basis += f"，det({name})={det}"
        return _Facts(quantities, statements, basis)

    system = _SYSTEM.fullmatch(declaration)
    if not system:
        raise ValueError
    rows, rhs, names = _equations(system[1])
    rank, _ = _rank_det(rows)
    augmented, _ = _rank_det([row + [b] for row, b in zip(rows, rhs)])
    consistent = rank == augmented
    quantities["系数矩阵的秩"] = Fraction(rank)
    quantities["增广矩阵的秩"] = Fraction(augmented)
    statements = {
        "方程组无解": not consistent, "方程组有解": consistent,
        "方程组有唯一解": consistent and rank == len(names),
        "方程组有无穷多解": consistent and rank < len(names),
        "方程组有无穷多组解": consistent and rank < len(names),
    }
    basis = f"未知数 {','.join(names)}，系数秩 {rank}，增广秩 {augmented}"
    return _Facts(quantities, statements, basis, (rows, rhs, names))


def _evaluate(text: str, facts: _Facts) -> tuple[bool, str]:
    text = _plain(text).removesuffix("。").strip()
    assignment = re.fullmatch(r"(.+?)\s*是(?:该)?方程组的(?:一个)?解", text)
    if assignment and facts.system is not None:
        rows, rhs, names = facts.system
        values: dict[str, Fraction] = {}
        for item in re.split(r"[,，]", assignment[1]):
            pair = re.fullmatch(rf"\s*([xyz])\s*=\s*({_NUMBER})\s*", item)
            if not pair or pair[1] in values:
                raise ValueError
            values[pair[1]] = _number(pair[2])
        if set(values) != set(names):
            raise ValueError
        actual = [sum(a * values[name] for a, name in zip(row, names)) for row in rows]
        truth = actual == rhs
        return truth, f"代入各行得 {', '.join(map(str, actual))}，右端为 {', '.join(map(str, rhs))}"
    for latex, symbol in ((r"\\det\b", "det"), (r"\\(?:ne|neq)\b", "≠"),
                          (r"\\(?:ge|geq)\b", "≥"), (r"\\(?:le|leq)\b", "≤"),
                          (r"\\operatorname\{rank\}", "rank")):
        text = re.sub(latex, symbol, text)
    text = text.removeprefix("该")
    text = re.sub(r"\bdet\s+([A-Z])\b", r"det\1", text)
    # Only ignore whitespace beside brackets, bars or Chinese prose.
    text = re.sub(r"(?<=[()|\u4e00-\u9fff])\s+|\s+(?=[()|\u4e00-\u9fff])", "", text)
    if text in facts.statements:
        truth = facts.statements[text]
        return truth, f"{facts.basis}，{text}为{'真' if truth else '假'}"
    comparison = re.fullmatch(rf"(.+?)\s*([=≠<>≥≤]|为|等于)\s*({_NUMBER})", text)
    if not comparison or comparison[1] not in facts.quantities:
        raise ValueError
    value = facts.quantities[comparison[1]]
    relation = "=" if comparison[2] in ("为", "等于") else comparison[2]
    truth = _RELATIONS[relation](value, _number(comparison[3]))
    return truth, f"{comparison[1]}={value}，命题为{'真' if truth else '假'}"


def verify_linear_algebra_choices(stem: str, options: tuple[str, ...]) -> ExactChoiceResult | None:
    """Check the entire final positive-selection stem and all ordered options, or abstain."""
    if not (0 < len(stem) <= 2048 and 2 <= len(options) <= 12
            and all(0 < len(option) <= 256 for option in options)):
        return None
    parts = re.fullmatch(rf"(.+?)\s*[,，。；;]\s*{_QUERY}", _plain(stem), re.DOTALL)
    if not parts:
        return None
    try:
        facts = _facts(parts[1].strip())
        decisions = [_evaluate(option, facts) for option in options]
    except (ValueError, ZeroDivisionError):
        return None
    return ExactChoiceResult(
        tuple(i for i, (truth, _) in enumerate(decisions) if truth),
        tuple(evidence for _, evidence in decisions),
    )
