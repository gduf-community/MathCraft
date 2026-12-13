"""Verify quoted arithmetic-progression conditions against the final question text."""

from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor, gcd, isqrt
import re
from typing import Literal


CONDITIONS_PROMPT = """从最终题干逐句摘录等差数列条件与目标，返回一个完整的 JSON 对象：
{"conditions":[{"kind":"progression","quote":"各排座位数构成等差数列"},
{"kind":"term","index":3,"value":"26","quote":"第3排有26个座位"}],
"target":{"kind":"index_of_term","value":"71","quote":"若某排恰好有71个座位，则该排是第几排"}}
示例仅说明字段。quote 必须逐字复制实际原文，保留数学定界符与单位，可带标点或已知、求等前缀。
每一项条件都要提取，包括多余或矛盾的条件，不要从选项、答案、解析或常识反推条件。
kind 可为 progression（明说等差）、difference（明说公差或每排/层固定增减，value 带符号）、
term（第 index 项的值）、sum（前 index 项的和）、limit（共几排/层或共有几项，value）、
last_term（最底层/最后一排的值）。明说每一层固定增减可直接用 difference 独立表明等差关系。
若只说每排/层多相同数量或少相同数量，写 increasing 或 decreasing，只填 kind、quote。
不能填写推算出的公差，也不能把 d 当作数值。场景和符号说明无需作为条件。
目标 kind 可为 term、sum（均需 index）、difference、index_of_term、index_of_sum（均需 value）、
length（已给末项而问层数/排数）。例如前5排座位总数是 sum，第5排座位数是 term。
若问全部总数，且层数或排数由单独的 limit 给出，目标写 total，只填 kind、quote。
两个前缀和之差用 sum_difference，index 是被减数的项数，subtract_index 是减数的项数。
数值用整数字面量或有理数字符串；index 为从1起的整数。仅填写适用字段。
目标、单位、索引类别及任何上下界都须在原文有对应依据。无法完整表达时返回 {}。"""

Status = Literal["solved", "unsupported", "contradictory", "insufficient", "invalid_options"]


@dataclass(frozen=True)
class ConditionResult:
    """Exact numeric answer and zero-based matching option when available."""

    status: Status
    answer: str = ""
    indices: tuple[int, ...] | None = None
    explanation: str = ""


@dataclass(frozen=True)
class _Fact:
    kind: str
    unit: str = ""
    index: int | None = None
    value: Fraction | None = None
    subtract_index: int | None = None


_NUM = r"[+-]?(?:[0-9]{1,18}/[0-9]{1,18}|[0-9]{1,18}(?:\.[0-9]{1,18})?)"
_DIGITS = "零一二三四五六七八九"
_IDX = r"(?:[1-9][0-9]{0,8}|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])"
_PUNCT = "，,、。；;：:？? \t\r\n"
_SEAT = r"(?:个座位|个座席|个座|座位|座席|座)"
_PIPE = r"(?:根钢管|根)"
_BOOK = r"(?:本|册)(?:图书|书籍|书)?"
_LAYER_COUNT = rf"(?:{_PIPE}|{_BOOK})"
_VENUE = r"(?:某|一个|一座)?(?:剧院|剧场|礼堂|电影院|体育场|会场|报告厅)"
_NEUTRAL = re.compile(
    rf"(?:{_VENUE}(?:内|里|中|的座位)?(?:呈(?:扇形)?阶梯(?:式座位排列|座席)|按排排列)?|"
    r"(?:某书店|书店|图书馆|某仓库|工人)?(?:把|将)(?:新到的|一批)?(?:图书|书籍|钢管)"
    r"(?:在(?:橱窗|展台)(?:里|上))?(?:堆成|码成|摆成)(?:阶梯状|梯形垛?)(?:展示)?|"
    r"(?:第一排|首排|最上层)(?:有|摆放|放有)若干(?:个座位|座位|本|册)|"
    r"(?:若|设)?(?:把|将)座位数逐排记为数列\\?\{a_n\\?\}|"
    r"(?:已知)?这批钢管恰好全部堆完|没有剩余也没有不足|已知|求|问|则|若|在|其中|且|又|若有|)"
)


