"""切片策略：练习卷按题号切，教材与知识点文档按二级标题切，其余按长度聚合。

题号切片对「导数与微分_50题练习卷」这类文件效果最好：一道题一个 chunk，
检索命中即为完整题目，出题时模型参考的是原题全文而不是半道题。
行级判定：任何一行以「12.」「3、」开头即计入题号；大题标题（一、二、…）
独立起块并作为后续题目的上下文；随题答案留在当前题，集中答案区整段聚合，
保证原题模式下答案可被检索到。

二级标题切片对教材与知识点文档效果最好：一个节（##/### 级标题）一个 chunk，
检索命中即为完整一节，公式与例题不会被滑窗拦腰截断；#### 及正文归属当前节；
「目录」区域整体跳过（纯标题与锚点链接，对检索有害）；超长节内部滑窗兜底。

每个 chunk 携带元信息（chunk_type / section），供原题数量统计使用。
"""
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from app.config import settings
from app.services.parsing.base import ParsedBlock

# 匹配 1. 2、3．4， 这类题号行首
QUESTION_NO = re.compile(r"^\s{0,4}\d{1,3}\s*[\.、．]\s*\S")
SOURCE_QUESTION_NO = re.compile(r"^\s{0,4}\d{1,3}\s*(?:[.．](?!\d)|、)\s*\S")
# 大题标题：一、单项选择题（共 15 题）
SECTION_NO = re.compile(r"^\s{0,4}[一二三四五六七八九十]{1,3}\s*[、.．]\s*\S")
ANSWER_START = re.compile(r"^\s*参考答案")
_ANSWER_BODY = re.compile(r"^\s*参考答案\s*[:：]\s*(\S.*)")
_ANSWER_NUMBER = re.compile(r"\d{1,3}\s*(?:[、:：]|[.．](?!\d))|第\s*\d+\s*题")
_NUMERIC_ANSWER = re.compile(r"\d+(?:(?:\s*、\s*\d+)+|\s*[:：]\s*\d+)?\s*[.．。]?")
_NUMBERED_VALUE = re.compile(r"(\d{1,3})\s*[、:：]\s*\d+(?:\s*、\s*\d+)*\s*[.．。]?")
QUESTION_NO_MIN_HITS = 5

# 标题锚点：## 章与 ### 节作为切分点，#### 及正文归属当前节
HEADING_H2 = re.compile(r"^##\s+(?!#)\S")
HEADING_H3 = re.compile(r"^###\s+(?!#)\S")
HEADING_H4 = re.compile(r"^####\s+\S")
HEADING_TOC = re.compile(r"^#{2,3}\s*目\s*录\s*$")
HEADING_ANCHOR_MIN_HITS = 2


@dataclass
class Chunk:
    text: str
    meta: dict = field(default_factory=dict)


def source_page_range(meta: Mapping[str, object]) -> tuple[int, int] | None:
    """Return only complete, positive one-based PDF page bounds, including legacy pages."""
    start, end = meta.get("original_page_start"), meta.get("original_page_end")
    if start is None and end is None:
        start = end = meta.get("page")
    if type(start) is int and type(end) is int and 1 <= start <= end:
        return start, end
    return None


@dataclass(frozen=True)
class _SourceText:
    text: str
    pages: tuple[int, int] | None


def _source_meta(meta: dict, parts: list[_SourceText]) -> dict:
    result = dict(meta)
    for key in ("page", "original_page_start", "original_page_end"):
        result.pop(key, None)
    bounds = [part.pages for part in parts if part.text.strip()]
    if bounds and all(bound is not None for bound in bounds):
        known = [bound for bound in bounds if bound is not None]
        start, end = min(bound[0] for bound in known), max(bound[1] for bound in known)
        result.update(original_page_start=start, original_page_end=end)
        if start == end:
            result["page"] = start
    return result


def _source_lines(blocks: list[ParsedBlock]) -> list[_SourceText]:
    return [
        _SourceText(line.strip(), source_page_range(block.meta))
        for block in blocks for line in block.text.splitlines() if line.strip()
    ]


def _looks_like_exam(blocks: list[ParsedBlock]) -> bool:
    hits = sum(1 for b in blocks for line in b.text.splitlines() if QUESTION_NO.match(line))
    return hits >= QUESTION_NO_MIN_HITS


def _split_long(text: str) -> list[tuple[str, int, int]]:
    """超长块滑窗切分，带 overlap。"""
    size, overlap = settings.chunk_size, settings.chunk_overlap
    if len(text) <= size:
        return [(text, 0, len(text))]
    parts = []
    step = size - overlap
    for i in range(0, len(text), step):
        raw = text[i : i + size]
        piece = raw.strip()
        if len(piece) > overlap // 2:
            start = i + len(raw) - len(raw.lstrip())
            parts.append((piece, start, start + len(piece)))
        if i + size >= len(text):
            break
    return parts


def _flush(chunks: list[Chunk], buf: list[_SourceText], meta: dict) -> None:
    if buf:
        raw = "\n".join(part.text for part in buf)
        text = raw.strip()
        if text:
            # 过滤答案区溢出产生的无意义碎块
            if len(text) >= 10 or not chunks:
                intervals = []
                offset = -(len(raw) - len(raw.lstrip()))
                for part in buf:
                    intervals.append((offset, offset + len(part.text), part))
                    offset += len(part.text) + 1
                for piece, start, end in _split_long(text):
                    sources = [part for left, right, part in intervals if left < end and start < right]
                    chunks.append(Chunk(text=piece, meta=_source_meta(meta, sources)))
        buf.clear()


