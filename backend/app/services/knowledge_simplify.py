"""扫描件入库的简化层：OCR 全文 → 提取三级目录 → 按节标题定位正文 → 按章概括 → 简化知识点 Markdown。

流程对齐 experiments/toc_pipeline 验证版本：
前部目录页提取三级目录（只展示一二级）→ 三级知识点作为关键词定位标题下方正文 →
按章整合简化概括（保留核心公式、排除题目）→ 组装带目录的简化文档。
LLM 走 DeepSeek（低推理档位省 token）；调用失败按类型区分：服务类错误抛
SimplifyServiceError 由调用方标记失败，内容类错误由调用方决定回退策略。
"""
import json
import logging
import re
import time
from bisect import bisect_left, bisect_right
from concurrent.futures import as_completed
from pathlib import Path
from threading import BoundedSemaphore
from typing import Callable, NamedTuple

import openai
from app.services.rag import llm
from app.services.rag.model_logging import private_model_logs
from app.services.run_events import TracingThreadPoolExecutor

logger = logging.getLogger("app.simplify")

# 目录提取只读 OCR 文本开头（首片 15 页，含封面、前言与完整目录页）
TOC_HEAD_CHARS = 24000
# 单节正文分段长度（字符）
SECTION_SLICE_LIMIT = 20000


class SimplifyServiceError(RuntimeError):
    """LLM 服务不可用（余额不足 / 鉴权失败 / 超时等），调用方应标记失败而非静默降级。"""


class SimplifyContentError(ValueError):
    """源小节或简化分段缺少有效内容。"""


def _ws_regex(keyword: str) -> re.Pattern:
    """空白不敏感匹配：OCR 结果中标题常被换行、空格打断。"""
    parts = [re.escape(ch) for ch in keyword if not ch.isspace()]
    return re.compile(r"\s*".join(parts))


def clean_ocr_text(md: str) -> str:
    """清洗 MinerU markdown：表格化的公式碎片还原为纯文本，去图片与杂质。"""
    lines = md.splitlines()
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        if lines[i].lstrip().startswith("|"):
            rows: list[str] = []
            while i < n and lines[i].lstrip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                    rows.append(" ".join(c for c in cells if c))
                i += 1
            out.extend(rows)
            continue
        out.append(lines[i])
        i += 1
    text = "\n".join(out)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"<html>.*?</html>", "", text, flags=re.S)
    return re.sub(r"\n{3,}", "\n\n", text)


# ---------------- LLM 调用（低推理档位 + 用量统计） ----------------

_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0}


def _add_usage(a: dict, b: dict | None) -> dict:
    b = b or {}
    return {
        "prompt_tokens": a["prompt_tokens"] + (b.get("prompt_tokens") or 0),
        "completion_tokens": a["completion_tokens"] + (b.get("completion_tokens") or 0),
        "reasoning_tokens": a["reasoning_tokens"] + (b.get("reasoning_tokens") or 0),
    }


@private_model_logs()
def _chat_text(messages: list[dict], max_tokens: int | None = None, max_retries: int = 2,
               json_mode: bool = False, *, api_key: str | None = None) -> tuple[str, dict]:
    """调用模型并返回正文和用量，仅在调用方指定时设置输出预算。"""
    last: Exception | None = None
    usage = dict(_ZERO_USAGE)
    runtime = llm.resolve_llm_runtime(api_key)
    resolved_key = llm.ResolvedApiKey(runtime)
    for attempt in range(max_retries + 1):
        try:
            kwargs: dict = {"model": runtime.model, "messages": messages,
                            "timeout": 600.0, "stream": False}
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            create = llm.get_client(api_key=resolved_key).chat.completions.create
            try:
                with llm.model_call_slot():
                    resp = llm.tracked_completion(
                        runtime, lambda: create(**kwargs, extra_body={"effort": "low"}),
                        scene="knowledge_simplify",
                    )
            except openai.BadRequestError as exc:
                if "effort" not in str(exc):
                    raise
                with llm.model_call_slot():
                    resp = llm.tracked_completion(
                        runtime, lambda: create(**kwargs), scene="knowledge_simplify",
                    )
            if resp is None or not getattr(resp, "choices", None):
                last = RuntimeError("DeepSeek 返回空响应")
                time.sleep(8 * (attempt + 1))
                continue
            choice = resp.choices[0]
            content = (choice.message.content or "") if choice.message else ""
            if choice.message and getattr(choice.message, "usage", None) is None:
                pass
            if resp.usage:
                usage = _add_usage(usage, {
                    "prompt_tokens": resp.usage.prompt_tokens,
                    "completion_tokens": resp.usage.completion_tokens,
                    "reasoning_tokens": getattr(
                        resp.usage.completion_tokens_details, "reasoning_tokens", 0) or 0,
                })
            if not content.strip():
                last = RuntimeError("DeepSeek 返回空内容")
                time.sleep(8 * (attempt + 1))
                continue
            return content, usage
        except openai.APIStatusError as exc:
            status = exc.status_code
            if status < 500 and status != 429:
                logger.warning("DeepSeek summary request rejected attempts=%d type=%s status=%d",
                               attempt + 1, type(exc).__name__, status)
                raise SimplifyServiceError(f"DeepSeek 服务拒绝（HTTP {status}）") from exc
            last = exc
        except (openai.APIConnectionError, openai.APITimeoutError) as exc:
            last = exc
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(8 * (attempt + 1))
    logger.warning("DeepSeek summary requests exhausted attempts=%d type=%s",
                   max_retries + 1, type(last).__name__)
    raise SimplifyServiceError("DeepSeek 调用失败") from last


