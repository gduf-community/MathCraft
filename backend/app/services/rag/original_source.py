"""Extract source exercises only where their boundaries and location are known."""
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import sha256

from app.models.bank import RetrievalSource
from app.schemas.question import (
    GenerateParams,
    OptionItem,
    OriginalPartialItem,
    Question,
    QuestionProvenance,
    QuestionType,
    normalize_latex,
)
from app.services.latex_utils import latex_issue
from app.services.rag.chunking import SECTION_NO, is_inline_answer

_QUESTION = re.compile(
    r"^(?:第\s*(?P<named>\d{1,3})\s*题\s*[、.．:：]?"
    r"|(?P<plain>\d{1,3})\s*(?:[、:：]|[.．](?!\d)))\s*"
)
_SUBQUESTION = re.compile(r"^[（(](\d{1,3})[）)]\s*|^(\d{1,3})[）)]\s*")
_EXAMPLE = re.compile(
    r"^(?:【\s*)?(例题?|习题|练习)\s*(\d{1,3}(?:[-－.．]\d+)*)"
    r"(?=\s|[】.．、:：]|[^\x00-\x7f]|$)(?:\s*[】.．、:：])?\s*"
)
_OPTION = re.compile(
    r"(?<![A-Za-z0-9\\])(?:\*\*)?(?:[（(]([A-HＡ-Ｈ])[）)]"
    r"|([A-HＡ-Ｈ])[ \t]*[.．、:：)）])(?:\*\*)?"
)
_ANSWER = re.compile(
    r"^(?P<mark>[【［\[]|\*\*)?\s*(?P<label>参考答案|答案与解析|答案|解答|解析|解|证明|证)"
    r"\s*(?:[】］\]]\s*[:：]?|[:：](?:\*\*)?|\*\*\s*[:：]?|$)"
)
_MATH = re.compile(r"(?<!\\)(?:\$\$?|\n)|\\(?:\(|\)|\[|\])")
_MATH_CLOSE = {"$$": "$$", "$": "$", r"\[": r"\]", r"\(": r"\)"}
_FORMULA_GROUP = re.compile(r"\\(begin|end)\{([^{}]+)\}|\\[{}]|[{}]")
_SECTION_CONTEXT = re.compile(r"^\[(第\d+页|[^]\n]{1,120})\]\s+")
_EXERCISE_SECTION = re.compile(r"^(?:本节|课后|综合)?(?:习题|练习)\s*[\d.．\-－]*$")
_SOLUTIONS_SECTION = re.compile(r"^(?:参考答案|答案与解析|习题解答)(?:\s|[：:]|$)")
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+")
_INCOMPLETE = re.compile(r"(?:见下图|如图所示|由下表|如表所示|缺页|缺图|无法识别|�|[，,：:、=+\-])\s*$")
_GRAPHIC_REFERENCE = re.compile(
    r"如[下右左上]?图|见[下右左上]?图|如[下]?表|见[下]?表|!\[|<img\b"
)
_TEXT_TABLE = re.compile(r"^\s*\|[^\n]+\|\n\s*\|(?:\s*:?-+:?\s*\|)+", re.M)
_OPTION_COUNT = re.compile(r"(?:下列|以下|共)\s*([二两三四五六七八2-8])\s*(?:个|项)\s*选项")
_CHAPTER = re.compile(r"^第\s*([一二三四五六七八九十百零〇0-9]+)\s*([章节单元篇]+)")
_SECTION_TITLE = re.compile(r"^§\s*\d+(?:[.．]\d+)*[ \t]+(?P<title>\S.{0,70})$")
_DECIMAL_SECTION = re.compile(r"^(?:第\s*|§\s*)?(\d+(?:[.．]\d+)+)(?=\s|节|$)")
_WHOLE_DOCUMENT = {"当前所选知识库文档覆盖的知识点", "全文", "整本文档", "全部"}
_PAGES = re.compile(r"^(?:第\s*)?(\d+)\s*(?:[-—至到~～]\s*(\d+))?\s*页$")
_CHOICE_TYPES = {QuestionType.single, QuestionType.multiple}
_JUDGE_OPTIONS = [OptionItem(label="A", text="正确"), OptionItem(label="B", text="错误")]


