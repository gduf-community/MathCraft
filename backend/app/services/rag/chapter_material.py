"""Resolve chapter boundaries from pinned published document chunks."""
import json
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TypedDict

from sqlalchemy import select

from app.db import SessionLocal
from app.models.bank import Document, DocumentChunk, RetrievalSource
from app.schemas.question import TemporaryChapterRange
from app.services.generation_cancellation import check_cancellation
from app.services.knowledge_simplify import has_effective_content, is_contents_title
from app.services.rag import retrieval
from app.services.rag.material_retrieval import MaterialScope

_NUMBER = r"[0-9零〇一二两三四五六七八九十百千]+"
_CHAPTER = re.compile(
    rf"^(?:第\s*(?P<zh>{_NUMBER})\s*章"
    r"|(?:chapter|chap\.)\s+(?P<en>[0-9]+)\b)"
    r"\s*[:：.．、\-—]?\s*(?P<title>.*)$",
    re.IGNORECASE,
)
_CHAPTER_NUMBER = re.compile(rf"^(?P<number>{_NUMBER})(?:\s*章)?$")
_SELECTOR_SEPARATOR = re.compile(r"[\s:、.]+")
_APPENDIX = re.compile(r"^(?:附\s*[录錄]|appendix\b)(?P<suffix>.*)$", re.IGNORECASE)
_APPENDIX_LABEL = re.compile(
    r"^(?:[\s:、.\-—]|[A-Z一二三四五六七八九\d]+(?:[\s:、.\-—]|$)|[A-Z](?=[\u3400-\u9fff]))",
)
_TERMINATOR = re.compile(
    r"^(?:参考文献|索引|后记|[上中下]册|第\s*[0-9一二三四五六七八九十]+\s*[篇卷].*|"
    r"(?:part|volume)\s+[0-9IVX]+(?:\s+.*)?|bibliography|references|index|epilogue)$",
    re.IGNORECASE,
)
_FRONT_MATTER = re.compile(
    r"^(?:[前序]言|序|导读|绪论|preface|foreword|introduction)$", re.IGNORECASE,
)
_HEADING = re.compile(r"^#{1,6}\s+")
_CONTEXT = re.compile(r"^\[([^\]\n]+)\][ \t]+")
_PAGE_CONTEXT = re.compile(r"^第\s*\d+\s*页$")
_TOC_BULLET = re.compile(r"^(?:[-*+]|\d{1,3}[.)])\s+")
_TOC_LINK = re.compile(r"^\[(?P<label>[^\]]+)\]\(#[^)]+\)$")
_TOC_PAGE = re.compile(r"(?:[.·…⋯。]{2,}|\s{2,})\s*\d+\s*$")
_NAVIGATION = re.compile(r"[.·…⋯。]{2,}|^\s*[-*+]\s+|\]\(#|\s{2,}\d+\s*$")
_PATH_SEPARATOR = re.compile(r"\s+(?:/|>|·)\s+")
_DIGITS = "零一二三四五六七八九"


@dataclass(frozen=True)
class Chapter:
    """A chapter located in a pinned document, in reading order."""

    id: str
    title: str
    order: int
    original_available: bool
    simplified_available: bool


@dataclass(frozen=True)
class ChapterCatalog:
    """Verified chapters and the state of whole-document coverage."""

    chapters: tuple[Chapter, ...]
    issues: tuple[str, ...]

    @property
    def complete(self) -> bool:
        """Whether all chapter boundaries and document coverage were verified."""
        return bool(self.chapters) and not self.issues

    @property
    def whole_book_supported(self) -> bool:
        """Whether a request for the whole document can use the catalog."""
        return self.complete

    @property
    def reason(self) -> str | None:
        """Explain why the catalog needs a narrower scope."""
        return "；".join(self.issues) if self.issues else None


class ChapterRetrievalKwargs(TypedDict):
    """Arguments shared by chapter-scoped retrieval entry points."""

    document_id: str
    source: RetrievalSource
    version: str | None
    chunk_ids: tuple[str, ...]


