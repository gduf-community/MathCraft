"""Check a quoted affine model of a word problem using bounded rational arithmetic."""

import json
import re
from fractions import Fraction

from app.services.question_conditions import ConditionResult

LINEAR_CONDITIONS_PROMPT = """只阅读当前完整题干一次。题面明确给出线性等式且只求一个数值时返回 JSON：
{"family":"linear","variables":[{"id":"a","meaning":"成人票","unit":"张",
"domain":"nonnegative_integer","quote":"成人票和学生票共20张"},{"id":"b","meaning":"学生票",
"unit":"张","domain":"nonnegative_integer","quote":"成人票和学生票共20张"}],
"equations":[{"quote":"成人票和学生票共20张","coefficients":{"a":"1","b":"1"},
"unit":"张","rates":{},"rhs":"20"},{"quote":"成人票每张6元，学生票每张3元，共90元",
"coefficients":{"a":"6","b":"3"},"unit":"元","rates":{"a":"元/张","b":"元/张"},"rhs":"90"}],
"target":{"quote":"成人票多少张","coefficients":{"a":"1"},"rates":{},"unit":"张"}}
示例只展示字段。每个变量均须声明，id 用 a 至 d。meaning 和 quote 逐字引用题面。
domain 为 real、positive、nonnegative、integer、positive_integer 或 nonnegative_integer。
方程表示各系数乘变量之和等于 rhs。目标同样是线性组合。系数和右端用有界整数字面量、
小数或分数字符串。数值必须出自该行引用，允许移项变号、结构系数 ±1 和齐次右端 0。
逐行检查 equations 和 target：对 coefficients 中每个变量，若变量单位与行单位不同，
在 rates 中按其 id 填写“行单位 ÷ 变量单位”化简后的单位。两个变量费率单位相同也要分别填写；
只有该行所有参与变量都与行单位相同时，rates 才是 {}。
变量单位与行单位使用题面原单位，目标单位明确，纯数用 1。不要自行缩放、化简或换单位。
equations 的 quote 按原文顺序完整覆盖每一项条件，target.quote 接续并完整覆盖设问。
每个等式单独一行；同句涉及多个等式可连续重复同一引文。跨句系数可把相邻原句合并为一段引用。
不要跳过背景、反例或附加限制；变量含义、计数域、单位、方向及系数均须在原句有依据。
有不等式、近似值、分支、非线性、多个目标、未说明的换算或歧义时返回 {}。"""


_NUMBER = r"(?:[0-9]{1,7}/[1-9][0-9]{0,5}|[0-9]{1,7}(?:\.[0-9]{1,6})?)"
_LITERAL = re.compile(r"[0-9]+(?:[./][0-9]+)*")
_UNIT = re.compile(r"(?:1|[a-zA-Z\u4e00-\u9fff]{1,8})(?:/[a-zA-Z\u4e00-\u9fff]{1,8})?")
_BOUNDARY = " \t\n\r，,。；;：:？?"
_UNSUPPORTED = re.compile(r"[<>≤≥≈²³^]|\\(?:le|ge|lt|gt|frac|sqrt)|至少|至多|不超过|不少于|"
                          r"不低于|不高于|大于|小于|超过|或者|约为|平方|乘积|最大|最小")
_DOMAINS = {"real", "positive", "nonnegative", "integer", "positive_integer", "nonnegative_integer"}
# Conversion is confined to numeric options. Equations always use their declared native units.
_SCALES = {
    "元": ("money", 100), "角": ("money", 10), "分币": ("money", 1),
    "小时": ("time", 3600), "分钟": ("time", 60), "秒": ("time", 1),
    "千米": ("length", 1000), "公里": ("length", 1000), "米": ("length", 1),
    "千克": ("mass", 1000), "克": ("mass", 1),
}


def _number(value: object) -> Fraction:
    if type(value) is int and abs(value) > 9_999_999:
        raise ValueError
    if type(value) not in (str, int) or not re.fullmatch(rf"-?{_NUMBER}", str(value)):
        raise ValueError
    return Fraction(str(value))


def _record(value: object, fields: str) -> dict:
    if not isinstance(value, dict) or value.keys() != set(fields.split()):
        raise ValueError
    return value