def _chat_json(messages: list[dict], max_tokens: int = 16384,
               *, api_key: str | None = None) -> tuple[dict, dict]:
    msgs = list(messages)
    usage = dict(_ZERO_USAGE)
    for _ in range(2):
        content, u = _chat_text(msgs, max_tokens=max_tokens, json_mode=True, api_key=api_key)
        usage = _add_usage(usage, u)
        try:
            return json.loads(content), usage
        except Exception:  # noqa: BLE001
            msgs = msgs + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": "上面的输出无法解析为 JSON，请严格只输出合法 JSON。"},
            ]
    raise RuntimeError("DeepSeek JSON 解析失败")


# ---------------- 提示词 ----------------

_TOC_PROMPT = (
    "下面是一本教材 OCR 识别结果的开头部分，包含封面、前言与目录页，文本可能有识别噪声。\n"
    "任务一：提取完整的三级目录结构（章、节、知识点）。\n"
    "任务二：基于任务一的结果，生成只含章、节两级标题的简化目录。\n"
    "严格只输出 JSON，结构如下：\n"
    '{"chapters": [{"title": "第1章 函数与极限", '
    '"sections": [{"title": "1.1 映射与函数", "points": ["邻域", "区间与数集"]}]}], '
    '"toc_brief": ["第1章 函数与极限", "  1.1 映射与函数"]}\n'
    "要求：\n"
    "1. title 保留原书编号与名称；points 为三级知识点标题，保持原书措辞与顺序。\n"
    "2. 只依据 OCR 文本提取，不要凭记忆补全；缺少节或知识点时对应数组留空，不补造标题。\n"
)


def _clean_heading(text: str) -> str:
    """去掉标题开头误带的星号、列表符号与多余空白。"""
    text = re.sub(r"^[\s*_\-·]+", "", text or "")
    return re.sub(r"^\*+", "", text).strip()


def _normalize_toc(data) -> dict:
    """防御性归一化：LLM 偶尔返回数组或字段缺失的结构，逐层校验避免崩溃。"""
    chapters = data.get("chapters") if isinstance(data, dict) else None
    if not isinstance(chapters, list):
        return {"chapters": []}
    clean: list[dict] = []
    for c in chapters:
        if not isinstance(c, dict):
            continue
        title = _clean_heading(str(c.get("title") or ""))
        secs: list[dict] = []
        for s in c.get("sections") or []:
            if not isinstance(s, dict):
                continue
            raw_points = s.get("points")
            points = [str(p).strip() for p in raw_points
                      if isinstance(p, str) and p.strip()] if isinstance(raw_points, list) else []
            st = _clean_heading(str(s.get("title") or ""))
            if st and not _is_chapter_end_heading(st):
                secs.append({"title": st, "points": points})
        if title and not _is_chapter_end_heading(title) and not is_contents_title(title):
            clean.append({"title": title, "sections": secs})
    return {"chapters": clean}


def _parse_toc(toc_md: str, *, api_key: str | None = None) -> tuple[dict, dict]:
    """从 OCR 文本开头提取三级目录；多次为空视为提取失败。"""
    # 模板内含 JSON 花括号示例，不能用 str.format 拼接（KeyError 陷阱）
    prompt = _TOC_PROMPT + "\nOCR 文本如下：\n" + toc_md[:TOC_HEAD_CHARS]
    data: dict = {}
    usage = dict(_ZERO_USAGE)
    for _ in range(3):
        data, u = _chat_json([{"role": "user", "content": prompt}], api_key=api_key)
        usage = _add_usage(usage, u)
        data = _normalize_toc(data)
        chapters = data.get("chapters") or []
        if chapters:
            return data, usage
    return {}, usage