@dataclass(frozen=True)
class ChapterMaterial:
    """Ordered evidence and candidate IDs for one chapter."""

    chapter: Chapter
    document_id: str
    original_version: str | None
    simplified_version: str | None
    original_blocks: list[dict]
    simplified_blocks: list[dict]
    issues: tuple[str, ...]

    def retrieval_kwargs(self, source: RetrievalSource) -> ChapterRetrievalKwargs:
        """Bind retrieval to the pinned source and chunks wholly inside this chapter."""
        blocks = self.original_blocks if source == "original" else self.simplified_blocks
        return {
            "document_id": self.document_id,
            "source": source,
            "version": self.original_version if source == "original" else self.simplified_version,
            "chunk_ids": tuple(block["chunk_id"] for block in blocks if block["chapter_indexable"]),
        }


@dataclass
class _Span:
    number: int
    title: str
    original: list[dict] = field(default_factory=list)
    simplified: list[dict] = field(default_factory=list)

    def has_body(self) -> bool:
        return any(block["chapter_body"] for block in self.original)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def _number(value: str) -> int:
    if value.isdecimal():
        return int(value)
    value = value.replace("〇", "零").replace("两", "二")
    if all(char in _DIGITS for char in value):
        return int("".join(str(_DIGITS.index(char)) for char in value))
    total = digit = 0
    for char in value:
        if char in "十百千":
            total += (digit or 1) * 10 ** ("十百千".index(char) + 1)
            digit = 0
        elif char in _DIGITS:
            digit = _DIGITS.index(char)
        else:
            return 0
    return total + digit


def _chapter_heading(line: str) -> tuple[int, str] | None:
    title = " ".join(_HEADING.sub("", _normalize(line)).strip("*# ").split())
    match = _CHAPTER.fullmatch(title)
    if not match or _NAVIGATION.search(line) or len(title) > 100:
        return None
    if re.search(r"[。；!?！？]", match["title"]) or match["title"].startswith(("的", "中，")):
        return None
    number = _number(match["zh"] or match["en"])
    return (number, title) if number > 0 else None


def matches_chapter_selector(chapter_title: str, selector: str) -> bool:
    """Match a normalized full title, chapter number, or the title after its number."""
    chapter_title = _normalize(chapter_title)
    selector = _normalize(selector)
    key = _SELECTOR_SEPARATOR.sub("", selector).casefold()
    if not key:
        return False
    if key == _SELECTOR_SEPARATOR.sub("", chapter_title).casefold():
        return True
    chapter = _CHAPTER.fullmatch(chapter_title)
    if chapter is None:
        return False
    number = _number(chapter["zh"] or chapter["en"])
    if numbered := _CHAPTER.fullmatch(selector):
        if _number(numbered["zh"] or numbered["en"]) != number:
            return False
        key = _SELECTOR_SEPARATOR.sub("", numbered["title"]).casefold()
        if not key:
            return True
    elif bare := _CHAPTER_NUMBER.fullmatch(selector):
        return _number(bare["number"]) == number
    return key == _SELECTOR_SEPARATOR.sub("", chapter["title"]).casefold()


_SCOPE_CHAPTER = re.compile(
    rf"第\s*({_NUMBER})\s*(?:章?\s*[-~～至到—]\s*第?\s*({_NUMBER})\s*)?章"
)


def explicit_chapter_numbers(message: str) -> list[int]:
    """Read numbered chapter selections and per-chapter counts in a generation request."""
    selected: list[int] = []
    for clause in re.split(r"[。；;！？!?\n]", _normalize(message)):
        for match in _SCOPE_CHAPTER.finditer(clause):
            before = clause[:match.start()].rstrip()
            after = clause[match.end():].lstrip()
            scope = re.search(
                r"(?:^|请|按|按照|依据|针对|范围为|范围是|覆盖|选取|从|[、，,和与及]|章节[（(])$", before,
            )
            quota = re.match(r"(?:各|共|出)?\s*\d+\s*[道题]", after)
            if not (scope or quota) or re.search(r"(?:不|别|不要)(?:按|包括|覆盖|选取)?$", before):
                continue
            start = _number(match[1])
            end = _number(match[2]) if match[2] else start
            if 0 < start <= end and end - start <= 100:
                selected.extend(range(start, end + 1))
    return list(dict.fromkeys(selected))


def _same_chapter_title(first: str, second: str) -> bool:
    return matches_chapter_selector(first, second) and matches_chapter_selector(second, first)


def _toc_chapter(line: str) -> tuple[int, str] | None:
    label = _TOC_BULLET.sub("", _normalize(line)).strip("* ")
    label = _TOC_PAGE.sub("", label).strip("* ")
    if link := _TOC_LINK.fullmatch(label):
        label = link["label"]
    return _chapter_heading(label)