def source_text(text: str) -> str:
    """Ignore whitespace and math delimiters while preserving the formula and text."""
    return re.sub(r"(?<!\\)\$+|\s+", "", normalize_latex(text))


def names_knowledge_point(scope: str) -> bool:
    """Return whether an explicit topic can guide generation without retrieved material."""
    term = scope.strip().strip("「」")
    return bool(term and term not in _WHOLE_DOCUMENT
                and term not in {"全部章节", "附件参考片段覆盖的知识点", "截图覆盖的知识点"}
                and not _PAGES.fullmatch(term) and not _CHAPTER.fullmatch(term))


def is_source_edit(
    old_type: str, old_stem: str, old_options: list, new_type: str, new_stem: str, new_options: list,
) -> bool:
    """Detect changes to the sourced exercise while allowing display formatting."""
    old = [OptionItem.model_validate(item) for item in old_options]
    new = [OptionItem.model_validate(item) for item in new_options]
    return old_type != new_type or not same_question_content(
        _without_question_number(old_stem), old, _without_question_number(new_stem), new,
    )


def _without_question_number(stem: str) -> str:
    text = stem.strip()
    match = _EXAMPLE.match(text) or _QUESTION.match(text)
    return text[match.end():] if match else text


def same_innovation_stem(left: str, right: str) -> bool:
    """Compare parent and innovation stems while ignoring title numbering and final stops."""
    left_stem = _without_question_number(left).rstrip("。．. \t\r\n")
    right_stem = _without_question_number(right).rstrip("。．. \t\r\n")
    return source_text(left_stem) == source_text(right_stem)


def same_question_content(
    left_stem: str, left_options: list[OptionItem],
    right_stem: str, right_options: list[OptionItem],
) -> bool:
    """Compare the full stem and the ordered labeled options."""
    return source_text(left_stem) == source_text(right_stem) and [
        (option.label, source_text(option.text)) for option in left_options
    ] == [(option.label, source_text(option.text)) for option in right_options]


@dataclass(frozen=True)
class SourceExercise:
    """Source text, inferred type and identifying details for an exercise."""

    kind: QuestionType | None
    stem: str
    options: list[OptionItem]
    item: OriginalPartialItem

    def prompt_text(self) -> str:
        """Return the complete parent stem and its ordered options."""
        return "\n".join([self.stem, *(f"{opt.label}. {opt.text}" for opt in self.options)])


_TASK = re.compile(
    r"(?:^|[，,。；;：:\n])\s*(?:试?求(?!证)|请(?:求|计算|判断|选择)|计算|判断|"
    r"选择|试说明|写出|推导|解(?:方程|不等式))\s*\S|多少|为何|是否|[?？]|_{2,}"
)
_PROOF_TASK = re.compile(
    r"(?:^|[，,。；;：:\n]|并)\s*(?:[（(]\d{1,3}[）)]\s*|\d{1,3}[）)]\s*)?"
    r"(?:求证|试(?:证明|证(?!明))|请证明|证明(?!\s*(?:题|过程|方法|思路|如下|见)))"
    r"\s*[:：]?\s*[^\s:：]"
)


