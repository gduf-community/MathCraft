"""Generation evidence built solely from the caller's authorized attachment excerpts."""

import hashlib
import json
import re
from dataclasses import dataclass

from app.schemas.question import GenerateParams, QuestionProvenance
from app.services.rag.original_source import (
    SourceExercise,
    attachment_exercises,
    extract_source_exercises,
    source_text,
)

_CHAPTER = re.compile(r"^第\s*([一二三四五六七八九十百零〇\d]+)\s*([章节单元篇]+)(.*)$")
_FRAGMENT = re.compile(r"^\[片段\s+(\d+)(?:\s+·[^\]]*)?\]$", re.MULTILINE)
_PREFIX = "attachment:"


def attachment_only(params: GenerateParams) -> bool:
    """Recognize the paired empty material identifiers; reject a partial binding."""
    if bool(params.kb_id) != bool(params.doc_id):
        raise ValueError("题库与文档标识必须成对提供，附件独立出题时均为空字符串")
    return not params.kb_id


def attachment_provenance(provenance: QuestionProvenance | None) -> bool:
    """Recognize attachment evidence without treating an empty ID as a textbook."""
    return bool(
        provenance and provenance.source_role == "original" and provenance.document_id == ""
        and provenance.source_version and provenance.source_version.startswith(_PREFIX)
        and provenance.chunk_ids and all(c.startswith(_PREFIX) for c in provenance.chunk_ids)
    )


def _chapter_matches(heading: str, title: str) -> bool:
    if " / " in heading:
        return any(_chapter_matches(part, title) for part in heading.split(" / "))
    actual, requested = source_text(heading), source_text(title)
    chapter = _CHAPTER.fullmatch(title)
    return actual == requested or bool(
        chapter and not chapter[3].strip()
        and actual.startswith(requested)
    )


@dataclass(frozen=True)
class _Region:
    text: str
    filename: str
    section: str
    start_line: int
    identity: str
    page: int | None


def _regions(context: str) -> list[_Region]:
    regions: list[_Region] = []
    lines: list[str] = []
    filename, identity, section = "", "excerpt", ""
    start_line, fragment, page, initial_page = 1, None, None, None
    directory = False
    headings: list[tuple[int, str]] = []

    def finish() -> None:
        if lines:
            regions.append(_Region(
                "\n".join(lines), filename, section, start_line, identity, initial_page,
            ))
            lines.clear()

    for number, line in enumerate(context.splitlines(), 1):
        text = line.strip()
        if text.startswith('{"attachment_id"'):
            finish()
            try:
                metadata = json.loads(text)
            except (ValueError, TypeError):
                metadata = {}
            filename = str(metadata.get("filename", ""))
            identity = str(metadata.get("attachment_id", "excerpt"))
            section, fragment, page, directory = "", None, None, False
            headings.clear()
            start_line = number + 1
            continue
        if text.startswith("【截图母题】"):
            finish()
            filename, identity, section = "", f"screenshot-{number}", ""
            fragment, page, directory = None, None, False
            headings.clear()
            start_line = number + 1
            continue
        if match := _FRAGMENT.fullmatch(text):
            current = int(match[1])
            chapter = next((s.strip() for s in text[1:-1].split("·")[1:]
                            if not re.fullmatch(r"第\s*\d+\s*页", s.strip())), "")
            page_match = re.search(r"第\s*(\d+)\s*页", text)
            next_page = int(page_match[1]) if page_match else None
            if ((fragment is not None and current != fragment + 1)
                    or (chapter and chapter != section)):
                finish()
                if fragment is not None and current != fragment + 1:
                    section = ""
                    headings.clear()
                start_line = number
            fragment, page = current, next_page
            if chapter:
                section, directory = chapter, False
                headings = [(0, chapter)]
            if not lines:
                start_line, initial_page = number, page
            lines.append(text)
            continue
        markdown = re.match(r"^(#{1,6})\s+", text)
        heading = re.sub(r"^#{1,6}\s+", "", text).strip()
        if re.fullmatch(r"目\s*录", heading):
            finish()
            directory = True
            continue
        if directory and not (markdown and len(markdown[1]) <= 2):
            if not _CHAPTER.match(heading) or re.search(r"(?:[.…·]{2,}|\s+)\d+$", heading):
                continue
        if _CHAPTER.match(heading) or markdown:
            finish()
            if _CHAPTER.match(heading):
                headings = [(0, heading)]
            else:
                assert markdown is not None
                level = len(markdown[1])
                headings = [(depth, name) for depth, name in headings if depth < level]
                headings.append((level, heading))
            section = " / ".join(name for _, name in headings)
            directory, start_line = False, number
        if not lines:
            start_line, initial_page = number, page
        lines.append(line)
    finish()
    return regions