def capture_chapter_contents(blocks: Iterable[tuple[str, str]]) -> list[str] | None:
    """Read explicit TOC titles from source text and parser heading paths before chunking."""
    contents: list[str] = []
    active = False
    structured = False
    pending: str | None = None
    for text, section in blocks:
        contents_section = any(is_contents_title(part) for part in _PATH_SEPARATOR.split(section))
        if structured and not contents_section:
            break
        if contents_section:
            structured = active = True
        for line in text.splitlines():
            line = _normalize(line)
            if is_contents_title(_HEADING.sub("", line).strip("*# ")):
                active = True
                continue
            if not active:
                continue
            if entry := _toc_chapter(line):
                if pending is not None:
                    contents.append(pending)
                    pending = None
                if structured or _NAVIGATION.search(line) or _TOC_BULLET.match(line):
                    contents.append(entry[1])
                else:
                    pending = entry[1]
            elif not structured and has_effective_content(line) and not (
                _NAVIGATION.search(line) or _TOC_BULLET.match(line)
            ):
                if contents and pending and _same_chapter_title(contents[0], pending):
                    return contents
                return None
    return contents if structured and contents else None


def _published_contents(scope: MaterialScope) -> list[tuple[int, str]]:
    statement = select(Document.chapter_contents_json).where(
        Document.id == scope.document_id,
        Document.bank_id == scope.bank_id,
        Document.original_version == scope.original_version,
    )
    with SessionLocal() as db:
        payload = db.scalar(statement)
    if payload is None:
        return []
    try:
        titles = json.loads(payload)
    except json.JSONDecodeError:
        return []
    if not isinstance(titles, list):
        return []
    contents: list[tuple[int, str]] = []
    for title in titles:
        if not isinstance(title, str) or (entry := _chapter_heading(title)) is None:
            return []
        contents.append(entry)
    return contents


def _is_appendix_heading(line: str, *, structured: bool = False) -> bool:
    normalized = _normalize(line)
    marked = _HEADING.match(normalized)
    heading = _HEADING.sub("", normalized).strip("*# ")
    appendix = _APPENDIX.fullmatch(heading)
    if appendix is None or len(heading) > 100 or _NAVIGATION.search(line):
        return False
    suffix = appendix["suffix"]
    if re.search(r"[。；!?！？]", suffix):
        return False
    return structured or marked is not None or not suffix or bool(_APPENDIX_LABEL.match(suffix))


def _line_context(
    line: str, section: str, *, use_section: bool = False,
) -> tuple[str, list[str]]:
    prefix = _CONTEXT.match(line)
    if prefix is None:
        return line, _PATH_SEPARATOR.split(section) if use_section and section else []
    if _PAGE_CONTEXT.fullmatch(prefix[1]):
        return line[prefix.end():], _PATH_SEPARATOR.split(section) if use_section and section else []
    path = prefix[1]
    if (
        " > " in path or path == section or section.startswith(path + " > ")
        or is_contents_title(path) or _chapter_heading(path)
        or _is_appendix_heading(path, structured=True)
    ):
        return line[prefix.end():], _PATH_SEPARATOR.split(path)
    return line, []


def _append_piece(
    span: _Span, row: dict, lines: list[str], body: bool, *, indexable: bool,
) -> None:
    if not lines:
        return
    text = "\n".join(lines).strip()
    span.original.append({
        **row,
        "text": text,
        "section": (row["section"] or span.title) if indexable else span.title,
        "chapter_indexable": indexable,
        "chapter_body": body,
        "source_boundary": False,
    })


def _close_boundary(span: _Span | None) -> None:
    if span is not None and span.original:
        span.original[-1]["source_boundary"] = True


def _overlap(previous: str, current: str) -> int:
    # Overlapping historical chunks can repeat a heading or the text before it.
    # Require enough exact text to distinguish a repeated line from a copied suffix.
    minimum = 12
    if len(current) < minimum:
        return 0
    prefix = current[:minimum]
    start = previous.find(prefix, max(0, len(previous) - min(len(current), 1024)))
    while start >= 0:
        if current.startswith(previous[start:]):
            return len(previous) - start
        start = previous.find(prefix, start + 1)
    return 0