_CHAPTER_PROMPT = (
    "你是数学教材编辑。下面是数学教材「{chapter}」"
    "经 OCR 识别的正文（可能含识别噪声），仅作为事实依据。\n"
    "请用自己的话分析、总结并概括，写成本章知识点讲解，严格遵守：\n"
    "1. 按原书每章的每个小节整理。保留本节的定义、定理适用条件、关键结论和方法步骤；无对应内容时省略该项。\n"
    "2. 保留准确表达定义、条件、结论和步骤所需的公式；说明变量含义与取值范围。公式一律 LaTeX：行内用 $...$；"
    "独立公式单独成段，即 $$ 独占一行、公式内容独占一行、$$ 独占一行。\n"
    "3. 排版契约：节标题用 ###，知识点标题用 ####，标题文字与所给目录一致；"
    "禁止输出一、二级标题；禁止使用 markdown 表格；正文与公式块之间空一行。\n"
    "4. 竖线只能出现在数学定界符内部（如绝对值 $|x|$）；"
    "不写书上的公式编号；不引用图片；不用 \\[ \\] \\( \\) 定界符。\n"
    "5. 严格排除题目类内容：例题、习题、练习、测试、解答一律不写，只写本节的知识内容。\n"
    "6. 若某知识点在正文中没有对应内容，标题下写（本节未检索到原文片段），不要凭记忆编造。\n"
    "7. 每个完整小节的讲解正文至少 300 个中文字，标题和公式不计入。用原文支持的条件、"
    "推导和结论讲清知识点。长节分段时，按各段内容分配篇幅，300 字按全节合计。"
    "若原文不足，只写有依据的内容，不重复凑字。\n\n"
    "目录结构：{toc_json}\n\n"
    "正文：\n{chapter_input}"
)


def _norm_title(text: str) -> str:
    """标题归一化：去空白与装饰符号，用于同名标题判重。"""
    return re.sub(r"[\s*_\-·]+", "", text or "")


def sanitize_chapter(md: str) -> str:
    """对章级 LLM 输出做确定性排版修复：定界符、公式块、表格残留、标题层级。"""
    md = re.sub(r"\\\((.+?)\\\)", r"$\1$", md, flags=re.S)
    md = re.sub(r"\\\[(.+?)\\\]", r"$$\1$$", md, flags=re.S)
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", md)
    md = clean_ocr_text(md)
    lines = md.splitlines()
    out: list[str] = []
    in_math = False
    last_section = ""
    for ln in lines:
        s = ln.strip()
        if s == "$$":
            if in_math:
                out.append("$$")
                out.append("")
                in_math = False
            else:
                if out and out[-1].strip():
                    out.append("")
                out.append("$$")
                in_math = True
            continue
        if in_math:
            if not s:
                continue
            if re.fullmatch(r"\|[\s:|\-]*\|?", s):
                continue
            out.append(ln)
        else:
            m = re.match(r"^(#{1,6})\s*(.*)$", ln)
            if m:
                level, text_h = len(m.group(1)), m.group(2)
                # 清掉模型误带的列表符号、星号与强调标记，统一编号外观
                text_h = re.sub(r"^[\s*_\-·]+", "", text_h).strip()
                text_h = re.sub(r"^\*+", "", text_h).strip()
                if not text_h:
                    continue
                if level < 3:
                    ln = "### " + text_h
                elif level > 4:
                    ln = "#### " + text_h
                else:
                    ln = "#" * level + " " + text_h
                # 知识点标题与上一级节标题重复时丢弃，避免同名两级标题
                if level >= 4 and last_section and _norm_title(text_h) == last_section:
                    continue
                if level == 3:
                    last_section = _norm_title(text_h)
            out.append(ln)
    if in_math:
        out.append("$$")
    md = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return md.strip() + "\n"


# ---------------- 按节标题定位正文 ----------------

_MARKDOWN_HEADING = re.compile(r"^\s*#{1,6}\s*")
_MARKDOWN_HEADING_END = re.compile(r"\s+#+$")
_HEADING_DECORATION = re.compile(r"^(?:\\?[*＊_·]+\s*)+")
_TOC_PAGE_LEADER = re.compile(r"[.．·…⋯。]{2,}\s*\d+\s*$")
_PAGE_FOLIO = re.compile(r"[\s\d.．·…⋯。*_=—–－\-]+")
_OCR_LINE = re.compile(r"[^\n]+")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")
_CONTENTS_TITLE = re.compile(r"^(?:目\s*[录錄]|table of contents|contents)(?:\s*[:：])?$", re.I)
_CHAPTER_END_HEADING = re.compile(
    r"(?:(?:本章|第[\d零〇一二三四五六七八九十百]+章)?"
    r"(?:总?习题|课后(?:习题|练习|自测)|补充题|复习题|自测题|思考题|"
    r"(?:习题|练习)?参考答案|答案与提示)|本章(?:小结|总结|回顾)|章末小结)"
    r"(?:[（(]?[\d零〇一二三四五六七八九十百]+(?:[-－—–−.．]\d+)*[）)]?)?[:：]?"
)
_PLACEHOLDER = re.compile(
    r"未(?:能)?(?:定位|检索|找到|生成|识别|提取|提供)|暂无|没有(?:对应|检索到|可用|相关)"
    r"|内容缺失|待(?:补充|完善|生成)|请重新解析|^\s*(?:todo|tbd|n/a)\b",
    re.I,
)
_NAVIGATION_ENTRY = re.compile(
    r"^(?:[-*+]\s+)?(?:第\s*[\d一二三四五六七八九十百]+\s*[章节篇]|§\s*\d+|\d+(?:[.．]\d+)+)"
    r"\s*\S.{0,65}\s+\d{1,4}$"
)
_NUMBERED_CHAPTER = re.compile(
    r"第\s*[\d零〇一二两三四五六七八九十百]+\s*章[^。；，：？！=]{0,60}"
)
_BARE_NUMBERED_TITLE = re.compile(
    r"^(?:[-*+]\s+)?\**第\s*[\d零〇一二三四五六七八九十百]+\s*[章节篇]"
    r"[^。；，：？！=]{0,60}$"
)