def _mixed_fraction(match: re.Match[str]) -> str:
    whole, numerator, denominator = map(int, match.groups())
    if not whole or not 0 < numerator < denominator:
        return match[0]
    # The leading sign remains outside the entire improper fraction.
    return str(whole + Fraction(numerator, denominator))


def _clean(text: str) -> str:
    # Keep spaces between digits so distinct numeric tokens cannot become one number.
    text = re.sub(
        r"(?<![0-9./])([0-9]{1,18})\s*\\[dt]?frac\s*"
        r"\{([0-9]{1,18})\}\s*\{([0-9]{1,18})\}(?![0-9./])",
        _mixed_fraction, text,
    )
    text = re.sub(r"\\[()]|\$", "", text)
    text = re.sub(r"(?<![0-9])\\[dt]?frac\{(-?[0-9]+)\}\{([0-9]+)\}", r"\1/\2", text)
    text = re.sub(r"(?<=\d)\s+(?=\d)", "·", text)
    text = re.sub(r"\s+", "", text).replace("−", "-")
    text = re.sub(r"\\(?:left|right)(?=\\?[{}()])", "", text)
    text = re.sub(r"_\{([0-9]+|n)\}", r"_\1", text)
    return re.sub(r"[（(][_]*[）)]$", "", text.strip(_PUNCT)).strip(_PUNCT)


def _number(raw: object) -> Fraction:
    if type(raw) not in (int, str) or not re.fullmatch(_NUM, str(raw)):
        raise ValueError("数值无法核验")
    return Fraction(str(raw))


def _index(text: str) -> int:
    if text.isascii():
        return int(text)
    tens, ten, ones = text.partition("十")
    if ten:
        return 10 * (_DIGITS.index(tens) if tens else 1) + _DIGITS.index(ones)
    return _DIGITS.index(text)


