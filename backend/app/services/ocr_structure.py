"""Recover chapter starts from verified OCR headers without changing source paragraphs."""

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from operator import itemgetter
from typing import NamedTuple


class OcrContentBlock(NamedTuple):
    """A verified-cache OCR block; page zero is an internal marker for unknown location."""

    kind: str
    text: str
    page: int
    text_level: int | None = None

    @property
    def markdown(self) -> str:
        """Reconstruct the Markdown representation used for paragraph matching."""
        text = self.text
        if self.text_level is not None:
            text = f"{'#' * self.text_level} {text}"
        if self.kind == "equation" and not text.strip().startswith("$$"):
            text = f"$$ {text} $$"
        return text


class _Passage(NamedTuple):
    number: int
    matches: list[tuple[int, int]]
    lo: int
    hi: int


def locate_paragraph_pages(
    paragraphs: list[str], blocks: list[OcrContentBlock],
) -> dict[int, tuple[int, int]]:
    """Locate exact ordered passages, retaining unknown blocks as evidence against false matches.

    Only placements shared by the earliest and latest complete alignment between unique
    anchors are accepted. Ambiguous passages and passages touching unknown pages stay unset.
    """
    fragments = [
        (" ".join(part.split()), block.page if type(block.page) is int and block.page > 0 else 0)
        for block in blocks
        for part in re.split(r"\n[ \t]*\n", block.markdown.strip()) if part.strip()
    ]
    known_pages = [page for _, page in fragments if page > 0]
    if not fragments or any(left > right for left, right in zip(known_pages, known_pages[1:])):
        return {}
    starts: list[int] = []
    ends: dict[int, int] = {}
    offset = 0
    for index, (text, _) in enumerate(fragments):
        starts.append(offset)
        ends[offset + len(text)] = index
        offset += len(text) + 1
    stream = " ".join(text for text, _ in fragments)
    start_indices = {start: index for index, start in enumerate(starts)}
    cached: dict[str, list[tuple[int, int]]] = {}
    candidates: list[tuple[int, list[tuple[int, int]]]] = []
    for number, paragraph in enumerate(paragraphs, 1):
        key = " ".join(paragraph.split())
        if key not in cached:
            matches = []
            position = stream.find(key)
            while position >= 0:
                end = position + len(key)
                if position in start_indices and end in ends:
                    matches.append((start_indices[position], ends[end] + 1))
                position = stream.find(key, position + 1)
            cached[key] = matches
        if cached[key]:
            candidates.append((number, cached[key]))
    unique = [(number, matches[0]) for number, matches in candidates if len(matches) == 1]
    following_starts = [len(fragments)] * len(unique)
    cursor = len(fragments)
    for index in reversed(range(len(unique))):
        following_starts[index] = cursor
        cursor = min(cursor, unique[index][1][0])
    anchors: list[tuple[int, tuple[int, int]]] = []
    cursor = 0
    for index, (number, bounds) in enumerate(unique):
        if cursor <= bounds[0] and bounds[1] <= following_starts[index]:
            anchors.append((number, bounds))
        cursor = max(cursor, bounds[1])
    located = dict(anchors)
    anchor_numbers = [number for number, _ in anchors]
    boundaries = [(0, (0, 0)), *anchors, (len(paragraphs) + 1, (len(fragments), len(fragments)))]
    groups: list[list[_Passage]] = [[] for _ in boundaries[:-1]]
    # Each list matches one fixed-length string, so both endpoints increase together.
    by_start, by_end = itemgetter(0), itemgetter(1)
    for number, matches in candidates:
        if number in located:
            continue
        group = bisect_left(anchor_numbers, number)
        lower, upper = boundaries[group][1][1], boundaries[group + 1][1][0]
        lo = bisect_left(matches, lower, key=by_start)
        hi = bisect_right(matches, upper, lo, key=by_end)
        if lo < hi:
            groups[group].append(_Passage(number, matches, lo, hi))
    for group, passages in enumerate(groups):
        earliest: dict[int, tuple[int, int]] = {}
        latest: dict[int, tuple[int, int]] = {}
        cursor = boundaries[group][1][1]
        for number, matches, lo, hi in passages:
            index = bisect_left(matches, cursor, lo, hi, key=by_start)
            if index == hi:
                break
            earliest[number] = matches[index]
            cursor = matches[index][1]
        else:
            cursor = boundaries[group + 1][1][0]
            for number, matches, lo, hi in reversed(passages):
                index = bisect_right(matches, cursor, lo, hi, key=by_end) - 1
                if index < lo:
                    break
                latest[number] = matches[index]
                cursor = matches[index][0]
            else:
                located.update({number: bounds for number, bounds in earliest.items()
                                if latest[number] == bounds})
    return {
        number: (fragments[start][1], fragments[end - 1][1])
        for number, (start, end) in located.items() if all(page > 0 for _, page in fragments[start:end])
    }