def markdown_paragraphs(markdown: str) -> list[str]:
    """返回与原文检索共用的一基段落序列。"""
    return [block.strip() for block in _PARAGRAPH_BREAK.split(markdown.strip()) if block.strip()]


def is_contents_title(title: str) -> bool:
    """匹配 OCR 标记的目录标题。"""
    return bool(_CONTENTS_TITLE.fullmatch(title.strip()))


def has_toc_page(title: str) -> bool:
    """识别以目录引导符和页码结尾的 OCR 标题。"""
    return bool(_TOC_PAGE_LEADER.search(title))


def _is_body_line(line: str) -> bool:
    text = re.sub(r"</?[^>]+>|!\[[^\]]*\]\([^)]*\)", "", line).strip()
    if (not text or text.startswith(("#", "<!--", "![")) or _PAGE_FOLIO.fullmatch(text)
            or has_toc_page(text) or _NAVIGATION_ENTRY.match(text)
            or is_contents_title(text) or _PLACEHOLDER.search(text)
            or _BARE_NUMBERED_TITLE.fullmatch(text)
            or re.fullmatch(r"(?:[-*+]\s+)?\[[^]]+\]\(#[^)]+\)", text)):
        return False
    return bool(re.search(r"[A-Za-z\u3400-\u9fff]|[=<>≤≥∈∑∫√]", text))


def has_effective_content(markdown: str) -> bool:
    """确认正文至少含一条有效文本或公式，过滤目录条目与占位文案。"""
    return any(_is_body_line(line) for line in markdown.splitlines())


def _validated_sections(markdown: str, expected: list[dict]) -> dict[str, str]:
    """逐节验证指定分段的结果，过滤目录页和正文中的占位段落。"""
    headings = list(re.finditer(r"^###[ \t]+([^\n]+)", markdown, flags=re.M))
    if any(is_contents_title(heading[1]) for heading in headings):
        return {}
    keys = {_norm_title(_clean_heading(section["title"])) for section in expected}
    result: dict[str, str] = {}
    for index, heading in enumerate(headings):
        key = _norm_title(_clean_heading(heading[1]))
        if key not in keys:
            continue
        stop = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        paragraphs = []
        for paragraph in markdown_paragraphs(markdown[heading.end():stop]):
            lines = paragraph.splitlines()
            if any(_PLACEHOLDER.search(line) for line in lines):
                continue
            if has_effective_content(paragraph) or all(line.startswith("#### ") for line in lines):
                paragraphs.append(paragraph)
        body = "\n\n".join(paragraphs)
        if has_effective_content(body):
            result[key] = body
    return result


class _TitleSpan(NamedTuple):
    start: int
    end: int
    markdown: bool
    continued: bool = False


def _heading_key(text: str) -> str:
    return re.sub(r"\s+", "", _HEADING_DECORATION.sub("", text.strip()))


def _is_chapter_end_heading(title: str) -> bool:
    return bool(_CHAPTER_END_HEADING.fullmatch(_heading_key(title)))


def _section_end(
    corpus: str, span: _TitleSpan, upper_bound: int, *, whole_chapter: bool = False,
) -> int:
    """在独立习题标题或同级及更高的章末标题前停止取材。"""
    section_heading = _MARKDOWN_HEADING.match(corpus[span.start:span.end].partition("\n")[0])
    section_level = len(section_heading[0].strip()) if section_heading else 2
    for line in _OCR_LINE.finditer(corpus, span.end, upper_bound):
        text = line[0].strip()
        heading = _MARKDOWN_HEADING.match(text)
        title = _MARKDOWN_HEADING_END.sub("", text[heading.end():]) if heading else text
        if whole_chapter and _NUMBERED_CHAPTER.fullmatch(title):
            return line.start()
        if _is_chapter_end_heading(title) and (
            whole_chapter or not heading or len(heading[0].strip()) <= section_level
            or _heading_key(title).startswith("习题")
        ):
            return line.start()
    return upper_bound


def _find_title_spans(
    corpus: str, keys: set[str],
) -> dict[str, list[_TitleSpan]]:
    """索引整行标题及其相邻行续写形式，保留原文范围。"""
    spans: dict[str, list[_TitleSpan]] = {}
    previous_line: tuple[str, int, bool] | None = None
    for line in _OCR_LINE.finditer(corpus):
        text = line[0].strip()
        if not text:
            continue
        heading = _MARKDOWN_HEADING.match(text)
        title = _MARKDOWN_HEADING_END.sub("", text[heading.end():]) if heading else text
        key = _heading_key(title)
        if key in keys:
            spans.setdefault(key, []).append(_TitleSpan(line.start(), line.end(), bool(heading)))
        if key and previous_line:
            previous_key, previous_start, previous_markdown = previous_line
            combined = previous_key + key
            if combined in keys:
                spans.setdefault(combined, []).append(
                    _TitleSpan(previous_start, line.end(), previous_markdown, continued=True),
                )
        previous_line = (key, line.start(), bool(heading)) if key else None
    return spans