def _parse(quote: str, target: bool) -> _Fact:
    text = _clean(quote)
    text = re.sub(r"^(?:又已知|已知|其中|若|设|则|试问|请问|试求|求|问|且|又)+", "", text)
    index = rf"(?P<i>{_IDX})"
    number = rf"(?P<v>{_NUM})"
    if target:
        if re.fullmatch(r"(?:(?:这堆|全部|所有|该批)?(?:图书|书籍|钢管|座位)(?:的)?"
                        r"(?:总本数|总册数|总根数|总数)|总本数|总册数|总根数)(?:为多少|是多少|为)?", text):
            return _Fact("total", "排" if "座位" in text else "层")
        prefix = rf"前({_IDX})(排|层|项)(?:的)?(?:座位总数|总本数|总数|和)"
        match = re.fullmatch(rf"{prefix}(比|减去|减){prefix}(多(?:多少)?|的差)?", text)
        if match and match[2] == match[5] and (match[3] != "比" or match[6]):
            return _Fact("sum_difference", match[2], _index(match[1]),
                         subtract_index=_index(match[4]))
        if match := re.fullmatch(r"S_([1-9]\d{0,8})-S_([1-9]\d{0,8})", text):
            return _Fact("sum_difference", "项", int(match[1]), subtract_index=int(match[2]))
    for unit, noun, quantity in (("排", "排", _SEAT), ("层", "层", _LAYER_COUNT), ("项", "项", "")):
        measure = {"排": "个", "层": "根", "项": ""}[unit]
        if target:
            patterns = [
                ("index_of_term", rf"第(?:几|多少){noun}(?:恰好)?(?:有|为|是){number}{quantity}"),
                ("index_of_term", rf"(?:某|一){noun}(?:恰好|正好)?有{number}{quantity}[，,]"
                 rf"(?:则|请问|问)?(?:该|这){noun}是第几{noun}"),
                ("index_of_sum", rf"前(?:几|多少){noun}(?:的和|共有|一共有|共计|合计)"
                 rf"(?:为|是)?{number}{quantity}"),
                ("term", rf"第{index}{noun}(?:有多少|为多少|是多少|的值){quantity}"),
                ("term", rf"第{index}{noun}(?:的)?{quantity}(?:数)?(?:为多少|是多少)"),
                ("sum", rf"前{index}{noun}(?:共有多少|一共有多少|(?:的)?和(?:是多少)?){quantity}"),
                ("sum", rf"前{index}{noun}(?:的)?{quantity}总数(?:是多少|为多少)?"),
                ("length", rf"(?:这堆钢管|该剧场|该数列)?(?:一共|共)有多少{noun}"),
            ]
        else:
            patterns = [
                ("term", rf"第{index}{noun}(?:摆放|放有|有|放|为|是|=)?{number}{quantity}"),
                ("term", rf"第{index}{noun}(?:的)?{quantity}数(?:为|是){number}(?:{measure})?"),
                ("sum", rf"前{index}{noun}(?:共有?|一共有|合计|(?:的)?和(?:为|是|=))"
                 rf"{number}(?:{quantity})?"),
                ("limit", rf"(?:一共|共)(?:有|摆放|分为)?{number}{noun}"),
            ]
        for kind, pattern in patterns:
            if match := re.fullmatch(pattern, text):
                data = match.groupdict()
                n = data.get("i")
                return _Fact(kind, unit, _index(n) if n else None,
                             _number(data["v"]) if data.get("v") else None)
    if target:
        if text in ("公差", "公差是多少"):
            return _Fact("difference")
        if match := re.fullmatch(r"([aS])_([1-9]\d{0,8})(?:的值|是多少|为多少)?", text):
            return _Fact("term" if match[1] == "a" else "sum", "项", int(match[2]))
        if match := re.fullmatch(rf"([aS])_n={number}[，,](?:求|则)n(?:的值|是多少)?", text):
            return _Fact("index_of_term" if match[1] == "a" else "index_of_sum",
                         "项", value=_number(match["v"]))
    else:
        if re.fullmatch(r"(?:各层|每层)(?:的)?(?:图书|钢管|书籍)(?:数量|数)(?:依次)?"
                        r"(?:构成|组成|成)(?:一个)?等差数列", text):
            return _Fact("progression", "层")
        if re.fullmatch(rf"(?:{_VENUE}(?:内|中|的)?)?(?:从第一排起)?(?:各排|每排)(?:的)?"
                        r"座位(?:数|数量)(?:依次)?(?:构成|组成|成|呈)(?:一个)?等差数列", text):
            return _Fact("progression", "排")
        if text == "等差" or re.fullmatch(r"(?:在)?(?:等差数列(?:\\?\{a_n\\?\})?|"
                        r"数列(?:\\?\{a_n\\?\})?(?:为|是)等差数列)(?:中)?", text):
            return _Fact("progression")
        if match := re.fullmatch(rf"(?:公差(?:d)?(?:为|是|=)|d=){number}", text):
            return _Fact("difference", value=_number(match["v"]))
        if match := re.fullmatch(rf"首项(?:为|是|=){number}", text):
            return _Fact("term", "项", 1, _number(match["v"]))
        if match := re.fullmatch(rf"末项(?:为|是|=){number}", text):
            return _Fact("last_term", "项", value=_number(match["v"]))
        if match := re.fullmatch(rf"([aS])_([1-9]\d{{0,8}})={number}", text):
            return _Fact("term" if match[1] == "a" else "sum", "项",
                         int(match[2]), _number(match["v"]))
        for unit, quantity, first, last in (
            ("层", _LAYER_COUNT, "最上层", "最底层"), ("排", _SEAT, "首排", "最后一排"),
        ):
            if match := re.fullmatch(rf"({first}|{last})(?:有|放){number}{quantity}", text):
                first_term = match[1] == first
                return _Fact("term" if first_term else "last_term", unit,
                             1 if first_term else None, _number(match["v"]))
            comparison = (rf"(?:以下|往后|往下|以后|从第二{unit}起)?(?:每一?{unit}|后一{unit})"
                rf"(?:都)?比(?:前|上)一{unit}(多|少)(?:摆放|放)?")
            if match := re.fullmatch(comparison + r"(?:相同|固定)(?:数量|数目)"
                                     r"(?:的)?(?:书籍|图书|书|座位|钢管)", text):
                return _Fact("increasing" if match[1] == "多" else "decreasing", unit)
            if match := re.fullmatch(comparison + number + quantity, text):
                value = _number(match["v"])
                if value < 0:
                    raise ValueError("增减方向与原文数值无法核验")
                return _Fact("difference", unit, value=value if match[1] == "多" else -value)
    raise ValueError("引文中的条件或求解目标无法独立识别")


