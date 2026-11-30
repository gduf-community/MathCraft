"""Extract source exercises only where their boundaries and location are known."""
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from app.schemas.question import (
    OptionItem,
    OriginalPartialItem,
    QuestionProvenance,
    QuestionType,
    normalize_latex,
)
from app.services.rag.chunking import ANSWER_START, SECTION_NO, SOURCE_QUESTION_NO

_QUESTION = re.compile(
    r"^\s*(?:[（(](\d{1,3})[）)]|(\d{1,3})\s*[、.．:：])\s*"
)
_EXAMPLE = re.compile(
    r"^(?:【\s*)?(?:例题?|习题)\s*(\d{1,3}(?:[-－.．]\d+)*)"
    r"(?=\s|[】.．、:：]|$)(?:\s*[】.．、:：])?\s*"
)
_OPTION = re.compile(r"(?<![A-Za-z0-9\\])([A-HＡ-Ｈ])\s*[.．、:：)）]\s*")
_ANSWER = re.compile(r"^\s*(?:[【［\[]\s*)?(?:参考答案|答案|解答|解析|解|证明)\s*(?:[】］\]:：]|$)")
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+")
_INCOMPLETE = re.compile(r"(?:见下图|如图所示|由下表|如表所示|缺页|缺图|无法识别|�|[，,：:、=+\-])\s*$")
_GRAPHIC_REFERENCE = re.compile(
    r"如[下右左上]?图|见[下右左上]?图|如[下]?表|见[下]?表|!\[|<img\b"
)
_TEXT_TABLE = re.compile(r"^\s*\|[^\n]+\|\n\s*\|(?:\s*:?-+:?\s*\|)+", re.M)
_CHAPTER = re.compile(r"^第\s*([一二三四五六七八九十百零〇0-9]+)\s*([章节单元篇]+)")
_DECIMAL_SECTION = re.compile(r"^(?:第\s*|§\s*)?(\d+(?:[.．]\d+)+)(?=\s|节|$)")
_WHOLE_DOCUMENT = {"当前所选知识库文档覆盖的知识点", "全文", "整本文档", "全部"}
_PAGES = re.compile(r"^(?:第\s*)?(\d+)\s*(?:[-—至到~～]\s*(\d+))?\s*页$")
_CHOICE_TYPES = {QuestionType.single, QuestionType.multiple}
_JUDGE_OPTIONS = [OptionItem(label="A", text="正确"), OptionItem(label="B", text="错误")]


def source_text(text: str) -> str:
    """Ignore whitespace and math delimiters while preserving the formula and text."""
    return re.sub(r"(?<!\\)\$+|\s+", "", normalize_latex(text))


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
    match = _EXAMPLE.match(text)
    if not match and SOURCE_QUESTION_NO.match(text):
        match = _QUESTION.match(text)
    return text[match.end():] if match else text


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


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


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
    if "多选" in section or "多项选择" in section:
        return QuestionType.multiple
    if options or "选择" in section:
        return QuestionType.single
    if "判断" in section or re.search(r"[（(]\s*(?:对|错|[√×])?\s*[）)]$", stem):
        return QuestionType.judge
    if "填空" in section or re.search(r"_{2,}|\\(?:underline|blank)\b", stem):
        return QuestionType.blank
    if "简答" in section or re.search(r"^(?:试说明|说明|简述|解释|论述|回答)", stem):
        return QuestionType.essay
    if "计算" in section or "证明" in section or re.search(r"^(?:试?[求证]|计算|证明|解(?:方程|不等式))", stem):
        return QuestionType.compute
    if "解答" in section or "论述" in section:
        return QuestionType.essay
    return None


