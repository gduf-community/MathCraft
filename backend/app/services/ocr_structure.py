"""Recover chapter starts from verified OCR headers without changing source paragraphs."""

import re
from collections import defaultdict
from typing import NamedTuple


class OcrContentBlock(NamedTuple):
    """An OCR content block bound to a verified cache and a one-based PDF page."""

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
        if self.kind == "equation":
            text = f"$$ {text} $$"
        return text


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