def _ground(stem: str, payload: object) -> tuple[list[_Fact], _Fact, str]:
    if not isinstance(payload, dict) or set(payload) != {"conditions", "target"}:
        raise ValueError("需要包含全部条件与目标的对象")
    rows = payload["conditions"]
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError("条件列表无效")
    spans = []
    facts = []
    for index, row in enumerate([*rows, payload["target"]]):
        if not isinstance(row, dict) or not isinstance(quote := row.get("quote"), str) or not quote:
            raise ValueError("每项条件和目标都需要原文引文")
        starts = [m.start() for m in re.finditer(re.escape(quote), stem)
                  if all(m.end() <= left or m.start() >= right for left, right in spans)]
        if len(starts) != 1:
            raise ValueError("引文无法唯一对应原文")
        start = starts[0]
        stop = start + len(quote)
        # Include omitted framing from the same clause, e.g. 在等差数列 ... 中.
        left = re.search(r"[^，,、。；;：:？?]*$", stem[:start])
        right = re.match(r"[^，,、。；;：:？?]*", stem[stop:])
        assert left is not None and right is not None
        try:
            fact = _parse(stem[left.start():stop + right.end()], index == len(rows))
            start, stop = left.start(), stop + right.end()
        except ValueError:
            fact = _parse(quote, index == len(rows))
        spans.append((start, stop))
        keys = {"quote", "kind"}
        if fact.index is not None:
            keys.add("index")
            if type(row.get("index")) is not int or row["index"] != fact.index:
                raise ValueError("序号与引文不符")
        if fact.subtract_index is not None:
            keys.add("subtract_index")
            if type(row.get("subtract_index")) is not int or row["subtract_index"] != fact.subtract_index:
                raise ValueError("被减与减去的前缀范围必须分别对应原文")
        if fact.value is not None:
            keys.add("value")
            if _number(row.get("value")) != fact.value:
                raise ValueError("数值与引文不符")
        if set(row) != keys or row["kind"] != fact.kind:
            raise ValueError("字段或类别与原文不符")
        facts.append(fact)
    end = 0
    for start, stop in [*sorted(spans), (len(stem), len(stem))]:
        gap = stem[end:start]
        if start < end or any(
            not _NEUTRAL.fullmatch(_clean(part))
            for part in re.split("[，,、。；;：:？?]", gap)
        ):
            raise ValueError("存在未核验的题面条件、范围或设问")
        end = stop
    target = facts.pop()
    if not any(f.kind in {"progression", "increasing", "decreasing"} or f.kind == "difference" and
               (f.unit or "公差" in row["quote"]) for f, row in zip(facts, rows)):
        raise ValueError("缺少等差关系的原文依据")
    units = {f.unit for f in [*facts, target] if f.unit}
    if len(units) > 1:
        raise ValueError("条件与目标的单位没有对应依据")
    unit = next(iter(units), "项")
    if unit == "排" and not re.search("座", stem):
        raise ValueError("缺少每排所计数量的单位")
    if unit == "层" and not re.search("书|本|册|钢管|根", stem):
        raise ValueError("缺少每层所计数量的单位")
    if re.search("书|本|册", stem) and re.search("钢管|根", stem):
        raise ValueError("题面使用了不同的物品单位")
    return facts, target, unit


def _coefficients(fact: _Fact) -> tuple[int, int]:
    if fact.kind == "difference":
        return 0, 1
    n = fact.index
    if n is None:
        raise ValueError("缺少固定序号")
    if fact.kind in {"sum", "sum_difference"}:
        m = fact.subtract_index or 0
        return n - m, (n * (n - 1) - m * (m - 1)) // 2
    return 1, n - 1