_ATTACHMENT_FRAGMENT = re.compile(r"^\[片段\s+(\d+)(?:\s+·[^\]]*)?\]$")
_CHOICE_STEM = re.compile(r"选择|选项|下列|以下.{0,10}正确|多选|单选")
_CHOICE_START = re.compile(r"^(?:在\s*)?(?:下列|以下|(?:请)?选出|单[项选]|多[项选])")
_JUDGE_STEM = re.compile(
    r"^(?:请)?判断(?:题|(?:下列|以下)(?:命题|说法|等式|结论)(?:的)?(?:正误|对错|是否正确))?"
    r"\s*[：:]\s*(?P<statement>\S[\s\S]*)"
)
_DIRECTORY_HEADING = re.compile(r"^目\s*录\s*[：:]?$")
_PRACTICE_HEADING = re.compile(
    r"^(?:(?:[一二三四五六七八九十]+|\d+)[、.．]\s*)?"
    r"(?P<kind>(?:单项|多项|不定项)?选择|单选|多选|填空|判断|计算|证明|简答|解答|应用)题"
    r"\s*(?:[：:]|[（(][^（）()]*[）)])?$"
)


def attachment_exercises(context: str) -> list[SourceExercise]:
    """Read complete exercises across adjacent fragments of a single attachment."""
    parents: list[SourceExercise] = []
    lines: list[str] = []
    fragment: int | None = None
    directory_level: int | None = None
    in_solution = False
    section = ""

    def finish() -> None:
        text = "\n".join(lines).strip()
        lines.clear()
        stem, options = _split_options(text)
        if len(re.findall(r"[^\W_]", stem)) < 2 or _CHAPTER.match(stem):
            return
        if _INCOMPLETE.search(stem) or _GRAPHIC_REFERENCE.search(text):
            return
        if re.search(r"学习(?:目标|要求)|教学(?:目标|要求)|�|无法识别|缺页", stem):
            return
        if any(_formula_incomplete(field) for field in [stem, *(o.text for o in options)]):
            return
        if judgment := _JUDGE_STEM.match(stem):
            if len(re.findall(r"[^\W_]", judgment["statement"])) < 2:
                return
            kind = QuestionType.judge
        elif options or (_CHOICE_STEM.search(stem) and not _PROOF_TASK.search(stem)):
            if _missing_choice_options(stem, options):
                return
            kind = _kind(section, stem, options)
        elif _TASK.search(stem) or _PROOF_TASK.search(stem):
            kind = _kind(section, stem, options)
            if kind is None and re.search(r"求|计算|解方程", stem):
                kind = QuestionType.compute
        else:
            return
        parents.append(SourceExercise(kind, stem, options, OriginalPartialItem(excerpt=stem[:160])))

    for line in context.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("[部分内容"):
            lines.clear()
            fragment = None
            in_solution = False
            section = ""
            continue
        if text.startswith(('{"attachment_id"', '【截图母题】')):
            finish()
            fragment = None
            directory_level = None
            in_solution = False
            section = ""
            continue
        if match := _ATTACHMENT_FRAGMENT.fullmatch(text):
            number = int(match[1])
            if fragment is not None and number != fragment + 1:
                finish()
                in_solution = False
                section = ""
            fragment = number
            continue
        heading = _MARKDOWN_HEADING.match(text)
        heading_level = None
        if heading:
            heading_level = len(heading[0].rstrip())
            text = text[heading.end():]
        if _DIRECTORY_HEADING.fullmatch(text):
            finish()
            directory_level = heading_level or 6
            in_solution = False
            continue
        if directory_level is not None:
            if heading_level is None or heading_level > directory_level:
                continue
            directory_level = None
        if practice_heading := _PRACTICE_HEADING.fullmatch(text):
            finish()
            section = text if practice_heading["kind"] == "证明" else ""
            in_solution = False
            continue
        marker = _EXAMPLE.match(text) or _QUESTION.match(text)
        if marker:
            finish()
            in_solution = False
            text = text[marker.end():]
        elif heading or _CHAPTER.match(text):
            finish()
            section = ""
            in_solution = False
            continue
        elif _ANSWER.match(text):
            finish()
            in_solution = True
            continue
        if text and not in_solution:
            if lines and (_CHOICE_START.match(text) or _JUDGE_STEM.match(text)):
                previous_stem, previous_options = _split_options("\n".join(lines))
                if not _missing_choice_options(previous_stem, previous_options):
                    finish()
            lines.append(text)
    finish()
    return parents


