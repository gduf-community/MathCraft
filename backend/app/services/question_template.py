"""Fixed wording for low-difficulty, positive-integer linear equation variants."""

import random
import re

from app.schemas.question import Difficulty, OptionItem, Question, QuestionType
from app.services.rag.original_source import SourceExercise

_TOPIC = "一元一次方程"
_LABELS = "ABCD"
_EQUATION = r"(?P<a>[2-9])x\+(?P<b>[1-9])=(?P<c>[1-9][0-9]{0,2})"
_FORMULA = rf"(?P<delimiter>\$?){_EQUATION}(?P=delimiter)"
_STEMS = {
    QuestionType.compute: re.compile(rf"解方程[：:]? *{_FORMULA}[。.]?"),
    QuestionType.single: re.compile(rf"方程 *{_FORMULA} *的解是(?:（ *）|\( *\))[。.]?"),
}
_OPTION = re.compile(r"(?P<delimiter>\$?)(?:x=)?(?P<n>[1-9][0-9]?)(?P=delimiter)")
_SOLUTION = re.compile(
    r"等式两边同时减去 \$(?P<b>[1-9])\$，得到 \$(?P<a>[2-9])x=(?P<c>[1-9][0-9]{0,2})"
    r"-(?P=b)=(?P<difference>[1-9][0-9]{0,2})\$。两边同时除以 \$(?P=a)\$，得到 "
    r"\$x=(?P<root>[1-9][0-9]?)\$。代回原方程，左边为 \$(?P=a)\\times (?P=root)"
    r"\+(?P=b)=(?P=c)\$，与右边相等。(?:因此选 (?P<label>[A-D])。)?"
)


def _parameters(kind: QuestionType | None, stem: str) -> tuple[int, int, int] | None:
    pattern = _STEMS.get(kind) if kind is not None else None
    match = pattern.fullmatch(stem) if pattern else None
    if match is None:
        return None
    return int(match["a"]), int(match["b"]), int(match["c"])


def _option_values(options: list[OptionItem]) -> list[int] | None:
    if [opt.label for opt in options] != list(_LABELS):
        return None
    values = []
    for option in options:
        match = _OPTION.fullmatch(option.text)
        if match is None:
            return None
        values.append(int(match["n"]))
    return values if len(set(values)) == 4 else None


def _parent_parameters(parent: SourceExercise) -> tuple[int, int, int] | None:
    params = _parameters(parent.kind, parent.stem)
    if params is None or parent.item.reason is not None:
        return None
    a, b, c = params
    root, remainder = divmod(c - b, a)
    if remainder or not 1 <= root <= 99:
        return None
    if parent.kind == QuestionType.single:
        values = _option_values(parent.options)
        if values is None or root not in values:
            return None
    elif parent.options:
        return None
    return params


def _stem(kind: QuestionType, a: int, b: int, c: int) -> str:
    formula = f"${a}x+{b}={c}$"
    return f"方程{formula}的解是（）。" if kind == QuestionType.single else f"解方程：{formula}。"


def _analysis(a: int, b: int, c: int, root: int, label: str = "") -> str:
    return (
        f"等式两边同时减去 ${b}$，得到 ${a}x={c}-{b}={c - b}$。"
        f"两边同时除以 ${a}$，得到 $x={root}$。"
        f"代回原方程，左边为 ${a}\\times {root}+{b}={c}$，与右边相等。"
        + (f"因此选 {label}。" if label else "")
    )


def make_equation_variant(
    parent: SourceExercise, *, kind: QuestionType, score: int, avoid_stems: list[str],
) -> Question | None:
    """Change the right-hand side of a supported parent and supply a worked solution."""
    params = _parent_parameters(parent)
    if params is None or parent.kind != kind:
        return None
    a, b, original = params
    roots = [n for n in range(2, 31)
             if a * n + b != original and _stem(kind, a, b, a * n + b) not in avoid_stems]
    if not roots:
        return None
    root = random.choice(roots)
    c = a * root + b
    options = []
    label = ""
    if kind == QuestionType.single:
        values = [root - 1, root, root + 1, root + 2]
        random.shuffle(values)
        options = [OptionItem(label=k, text=f"$x={n}$") for k, n in zip(_LABELS, values)]
        label = _LABELS[values.index(root)]
    return Question(
        type=kind, score=score, difficulty=Difficulty.low, stem=_stem(kind, a, b, c),
        options=options, answer=label or f"$x={root}$", analysis=_analysis(a, b, c, root, label),
        knowledgePoint=_TOPIC, classification="variant", source_mode="variant_data",
        provenance=parent.item.provenance,
    )


def verified_template(question: Question) -> bool:
    """Re-solve the final equation and check every displayed field against its bound parent."""
    from app.services.rag.question_gen import QuestionWithParent

    if (not isinstance(question, QuestionWithParent) or question.difficulty != Difficulty.low
            or question.classification != "variant" or question.source_mode != "variant_data"
            or question.knowledgePoint != _TOPIC or question.blueprint or question.scoringPoints
            or question.selfCheck):
        return False
    parent = getattr(question, "_source_exercise", None)
    if (not isinstance(parent, SourceExercise) or parent.kind != question.type
            or parent.item.provenance != question.provenance):
        return False
    original = _parent_parameters(parent)
    final = _parameters(question.type, question.stem)
    if original is None or final is None:
        return False
    a, b, c = final
    if original[:2] != (a, b) or original[2] == c or question.stem != _stem(question.type, a, b, c):
        return False
    root, remainder = divmod(c - b, a)
    if remainder or not 2 <= root <= 30:
        return False
    label = ""
    if question.type == QuestionType.single:
        values = _option_values(question.options)
        if values is None or set(values) != {root - 1, root, root + 1, root + 2}:
            return False
        if any(opt.text != f"$x={n}$" for opt, n in zip(question.options, values)):
            return False
        label = _LABELS[values.index(root)]
    elif question.options:
        return False
    proof = _SOLUTION.fullmatch(question.analysis)
    return (
        question.answer == (label or f"$x={root}$")
        and proof is not None and (proof["label"] or "") == label
        and (int(proof["a"]), int(proof["b"]), int(proof["c"])) == final
        and int(proof["difference"]) == a * root and int(proof["root"]) == root
    )