def _roots(a: Fraction, b: Fraction, c: Fraction) -> set[Fraction] | None:
    """Return exact rational roots, or None for an identity."""
    if not a:
        if b:
            return {-c / b}
        return set() if c else None
    disc = b * b - 4 * a * c
    if disc < 0:
        return set()
    root = Fraction(isqrt(disc.numerator), isqrt(disc.denominator))
    if root * root != disc:
        return set()
    return {(-b + root) / (2 * a), (-b - root) / (2 * a)}


def _failure(status: Status, message: str) -> ConditionResult:
    return ConditionResult(status, explanation=message)


def _count_family(
    x: int, y: int, z: int, end: int,
) -> tuple[int, int, int, int, int | None, int | None] | None:
    """Integer solutions of x*a+y*d=z with positive counts through the given end."""
    divisor = gcd(x, y)
    if z % divisor:
        return None
    x, y, z = x // divisor, y // divisor, z // divisor
    # (first, step) + k*(-y, x) spans every integer solution.
    step = (z * pow(y, -1, x)) % x if x else z
    first = (z - y * step) // x if x else 0
    lower = upper = None
    for position in (0, end - 1):
        count = first + position * step
        slope = -y + position * x
        if slope > 0:
            bound = ceil(Fraction(1 - count, slope))
            lower = max(lower, bound) if lower is not None else bound
        elif slope < 0:
            bound = floor(Fraction(1 - count, slope))
            upper = min(upper, bound) if upper is not None else bound
        elif count < 1:
            return None
    if lower is not None and upper is not None and lower > upper:
        return None
    return first, step, -y, x, lower, upper


def _solve(facts: list[_Fact], target: _Fact, unit: str) -> ConditionResult:
    limits = {f.value for f in facts if f.kind == "limit" and f.value is not None}
    last = {f.value for f in facts if f.kind == "last_term" and f.value is not None}
    if len(limits) > 1 or len(last) > 1:
        return _failure("contradictory", "总项数或末项的已知值互相矛盾")
    limit = next(iter(limits), None)
    highest = max(max(f.index or 1, f.subtract_index or 1) for f in [*facts, target])
    if limit is not None and (limit.denominator != 1 or limit < highest):
        return _failure("contradictory", "项数必须为正整数且覆盖所有给定序号")
    if target.kind == "total":
        if limit is None:
            return _failure("insufficient", "缺少总项数，无法确定求和范围")
        target = _Fact("sum", unit, int(limit))
    if last and limit is not None:
        facts = [*facts, _Fact("term", unit, int(limit), next(iter(last)))]
    elif last:
        if target.kind != "length":
            raise ValueError("末项的序号尚未核实")
        target = _Fact("index_of_term", unit, value=next(iter(last)))

    rows = [(*_coefficients(f), f.value) for f in facts
            if f.kind in {"term", "difference", "sum"} and f.value is not None]
    physical = unit in ("排", "层")
    if physical and any(f.value is not None and (
        f.value.denominator != 1 or (f.kind != "difference" and f.value <= 0)
    ) for f in facts):
        return _failure("contradictory", "排、层及物品数量必须符合整数计数条件")
    row = rows[0] if rows else None
    parameters = None
    if row:
        x, y, z = row
        for u, v, w in rows[1:]:
            determinant = x * v - u * y
            if determinant:
                parameters = (z * v - w * y) / determinant, (x * w - u * z) / determinant
                break
            if x * w != u * z or y * w != v * z:
                return _failure("contradictory", "同一线性条件给出了不相容的数值")

    if physical and row and parameters is None:
        x, y, z = row
        family = _count_family(x, y, int(z), int(limit or highest))
        if family is None:
            return _failure("contradictory", "没有满足全部条件的整数计数数列")
        first0, step0, da, dd, lower, upper = family
        if lower is not None and lower == upper:
            parameters = Fraction(first0 + lower * da), Fraction(step0 + lower * dd)

    known = None
    reason = ""
    directions = {f.kind for f in facts if f.kind in {"increasing", "decreasing"}}
    if len(directions) > 1:
        return _failure("contradictory", "同一数列不能同时严格递增和递减")
    if directions and parameters is None:
        raise ValueError("欠定方程还需满足原文的公差方向")
    if parameters is not None:
        first, step = parameters
        if ("increasing" in directions and step <= 0) or ("decreasing" in directions and step >= 0):
            return _failure("contradictory", "求得的公差与原文的增减方向不符")
        if any(u * first + v * step != w for u, v, w in rows):
            return _failure("contradictory", "求得的首项和公差不满足全部条件")
        if physical and (
            first.denominator != 1 or step.denominator != 1 or first <= 0
            or first + ((limit or highest) - 1) * step <= 0
        ):
            return _failure("contradictory", "已知排或层的物品数量无法同时为正整数")
        reason = f"首项为 {first}，公差为 {step}。"
        if target.kind.startswith("index_of"):
            value = target.value
            assert value is not None
            roots = (_roots(step, 2 * first - step, -2 * value)
                     if target.kind == "index_of_sum" else
                     _roots(Fraction(0), step, first - step - value))
            minimum = highest if last and limit is None else 1
            maximum = limit
            if physical and step < 0:
                positive_end = (first - 1) // (-step) + 1
                maximum = min(maximum, positive_end) if maximum is not None else positive_end
            if roots is None:
                if maximum != minimum:
                    return _failure("insufficient", "有多个满足条件的正整数序号")
                roots = {Fraction(minimum)}
            possible = [n for n in roots if n.denominator == 1 and n >= minimum
                        and (maximum is None or n <= maximum)]
            if not possible:
                return _failure("contradictory", reason + "目标没有范围内的正整数序号")
            if len(possible) > 1:
                return _failure("insufficient", reason + "目标对应多个合法序号")
            known = possible[0]
        elif target.kind != "length":
            u, v = _coefficients(target)
            known = u * first + v * step
    elif target.kind.startswith("index_of"):
        if physical or limit is not None:
            raise ValueError("欠定数列在指定计数范围内的可行序号尚未核验")
        return _failure("insufficient", "已知线性条件允许多个正整数序号")
    elif row and target.kind in {"term", "sum", "sum_difference", "difference"}:
        x, y, z = row
        u, v = _coefficients(target)
        if x * v == y * u:
            known = z * Fraction(u, x) if x else z * Fraction(v, y)
            reason = "目标是已知线性条件的确定倍数。"
    if target.kind == "length":
        known = limit
    if known is None:
        return _failure("insufficient", "题面条件无法唯一确定目标")
    return ConditionResult("solved", str(known), explanation=reason + f"目标值为 {known}。")