def is_inline_answer(line: str, next_line: str = "") -> bool:
    """结合下一行区分随题数值和连续编号的集中答案。"""
    match = _ANSWER_BODY.match(line)
    if not match:
        return False
    body = match[1].rstrip()
    if not _ANSWER_NUMBER.match(body):
        return True
    if not _NUMERIC_ANSWER.fullmatch(body):
        return False
    first = _NUMBERED_VALUE.fullmatch(body)
    following = _NUMBERED_VALUE.fullmatch(next_line.strip())
    return first is None or following is None or int(following[1]) != int(first[1]) + 1


def _chunk_exam(blocks: list[ParsedBlock]) -> list[Chunk]:
    lines = _source_lines(blocks)
    chunks: list[Chunk] = []
    cur: list[_SourceText] = []
    cur_meta: dict = {"chunk_type": "question", "section": ""}
    in_answer = False
    answer_buf: list[_SourceText] = []
    # 当前块以大题标题开头时，第一道题直接并入该块，标题作为上下文
    cur_is_section = False

    for index, part in enumerate(lines):
        line = part.text
        next_line = lines[index + 1].text if index + 1 < len(lines) else ""
        if ANSWER_START.match(line) and not (cur and is_inline_answer(line, next_line)):
            _flush(chunks, cur, cur_meta)
            cur_is_section = False
            in_answer = True
            answer_buf.append(part)
            continue
        if in_answer:
            answer_buf.append(part)
            if sum(len(x.text) for x in answer_buf) > settings.chunk_size:
                _flush(chunks, answer_buf, {"chunk_type": "answer", "section": "参考答案"})
            continue
        if QUESTION_NO.match(line):
            if not cur_is_section:
                _flush(chunks, cur, cur_meta)
                cur_meta = {"chunk_type": "question", "section": cur_meta.get("section", "")}
            cur_is_section = False
        elif SECTION_NO.match(line):
            _flush(chunks, cur, cur_meta)
            cur_meta = {"chunk_type": "question", "section": line}
            cur_is_section = True
        cur.append(part)

    _flush(chunks, cur, cur_meta)
    _flush(chunks, answer_buf, {"chunk_type": "answer", "section": "参考答案"})
    return chunks


def _chunk_generic(blocks: list[ParsedBlock]) -> list[Chunk]:
    """通用模式：块按顺序聚合到 chunk_size，保留元信息前缀。"""
    chunks: list[Chunk] = []
    buffer: list[_SourceText] = []
    length = 0
    cur_meta: dict = {"chunk_type": "general", "section": ""}
    for b in blocks:
        prefix = ""
        section = b.meta.get("section")
        page = b.meta.get("page")
        if section:
            prefix = f"[{section}] "
            cur_meta = {"chunk_type": "general", "section": section}
        elif page:
            prefix = f"[第{page}页] "
        text = prefix + b.text
        if length + len(text) > settings.chunk_size and buffer:
            chunks.append(Chunk(text="\n".join(part.text for part in buffer).strip(),
                                meta=_source_meta(cur_meta, buffer)))
            tail = buffer[-1].text[-settings.chunk_overlap :] if settings.chunk_overlap else ""
            buffer = [_SourceText(tail, buffer[-1].pages)] if tail else []
            length = len(tail)
        buffer.append(_SourceText(text, source_page_range(b.meta)))
        length += len(text)
    if buffer:
        chunks.append(Chunk(text="\n".join(part.text for part in buffer).strip(),
                            meta=_source_meta(cur_meta, buffer)))
    return [c for c in chunks if c.text]


def _chunk_by_headings(blocks: list[ParsedBlock]) -> list[Chunk]:
    """教材/知识点文档：以二级标题（## 章与 ### 节）为切分点，一节一个 chunk。

    章标题（##）作为其后各节的上下文前缀；目录区域整体跳过；
    超长节内部用滑窗兜底，保证单节内容完整地落在同一个或相邻 chunk 中。
    """
    lines = _source_lines(blocks)
    chunks: list[Chunk] = []
    cur: list[_SourceText] = []
    cur_section = ""
    chapter = ""  # 最近一级标题（## 章），作为节的上下文前缀
    in_toc = False

    for part in lines:
        line = part.text
        if HEADING_TOC.match(line):
            _flush(chunks, cur, {"chunk_type": "general", "section": cur_section})
            in_toc = True
            continue
        if in_toc and (HEADING_H2.match(line) or HEADING_H3.match(line)):
            # 目录结束：该标题是正文第一级标题，作为上下文前缀
            in_toc = False
        if in_toc:
            continue  # 目录区内容跳过
        if HEADING_H2.match(line):
            _flush(chunks, cur, {"chunk_type": "general", "section": cur_section})
            chapter = line
            cur_section = line
            cur = [part]
            continue
        if HEADING_H3.match(line):
            _flush(chunks, cur, {"chunk_type": "general", "section": cur_section})
            cur_section = f"{chapter} · {line}" if chapter else line
            cur = [part]
            continue
        cur.append(part)

    _flush(chunks, cur, {"chunk_type": "general", "section": cur_section})
    return chunks


def chunk_blocks(blocks: list[ParsedBlock]) -> list[Chunk]:
    if not blocks:
        return []
    if _looks_like_exam(blocks):
        return _chunk_exam(blocks)
    # 教材与知识点文档：存在章节标题锚点时按二级标题切分
    anchor_hits = sum(
        1 for b in blocks for ln in b.text.splitlines()
        if HEADING_H2.match(ln.strip()) or HEADING_H3.match(ln.strip())
    )
    if anchor_hits >= HEADING_ANCHOR_MIN_HITS:
        return _chunk_by_headings(blocks)
    return _chunk_generic(blocks)
