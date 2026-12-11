"""Legacy extraction adapter and explicit requirement updates for finite planning."""
from collections.abc import Callable
import logging
import math
import re

from agents.items import TResponseInputItem

from app.evaluation.question_trace import trace_stage
from app.schemas.question import (
    LEGACY_HIGH_DIFFICULTY, Difficulty, GenerateParams, QuestionType, TypeCount,
    normalize_difficulty,
)
from app.services.generation_cancellation import (
    GenerationCanceled, cancellation_kwargs, check_cancellation,
)
from app.services.rag import sdk_runtime
from app.services.rag.prompts import FOLLOWUP_SYSTEM, SLOT_EXTRACT_SYSTEM

logger = logging.getLogger("app.rag.slots")

PENDING_QUESTION_BATCH = "pending_question_batch"


def _message_input(messages: list[dict[str, object]]) -> tuple[str, TResponseInputItem]:
    """将槽位模块的旧消息形状转换为 SDK runtime 输入。"""
    instructions = str(messages[0].get("content", "")) if messages else ""
    content = messages[-1].get("content", "") if messages else ""
    if isinstance(content, list):
        text_parts: list[str] = []
        images: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text_parts.append(str(part.get("text", "")))
            elif part.get("type") == "image_url":
                image = part.get("image_url")
                if isinstance(image, dict) and isinstance(image.get("url"), str):
                    images.append(image["url"])
        text = "\n".join(text_parts)
    else:
        text, images = str(content), []
    return instructions, sdk_runtime.user_input(text, images)


def chat_json(
    messages: list[dict[str, object]], api_key: str | None = None, retries: int = 1,
    max_tokens: int | None = None, thinking_off: bool = False,
    cancel_check: Callable[[], None] | None = None, **_options: object,
) -> dict:
    """保留槽位测试接缝，实际模型调用统一经过 Agents SDK。"""
    instructions, input_item = _message_input(messages)
    result = sdk_runtime.run_json_agent(
        "slot_extraction", instructions, [input_item], api_key,
        max_output_tokens=max_tokens, thinking=False if thinking_off else None,
        cancel_check=cancel_check, retries=retries, budget_escalations=2,
    )
    return result


def chat_text(
    messages: list[dict[str, object]], api_key: str | None = None, temperature: float = 0.7,
    max_tokens: int | None = None, thinking_off: bool = False, cancel_check: Callable[[], None] | None = None,
    **_options: object,
) -> str:
    """保留追问测试接缝，实际模型调用统一经过 Agents SDK。"""
    instructions, input_item = _message_input(messages)
    result = sdk_runtime.run_agent(
        "slot_followup", instructions, [input_item], api_key, [],
        max_output_tokens=max_tokens, temperature=temperature, cancel_check=cancel_check,
    )
    return result if isinstance(result, str) else ""


# 题型条件补齐后由聊天入口确认命题来源。
SLOT_ORDER = ["types", "count", "difficulty", "scope"]

SOURCE_ALIASES = {
    "原题": "original", "书中原题": "original", "书上的": "original",
    "改数据": "variant_data", "换数字": "variant_data", "改数据后的": "variant_data",
    "改背景": "variant_context", "换背景": "variant_context",
    "全新": "new", "新题": "new", "全新的": "new",
}
DIFFICULTY_ALIASES = {
    "简单": "低", "容易": "低", "基础": "低", "中等": "中", "常规": "中", "难": "高", "很难": "高",
}
DIFFICULTY_VALUES = frozenset(tier.value for tier in Difficulty)
# 子串扫描用：按长度降序匹配并消耗原文，避免「中等」里的「中」、「高难」里的「难」被重复命中
DIFFICULTY_TOKENS = (
    (LEGACY_HIGH_DIFFICULTY, "高"), ("简单", "低"), ("容易", "低"), ("偏易", "低"), ("较易", "低"),
    ("基础", "低"), ("中等", "中"), ("中档", "中"), ("常规", "中"), ("高难", "高"),
    ("较难", "高"), ("很难", "高"), ("困难", "高"), ("偏难", "高"), ("难题", "高"),
    ("难", "高"), ("高", "高"), ("中", "中"), ("低", "低"),
)
TYPE_ALIASES = {
    "选择": "single", "单选": "single", "多选": "multiple", "判断": "judge",
    "填空": "blank", "计算": "compute", "证明": "proof", "证明题": "proof", "求证": "proof",
    "简答": "essay", "解答": "essay",
}
TYPE_LABELS = {"single": "选择题", "multiple": "多选题", "judge": "判断题",
               "blank": "填空题", "compute": "计算题", "proof": "证明题", "essay": "简答题"}