def _within_scope(scope: str, section: str, text: str, blocks: list[dict]) -> bool:
    term = scope.strip().strip("「」")
    if not term or term in _WHOLE_DOCUMENT:
        return True
    if match := _PAGES.fullmatch(term):
        first, last = int(match[1]), int(match[2] or match[1])
        return any(isinstance(block.get("page"), int) and first <= block["page"] <= last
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
    if start.get("document_id") and chunk_ids and (
        page is not None or (section and paragraph is not None)
    ):
        provenance = QuestionProvenance(
            source_role="original", document_id=start["document_id"],
            document_name=start.get("doc_name", ""), chunk_ids=chunk_ids, page=page,
            section=section, paragraph=paragraph, question_number=number,
            source_version=start.get("source_version"),
        )
    labels = list(_OPTION.finditer(text))
    stem = text[:labels[0].start()].rstrip() if labels else text
    options = [
        OptionItem(label=chr(ord(match[1]) - 0xFEE0) if ord(match[1]) > 127 else match[1],
                   text=text[match.end():end].strip())
        for match, end in zip(labels, [*(label.start() for label in labels[1:]), len(text)])
    ]
    kind = _kind(section + " " + heading, stem, options)
    reason = None
    if not closed or not stem or "�" in text or _INCOMPLETE.search(stem):
        reason = "题面或必要材料缺失"
    elif _GRAPHIC_REFERENCE.search(text) and not (
        _TEXT_TABLE.search(text) and not re.search(r"图|!\[|<img\b", text)
    ):
        reason = "图表无法随原题交付"
    elif len(re.findall(r"(?<!\\)\$", stem)) % 2:
        reason = "题面公式不完整"
    elif start.get("source") != "original":
        reason = "缺少原文证据"
    elif kind in _CHOICE_TYPES and (
        len(options) < 2 or sorted(option.label for option in options) != list("ABCDEFGH"[:len(options)])
        or any(not option.text or _INCOMPLETE.search(option.text) for option in options)
    ):
        reason = "原题选项缺失或顺序无法核对"
    elif provenance is None:
        reason = "缺少原文页码或章节段落"
    elif kind is None:
        reason = "无法确认题型"
    if kind == QuestionType.judge and not options:
        options = _JUDGE_OPTIONS
    return SourceExercise(
        kind, stem, options,
        OriginalPartialItem(question_number=number, excerpt=text[:160], provenance=provenance,
                            reason=reason),
    )


def extract_source_exercises(
    blocks: list[dict], scope: str, check: Callable[[], None], *, complete_document: bool,
) -> list[SourceExercise]:
    """Assemble numbered source exercises across adjacent chunks in the same document."""
    found: list[SourceExercise] = []
    headings: dict[int, str] = {}
    number = ""
    lines: list[str] = []
    used: list[dict] = []
    in_answers = False

    def finish(closed: bool) -> None:
        nonlocal number, lines, used
        if number and (exercise := _exercise(
            number, lines, used, " / ".join(headings.values()), scope, closed,
        )):
            found.append(exercise)
        number, lines, used = "", [], []

    for line, block, gap in _ordered_lines(blocks):
        check()
        if gap:
            finish(False)
            in_answers = False
            headings.clear()
        marker = _MARKDOWN_HEADING.match(line)
        body = line[marker.end():] if marker else line
        example = _EXAMPLE.match(body)
        numbered = _QUESTION.match(body) if not marker and (
            SOURCE_QUESTION_NO.match(body) or (not number and body.startswith(("（", "(")))

        ) else None
        if ANSWER_START.match(body):
            finish(True)
            in_answers = True
        elif not in_answers and (match := example or numbered):
            finish(True)
            number = (match[1] or match[2]) if numbered else match[1]
            lines = [body[match.end():]]
            used = [block]
        elif _ANSWER.match(body):
            finish(True)
        elif SECTION_NO.match(body) or marker or _CHAPTER.match(body):
            finish(True)
            level = len(marker[0].rstrip()) if marker else 7 if SECTION_NO.match(body) else 2
            headings = {depth: title for depth, title in headings.items() if depth < level}
            headings[level] = body
            in_answers = False
        elif number:
            lines.append(line)
            if used[-1] is not block:
                used.append(block)
    finish(complete_document or bool(used and used[-1].get("source_boundary") is True))
    return found