def _quote(value: object, stem: str) -> str:
    if not isinstance(value, str) or not value.strip(_BOUNDARY) or value not in stem:
        raise ValueError
    return value


def _unit(value: object, quote: str) -> str:
    if not isinstance(value, str) or not _UNIT.fullmatch(value):
        raise ValueError
    if value != "1" and value not in quote:
        raise ValueError
    return value


def _rate_unit(result_unit: str, variable_unit: str) -> str:
    """Cancel units in result / variable, e.g. 元 divided by 元/张 gives 张."""
    top, _, bottom = result_unit.partition("/")
    other_top, _, other_bottom = variable_unit.partition("/")
    numerators = [u for u in (top, other_bottom) if u and u != "1"]
    denominators = [u for u in (bottom, other_top) if u and u != "1"]
    for unit in numerators.copy():
        if unit in denominators:
            numerators.remove(unit)
            denominators.remove(unit)
    if len(numerators) > 1 or len(denominators) > 1:
        raise ValueError
    numerator = next(iter(numerators), "1")
    return numerator + "/" + denominators[0] if denominators else numerator


def _check_rate(quote: str, meaning: str, rate: str, coefficient: Fraction) -> None:
    """Require the quoted unit price or purchase quantity next to its own subject."""
    subject = re.escape(meaning)
    numerator, _, denominator = rate.partition("/")
    amount = rf"(?<![\d./])({_NUMBER})\s*{re.escape(numerator)}"
    if denominator:
        pattern = rf"{subject}\s*每{re.escape(denominator)}\s*{amount}"
    else:
        pattern = rf"{amount}\s*{subject}"
    matches = re.findall(pattern, quote)
    if len(matches) != 1 or _number(matches[0]) != coefficient:
        raise ValueError("无法将费率或数量与原句中的变量逐项对应")


def _row(item: dict, variables: dict[str, dict], quote: str, *, target: bool) -> list[Fraction]:
    unit = _unit(item["unit"], quote)
    coefficients, rates = item["coefficients"], item["rates"]
    if not isinstance(coefficients, dict) or not coefficients or coefficients.keys() - variables.keys():
        raise ValueError
    if not isinstance(rates, dict):
        raise ValueError
    required_rates = {}
    given = {_number(token) for token in _LITERAL.findall(quote)}
    used = set()
    row = []
    for name, variable in variables.items():
        coefficient = _number(coefficients.get(name, 0))
        if name in coefficients:
            if not coefficient:
                raise ValueError
            if target and variable["meaning"] not in quote:
                raise ValueError("目标变量与设问不匹配")
            if variable["unit"] != unit:
                rate = _rate_unit(unit, variable["unit"])
                required_rates[name] = rate
                if any(part != "1" and part not in quote for part in rate.split("/")):
                    raise ValueError
                _check_rate(quote, variable["meaning"], rate, coefficient)
            if abs(coefficient) != 1 or name in required_rates:
                used.add(abs(coefficient))
        row.append(coefficient)
    rhs = Fraction() if target else _number(item["rhs"])
    if rhs:
        used.add(abs(rhs))
    if rates != required_rates or used - given or given - (used | {abs(v) for v in row} | {abs(rhs)}):
        raise ValueError
    return row + [rhs]


def _reduce(rows: list[list[Fraction]], target: list[Fraction], domains: list[str]) -> Fraction:
    """Reduce the target alongside the equations and verify one domain-feasible solution."""
    pivots: list[int] = []
    for col in range(len(domains)):
        rank = len(pivots)
        pivot = next((i for i in range(rank, len(rows)) if rows[i][col]), None)
        if pivot is None:
            continue
        rows[rank], rows[pivot] = rows[pivot], rows[rank]
        divisor = rows[rank][col]
        basis = [v / divisor for v in rows[rank]]
        rows[rank] = basis
        for i, row in enumerate(rows):
            if i != rank and row[col]:
                rows[i] = [a - row[col] * b for a, b in zip(row, basis)]
        scale = target[col]
        target[:] = [a - scale * b for a, b in zip(target, basis)]
        pivots.append(col)
    if any(row[-1] for row in rows[len(pivots):]):
        raise ValueError("转译方程不相容，需核对原句")
    if any(target[:-1]):
        raise ValueError("转译方程未唯一确定目标")
    # One feasible point suffices once the target is invariant on the full affine space.
    witness = [Fraction(1) for _ in domains]
    free = set(range(len(domains))) - set(pivots)
    for col, row in zip(pivots, rows):
        witness[col] = row[-1] - sum(row[j] * witness[j] for j in free)
    for value, domain in zip(witness, domains):
        if ((domain.endswith("integer") and value.denominator != 1)
                or (domain.startswith("positive") and value <= 0)
                or (domain.startswith("nonnegative") and value < 0)):
            raise ValueError("尚未验证定义域内存在可行解")
    return -target[-1]