def has_attachment_exercise(context: str) -> bool:
    """Return whether the excerpt supplies a complete, usable question."""
    return bool(attachment_exercises(context))


def contains_exercise_material(text: str, *, section: str = "") -> bool:
    """Identify retrieved practice material before forwarding knowledge-only context."""
    for line in [*section.split(" / "), *_lines(text)]:
        body = _SECTION_CONTEXT.sub("", line.lstrip())
        body = _MARKDOWN_HEADING.sub("", body)
        if (_EXERCISE_SECTION.match(body) or _SOLUTIONS_SECTION.match(body)
                or _EXAMPLE.match(body) or _PRACTICE_HEADING.fullmatch(body)):
            return True
    return has_attachment_exercise(text)


def chapter_knowledge_passages(text: str) -> list[str]:
    """Recover complete, titled statements from a chapter chunk also containing exercises."""
    passages = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for title, body in zip(lines, lines[1:]):
        if section := _SECTION_TITLE.fullmatch(title):
            title = section["title"]
        if (not re.fullmatch(r"[\w（）()·、 \-]{2,70}", title)
                or re.search(r"习题|练习|答案|解析|例题|目录|解答|证明题", title)
                or contains_exercise_material(title) or _ANSWER.match(title)):
            continue
        if (not body.endswith("。") or not re.search(r"称[为作]|定义|定理|当且仅当|满足", body)
                or _QUESTION.match(body) or _SUBQUESTION.match(body) or _ANSWER.match(body)
                or contains_exercise_material(body) or _TASK.search(body) or _PROOF_TASK.search(body)
                or _formula_incomplete(body)):
            continue
        passages.append(f"{title}\n{body}")
    return list(dict.fromkeys(passages))


def original_source_version(params: GenerateParams) -> str | None:
    """Resolve the version for original evidence, including older original requests."""
    if params.original_version is not None:
        return params.original_version
    if params.source_mode == "original" or params.variants_only:
        return params.source_version
    return None


def original_candidate_id(
    bank_id: str, scope: str, kind: QuestionType, stem: str, options: list[OptionItem],
    provenance: QuestionProvenance,
) -> str:
    """Bind a candidate to its bank, scope, source location and complete question text."""
    identity = (
        bank_id, source_text(scope), provenance.document_id, provenance.source_version,
        provenance.chunk_ids, provenance.page, provenance.section, provenance.paragraph,
        provenance.question_number, kind.value, source_text(stem),
        [(option.label, source_text(option.text)) for option in options],
    )
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
    return "q-src-" + sha256(encoded).hexdigest()[:32]


def matches_original(question: Question, exercise: SourceExercise) -> bool:
    """Compare an actual candidate with the full sourced exercise."""
    return question.type == exercise.kind and not is_source_edit(
        question.type, exercise.stem, exercise.options,
        question.type, question.stem, question.options,
    )


def _lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def _ordered_lines(blocks: list[dict]) -> Iterator[tuple[str, dict, bool]]:
    previous: dict = {}
    previous_lines: list[str] = []
    for block in blocks:
        lines = _lines(block["text"])
        old_index, index = previous.get("chunk_index"), block.get("chunk_index")
        adjacent = (
            previous.get("document_id") == block.get("document_id")
            and previous.get("source_version") == block.get("source_version")
            and isinstance(old_index, int) and index == old_index + 1
        )
        overlap = 0
        if adjacent:
            for size in range(min(len(lines), len(previous_lines)), 0, -1):
                if previous_lines[-size:] == lines[:size]:
                    overlap = size
                    break
        for offset, line in enumerate(lines[overlap:]):
            yield line, block, offset == 0 and not adjacent
        previous, previous_lines = block, lines


