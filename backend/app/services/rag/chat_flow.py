"""对话出题编排：原始查询检索、生成及按题型配额审核补齐。"""
import re
from typing import Callable

from app.models.ops_run import RunErrorCode
from app.schemas.api import GenerationReviewGroup
from app.schemas.question import GenerateParams, OriginalShortageChoice
from app.services.generation_cancellation import GenerationCanceled, cancellation_kwargs
from app.services.question_delivery import review_with_refill as review_with_refill
from app.services.rag.chat_attachment_context import SCOPE_ATTACHMENT_REFERENCES, AttachmentContext
from app.services.rag.llm import friendly_error
from app.services.rag.prompts import CREATIVE_SYSTEM_EXTRA
from app.services.rag.question_gen import TYPE_LABELS, FailureCB, NeedConfirmError, generate_questions
from app.services.rag.slots import (
    build_followup, build_natural_followup, build_params, extract_slots, merge_slots,
    missing_keys,
)

DONE_REPLY = "题目已生成完成，共 {n} 道，已同步到「题目预览」标签页。还需要生成其他题型吗？"
SHORTFALL_REPLY = (
    "实际生成 {actual} 道（你要求 {requested} 道，{reasons}已剔除）。"
    "需要的话回复「再补 {missing} 道」，我会换考点重新出。"
)
EMPTY_REPLY = "这轮题目都被查重或难度校验拦下了，没有可入库的题。换个知识点或降低数量再试试？"
PAUSED_REPLY = "已暂停本次生成，未写入题目预览。"

def original_shortage_reply(exc: NeedConfirmError) -> str:
    """Explain the missing originals and the choices available in the next turn."""
    if exc.shortage is None:
        lines = [f"材料中「{exc.type_label}」的原题只有 {exc.available} 道，不足 {exc.requested} 道。"]
    else:
        scope = exc.shortage.scope or "所选文档"
        lines = [f"「{scope}」内的原题不足。"]
        for group in exc.shortage.groups:
            label = TYPE_LABELS[group.type]
            detail = "、".join(f"{name} {n} 道" for name, n in group.reasons.items())
            lines.append(
                f"- {label}（{group.difficulty.value}档）可用 {group.available}/{group.requested} 道"
                + (f"。{detail}" if detail else "")
            )
            for item in group.items[:5]:
                location = item.provenance
                where = ""
                if location and location.page is not None:
                    where = f"第 {location.page} 页"
                elif location:
                    where = f"{location.section}第 {location.paragraph} 段"
                lines.append(
                    f"  - {where}题 {item.question_number or '未编号'}：{item.excerpt}"
                    + (f"（{item.reason}）" if item.reason else "")
                )
    lines.extend(("回复「1」只交付可用原题，或回复「2」同意用变式题补齐缺额。",))
    return "\n".join(lines)


def original_shortage_choice(state: dict, message: str) -> OriginalShortageChoice | None:
    """Recognize explicit replies to a pending original shortage."""
    if not state.get("original_shortage_pending"):
        return None
    choice = message.strip().rstrip("。.!！")
    if choice in {"1", "只要原题", "只用原题", "只交付可用原题"}:
        return "original_only"
    if choice in {"2", "同意补变式题", "用变式题补齐", "同意用变式题补齐缺额"}:
        return "fill_with_variants"
    return None


def original_shortage_result(state: dict, exc: NeedConfirmError) -> dict:
    """Keep the requested slots available for the user's decision."""
    return {
        "reply": original_shortage_reply(exc),
        "slot_state": {
            **state,
            "original_shortage_pending": (
                exc.shortage.model_dump(mode="json") if exc.shortage is not None else True
            ),
        },
        "original_shortage": exc.shortage,
        "approved_originals": exc.approved_questions,
        "questions": [],
        "done": False,
        "generation_error": RunErrorCode.NEED_CONFIRM,
    }