def _has_section_body(
    corpus: str, span: _TitleSpan, end: int,
    section_starts: list[int], chapter_starts: set[int],
) -> bool:
    """检查节标题之后是否有页眉和目录页码之外的内容。"""
    following = bisect_right(section_starts, span.start)
    if following < len(section_starts):
        end = min(end, section_starts[following])
    for line in _OCR_LINE.finditer(corpus, span.end, end):
        text = line[0].strip()
        if line.start() not in chapter_starts and _is_body_line(text):
            return True
    return False


def _find_chapters(
    corpus: str, chapter_keys: list[str], section_keys: list[list[str]],
    spans: dict[str, list[_TitleSpan]], section_starts: list[int], chapter_starts: set[int],
) -> dict[int, _TitleSpan]:
    """用节标题和其后正文确认章首，允许正文证据跨过同章页眉。"""
    candidates = sorted(
        (span, ci) for ci, key in enumerate(chapter_keys) for span in spans.get(key, [])
    )
    later_body_sections: dict[int, set[str]] = {}
    later_continued_sections: dict[int, set[str]] = {}
    body_end = len(corpus)
    found: dict[int, _TitleSpan] = {}
    for index in reversed(range(len(candidates))):
        chapter, ci = candidates[index]
        anchor_end = len(corpus)
        if index + 1 < len(candidates):
            following, following_ci = candidates[index + 1]
            anchor_end = following.start
            if following_ci != ci:
                body_end = anchor_end
        anchored_sections = [
            (key, section)
            for key in section_keys[ci] for section in spans.get(key, [])
            if chapter.end <= section.start < anchor_end
        ]
        supported_sections = {
            key for key, section in anchored_sections
            if _has_section_body(corpus, section, body_end, section_starts, chapter_starts)
        }
        if not supported_sections:
            continue
        if not chapter.continued:
            # 目录通常会重列多节，页眉续接处至多重列正在阅读的一节。
            repeated_sections = (
                {key for key, _ in anchored_sections} & later_body_sections.get(ci, set())
            )
            if supported_sections & later_continued_sections.get(ci, set()):
                continue
            if repeated_sections and (
                (len(repeated_sections) > 1 and anchored_sections[0][0] in repeated_sections)
                or any(
                    _TOC_PAGE_LEADER.search(line[0])
                    for line in _OCR_LINE.finditer(corpus, chapter.end, anchor_end)
                )
            ):
                continue
        found[ci] = chapter
        later_body_sections.setdefault(ci, set()).update(supported_sections)
        if chapter.continued:
            later_continued_sections.setdefault(ci, set()).update(supported_sections)

    # 正文节标题全部丢失时，仍在已确定的相邻章之间寻找章首，供关键词兜底。
    for ci, key in enumerate(chapter_keys):
        if ci in found:
            continue
        start = max((span.end for index, span in found.items() if index < ci), default=0)
        end = min((span.start for index, span in found.items() if index > ci), default=len(corpus))
        matches = [span for span in spans.get(key, []) if start <= span.start < end]
        if matches:
            found[ci] = next((span for span in matches if span.markdown), matches[0])

    for ci, keys in enumerate(section_keys):
        if ci in found or not keys:
            continue
        start = max((span.end for index, span in found.items() if index < ci), default=0)
        end = min((span.start for index, span in found.items() if index > ci), default=len(corpus))
        first_sections = [
            span for span in spans.get(keys[0], [])
            if span.markdown and start <= span.start < end
            and _has_section_body(corpus, span, end, section_starts, chapter_starts)
        ]
        if len(first_sections) == 1:
            first = first_sections[0]
            found[ci] = _TitleSpan(first.start, first.start, markdown=True)
    return found


def _keyword_fallback(corpus: str, start: int, end: int,
                      points: list[str], cap: int = 30000) -> list[list[int]]:
    """节标题定位失败时，在章范围内用三级知识点关键词开窗兜底。"""
    merged: list[list[int]] = []
    for point in points:
        positions = [m.start() for m in _ws_regex(point).finditer(corpus, start, end)][:2]
        for pos in positions:
            merged.append([max(start, pos - 1000), min(end, pos + 1800)])
    merged.sort()
    fused: list[list[int]] = []
    for a, b in merged:
        if fused and a <= fused[-1][1] + 150:
            fused[-1][1] = max(fused[-1][1], b)
        else:
            fused.append([a, b])
    total = sum(b - a for a, b in fused)
    while total > cap and len(fused) > 1:
        total -= fused[0][1] - fused[0][0]
        fused.pop(0)
    return fused