def _kind(section: str, stem: str, options: list[OptionItem]) -> QuestionType | None:
    if re.search(r"多[项選选]?选择|多选|有[两多]项", section + " " + stem):
        return QuestionType.multiple
    if options or "选择" in section:
        return QuestionType.single
    if "判断" in section or re.search(r"[（(]\s*(?:对|错|[√×])?\s*[）)]$", stem):
        return QuestionType.judge
    if "填空" in section or re.search(r"_{2,}|\\(?:underline|blank)\b", stem):
        return QuestionType.blank
    if _PROOF_TASK.search(stem) or re.search(r"(?:^|[\s/、.．])证明题(?=$|[\s/：:（(])", section):
        return QuestionType.proof
    if "简答" in section or re.search(r"^(?:试说明|说明|简述|解释|论述|回答)", stem):
        return QuestionType.essay
    if "计算" in section or re.search(
        r"(?:^|[，,。；;]\s*)(?:试?求(?!证)|计算|解(?:方程|不等式))", stem,
    ):
        return QuestionType.compute
    if "解答" in section or "论述" in section:
        return QuestionType.essay
    return None


def _math_spans(text: str) -> Iterator[tuple[int, int]]:
    start = 0
    closing = ""
    for token in _MATH.finditer(text):
        value = token[0]
        if value == closing:
            yield start, token.end()
            closing = ""
        elif value == "\n" and closing in ("$", r"\)"):
            yield start, token.start()
            closing = ""
        elif not closing and value in _MATH_CLOSE:
            start, closing = token.start(), _MATH_CLOSE[value]
    if closing:
        yield start, len(text)


def _split_options(text: str) -> tuple[str, list[OptionItem]]:
    masked = list(text)
    for start, end in _math_spans(text):
        masked[start:end] = " " * (end - start)
    labels = list(_OPTION.finditer("".join(masked)))
    if not labels:
        return text, []
    options = []
    for index, match in enumerate(labels):
        label = match[1] or match[2]
        label = chr(ord(label) - 0xFEE0) if ord(label) > 127 else label
        end = labels[index + 1].start() if index + 1 < len(labels) else len(text)
        options.append(OptionItem(label=label, text=text[match.end():end].strip()))
    return text[:labels[0].start()].rstrip(), options


def _formula_incomplete(text: str) -> bool:
    formula_text = normalize_latex(text)
    if latex_issue(formula_text):
        return True
    for start, end in _math_spans(formula_text):
        stack: list[str] = []
        for token in _FORMULA_GROUP.finditer(formula_text, start, end):
            if token[0] == "{":
                stack.append("}")
            elif token[1] == "begin":
                stack.append(token[2])
            elif token[0] == "}" or token[1] == "end":
                if not stack or stack.pop() != (token[2] or "}"):
                    return True
        if stack:
            return True
    return False


def complete_choice_options(options: list[OptionItem]) -> bool:
    """Check the full label set and each option while preserving source order."""
    return (
        2 <= len(options) <= 8
        and sorted(option.label for option in options) == list("ABCDEFGH"[:len(options)])
        and all(option.text.strip() and not _INCOMPLETE.search(option.text)
                and not _formula_incomplete(option.text) for option in options)
    )


def _missing_choice_options(stem: str, options: list[OptionItem]) -> bool:
    count = _OPTION_COUNT.search(stem)
    return not complete_choice_options(options) or bool(
        count and len(options) != int(_section_number(count[1].replace("两", "二")))
    )


def _within_scope(scope: str, section: str, text: str, blocks: list[dict]) -> bool:
    term = scope.strip().strip("「」")
    if not term or term in _WHOLE_DOCUMENT:
        return True
    if match := _PAGES.fullmatch(term):
        first, last = int(match[1]), int(match[2] or match[1])
        return all(isinstance(block.get("page"), int) and first <= block["page"] <= last
                   for block in blocks)
    chapter = _CHAPTER.match(term)
    decimal = _DECIMAL_SECTION.match(term)
    if chapter or decimal:
        headings = section.split(" / ")
        for heading in headings:
            heading = heading.strip()
            if chapter and (actual := _CHAPTER.match(heading)):
                if _section_number(chapter[1]) != _section_number(actual[1]) or chapter[2] != actual[2]:
                    continue
                topic = term[chapter.end():].strip(" ：:、")
                if not topic or source_text(topic) in source_text(heading):
                    return True
            elif decimal and (actual := _DECIMAL_SECTION.match(heading)):
                wanted = decimal[1].replace("．", ".")
                current = actual[1].replace("．", ".")
                topic = term[decimal.end():].strip(" 节：:、")
                if (current == wanted or current.startswith(wanted + ".")) and (
                    not topic or source_text(topic) in source_text(heading)
                ):
                    return True
        return False
    return source_text(term) in source_text(section + "\n" + text)


