"""Find exact integer witnesses for a small grammar of universally quantified identities."""

import ast
import re

_PROOF = re.compile(r"^(?:请证明|证明|求证|试证)\s*[：:]\s*")
_QUANTIFIER = re.compile(r"^(?:对于|对)?(?:任意|任一|一切|所有|每个)(?:的)?\s*")
_MEMBERSHIP = re.compile(r"([xty])\s*(?:∈\s*(?:ℝ|R)|\\in\s*(?:\\mathbb\{R\}|ℝ)|\\in +R)")
_POINTS = (0, 1, -1, 2, -2, 3, -3)


def _unmath(text: str) -> str:
    text = text.strip()
    for start, end in (("$$", "$$"), ("$", "$"), (r"\(", r"\)"), (r"\[", r"\]")):
        if text.startswith(start) and text.endswith(end):
            inside = text[len(start):-len(end)]
            if start not in inside and end not in inside:
                return inside.strip()
    return text


def _parse_side(text: str, variable: str) -> ast.expr:
    text = re.sub(r"\\(?:cdot|times)(?![a-zA-Z])|[·×]", "*", text)
    text = text.replace("−", "-")
    if "**" in text or not re.fullmatch(rf"[0-9{variable}()+*^{{}} \t-]+", text):
        raise ValueError
    # Only literal exponents. Juxtaposition is limited to a coefficient or closed group.
    text = re.sub(r"\^(?:\{([1-9])\}|([1-9])(?![0-9]))", lambda m: "**" + (m[1] or m[2]), text)
    if any(char in text for char in "^{}") or re.search(r"[0-9]{5}", text):
        raise ValueError
    text = re.sub(rf"(?<=[0-9)])\s*(?=[{variable}(])", "*", text)
    return ast.parse(text.strip(), mode="eval").body


def _value(node: ast.expr, variable: str, point: int) -> int:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.Name) and node.id == variable:
        return point
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _value(node.operand, variable, point)
        return -value if isinstance(node.op, ast.USub) else value
    if not isinstance(node, ast.BinOp):
        raise ValueError
    left = _value(node.left, variable, point)
    right = _value(node.right, variable, point)
    if isinstance(node.op, ast.Add):
        result = left + right
    elif isinstance(node.op, ast.Sub):
        result = left - right
    elif isinstance(node.op, ast.Mult):
        result = left * right
    elif isinstance(node.op, ast.Pow) and isinstance(node.right, ast.Constant) and 1 <= right <= 9:
        result = left ** right
    else:
        raise ValueError
    if result.bit_length() > 128:
        raise ValueError
    return result


def proof_counterexample(stem: str) -> str | None:
    """Return a verified counterexample, or defer the entire proof to the normal review."""
    if len(stem) > 256:
        return None
    statement = _unmath(_PROOF.sub("", stem.strip().removesuffix("。")))
    parts = re.split(r"[,，]", statement)
    if len(parts) != 2:
        return None
    domain, claim = parts
    universal = _QUANTIFIER.match(domain)
    if universal:
        binding = domain[universal.end():].strip()
    elif marker := re.match(r"^(?:∀|\\forall(?![A-Za-z]))\s*", domain):
        binding = domain[marker.end():]
    else:
        return None
    if universal and binding.startswith("实数"):
        variable = _unmath(binding.removeprefix("实数"))
        if variable not in ("x", "t", "y"):
            return None
    else:
        member = _MEMBERSHIP.fullmatch(_unmath(binding))
        if member is None:
            return None
        variable = member[1]
    claim = _PROOF.sub("", claim.strip())
    claim = re.sub(r"^(?:都有|恒有|有|等式)\s*", "", claim)
    formula = _unmath(re.sub(r"(?:恒成立|成立)$", "", claim))
    if formula.count("=") != 1 or variable not in formula:
        return None
    try:
        left, right = (_parse_side(side, variable) for side in formula.split("="))
        for point in _POINTS:
            lhs, rhs = _value(left, variable, point), _value(right, variable, point)
            if lhs != rhs:
                return f"反例：取 {variable}={point}，左边为 {lhs}，右边为 {rhs}。"
    except (SyntaxError, ValueError):
        return None
    return None