def _scan_original(
    rows: list[dict], cancel_check: Callable[[], None] | None,
    *, published_contents: Collection[tuple[int, str]] = (),
    chapter_starts: dict[int, list[str]] | None = None,
) -> tuple[list[_Span], list[str]]:
    spans: list[_Span] = []
    issues: list[str] = []
    active: _Span | None = None
    previous_index = -1
    previous_text = ""
    toc: list[tuple[int, str]] = []
    in_contents = False
    outside_body = False
    in_front_matter = False

    for row in rows:
        check_cancellation(cancel_check)
        if row["chunk_index"] != previous_index + 1:
            active = None
            previous_text = ""
            issues.append("原文切片顺序存在缺口")
        previous_index = row["chunk_index"]
        raw = row["text"]
        overlap = _overlap(previous_text, raw)
        previous_text = raw
        lines = raw[overlap:].splitlines()
        # Markdown chunks carry a heading path on each source paragraph. The row's
        # section can already name the next chapter while these lines are still in the last.
        has_paths = any(_CONTEXT.match(line.lstrip()) and " > " in line.partition("]")[0]
                        for line in lines)
        prior = active
        overlap_in_prior = bool(overlap and prior and prior.original
                                and prior.original[-1]["text"].endswith(raw[:overlap].rstrip()))
        pending: list[str] = []
        body = False
        divided = False
        for line_index, line in enumerate(lines):
            source_line, path = _line_context(
                line.strip(), row["section"], use_section=line_index == 0 and not has_paths,
            )
            heading = _HEADING.sub("", _normalize(source_line)).strip("*# ")
            context = next((item for part in path if (item := _chapter_heading(part))), None)
            chapter = _chapter_heading(source_line)
            if context and not chapter and (
                active is None or not _same_chapter_title(context[1], active.title)
            ):
                chapter = context

            contents_title = is_contents_title(heading)
            contents_path = bool(path and is_contents_title(path[-1]))
            if contents_title or contents_path:
                if not in_contents and spans:
                    issues.append("目录出现在正文章节之后，无法确认整书章节覆盖")
                if active is not None:
                    _append_piece(active, row, pending, body, indexable=False)
                    active = None
                pending, body, divided = [], False, True
                in_contents = True
                in_front_matter = False
                if contents_title:
                    continue
            navigation = _NAVIGATION.search(source_line) or _TOC_BULLET.match(source_line)
            if in_contents and navigation:
                if entry := _toc_chapter(source_line):
                    toc.append(entry)
                    continue
                if active is None:
                    continue
            if (
                _is_appendix_heading(source_line)
                or any(_is_appendix_heading(part, structured=True) for part in path)
                or (_TERMINATOR.fullmatch(heading) and not context)
            ):
                if active is not None:
                    _append_piece(active, row, pending, body, indexable=False)
                    _close_boundary(active)
                active = None
                pending, body, divided = [], False, True
                in_front_matter = True
                in_contents = False
                continue
            if chapter is not None:
                number, title = chapter
                if chapter_starts is not None:
                    chapter_starts.setdefault(row["chunk_index"], []).append(title)
                if active is not None:
                    if pending:
                        _append_piece(active, row, pending, body, indexable=False)
                        divided = True
                    _close_boundary(active)
                    if not active.has_body() and in_contents:
                        toc.append((active.number, active.title))
                in_front_matter = False
                pending, body = [], False
                active = _Span(number, title)
                spans.append(active)
            elif active is None:
                in_front_matter |= bool(_FRONT_MATTER.fullmatch(heading))
                if not in_contents and not in_front_matter and has_effective_content(source_line):
                    outside_body = True
                divided = True
                continue
            if active is not None:
                if chapter is None or context == chapter:
                    body |= has_effective_content(source_line)
                    if body:
                        in_contents = False
                pending.append(line)
        if active is not None:
            section_chapters = [entry for part in _PATH_SEPARATOR.split(row["section"])
                                if (entry := _chapter_heading(part))]
            same_section = all(_same_chapter_title(title, active.title)
                               for _, title in section_chapters)
            _append_piece(
                active, row, pending, body,
                indexable=not divided and pending == lines and same_section and
                (not overlap or (prior is active and overlap_in_prior)),
            )

    _close_boundary(active)
    valid = [span for span in spans if span.has_body()]
    empty = {span.number for span in spans if not span.has_body()}
    counts = Counter(span.number for span in valid)
    if any(count > 1 for count in counts.values()):
        issues.append("原文出现重复章号，无法唯一定位")
    valid = [span for span in valid if counts[span.number] == 1]
    numbers = [span.number for span in valid]
    stored = dict(published_contents)
    catalog = list(published_contents) if stored else toc
    if not valid:
        issues.append("原文没有可核验的章标题和正文")
    elif not catalog:
        issues.append("固定的原文版本缺少可核对的章目录，无法确认整书章节覆盖")
    elif numbers != list(range(1, len(numbers) + 1)) or [n for n, _ in catalog] != numbers:
        issues.append("固定的原文目录与可核验正文章号不一致")
    elif any(not _same_chapter_title(span.title, title)
             for span, (_, title) in zip(valid, catalog, strict=True)):
        issues.append("固定的原文目录与可核验正文标题不一致")
    elif stored and any(n not in stored or not _same_chapter_title(stored[n], title)
                        for n, title in toc):
        issues.append("已发布目录与原文切片保留的目录不一致")
    if empty - set(numbers):
        issues.append("部分章节缺少可核验的正文")
    if outside_body:
        issues.append("存在无法归属章节的正文")
    return valid, list(dict.fromkeys(issues))