def _section_number(value: str) -> str:
    if value.isdecimal():
        return str(int(value))
    digits = {character: index for index, character in enumerate("零一二三四五六七八九")}
    total = digit = 0
    for character in value:
        if character in "十百":
            total += (digit or 1) * (10 if character == "十" else 100)
            digit = 0
        else:
            digit = digits.get(character, 0)
    return str(total + digit)


def _exercise(
    number: str, lines: list[str], blocks: list[dict], heading: str, scope: str, closed: bool,
    source: RetrievalSource,
) -> SourceExercise | None:
    start = blocks[0]
    source_section = str(start.get("section") or "").strip("# ")
    section = " / ".join(dict.fromkeys(
        part for part in (*heading.split(" / "), *source_section.split(" / ")) if part
    ))
    text = "\n".join(lines).strip()
    if not _within_scope(scope, section, text, blocks):
        return None
    page = start.get("page")
    paragraph = start.get("paragraph")
    chunk_ids = list(dict.fromkeys(block["chunk_id"] for block in blocks if block.get("chunk_id")))
    provenance = None
    same_source = all(block.get("source") == source for block in blocks)
    if same_source and start.get("document_id") and chunk_ids and (
        source == "simplified" or page is not None or (section and paragraph is not None)
    ):
        provenance = QuestionProvenance(
            source_role=source, document_id=start["document_id"],
            document_name=start.get("doc_name", ""), chunk_ids=chunk_ids, page=page,
            section=section, paragraph=paragraph, question_number=number or None,
            source_version=start.get("source_version"),
        )
    stem, options = _split_options(text)
    kind = _kind(section, stem, options)
    reason = None
    if not closed:
        reason = "原题边界无法核对"
    elif not stem or "�" in text:
        reason = "题面或必要材料缺失"
    elif _GRAPHIC_REFERENCE.search(text) and not (
        _TEXT_TABLE.search(text) and not re.search(r"图|!\[|<img\b", text)
    ):
        reason = "图表无法随原题交付"
    elif any(_formula_incomplete(field) for field in [stem, *(o.text for o in options)]):
        reason = "题面公式不完整"
    elif not same_source:
        reason = "题面与材料来源不符"
    elif _INCOMPLETE.search(stem):
        reason = "题面或必要材料缺失"
    elif kind in _CHOICE_TYPES and _missing_choice_options(stem, options):
        reason = "原题选项缺失或顺序无法核对"
    elif provenance is None:
        reason = "缺少原文页码或章节段落"
    elif kind is None:
        reason = "无法确认题型"
    if kind == QuestionType.judge and not options:
        options = _JUDGE_OPTIONS
    return SourceExercise(
        kind, stem, options,
        OriginalPartialItem(question_number=number or None, excerpt=text[:160], provenance=provenance,
                            reason=reason),
    )