def _attach_section_slices(
    toc: dict, corpus: str, *, explicit_chapter_starts: dict[int, str] | None = None,
) -> None:
    """按目录定位节首，以后续节、章末内容或章界限定正文。"""
    chapters = toc.get("chapters") or []
    chapter_keys = [_heading_key(chapter["title"]) for chapter in chapters]
    section_keys = [
        [_heading_key(section["title"]) for section in chapter["sections"]]
        for chapter in chapters
    ]
    all_sections = {key for keys in section_keys for key in keys}
    spans = _find_title_spans(corpus, set(chapter_keys) | all_sections)
    section_starts = sorted({span.start for key in all_sections for span in spans.get(key, [])})
    chapter_starts = {span.start for key in chapter_keys for span in spans.get(key, [])}
    chapter_spans = _find_chapters(
        corpus, chapter_keys, section_keys, spans, section_starts, chapter_starts,
    )
    explicit_spans: dict[int, _TitleSpan] = {}
    for start, title in (explicit_chapter_starts or {}).items():
        if type(start) is not int or not 0 <= start < len(corpus):
            continue
        key = _heading_key(title)
        if not key or chapter_keys.count(key) != 1:
            continue
        ci = chapter_keys.index(key)
        if ci in explicit_spans:
            raise SimplifyContentError("multiple explicit starts for one chapter")
        explicit_spans[ci] = _TitleSpan(start, start, markdown=True)
    ordered_explicit = sorted(explicit_spans.items())
    if any(left.start >= right.start for (_, left), (_, right)
           in zip(ordered_explicit, ordered_explicit[1:])):
        raise SimplifyContentError("explicit chapter starts contradict table of contents order")
    chapter_spans.update(explicit_spans)
    boundaries = sorted(chapter_starts | {span.start for span in explicit_spans.values()})
    reliable = set(explicit_spans)
    for ci, key in enumerate(chapter_keys):
        if ci in reliable or chapter_keys.count(key) != 1:
            continue
        if any(section.get("points") for section in chapters[ci]["sections"]):
            continue
        candidates = []
        for span in spans.get(key, []):
            if not span.markdown and not _NUMBERED_CHAPTER.fullmatch(key):
                continue
            pos = bisect_right(boundaries, span.start)
            stop = boundaries[pos] if pos < len(boundaries) else len(corpus)
            if has_effective_content(corpus[span.end:stop]):
                candidates.append(span)
        if len(candidates) == 1:
            reliable.add(ci)
            chapter_spans[ci] = candidates[0]
    ordered_chapters = sorted((span, ci) for ci, span in chapter_spans.items())
    if [ci for _, ci in ordered_chapters] != sorted(chapter_spans):
        reliable.clear()

    for chapter in chapters:
        for section in chapter["sections"]:
            section["_slice"] = None

    for index, (chapter_span, ci) in enumerate(ordered_chapters):
        end = (ordered_chapters[index + 1][0].start
               if index + 1 < len(ordered_chapters) else len(corpus))
        sections = chapters[ci]["sections"]
        located: list[tuple[int, _TitleSpan]] = []
        missing: list[int] = []
        start = chapter_span.end
        for si, key in enumerate(section_keys[ci]):
            matches = [span for span in spans.get(key, []) if start <= span.start < end]
            if matches:
                span = next(
                    (match for match in matches
                     if _has_section_body(corpus, match, end, section_starts, chapter_starts)),
                    matches[0],
                )
                located.append((si, span))
                start = span.end
            else:
                missing.append(si)

        summary_end = _section_end(
            corpus, located[-1][1] if located else chapter_span, end, whole_chapter=not located,
        )
        if not located and ci in reliable and not any(s.get("points") for s in sections):
            if ci + 1 < len(chapters) and (
                index + 1 == len(ordered_chapters) or ordered_chapters[index + 1][1] != ci + 1
            ):
                continue
            if has_effective_content(corpus[chapter_span.end:summary_end]):
                chapters[ci]["sections"] = [{
                    "title": chapters[ci]["title"], "_whole_chapter": True,
                    "_slice": [chapter_span.start, summary_end],
                }]
            continue
        for si in missing:
            fused = _keyword_fallback(
                corpus, chapter_span.end, summary_end, sections[si].get("points") or [],
            )
            sections[si]["_slice"] = fused[0] if fused else None

        section_ends = [
            _section_end(corpus, span, following.start)
            for (_, span), (_, following) in zip(located, located[1:])
        ] + [summary_end]
        for (si, span), section_end in zip(located, section_ends):
            if _has_section_body(corpus, span, section_end, section_starts, chapter_starts):
                sections[si]["_slice"] = [span.start, section_end]


# ---------------- 按章概括 ----------------

# 按原文长度和节数分批概括。
SECTION_BATCH = 4
BATCH_INPUT_LIMIT = 64000
# 并发概括的批次数：DeepSeek 侧限流由 _chat_text 的退避重试兜底
LLM_CONCURRENCY = 4
_SUMMARY_SLOTS = BoundedSemaphore(LLM_CONCURRENCY)
_BATCH_HEADING = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")