def generation_attachment_context(params: GenerateParams, context: str) -> str:
    """Crop excerpts to their actual chapter and reject metadata-only material."""
    selected = []
    for region in _regions(context):
        if params.target_chapter and not _chapter_matches(region.section, params.target_chapter.title):
            continue
        text = region.text
        if "[部分内容" in text:
            text = text[:text.index("[部分内容")]
            fragments = list(_FRAGMENT.finditer(text))
            text = text[:fragments[-1].start()] if fragments else ""
            complete = attachment_exercises(region.text)
            if complete:
                text += "\n" + "\n".join(exercise.prompt_text() for exercise in complete)
        body = [line for line in text.splitlines()
                if line.strip() and not line.strip().startswith(("[", "【"))
                and not re.match(r"^#{1,6}\s+", line.strip())
                and not _CHAPTER.match(re.sub(r"^#{1,6}\s+", "", line.strip()))]
        if any(len(source_text(line)) >= 4 for line in body):
            selected.append(text)
    return "\n\n".join(selected)


def generation_attachment_exercises(params: GenerateParams, context: str) -> list[SourceExercise]:
    """Attach deterministic excerpt locations to complete exercise candidates."""
    result = []
    version = _PREFIX + hashlib.sha256(context.encode()).hexdigest()
    for region in _regions(context):
        if params.target_chapter and not _chapter_matches(region.section, params.target_chapter.title):
            continue
        exercises = []
        if "[部分内容" not in region.text:
            text = "\n".join(line for line in region.text.splitlines()
                             if not _FRAGMENT.fullmatch(line.strip()))
            exercises = [item for item in extract_source_exercises(
                [{"text": text, "document_id": region.identity, "source": "original",
                  "chunk_id": "excerpt", "chunk_index": 0, "page": region.page,
                  "section": region.section or "附件摘录", "paragraph": region.start_line}],
                "", lambda: None, complete_document=True,
            ) if item.item.reason is None]
        keys = {(source_text(item.stem), tuple((o.label, o.text) for o in item.options))
                for item in exercises}
        exercises.extend(item for item in attachment_exercises(region.text)
                         if (source_text(item.stem), tuple((o.label, o.text) for o in item.options))
                         not in keys)
        for index, exercise in enumerate(exercises, 1):
            page, paragraph = region.page, region.start_line
            needle = source_text(exercise.stem.splitlines()[0])
            for offset, line in enumerate(region.text.splitlines()):
                if _FRAGMENT.fullmatch(line.strip()):
                    match = re.search(r"第\s*(\d+)\s*页", line)
                    page = int(match[1]) if match else None
                elif needle and needle in source_text(line):
                    paragraph = region.start_line + offset
                    break
            key = hashlib.sha256(
                f"{region.identity}:{region.start_line}:{index}:{exercise.prompt_text()}".encode(),
            ).hexdigest()
            provenance = QuestionProvenance(
                source_role="original", document_id="", document_name=region.filename,
                source_version=version, chunk_ids=[_PREFIX + key], page=page,
                section=region.section or "附件摘录", paragraph=paragraph,
            )
            result.append(SourceExercise(
                exercise.kind, exercise.stem, exercise.options,
                exercise.item.model_copy(update={"provenance": provenance}),
            ))
    return result