def extract_slots(message: str, history: list[dict], api_key: str | None = None,
                  images: list[str] | None = None) -> dict:
    """让模型从用户消息里抽取槽位，未提及的字段为 null；图片以多模态 content 传入。

    history 由调用方传入短期记忆窗口（最近 3-5 轮，见 memory.build_short_term_history），
    此处再做一次防御性截断后格式化为记忆块。
    """
    recent = "\n".join(
        f"{'用户' if h.get('role') == 'user' else '助手'}：{h.get('text', '')}"
        for h in history[-10:]
    )
    prompt = (f"【短期记忆 · 最近对话轮次】\n{recent}\n\n" if recent else "") + f"【当前用户消息】\n{message}"
    if images:
        content: str | list[dict] = [
            {"type": "text", "text": prompt},
            *[{"type": "image_url", "image_url": {"url": img}} for img in images],
        ]
    else:
        content = prompt
    with trace_stage("planning.extract_slots") as details:
        data = chat_json(
            [
                {"role": "system", "content": SLOT_EXTRACT_SYSTEM},
                {"role": "user", "content": content},
            ],
            api_key=api_key,
            thinking_off=True,
        )
        if isinstance(data, dict):
            count = _norm_count(data.get("count"))
            types = data.get("types")
            if count is not None:
                details["count"] = count
            elif isinstance(types, list) and types:
                counts = [_norm_count(item.get("count")) for item in types
                          if isinstance(item, dict)]
                if len(counts) == len(types) and all(item is not None for item in counts):
                    details["count"] = sum(item for item in counts if item is not None)
        return data if isinstance(data, dict) else {}