ProgressCB = Callable[[int, str], None]
CancelCheck = Callable[[], bool]

_DOCUMENT_REFERENCE = re.compile(
    r"(?P<negated>不要|不需要|无需|不用|不必|不再|别|勿|不)?\s*(?:只|仅)?\s*"
    r"(?:按照?|根据|依据|基于|参照|参考|围绕|结合|使用|用|以)\s*"
    r"(?:(?P<attachment>(?:这份|这个|本轮|本次)?附件|(?:我)?上传的(?:文档|文件|资料))"
    r"|(?P<selected>(?:当前(?:所选|选中的)?|所选|选中的|这份|本)(?:文档|教材|资料)))"
)


class ChatCanceled(GenerationCanceled):
    """用户点了暂停：在阶段检查点抛出，阻止继续生成与落库。"""


def build_result_reply(
    actual: int, requested: int, stats=None, type_label: str | None = None,
    scope: str | None = None,
    groups: list[GenerationReviewGroup] | None = None,
) -> str:
    """按审核后的真实结果写回复，数量对不上时说明原因。"""
    if groups is not None:
        title = (
            f"出题完成，共 {actual} 道（请求 {requested} 道，缺额 {requested - actual} 道）。"
            if actual else f"没有可入库的题（请求 {requested} 道，缺额 {requested} 道）。"
        )
        lines = [title]
        for group in groups:
            line = (
                f"- {TYPE_LABELS[group.type]}（{group.difficulty.value}档）"
                f" 请求 {group.requested} 道，交付 {group.delivered} 道，缺额 {group.missing} 道"
            )
            if group.rejections:
                reasons = "、".join(f"{name} {n} 道" for name, n in group.rejections.items())
                line += f"。候选题拦截 {reasons}"
            if group.generation_events:
                events = "、".join(f"{name} {n} 次" for name, n in group.generation_events.items())
                line += f"。补题情况 {events}"
            lines.append(line)
        return "\n".join(lines)
    if actual <= 0:
        return EMPTY_REPLY
    if actual >= requested:
        context = "、".join(part for part in (
            f"知识点范围为「{scope}」" if scope else "",
            f"题型为{type_label}" if type_label else "",
        ) if part)
        return DONE_REPLY.format(n=actual) + (f"本次{context}。" if context else "")
    reasons = []
    if stats is not None:
        if getattr(stats, "duplicates", 0):
            reasons.append(f"重复 {stats.duplicates} 道")
        if getattr(stats, "regenerated", 0):
            reasons.append(f"重出后仍不合格 {stats.regenerated} 道")
    if not reasons:
        reasons.append("部分题目重复或难度不符")
    return SHORTFALL_REPLY.format(
        actual=actual,
        requested=requested,
        reasons="、".join(reasons) + "，",
        missing=requested - actual,
    )


def _guard(cancel_check: CancelCheck | None) -> None:
    if cancel_check and cancel_check():
        raise ChatCanceled


def _with_document_scope(
    state: dict, message: str, document_id: str, attachment_context: str | AttachmentContext,
) -> tuple[dict, str]:
    context = (
        attachment_context if isinstance(attachment_context, AttachmentContext)
        else AttachmentContext(text=attachment_context, fresh_text=attachment_context)
    )
    fresh_text = context.fresh_text
    state.pop(SCOPE_ATTACHMENT_REFERENCES, None)
    if str(state.get("scope") or "").strip():
        return state, fresh_text

    attachment_declined = False
    for reference in _DOCUMENT_REFERENCE.finditer(message):
        if reference["negated"]:
            attachment_declined |= bool(reference["attachment"])
            continue
        if reference["attachment"] and fresh_text.strip():
            if context.fresh_reads:
                state[SCOPE_ATTACHMENT_REFERENCES] = [
                    read.model_dump(exclude_defaults=True) for read in context.fresh_reads
                ]
            return {**state, "scope": "附件参考片段覆盖的知识点"}, fresh_text
        if reference["selected"] and document_id:
            return {**state, "scope": "当前所选知识库文档覆盖的知识点"}, fresh_text
    if context.carried_reads and not attachment_declined:
        state[SCOPE_ATTACHMENT_REFERENCES] = [
            read.model_dump(exclude_defaults=True) for read in context.carried_reads
        ]
        return {**state, "scope": "附件参考片段覆盖的知识点"}, context.text
    return state, fresh_text