def _attach_simplified(
    spans: list[_Span], rows: list[dict], source: MaterialScope,
    cancel_check: Callable[[], None] | None,
) -> None:
    if source.original_version == source.simplified_version:
        shared = {row["chunk_id"]: row for row in rows}
        for span in spans:
            for block in span.original:
                check_cancellation(cancel_check)
                if row := shared.get(block["chunk_id"]):
                    span.simplified.append({**block, "source": row["source"]})
        return

    paragraphs: dict[int, _Span | None] = {}
    for span in spans:
        for block in span.original:
            if isinstance(paragraph := block["paragraph"], int):
                paragraphs[paragraph] = (
                    span if paragraph not in paragraphs and block["chapter_indexable"] else None
                )
    positions = sorted(paragraphs)
    last_span: _Span | None = None
    last_index = -2
    for index, row in enumerate(rows):
        check_cancellation(cancel_check)
        start, end = row["original_paragraph_start"], row["original_paragraph_end"]
        if not (
            row["original_source_version"] == source.original_version
            and isinstance(start, int) and isinstance(end, int) and 0 < start <= end
        ):
            continue
        left, right = bisect_left(positions, start), bisect_right(positions, end)
        # Every paragraph in the published range must exist and belong to one chapter.
        if right - left != end - start + 1:
            continue
        span = paragraphs[positions[left]]
        if span is None or any(paragraphs[p] is not span for p in positions[left:right]):
            continue
        headings = _PATH_SEPARATOR.split(row["section"]) + row["text"].splitlines()
        if any(
            _is_appendix_heading(heading)
            or ((chapter := _chapter_heading(heading)) is not None
                and not _same_chapter_title(chapter[1], span.title))
            for heading in headings
        ):
            continue
        if last_span is not None and last_span is not span and last_index == index - 1:
            last_span.simplified[-1]["source_boundary"] = True
        span.simplified.append({
            **row, "chapter_indexable": True,
            "source_boundary": index == len(rows) - 1 or row.get("source_boundary") is True,
        })
        last_span, last_index = span, index