def _option(text: str, unit: str) -> Fraction:
    if not isinstance(text, str) or len(text) > 80:
        raise ValueError
    match = re.fullmatch(rf"(-?{_NUMBER})\s*([a-zA-Z\u4e00-\u9fff/]+)?", text.strip())
    if match is None:
        raise ValueError
    value = _number(match[1])
    if not match[2] or match[2] == unit:
        return value
    source, dest = _SCALES.get(match[2]), _SCALES.get(unit)
    if source is None or dest is None or source[0] != dest[0]:
        raise ValueError
    return value * Fraction(source[1], dest[1])


def verify_linear_conditions(stem: str, options: tuple[str, ...], payload: object) -> ConditionResult:
    """Return tentative exact evidence for joint review; translation alone cannot reject a question."""
    try:
        data = _record(payload, "family variables equations target")
        if not isinstance(stem, str) or not 0 < len(stem) <= 2048 or _UNSUPPORTED.search(stem):
            raise ValueError
        if data["family"] != "linear" or not isinstance(data["variables"], list):
            raise ValueError
        if not 1 <= len(data["variables"]) <= 4:
            raise ValueError
        variables = {}
        for raw in data["variables"]:
            var = _record(raw, "id meaning unit domain quote")
            name, meaning = var["id"], var["meaning"]
            quote = _quote(var["quote"], stem)
            if name not in ("a", "b", "c", "d") or name in variables or var["domain"] not in _DOMAINS:
                raise ValueError
            if not isinstance(meaning, str) or not 0 < len(meaning.strip()) <= 48 or meaning not in quote:
                raise ValueError
            _unit(var["unit"], quote)
            variables[name] = var
        equations = data["equations"]
        if not isinstance(equations, list) or not 1 <= len(equations) <= 8:
            raise ValueError
        rows = []
        remaining = stem
        previous = None
        for raw in [*equations, data["target"]]:
            target = len(rows) == len(equations)
            fields = "coefficients unit rates quote" if target else "coefficients unit rates quote rhs"
            item = _record(raw, fields)
            quote = _quote(item["quote"], stem)
            clause = quote.strip(_BOUNDARY)
            if clause != previous or target or remaining.lstrip(_BOUNDARY).startswith(clause):
                remaining = remaining.lstrip(_BOUNDARY)
                if not remaining.startswith(clause):
                    raise ValueError
                remaining = remaining[len(clause):]
            previous = clause
            rows.append(_row(item, variables, quote, target=target))
        if remaining.strip(_BOUNDARY) or not isinstance(options, (tuple, list)) or len(options) > 12:
            raise ValueError
        answer = _reduce(rows[:-1], rows[-1], [var["domain"] for var in variables.values()])
        indices = tuple(i for i, opt in enumerate(options) if _option(opt, item["unit"]) == answer)
        if options and len(indices) != 1:
            raise ValueError("当前选项未唯一匹配转译结果，需复核题面")
    except (ValueError, TypeError, ZeroDivisionError) as exc:
        return ConditionResult("unsupported", explanation=str(exc) or "无法完整核验线性条件")
    evidence = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    unit = data["target"]["unit"]
    explanation = f"逐条对照原句核验转译 {evidence}。精确消元所得目标为 {answer}（单位 {unit}）。"
    return ConditionResult("solved", str(answer), indices if options else None, explanation)