def handle_chat(
    bank_id: str,
    document_id: str,
    doc_name: str,
    message: str,
    history: list[dict],
    slot_state: dict,
    existing_stems: list[str] | None = None,
    api_key: str | None = None,
    hyde_text: str | None = None,
    images: list[str] | None = None,
    retrieve_fn=None,
    progress_cb: ProgressCB | None = None,
    cancel_check: CancelCheck | None = None,
    on_generate: Callable[[GenerateParams], None] | None = None,
    on_generation_failure: FailureCB | None = None,
    *,
    attachment_context: str | AttachmentContext = "",
    source_mode: str | None = None,
    resuming_originals: bool = False,
) -> dict:
    """从用户要求补齐槽位，再将附件资料传给命题。"""

    def report(percent: int, stage: str) -> None:
        if progress_cb:
            progress_cb(percent, stage)

    report(3, "正在理解你的要求")
    choice = original_shortage_choice(slot_state or {}, message)
    if choice:
        state = {**slot_state}
    else:
        state = merge_slots(slot_state or {}, extract_slots(
            message, history, api_key=api_key, images=images,
        ))
        state.pop("original_shortage_message_id", None)
        if source_mode is not None:
            state["source_mode"] = source_mode
    state.pop("original_shortage_pending", None)
    generation_state, generation_context = _with_document_scope(
        state, message, document_id, attachment_context,
    )
    missing = missing_keys(generation_state)
    if missing:
        reply = (
            build_natural_followup(message, generation_state, missing, api_key=api_key)
            or build_followup(missing, generation_state)
        )
        return {"reply": reply, "slot_state": state,
                "questions": [], "done": False}
    if document_id and not generation_state.get("source_mode"):
        return {
            "reply": "请选择使用原文段落出原题，或使用简化稿按知识点出题。",
            "slot_state": state, "questions": [], "done": False,
        }

    _guard(cancel_check)
    params, scope = build_params(generation_state, bank_id, document_id)
    params = params.model_copy(update={
        "scope": scope, "existing_stems": list(existing_stems or []),
        "original_shortage_choice": choice,
    })
    if on_generate:
        on_generate(params)
    requested = sum(t.count for t in params.types)
    report(8, f"已确定 {requested} 道题，开始检索知识点")

    def gen_progress(percent: int, stage: str) -> None:
        _guard(cancel_check)
        # 生成阶段占 10~75
        report(10 + int(percent * 0.65), stage)

    try:
        questions = [] if resuming_originals else generate_questions(
            params,
            doc_name,
            scope=scope,
            mixed_difficulty=bool(state.get("mixed_difficulty")),
            difficulty_note=str(state.get("difficulty_note") or ""),
            existing_stems=existing_stems,
            api_key=api_key,
            hyde_text=hyde_text,
            retrieve_fn=retrieve_fn,
            progress_cb=gen_progress,
            allow_partial=True,
            on_failure=on_generation_failure,
            attachment_context=generation_context,
            **cancellation_kwargs((lambda: _guard(cancel_check)) if cancel_check else None),
        )
    except NeedConfirmError as exc:
        return original_shortage_result({**state, "scope": scope}, exc)
    except ValueError as exc:
        _guard(cancel_check)
        return {"reply": friendly_error(exc), "slot_state": state, "questions": [], "done": True,
                "generation_error": RunErrorCode.GENERATION_ERROR}

    _guard(cancel_check)
    report(78, f"已生成 {len(questions)} 道，正在查重与评估难度")
    state.pop(SCOPE_ATTACHMENT_REFERENCES, None)
    return {
        "reply": DONE_REPLY.format(n=len(questions)),
        "generation_attachment_context": generation_context,
        "slot_state": {**state, "scope": scope},
        "questions": [q.model_dump() for q in questions],
        "done": True,
    }