def load_snapshot(
    scope: MaterialScope, cancel_check: Callable[[], None] | None = None,
    *, temporary_chapters: Sequence[TemporaryChapterRange] = (),
) -> tuple[ChapterCatalog, dict[str, ChapterMaterial]]:
    """Read the catalog and all chapter material from the same pinned sources."""
    check_cancellation(cancel_check)
    if not (scope.bank_id and scope.document_id and scope.original_version):
        if temporary_chapters:
            raise ValueError("临时章节必须绑定已固定的原文版本")
        return ChapterCatalog((), ("缺少已固定的原文版本",)), {}
    original = retrieval.ordered_blocks(
        scope.bank_id, scope.document_id, source="original", version=scope.original_version,
    )
    if not original:
        if temporary_chapters:
            raise ValueError("临时章节固定的原文版本没有可读取的正文")
        return ChapterCatalog((), ("固定的原文版本没有可读取的正文",)), {}
    chapter_starts: dict[int, list[str]] = {}
    spans, issues = _scan_original(
        original, cancel_check, published_contents=_published_contents(scope),
        chapter_starts=chapter_starts,
    )
    temporary_spans = _temporary_spans(
        scope, original, spans, temporary_chapters, cancel_check, chapter_starts,
    )
    if temporary_spans:
        issues.append("临时章节仅覆盖已定位段落，不能据此确认全书目录完整")
    all_spans = [*spans, *temporary_spans]
    if all_spans and scope.simplified_version:
        simplified = retrieval.ordered_blocks(
            scope.bank_id, scope.document_id, source="simplified", version=scope.simplified_version,
        )
        _attach_simplified(all_spans, simplified, scope, cancel_check)

    materials: dict[str, ChapterMaterial] = {}
    identified = [(span, None) for span in spans] + [
        (span, item.reference.id)
        for span, item in zip(temporary_spans, temporary_chapters, strict=True)
    ]
    identified.sort(key=lambda item: item[0].original[0]["chunk_index"])
    for order, (span, temporary_id) in enumerate(identified, 1):
        check_cancellation(cancel_check)
        identity = f"{scope.document_id}\n{scope.original_version}\n{span.number}"
        chapter_id = "ch_" + sha256(identity.encode()).hexdigest()[:24]
        if temporary_id is not None:
            chapter_id = temporary_id
        chapter = Chapter(
            chapter_id, span.title, order, bool(span.original), bool(span.simplified),
        )
        material_issues = () if span.simplified else ("本章没有与固定原文版本对齐的简化稿",)
        materials[chapter_id] = ChapterMaterial(
            chapter, scope.document_id, scope.original_version, scope.simplified_version,
            span.original, span.simplified, material_issues,
        )
    chapters = tuple(material.chapter for material in materials.values())
    return ChapterCatalog(chapters, tuple(issues)), materials


def chapter_reading_hints(scope: MaterialScope, known_titles: set[str]) -> list[dict]:
    """Locate promising original paragraphs using version-matched simplified section paths."""
    if not (scope.document_id and scope.original_version and scope.simplified_version):
        return []
    chunk = DocumentChunk
    statement = select(
        chunk.section, chunk.original_paragraph_start, chunk.original_paragraph_end,
    ).where(
        chunk.bank_id == scope.bank_id, chunk.document_id == scope.document_id,
        chunk.source_version == scope.simplified_version, chunk.has_simplified.is_(True),
        chunk.original_source_version == scope.original_version,
        chunk.original_paragraph_start > 0,
        chunk.original_paragraph_end >= chunk.original_paragraph_start,
    ).distinct()
    bounds: dict[str, tuple[int, int]] = {}
    with SessionLocal() as db:
        for section, first, last in db.execute(statement):
            if first is None or last is None:
                continue
            for part in _PATH_SEPARATOR.split(section or ""):
                heading = _chapter_heading(part)
                if heading:
                    title = heading[1]
                    if title not in known_titles:
                        low, high = bounds.get(title, (first, last))
                        bounds[title] = min(low, first), max(high, last)
                    break
    return [
        {"title": title, "first_linked_paragraph": low, "last_linked_paragraph": high}
        for title, (low, high) in sorted(bounds.items(), key=lambda entry: entry[1])
    ]


def _paragraphs(rows: list[dict]) -> dict[int, list[dict]]:
    paragraphs: dict[int, list[dict]] = {}
    for row in rows:
        paragraph = row.get("paragraph")
        if type(paragraph) is int and paragraph > 0:
            paragraphs.setdefault(paragraph, []).append(row)
    return paragraphs


def read_original_paragraphs(
    scope: MaterialScope, start_paragraph: int = 1, limit: int = 40,
    cancel_check: Callable[[], None] | None = None,
) -> dict:
    """Page through real paragraph coordinates, headings and pages of a pinned original."""
    from app.services.rag import pdf_context

    check_cancellation(cancel_check)
    if not scope.original_version:
        raise ValueError("没有可读取的固定原文版本")
    if start_paragraph < 1 or not 1 <= limit <= 80:
        raise ValueError("起始段落应为一基正数，每次读取 1 至 80 段")
    rows = retrieval.ordered_blocks(
        scope.bank_id, scope.document_id, source="original", version=scope.original_version,
    )
    paragraphs = _paragraphs(rows)
    positions = [position for position in sorted(paragraphs) if position >= start_paragraph]
    excerpts = []
    for position in positions[:limit]:
        check_cancellation(cancel_check)
        blocks = paragraphs[position]
        excerpts.append({
            "paragraph": position, "pages": list(dict.fromkeys(row.get("page") for row in blocks)),
            "sections": list(dict.fromkeys(row.get("section", "") for row in blocks)),
            "text": "\n".join(row["text"] for row in blocks)[:6000],
            "pdf_references": [pdf_context.reference(row) for row in blocks],
        })
    return {"original_version": scope.original_version, "paragraphs": excerpts,
            "next_paragraph": positions[limit] if len(positions) > limit else None,
            "last_paragraph": max(paragraphs, default=None)}