def _section_parts(section: dict, corpus: str) -> list[dict]:
    """把长小节按正文顺序拆开，优先在标题前分段，再找段落或换行。"""
    bounds = section.get("_slice")
    if not bounds:
        return []
    start, end = bounds
    parts = []
    while end - start > SECTION_SLICE_LIMIT:
        limit = start + SECTION_SLICE_LIMIT
        search_start = limit - SECTION_SLICE_LIMIT // 4
        headings = _BATCH_HEADING.finditer(corpus, start + 1, limit + 1)
        stop = max((m.start() for m in headings), default=start)
        if stop > start and has_effective_content(corpus[start:stop]):
            parts.append({**section, "_slice": [start, stop]})
            start = stop
            continue
        boundary = corpus.rfind("\n\n", search_start, limit)
        if boundary < 0:
            boundary = corpus.rfind("\n", search_start, limit)
        stop = boundary + 1 if boundary >= 0 else limit
        parts.append({**section, "_slice": [start, stop]})
        start = stop
    parts.append({**section, "_slice": [start, end]})
    return [part for part in parts if has_effective_content(corpus[slice(*part["_slice"])])]


def _plan_batches(chapter: dict, corpus: str) -> list[list[dict]]:
    """按输入长度与节数分批，同一小节的不同段落交给不同批次。"""
    batches: list[list[dict]] = []
    current: list[dict] = []
    used = 0
    for section in chapter.get("sections") or []:
        parts = _section_parts(section, corpus)
        for number, part in enumerate(parts, start=1):
            if len(parts) > 1:
                part["_part_label"] = f"本节第 {number}/{len(parts)} 段"
            start, end = part["_slice"]
            length = end - start
            if current and (
                len(current) >= SECTION_BATCH or used + length > BATCH_INPUT_LIMIT
                or current[-1]["title"] == section["title"]
            ):
                batches.append(current)
                current, used = [], 0
            current.append(part)
            used += length
    if current:
        batches.append(current)
    return batches


def _summarize_batch(chapter: dict, sections: list[dict], corpus: str,
                     *, api_key: str | None = None) -> tuple[str, dict]:
    """概括一章中的若干节，输出仅含 ### 节标题与 #### 知识点。"""
    blocks = []
    for section in sections:
        start, end = section["_slice"]
        label = section.get("_part_label")
        part_hint = f"（{label}）\n\n" if label else ""
        blocks.append(f"## 节：{section['title']}\n\n{part_hint}{corpus[start:end]}")
    batch_input = "\n\n".join(blocks)
    toc_json = json.dumps(
        {"title": chapter["title"],
         "sections": [{"title": s["title"], "points": s.get("points") or []} for s in sections]},
        ensure_ascii=False)
    prompt = _CHAPTER_PROMPT.format(
        chapter=chapter["title"], toc_json=toc_json, chapter_input=batch_input)
    prompt += ("\n\n注意：本次只写目录中列出的这几节，节标题逐个用 ### 输出，"
               "不要遗漏任何一节，也不要补写其他节。")
    with _SUMMARY_SLOTS:
        md, usage = _chat_text(
            [{"role": "user", "content": prompt}], api_key=api_key,
        )
    return sanitize_chapter(md), usage


def json_dumps_chapter(chapter: dict) -> str:
    return json.dumps(
        {"title": chapter["title"],
         "sections": [{"title": s["title"], "points": s.get("points") or []}
                      for s in chapter.get("sections") or []]},
        ensure_ascii=False)