def verify_conditions(stem: str, options: tuple[str, ...], payload: object) -> ConditionResult:
    """Verify all source clauses, solve exactly, then compare every ordered option."""
    if not isinstance(stem, str) or not 0 < len(stem) <= 4096:
        return _failure("unsupported", "题面超出可核验范围")
    try:
        facts, target, unit = _ground(stem, payload)
        result = _solve(facts, target, unit)
    except (ValueError, ZeroDivisionError) as exc:
        return _failure("unsupported", str(exc))
    if result.status != "solved" or not options:
        return result
    is_index = target.kind in ("length", "index_of_term", "index_of_sum")
    layer_unit = _BOOK if re.search("图书|书籍|本|册", stem) else _PIPE
    suffix = unit if is_index else {"排": _SEAT, "层": layer_unit, "项": ""}[unit]
    word = rf"第(?P<ordinal>{_NUM}){unit}" if is_index else r"(?!)"
    matches = []
    for i, option in enumerate(options):
        match = re.fullmatch(rf"(?P<number>{_NUM})(?:{suffix})?|{word}", _clean(option)) if (
            isinstance(option, str) and len(option) <= 256
            and not re.search(r"[，,。；;：:？?！!]|[(（]\s*[)）]", option)
        ) else None
        if not match:
            return ConditionResult("unsupported", result.answer, explanation="选项数值或单位无法核验")
        try:
            value = _number(match["number"] or match["ordinal"])
        except (ZeroDivisionError, ValueError):
            return ConditionResult("unsupported", result.answer, explanation="选项不是有效有理数")
        if value == Fraction(result.answer):
            matches.append(i)
    if len(matches) != 1:
        return ConditionResult("invalid_options", result.answer, explanation="匹配目标值的选项不唯一或缺失")
    return ConditionResult("solved", result.answer, tuple(matches), result.explanation)