_HEADING = re.compile(r"^#{1,6}\s+")
_CONTENTS = re.compile(r"^(?:目\s*[录錄]|contents|table of contents)$", re.I)
_CHAPTER = re.compile(r"^第\s*[\d零〇一二两三四五六七八九十百]+\s*章\s*\S+")
_SECTION = re.compile(r"^(?:第\s*[\d零〇一二三四五六七八九十百]+\s*节|§\s*\d)")
_TOC_PAGE = re.compile(r"(?:[.．·…⋯。]{2,}|\s{2,})\s*\d+\s*$")


def _key(text: str) -> str:
    return "".join(text.split())


def _contents_entries(paragraphs: list[str]) -> dict[str, tuple[str, str, int]]:
    """Read explicit chapter and first-section entries from the source contents."""
    entries: dict[str, tuple[str, str, int]] = {}
    active = False
    chapter: str | None = None
    for paragraph, block in enumerate(paragraphs, 1):
        for line in block.splitlines():
            title = _HEADING.sub("", line.strip()).strip("* ")
            if _CONTENTS.fullmatch(title):
                active = True
                chapter = None
                continue
            if not active:
                continue
            trailer = _TOC_PAGE.search(title)
            if trailer is None:
                if _HEADING.match(line.strip()):
                    active = False
                continue
            title = title[:trailer.start()].strip()
            if _CHAPTER.match(title):
                chapter = title
            elif chapter is not None and _SECTION.match(title):
                entries.setdefault(_key(chapter), (chapter, _key(title), paragraph))
                chapter = None
    return entries


def recover_chapter_starts(
    paragraphs: list[str], blocks: list[OcrContentBlock],
) -> dict[int, str]:
    """Require matching TOC, page header, section and adjacent source paragraph."""
    entries = _contents_entries(paragraphs)
    if not entries:
        return {}
    occurrences: dict[str, list[int]] = defaultdict(list)
    explicit_chapters: set[str] = set()
    for number, paragraph in enumerate(paragraphs, 1):
        occurrences[" ".join(paragraph.split())].append(number)
        if _HEADING.match(paragraph) and not _TOC_PAGE.search(paragraph):
            explicit_chapters.add(_key(_HEADING.sub("", paragraph)))

    by_page: dict[int, list[OcrContentBlock]] = defaultdict(list)
    for block in blocks:
        by_page[block.page].append(block)
    candidates: dict[str, set[int]] = defaultdict(set)
    for page_blocks in by_page.values():
        header = "".join(_key(block.text) for block in page_blocks if block.kind == "header")
        matched = [key for key in entries if key in header and key not in explicit_chapters]
        if len(matched) != 1:
            continue
        chapter_key = matched[0]
        _, first_section, contents_paragraph = entries[chapter_key]
        body = [block for block in page_blocks if block.kind == "text" and block.text.strip()]
        for section, following in zip(body, body[1:]):
            if (section.text_level is None or _key(section.text) != first_section
                    or following.text_level is not None or _TOC_PAGE.search(following.text)):
                continue
            starts = occurrences.get(" ".join(section.markdown.split()), [])
            next_paragraphs = occurrences.get(" ".join(following.markdown.split()), [])
            positions = [
                number for number in starts
                if number > contents_paragraph and number + 1 in next_paragraphs
            ]
            if len(positions) == 1:
                candidates[chapter_key].add(positions[0])

    recovered: dict[int, str] = {}
    for key, positions in candidates.items():
        if len(positions) == 1:
            number = next(iter(positions))
            if sum(number in other for other in candidates.values()) == 1:
                recovered[number] = entries[key][0]
    return recovered