def build_simplified_markdown(ocr_markdown: str, source_name: str = "教材",
                              on_progress: Callable[[int, int], None] | None = None,
                              *, api_key: str | None = None,
                              source_ranges: dict[int, tuple[int, int]] | None = None,
                              chapter_starts: dict[int, str] | None = None,
                              ) -> tuple[str, dict]:
    """完整简化流程：清洗 → 提目录 → 按节定位 → 按章概括 → 组装。

    返回 (简化文档 Markdown, LLM 用量统计)。目录提取失败或 LLM 服务不可用时抛异常，
    无法定位正文的小节保留提示。on_progress 汇报已概括章数及待概括的章数。
    api_key 为本次操作者的有效凭据，显式传入并发子任务；为空时沿用服务端默认。
    chapter_starts 将一基原文段落编号映射到已验证章名；无效编号或非唯一目录章名忽略，
    同章多个起点或与目录相悖的章序明确拒绝，不插入标题或改变原文段落编号。
    """
    original_paragraphs = markdown_paragraphs(ocr_markdown)
    cleaned = [clean_ocr_text(paragraph) for paragraph in original_paragraphs]
    starts: list[int] = []
    offset = 1
    for paragraph in cleaned:
        starts.append(offset)
        offset += len(paragraph) + 2
    corpus = "\n" + "\n\n".join(cleaned)
    toc, usage = _parse_toc(corpus[:TOC_HEAD_CHARS], api_key=api_key)
    chapters = toc.get("chapters") or []
    if not chapters:
        raise RuntimeError("目录解析失败：无法定位章节结构")

    explicit_chapter_starts = {
        starts[number - 1]: title for number, title in (chapter_starts or {}).items()
        if type(number) is int and 1 <= number <= len(cleaned)
    }
    _attach_section_slices(toc, corpus, explicit_chapter_starts=explicit_chapter_starts)

    chapters = [chapter for chapter in chapters if chapter["sections"]]

    # 按批并发概括：每批 4 节，结果按章序拼装，兼顾速度与不截断
    tasks: list[tuple[int, int, dict, list[dict]]] = []
    chapter_totals = [0] * len(chapters)
    for ci, chapter in enumerate(chapters):
        for si, section in enumerate(chapter["sections"]):
            bounds = section.get("_slice")
            if not bounds or not has_effective_content(corpus[slice(*bounds)]):
                logger.warning(
                    "Simplification skipped chapter=%d section=%d attempts=0 type=MissingSource",
                    ci + 1, si + 1,
                )
                section["_slice"] = None
        for bi, batch in enumerate(_plan_batches(chapter, corpus)):
            tasks.append((ci, bi, chapter, batch))
            chapter_totals[ci] += 1

    if not tasks:
        raise SimplifyContentError("no section has effective source content")
    chapters_to_summarize = sum(total > 0 for total in chapter_totals)

    batch_results: dict[tuple[int, int], dict[str, str]] = {}
    chapter_done = [0] * len(chapters)
    done_chapters = 0
    with TracingThreadPoolExecutor(max_workers=LLM_CONCURRENCY) as pool:
        futures = {pool.submit(_summarize_batch, ch, batch, corpus, api_key=api_key): (ci, bi, batch)
                   for ci, bi, ch, batch in tasks}
        for fut in as_completed(futures):
            ci, bi, batch = futures[fut]
            try:
                md, u = fut.result()
            except SimplifyServiceError as exc:
                logger.warning("Simplification failed chapter=%d batch=%d attempts=1 type=%s",
                               ci + 1, bi + 1, type(exc).__name__)
                raise
            batch_results[ci, bi] = _validated_sections(md, batch)
            usage = _add_usage(usage, u)
            chapter_done[ci] += 1
            if chapter_done[ci] == chapter_totals[ci]:
                done_chapters += 1
                if on_progress is not None:
                    on_progress(done_chapters, chapters_to_summarize)

    segments: dict[tuple[int, str], list[tuple[str, tuple[int, int]]]] = {}
    for ci, bi, chapter, batch in tasks:
        for pi, section in enumerate(batch):
            title = _norm_title(_clean_heading(section["title"]))
            body = batch_results[ci, bi].get(title)
            if not body:
                try:
                    md, u = _summarize_batch(chapter, [section], corpus, api_key=api_key)
                except SimplifyServiceError as exc:
                    logger.warning(
                        "Simplification failed chapter=%d batch=%d segment=%d attempts=2 type=%s",
                        ci + 1, bi + 1, pi + 1, type(exc).__name__,
                    )
                    raise
                body = _validated_sections(md, [section]).get(title)
                usage = _add_usage(usage, u)
            if not body:
                logger.warning(
                    "Simplification rejected chapter=%d batch=%d segment=%d attempts=2 type=EmptyContent",
                    ci + 1, bi + 1, pi + 1,
                )
                raise SimplifyContentError("section segment has no effective summary")
            start, end = section["_slice"]
            bounds = (max(1, bisect_right(starts, start)), bisect_left(starts, end))
            segments.setdefault((ci, title), []).append((body, bounds))

    lines = [f"# 《{Path(source_name).stem}》知识点简化版", "",
             "> 根据 OCR 正文按原书章、节自动归纳。"
             "目录仅列原书可用的章、节标题，"
             "保留定义、适用条件、关键结论、方法步骤和必要公式。", "", "## 目录", ""]
    for c in chapters:
        title = (c.get("title") or "").strip().lstrip("*- ").strip()
        lines.append(f"- **{title}**")
        for s in c.get("sections") or []:
            if s.get("_whole_chapter"):
                continue
            st = (s.get("title") or "").strip().lstrip("*- ").strip()
            lines.append(f"  - {st}")
    paragraphs = markdown_paragraphs("\n".join(lines))
    paragraphs.append("---")
    ranges: dict[int, tuple[int, int]] = {}
    for ci, chapter in enumerate(chapters):
        paragraphs.append(f"## {chapter['title']}")
        for section in chapter["sections"]:
            if not section.get("_whole_chapter"):
                paragraphs.append(f"### {section['title']}")
            if not section["_slice"]:
                paragraphs.append("（本节未检索到原文片段）")
                continue
            for body, bounds in segments[ci, _norm_title(_clean_heading(section["title"]))]:
                for paragraph in markdown_paragraphs(body):
                    paragraphs.append(paragraph)
                    ranges[len(paragraphs)] = bounds
    if source_ranges is not None:
        source_ranges.update(ranges)
    return "\n\n".join(paragraphs) + "\n", usage