def extract_source_exercises(
    blocks: list[dict], scope: str, check: Callable[[], None], *, complete_document: bool,
    source: RetrievalSource = "original",
) -> list[SourceExercise]:
    """Assemble numbered source exercises across adjacent chunks in the same document."""
    found: list[SourceExercise] = []
    headings: dict[int, str] = {}
    number = ""
    number_style = ""
    lines: list[str] = []
    used: list[dict] = []
    display_end = ""
    in_answers = False
    in_solution = False

    def finish(closed: bool) -> None:
        nonlocal number, number_style, lines, used, display_end
        if lines and (exercise := _exercise(
            number, lines, used, " / ".join(headings.values()), scope, closed, source,
        )):
            found.append(exercise)
        number, number_style, lines, used, display_end = "", "", [], [], ""

    def append(text: str, block: dict) -> None:
        nonlocal display_end
        lines.append(text)
        if not used or used[-1] is not block:
            used.append(block)
        for token in _MATH.finditer(text):
            if token[0] == display_end:
                display_end = ""
            elif not display_end and token[0] in ("$$", r"\["):
                display_end = _MATH_CLOSE[token[0]]

    inline_answer_block = None
    ordered = _ordered_lines(blocks)
    current = next(ordered, None)
    while current is not None:
        check()
        line, block, gap = current
        current = next(ordered, None)
        next_line = current[0] if current is not None and not current[2] else ""
        if gap:
            finish(bool(used and used[-1].get("source_boundary") is True))
            in_answers = False
            in_solution = False
            headings.clear()
        body = line.lstrip()
        if context := _SECTION_CONTEXT.match(body):
            if context[1] == block.get("section") or _PAGES.fullmatch(context[1]):
                body = body[context.end():]
        if display_end:
            append(body, block)
            continue
        marker = _MARKDOWN_HEADING.match(body)
        body = body[marker.end():] if marker else body
        example = _EXAMPLE.match(body)
        numbered = _QUESTION.match(body)
        subquestion = _SUBQUESTION.match(body)
        solution = _ANSWER.match(body)
        exercise_section = _EXERCISE_SECTION.fullmatch(body)
        practice_heading = _PRACTICE_HEADING.fullmatch(body)
        heading = (exercise_section or practice_heading or SECTION_NO.match(body)
                   or _CHAPTER.match(body) or _SECTION_TITLE.fullmatch(body))
        if lines and not marker and is_inline_answer(body, next_line):
            finish(True)
            in_solution = True
            # Older exam indexes grouped subsequent questions into the same answer chunk.
            inline_answer_block = block
        elif _SOLUTIONS_SECTION.match(body) or (
            marker and solution and solution["label"] in {"答案", "解析", "解答"}
        ) or (block.get("chunk_type") == "answer" and block is not inline_answer_block):
            finish(True)
            in_answers = True
        elif not in_answers and not heading and (
            example or numbered or (
                subquestion and not in_solution and number_style in ("", "subquestion")
            )
        ):
            match = example or numbered or subquestion
            assert match is not None
            finish(True)
            number = match[2] if example else match[1] or match[2]
            number_style = "subquestion" if match is subquestion else "numbered"
            in_solution = False
            append(body[match.end():], block)
        elif (source == "simplified" and not lines and not in_answers and not in_solution
              and not heading and not marker and not solution and block.get("chunk_type") == "question"
              and not any(_SECTION_TITLE.fullmatch(title) for title in headings.values())
              and (_TASK.search(body) or _PROOF_TASK.search(body) or _CHOICE_START.match(body))):
            number_style = "unnumbered"
            append(body, block)
        elif solution and lines and (
            (solution["label"] not in {"证明", "证"} or any(lines))
            and (solution["label"] != "证明" or not _SUBQUESTION.match(body[solution.end():]))
        ):
            finish(True)
            in_solution = True
        elif heading or marker:
            finish(True)
            if marker:
                level = len(marker[0].rstrip())
            elif practice_heading:
                level = 1 + max(
                    (depth for depth, title in headings.items()
                     if not _PRACTICE_HEADING.fullmatch(title)),
                    default=1,
                )
            else:
                level = 7 if SECTION_NO.match(body) else 2
            headings = {depth: title for depth, title in headings.items() if depth < level}
            headings[level] = body
            in_answers = False
            in_solution = False
        elif lines:
            append(body, block)
    finish(complete_document or bool(used and used[-1].get("source_boundary") is True))
    return found