def _norm_count(raw: object) -> int | None:
    """只接受 1–100 的整数数值，拒绝布尔值、小数和非有限数。

    高压长任务上限 100：50 道题这类规模由规划层拆批执行，不再在入口拦截。
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not 1 <= raw <= 100 or not math.isfinite(raw) or int(raw) != raw:
        return None
    return int(raw)


def _norm_types(raw) -> list[dict] | None:
    """Normalize type slots while rejecting explicit invalid counts instead of erasing them."""
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, dict) else []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            t_raw, c_raw, d_raw = item, None, None
        else:
            t_raw, c_raw, d_raw = item.get("type"), item.get("count"), item.get("difficulty")
        t = TYPE_ALIASES.get(str(t_raw).strip(), str(t_raw).strip() if t_raw else None)
        try:
            QuestionType(t)
        except ValueError:
            continue
        count = _norm_count(c_raw)
        if c_raw is not None and count is None:
            raise ValueError("明确题型数量必须是 1–100 的整数")
        out.append({"type": t, "count": count, "difficulty": _norm_difficulty(d_raw)})
    return out or None


def _coerce_extracted(extracted: dict) -> dict:
    """兼容模型把题型放在顶层 type/count 的写法。"""
    if extracted.get("types"):
        return extracted
    if extracted.get("type"):
        return {
            **{k: v for k, v in extracted.items() if k not in ("type", "count")},
            "types": [{"type": extracted.get("type"), "count": extracted.get("count")}],
        }
    return extracted


def _norm_source(raw) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    return SOURCE_ALIASES.get(s, s if s in ("original", "variant_data", "variant_context", "new") else None)


def _norm_single(raw: str) -> str | None:
    """归一化单个难度描述段；先查精确别名，再剥修饰词后按长度降序扫同义词。"""
    s = normalize_difficulty(raw.strip())
    direct = DIFFICULTY_ALIASES.get(s, s if s in DIFFICULTY_VALUES else None)
    if direct:
        return direct
    cleaned = s.removeprefix("难度").strip("的度请帮我要想出题生成一点些")
    for token, level in sorted(DIFFICULTY_TOKENS, key=lambda pair: -len(pair[0])):
        if token in cleaned:
            return level
    return None


def _norm_difficulty(raw) -> str | None:
    if not raw:
        return None
    return _norm_single(str(raw).strip())


def _levels_in(text: str) -> list[str]:
    """按分隔符切段逐段归一化，返回去重后的难度档序列，顺序即出现顺序。"""
    segments = [seg for seg in re.split(r"[，、,;；\s]+|[和与]", str(text)) if seg.strip()]
    levels = []
    for segment in segments:
        if level := _norm_single(segment):
            levels.append(level)
    return list(dict.fromkeys(levels))


def normalize_difficulty_slots(state: dict) -> dict:
    """Normalize historical difficulty fields without altering the conversation text."""
    normalized = dict(state)
    if state.get("difficulty") == LEGACY_HIGH_DIFFICULTY:
        normalized["difficulty"] = Difficulty.high.value
    if isinstance(types := state.get("types"), list):
        normalized["types"] = [
            {**item, "difficulty": Difficulty.high.value}
            if isinstance(item, dict) and item.get("difficulty") == LEGACY_HIGH_DIFFICULTY
            else item
            for item in types
        ]
    note = state.get("difficulty_note")
    if isinstance(note, str) and LEGACY_HIGH_DIFFICULTY in note:
        normalized["difficulty_note"] = note.replace(LEGACY_HIGH_DIFFICULTY, Difficulty.high.value)
        levels = _levels_in(note)
        if len(levels) == 1:
            normalized["difficulty"] = levels[0]
            normalized.pop("mixed_difficulty", None)
            normalized.pop("difficulty_note", None)
    return normalized


def _merge_type_quotas(existing: list[dict], incoming: list[dict], action: object) -> list[dict]:
    """追加增量、替换指定题型，或逐组补齐已有配额。"""
    if action == "append":
        return existing + incoming

    affected = {row["type"] for row in incoming}
    result = [row for row in existing if action != "replace" or row["type"] not in affected]
    unmatched = list(existing)
    for row in incoming:
        peers = [prior for prior in unmatched if prior["type"] == row["type"]]
        match = next((prior for prior in peers if prior.get("difficulty") == row["difficulty"]), None)
        if match is None and len(peers) == 1:
            prior = peers[0]
            if action == "replace" or not prior.get("difficulty") or not row["difficulty"]:
                match = prior
        if match is None:
            result.append(row)
        else:
            unmatched.remove(match)
            match.update({key: value for key, value in row.items() if value is not None})
            if action == "replace":
                result.append(match)
    return result


def merge_slots(state: dict, extracted: dict) -> dict:
    """合并明确要求与历史槽位；缺省数量保留为空，交由有限计划安排。"""
    from app.services.question_planning import merge_requirements, prepare_planning_state

    state = prepare_planning_state(state, new_task=extracted.get("task_action") == "new")
    extracted = _coerce_extracted(extracted)
    new = normalize_difficulty_slots(state)
    types = _norm_types(extracted.get("types"))
    if types:
        existing = [dict(t) for t in new.get("types", [])
                    if isinstance(t, dict) and t.get("type") in TYPE_LABELS]
        new["types"] = _merge_type_quotas(existing, types, extracted.get("types_action"))
    if v := _norm_source(extracted.get("source_mode")):
        new["source_mode"] = v
        new["allowed_sources"] = [v]
    if isinstance(allowed := extracted.get("allowed_sources"), list):
        sources = list(dict.fromkeys(source for item in allowed if (source := _norm_source(item))))
        if sources:
            new["allowed_sources"] = sources
            if len(sources) == 1:
                new["source_mode"] = sources[0]
            else:
                new.pop("source_mode", None)
    if len(new.get("allowed_sources") or []) > 1:
        new.pop("source_mode", None)
    if isinstance(cleared := extracted.get("clear_original_limits"), list):
        for limit in ("maximum_original_percent", "maximum_original_count"):
            if limit in cleared:
                new.pop(limit, None)
    ratio = extracted.get("maximum_original_percent")
    if isinstance(ratio, int) and not isinstance(ratio, bool) and 0 <= ratio <= 100:
        new["maximum_original_percent"] = ratio
    maximum = extracted.get("maximum_original_count")
    if isinstance(maximum, int) and not isinstance(maximum, bool) and maximum >= 0:
        new["maximum_original_count"] = maximum
    if isinstance(detailed := extracted.get("detailed_analysis"), bool):
        new["detailed_analysis"] = detailed
    if isinstance(constraints := extracted.get("constraints"), list):
        new["constraints"] = list(dict.fromkeys([
            *new.get("constraints", []),
            *(text.strip() for text in constraints if isinstance(text, str) and text.strip()),
        ]))
    raw_diff = str(extracted.get("difficulty") or "").strip()
    if raw_diff:
        levels = _levels_in(raw_diff)
        if len(set(levels)) >= 2:
            # 混合难度继续沿用用户的描述，历史档名统一成当前档名。
            new["mixed_difficulty"] = True
            new["difficulty_note"] = raw_diff.replace(LEGACY_HIGH_DIFFICULTY, Difficulty.high.value)[:120]
            new["difficulty"] = "中" if "中" in levels else levels[-1]
        elif v := _norm_difficulty(raw_diff):
            new["difficulty"] = v
            new.pop("mixed_difficulty", None)
            new.pop("difficulty_note", None)
    if extracted.get("mixed_difficulty") and not new.get("difficulty"):
        new["mixed_difficulty"] = True
    if scope := str(extracted.get("scope") or "").strip():
        new["scope"] = scope
    if v := extracted.get("image_note"):
        new["image_note"] = str(v).strip()[:200]
    total = _norm_count(extracted.get("count"))
    if total is not None:
        new["total_count"] = total
    requirement_input = dict(extracted)
    if types:
        requirement_input["types"] = types
    if raw_diff and not new.get("mixed_difficulty"):
        requirement_input["difficulty"] = new.get("difficulty")
    if new.get("mixed_difficulty") and (
        levels := _levels_in(str(new.get("difficulty_note") or ""))
    ):
        requirement_input["_legacy_difficulties"] = levels
    requirements = merge_requirements(state, requirement_input)
    new["question_requirements"] = requirements.model_dump(mode="json")
    if extracted.get("_legacy_requirements_migrated"):
        new.pop("chapter_requirements", None)
        new.pop("chapter_difficulty", None)
        new.pop("legacy_chapter_plan", None)
    new["scope"] = requirements.scope
    new["constraints"] = [item.text for item in requirements.constraints]
    new["detailed_analysis"] = requirements.detailed_analysis
    if requirements.allowed_sources is not None:
        new["allowed_sources"] = requirements.allowed_sources
        if len(requirements.allowed_sources) == 1:
            new["source_mode"] = requirements.allowed_sources[0]
        else:
            new.pop("source_mode", None)
    else:
        new.pop("allowed_sources", None)
        new.pop("source_mode", None)
    for limit in ("maximum_original_percent", "maximum_original_count"):
        value = getattr(requirements, limit)
        if value is None:
            new.pop(limit, None)
        else:
            new[limit] = value
    if extracted.get("question_plan") is not None:
        new["question_plan"] = extracted["question_plan"]
    elif requirements != merge_requirements(state, {}):
        new.pop("question_plan", None)
    if extracted.get("_planning_context") is not None:
        new["_planning_context"] = extracted["_planning_context"]
    if extracted.get("clarification"):
        new["planning_clarification"] = extracted["clarification"]
    else:
        new.pop("planning_clarification", None)
    return new


def _apply_total_count(state: dict) -> None:
    """只有一个题型且未给数量时，用户说的总数就是该题型的数量；多题型不猜分配。"""
    types = state.get("types") or []
    total = _norm_count(state.get("total_count"))
    if (total is not None and len(types) == 1 and isinstance(types[0], dict)
            and _norm_count(types[0].get("count")) is None):
        state["types"] = [{**types[0], "count": total}]
        state.pop("total_count", None)


def _types_complete(state: dict) -> bool:
    types = state.get("types") or []
    return isinstance(types, list) and bool(types) and all(
        isinstance(t, dict) and t.get("type") in TYPE_LABELS for t in types
    )


def _counts_complete(state: dict) -> bool:
    """每个题型都要有明确数量，不接受默认值；只给总数时算已给，等题型确定再分配。"""
    types = state.get("types") or []
    if not types:
        return _norm_count(state.get("total_count")) is not None
    return isinstance(types, list) and all(
        isinstance(t, dict) and _norm_count(t.get("count")) is not None for t in types
    )


def _difficulty_complete(state: dict) -> bool:
    """整体难度与题型级难度任一存在即视为已给；混合难度场景整体难度档必被写入。"""
    if _norm_difficulty(state.get("difficulty")):
        return True
    return any(
        isinstance(t, dict) and _norm_difficulty(t.get("difficulty"))
        for t in state.get("types") or []
    )


def missing_keys(state: dict) -> list[str]:
    if state.get("question_plan"):
        return []
    # Count, question types and difficulty are planning choices unless stated explicitly.
    if state.get("question_requirements") is not None:
        requirements = state["question_requirements"]
        return [] if (
            str(state.get("scope") or "").strip()
            or requirements.get("all_chapters") or requirements.get("chapters")
        ) else ["scope"]
    missing: list[str] = []
    for key in SLOT_ORDER:
        if key == "types":
            if not _types_complete(state):
                missing.append(key)
        elif key == "count":
            if not _counts_complete(state):
                missing.append(key)
        elif key == "scope" and not str(state.get(key) or "").strip():
            missing.append(key)
        elif key == "difficulty" and not _difficulty_complete(state):
            missing.append(key)
    return missing


FOLLOWUP_LINES = {
    "types": "生成哪些题型（选择题、多选题、判断题、填空题、计算题、证明题、简答题）",
    "difficulty": "题目的难度（低、中、高）",
    "scope": "考查哪些知识点，或书中哪些章节",
}
FOLLOWUP_HEAD = "生成题目还需要了解以下信息哦"
FOLLOWUP_TAIL = "您可以一次性告诉我"


def _count_line(state: dict) -> str:
    total = state.get("total_count")
    types = [t for t in state.get("types") or [] if isinstance(t, dict) and t.get("type")]
    pending = [TYPE_LABELS[t["type"]] for t in types
               if t["type"] in TYPE_LABELS and _norm_count(t.get("count")) is None]
    if pending:
        return "、".join(pending) + "分别多少道"
    if len(types) > 1:
        if total:
            return f"一共 {total} 道，各题型分别多少道"
        return "各题型分别多少道"
    return "生成多少道题"


def build_followup(missing: list[str], state: dict | None = None) -> str:
    """按缺槽生成追问：一行一条，序号连续，已给的信息不再问。"""
    state = state or {}
    lines = [
        _count_line(state) if key == "count" else FOLLOWUP_LINES[key]
        for key in SLOT_ORDER if key in missing
    ]
    numbered = [f"{i}. {line}" for i, line in enumerate(lines, 1)]
    return "\n".join([FOLLOWUP_HEAD, *numbered, FOLLOWUP_TAIL])


def _describe_state(state: dict) -> str:
    types = []
    for t in state.get("types") or []:
        if not isinstance(t, dict) or t.get("type") not in TYPE_LABELS:
            continue
        label = TYPE_LABELS[t["type"]]
        count = _norm_count(t.get("count"))
        if count is not None:
            label += f" {count} 道"
        diff = _norm_difficulty(t.get("difficulty"))
        if diff:
            label += f"（难度{diff}）"
        types.append(label)
    known = []
    if types:
        known.append("题型：" + "、".join(types))
    total = _norm_count(state.get("total_count"))
    if total is not None:
        known.append(f"总题量 {total} 道")
    diff = _norm_difficulty(state.get("difficulty"))
    if diff and not state.get("mixed_difficulty"):
        known.append(f"难度：{diff}")
    if state.get("mixed_difficulty") and state.get("difficulty_note"):
        known.append(f"难度分布：{state['difficulty_note']}")
    if str(state.get("scope") or "").strip():
        known.append(f"知识点范围：{state['scope']}")
    return "；".join(known) if known else "暂无"


def build_natural_followup(
    message: str, state: dict, missing: list[str], api_key: str | None = None,
    *, cancel_check: Callable[[], None] | None = None,
) -> str | None:
    """生成自然追问，未配置模型或生成失败时交由调用方回退，取消时传播异常。"""
    if not api_key:
        check_cancellation(cancel_check)
        return None
    need = "；".join(
        _count_line(state) if key == "count" else FOLLOWUP_LINES[key]
        for key in SLOT_ORDER if key in missing
    )
    prompt = (
        f"【当前用户消息】\n{message}\n\n【已确认的出题要求】\n{_describe_state(state)}"
        f"\n\n【还缺少的信息】\n{need}"
    )
    try:
        text = chat_text(
            [
                {"role": "system", "content": FOLLOWUP_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            api_key=api_key, temperature=0.4, max_tokens=200, thinking_off=True,
            **cancellation_kwargs(cancel_check),
        )
    except GenerationCanceled:
        raise
    except Exception as exc:  # 追问是辅助路径，失败回退模板并记日志
        check_cancellation(cancel_check)
        logger.warning("自然追问生成失败，回退模板：%s", exc)
        return None
    return (text or "").replace(LEGACY_HIGH_DIFFICULTY, Difficulty.high.value).strip() or None


def build_params(
    state: dict, bank_id: str, document_id: str,
) -> tuple[GenerateParams, str]:
    """从已校验计划或明确完整的历史槽位构造 GenerateParams 与 scope。

    题型级难度优先：types 条目自带难度时写入 TypeCount.difficulty，
    整体难度缺省时取第一个题型难度，再缺省回退中档。
    """
    from app.services.question_planning import finalize_plan, params_from_plan

    if state.get("question_plan") is not None:
        return params_from_plan(state, bank_id, document_id)
    if state.get("question_requirements") is not None:
        plan = finalize_plan(state)
        return params_from_plan({**state, "question_plan": plan.model_dump(mode="json")},
                                bank_id, document_id)
    state = normalize_difficulty_slots(state)
    missing = missing_keys(state)
    if missing:
        raise ValueError("出题信息不完整：" + "、".join(missing))
    types = []
    type_diffs: list[str | None] = []
    for item in state["types"]:
        count = _norm_count(item.get("count"))
        if count is None:
            raise ValueError("每个题型的数量必须是 1–100 的整数")
        tc_diff = _norm_difficulty(item.get("difficulty"))
        type_diffs.append(tc_diff)
        kind = QuestionType(item["type"])
        if state.get("mixed_difficulty") and not tc_diff:
            levels = _levels_in(str(state.get("difficulty_note") or ""))
            if len(levels) >= 2:
                share, extra = divmod(count, len(levels))
                types.extend(
                    TypeCount(type=kind, count=share + (i < extra), difficulty=Difficulty(level))
                    for i, level in enumerate(levels) if share or i < extra
                )
            else:
                high = count // 3
                types.append(TypeCount(type=kind, count=count - high, difficulty=Difficulty.mid))
                if high:
                    types.append(TypeCount(type=kind, count=high, difficulty=Difficulty.high))
        else:
            types.append(TypeCount(
                type=kind, count=count, difficulty=Difficulty(tc_diff) if tc_diff else None,
            ))

    global_diff = _norm_difficulty(state.get("difficulty")) or next(
        (d for d in type_diffs if d), None,
    )
    params = GenerateParams(
        kb_id=bank_id,
        doc_id=document_id,
        types=types,
        difficulty=Difficulty(global_diff or "中"),
        source_mode=state.get("source_mode", "variant_data"),
        allowed_sources=state.get("allowed_sources"),
        maximum_original_percent=state.get("maximum_original_percent"),
        maximum_original_count=state.get("maximum_original_count"),
        constraints=state.get("constraints", []),
        detailed_analysis=bool(state.get("detailed_analysis")),
        require_parent=bool(state.get("require_parent")),
    )
    return params, str(state["scope"]).strip()