def _temporary_spans(
    scope: MaterialScope, rows: list[dict], official: list[_Span],
    ranges: Sequence[TemporaryChapterRange], cancel_check: Callable[[], None] | None,
    chapter_starts: dict[int, list[str]],
) -> list[_Span]:
    paragraphs = _paragraphs(rows)
    occupied: set[int] = set()
    spans = []
    for item in ranges:
        check_cancellation(cancel_check)
        if (item.bank_id, item.document_id, item.original_version) != (
            scope.bank_id, scope.document_id, scope.original_version,
        ):
            raise ValueError("临时章节不属于当前授权教材的固定原文版本")
        positions = [p for p in sorted(paragraphs)
                     if item.start_paragraph <= p <= item.end_paragraph]
        if len(positions) != item.end_paragraph - item.start_paragraph + 1:
            raise ValueError("临时章节段落越界或原文存在缺口")
        if occupied.intersection(positions):
            raise ValueError("临时章节范围互相重叠")
        for position, anchor in ((positions[0], item.start_anchor), (positions[-1], item.end_anchor)):
            text = "\n".join(row["text"] for row in paragraphs[position])
            if _normalize(anchor) not in _normalize(text):
                raise ValueError("临时章节起止锚点与固定原文不匹配")
        selected_positions = set(positions)
        selected = [row for row in rows if row.get("paragraph") in selected_positions]
        opening = paragraphs[positions[0]]
        if not any(
            _HEADING.match(line.strip()) or _chapter_heading(line)
            or re.match(r"^(?:§\s*\d|\d+[.．]\d|第.+节)", line.strip())
            for row in opening for line in row["text"].splitlines()
            if _normalize(item.start_anchor) in _normalize(line)
        ):
            raise ValueError("临时章节起点需以实际正文标题或小节标题为锚点")
        for row in selected:
            if any(not _same_chapter_title(title, item.title)
                   for title in chapter_starts.get(row["chunk_index"], [])):
                raise ValueError("临时章节不能覆盖其他章节的明确章首")
            sections = _PATH_SEPARATOR.split(row["section"])
            headings = row["text"].splitlines()
            if any(is_contents_title(_HEADING.sub("", heading).strip())
                   or _is_appendix_heading(heading, structured=True)
                   or _TERMINATOR.fullmatch(_HEADING.sub("", heading).strip())
                   for heading in [*sections, *headings]) or any(
                       (chapter := _chapter_heading(heading)) is not None
                       and not _same_chapter_title(chapter[1], item.title) for heading in headings
                   ):
                raise ValueError("临时章节不能跨入目录、附录或其他章节")
        if not any(has_effective_content(row["text"]) for row in selected):
            raise ValueError("临时章节范围没有有效正文")
        number = _chapter_heading(item.title)
        span = _Span(number[0] if number else len(official) + len(spans) + 1, item.title)
        span.original = [
            {**row, "section": item.title,
             "chapter_indexable": True, "chapter_body": has_effective_content(row["text"]),
             "source_boundary": index == len(selected) - 1}
            for index, row in enumerate(selected)
        ]
        occupied.update(positions)
        spans.append(span)
    if occupied:
        replaced = {
            id(span) for span in official for item in ranges
            if _same_chapter_title(span.title, item.title)
            and span.original[0].get("paragraph") == item.start_paragraph
            and any(_same_chapter_title(title, item.title) for title in chapter_starts.get(
                span.original[0]["chunk_index"], [],
            ))
        }
        official[:] = [span for span in official if id(span) not in replaced]
        for span in official:
            span.original = [block for block in span.original
                             if block.get("paragraph") not in occupied]
            for index, block in enumerate(span.original):
                if (index == len(span.original) - 1
                        or span.original[index + 1]["chunk_index"] > block["chunk_index"] + 1):
                    block["source_boundary"] = True
        official[:] = [span for span in official if span.has_body()]
    official_numbers = {span.number for span in official}
    numbers = [heading[0] for span in spans if (heading := _chapter_heading(span.title))]
    if len(numbers) != len(set(numbers)) or official_numbers.intersection(numbers):
        raise ValueError("临时章节章号与其他已定位章节重复")
    return spans