# ---------------- 创新命题：一次一道，支持图片题型模仿 ----------------

def _creative_missing(state: dict) -> list[str]:
    missing = []
    if not state.get("scope"):
        missing.append("scope")
    types = state.get("types") or []
    if not types or not types[0].get("type"):
        missing.append("types")
    if not state.get("difficulty"):
        missing.append("difficulty")
    return missing


def build_creative_followup(missing: list[str]) -> str:
    from app.services.rag.prompts import CREATIVE_FOLLOWUP_LINES

    lines = [CREATIVE_FOLLOWUP_LINES[k] for k in ("scope", "types", "difficulty") if k in missing]
    numbered = [f"{i}. {line}" for i, line in enumerate(lines, 1)]
    return "\n".join(["生成创新题还需要了解以下信息哦", *numbered, "您可以一次性告诉我"])


def handle_creative(
    bank_id: str,
    document_id: str,
    doc_name: str,
    message: str,
    history: list[dict],
    slot_state: dict,
    existing_stems: list[str] | None = None,
    api_key: str | None = None,
    hyde_text: str | None = None,
    images: list[str] | None = None,
    progress_cb: ProgressCB | None = None,
    cancel_check: CancelCheck | None = None,
    on_generate: Callable[[GenerateParams], None] | None = None,
    on_generation_failure: FailureCB | None = None,
    *,
    attachment_context: str | AttachmentContext = "",
) -> dict:
    """创新命题：固定单题，题干追求新颖；查重与难度评估复用快速出题中间件。"""

    def report(percent: int, stage: str) -> None:
        if progress_cb:
            progress_cb(percent, stage)

    report(3, "正在理解你的要求")
    state = merge_slots(slot_state or {}, extract_slots(
        message, history, api_key=api_key, images=images,
    ))
    types = state.get("types") or []
    state["types"] = ([{"type": types[0]["type"], "count": 1}]
                      if types and types[0].get("type") else [])
    generation_state, generation_context = _with_document_scope(
        state, message, document_id, attachment_context,
    )
    missing = _creative_missing(generation_state)
    if missing:
        return {"reply": build_creative_followup(missing), "slot_state": state,
                "questions": [], "done": False}

    params, scope = build_params(generation_state, bank_id, document_id)
    params = params.model_copy(update={
        "source_mode": "new", "scope": scope, "existing_stems": list(existing_stems or []),
    })
    _guard(cancel_check)
    if on_generate:
        on_generate(params)
    directive = CREATIVE_SYSTEM_EXTRA
    if state.get("image_note"):
        directive += f"\n参考图片的题型说明：{state['image_note']}"
    report(8, "正在构思创新题")

    def gen_progress(percent: int, stage: str) -> None:
        _guard(cancel_check)
        report(10 + int(percent * 0.65), stage)

    questions = generate_questions(
        params, doc_name, scope=scope, existing_stems=existing_stems,
        api_key=api_key, hyde_text=hyde_text, directive=directive,
        progress_cb=gen_progress,
        allow_partial=True,
        on_failure=on_generation_failure,
        attachment_context=generation_context,
        **cancellation_kwargs((lambda: _guard(cancel_check)) if cancel_check else None),
    )
    _guard(cancel_check)
    report(78, "正在查重与评估难度")
    state.pop(SCOPE_ATTACHMENT_REFERENCES, None)
    return {
        "reply": DONE_REPLY.format(n=len(questions)),
        "generation_attachment_context": generation_context,
        "slot_state": state,
        "questions": [q.model_dump() for q in questions],
        "done": True,
    }
