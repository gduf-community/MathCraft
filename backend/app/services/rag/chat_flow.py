"""对话出题编排：原始查询检索、生成及按题型配额审核补齐。"""
import re
from typing import Callable
from uuid import UUID, uuid4

from app.models.ops_run import RunErrorCode
from app.schemas.api import ChatSourceClarification, GenerationReviewGroup
from app.schemas.question import (
    ExistingQuestion, GenerateParams, OriginalShortageChoice, QuestionPlan, SourceMode,
)
from app.services.question_planning import finalize_plan, requirements_from_state
from app.services.generation_cancellation import GenerationCanceled, cancellation_kwargs
from app.services.question_delivery import review_with_refill as review_with_refill
from app.services.rag.chat_attachment_context import (
    SCOPE_ATTACHMENT_REFERENCES, AttachmentContext, declines_all_attachments,
)
from app.services.rag.original_source import has_attachment_exercise
from app.services.rag.prompts import CREATIVE_SYSTEM_EXTRA
from app.services.rag.question_gen import (
    TYPE_LABELS, FailureCB, NeedConfirmError,
)
from app.services.rag.question_gen import ParentRequired as ParentRequired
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
    lines.append(
        "请在缺额卡片中选择只交付可用原题，或用变式题补齐缺额。"
        if exc.shortage is not None else "请调整范围或题量后重新发送出题需求。"
    )
    return "\n".join(lines)


def is_legacy_shortage_reply(message: str) -> bool:
    """识别旧确认文字，用于提示用户改用当前卡片。"""
    return message.strip().rstrip("。.!！") in {
        "1", "只要原题", "只用原题", "只交付可用原题",
        "2", "同意补变式题", "用变式题补齐", "同意用变式题补齐缺额",
    }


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


_SCREENSHOT_REFERENCE = re.compile(
    r"(?P<negated>不要|不需要|无需|不用|不必|不再|不是|别|勿|不|排除|忽略)?\s*"
    r"(?:只|仅)?\s*(?:按照?|根据|依据|基于|参照|参考|围绕|结合|使用|用|以)?\s*"
    r"(?:(?P<previous>上一张|上张|上轮|上次|之前|原来|旧)(?:上传)?的?"
    r"|这张|这幅|这个|本轮上传的|上传的|新)?(?:截图|图片|图中|图里|图上的|图(?=[，。,.\s出命做]|$))"
    r"(?:\s*(?P<excluded_after>不用|不使用|不参考|不采用|不要用|不要参考|不再用)"
    r"(?:了|啦)?(?=\s*(?:[，,。.!！?？;；:：\r\n]|$)))?"
)
_SCREENSHOT_REPLACEMENT = re.compile(r"改为|改按|改成|换成|换为|换作|改用|只考|只按|仅按|仅考")
_SCREENSHOT_SCOPE = "截图覆盖的知识点"
_SOURCE_CHOICES: list[SourceMode] = ["original", "variant_data", "variant_context", "new"]
_DEFAULT_ALLOWED_SOURCES: list[SourceMode] = ["variant_data", "variant_context"]


def screenshot_reference(message: str, *, current_images: bool = False) -> str | None:
    """有新上传时，只用针对当前图片的指令决定是否使用它们。"""
    if declines_all_attachments(message):
        return "exclude"
    matches = [match for match in _SCREENSHOT_REFERENCE.finditer(message)
               if not (current_images and match["previous"])]
    if any(match["negated"] or match["excluded_after"] for match in matches):
        return "exclude"
    return "include" if matches else None


def confirms_knowledge_only(state: dict, message: str, source_mode: str | None) -> bool:
    """Recognize a reply granting the pending generation permission."""
    return bool(state.get("parent_confirmation_pending")) and (
        message.strip().rstrip("。.!！") in {"同意只按知识点创新", "只按知识点创新", "仅按知识点创新"}
        and source_mode in (None, "new", state.get("source_mode"))
    )


def repeats_source_prompt(state: dict, message: str, source_mode: str | None) -> bool:
    """A resend or generic continuation leaves a pending conflict open."""
    if source_mode or not state.get("source_clarification_pending"):
        return False
    text = message.strip().rstrip("。.!！")
    conflict = str(state.get("source_conflict_message") or "").strip().rstrip("。.!！")
    return bool(text and text in {conflict, "继续", "继续出题", "重新生成", "再试一次"})


def pending_source_clarification(state: dict) -> ChatSourceClarification | None:
    """Read the current source choices from stored generation state."""
    identifier = state.get("source_clarification_id")
    if not isinstance(identifier, str):
        return None
    return ChatSourceClarification(id=UUID(identifier), choices=_SOURCE_CHOICES)


def _await_source(state: dict, *, conflict: bool) -> dict:
    if not state.get("source_clarification_id"):
        state["source_clarification_id"] = str(uuid4())
    reply = (
        "这次的取材要求有冲突，请确认要取教材原题、改数据、换背景，还是全新命题？"
        if conflict else "请用文字说明要取教材原题、改数据、换背景、全新命题，或允许哪些混合来源。"
    )
    return {"reply": reply, "slot_state": state, "questions": [], "done": False}


def _apply_default_source_policy(state: dict) -> None:
    """默认允许改数据和换背景，保留明确的章节来源限制。"""
    requirements = requirements_from_state(state)
    if requirements.allowed_sources is not None:
        return
    if any(item.allowed_sources is not None for item in requirements.chapter_sources):
        return
    allowed_sources = list(_DEFAULT_ALLOWED_SOURCES)
    requirements = requirements.model_copy(update={"allowed_sources": allowed_sources})
    state["allowed_sources"] = allowed_sources
    state.pop("source_mode", None)
    state["question_requirements"] = requirements.model_dump(mode="json")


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
    *, replace_scope: bool = False,
) -> tuple[dict, str]:
    context = (
        attachment_context if isinstance(attachment_context, AttachmentContext)
        else AttachmentContext(text=attachment_context, fresh_text=attachment_context)
    )
    fresh_text = context.fresh_text
    state.pop(SCOPE_ATTACHMENT_REFERENCES, None)
    references = list(_DOCUMENT_REFERENCE.finditer(message))
    attachment_declined = declines_all_attachments(message)
    if attachment_declined:
        fresh_text = ""
    if str(state.get("scope") or "").strip():
        if attachment_declined:
            return state, ""
        reads = [] if replace_scope else list(context.carried_reads)
        reads.extend(read for read in context.fresh_reads if read not in reads)
        if reads:
            state[SCOPE_ATTACHMENT_REFERENCES] = [
                read.model_dump(exclude_defaults=True) for read in reads
            ]
        return state, context.text if context.carried_reads and not replace_scope else fresh_text

    for reference in references:
        if reference["negated"]:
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
    existing_questions: list[ExistingQuestion] | None = None,
    source_mode: str | None = None,
    shortage_choice: OriginalShortageChoice | None = None,
    extracted_slots: dict | None = None,
    screenshot_message_id: str | None = None,
) -> dict:
    """从用户要求补齐槽位，再将附件资料传给命题。"""

    def report(percent: int, stage: str) -> None:
        if progress_cb:
            progress_cb(percent, stage)

    report(3, "正在理解你的要求")
    replace_scope = False
    task_action = None
    if repeats_source_prompt(slot_state, message, source_mode):
        return _await_source(dict(slot_state), conflict=True)
    confirmed_parent = confirms_knowledge_only(slot_state, message, source_mode)
    if shortage_choice or confirmed_parent:
        state = {**slot_state}
        if confirmed_parent:
            state["source_mode"] = "new"
            state["allowed_sources"] = ["new"]
    else:
        extracted = extracted_slots if extracted_slots is not None else extract_slots(
            message, history, api_key=api_key, images=images,
        )
        task_action = extracted.get("task_action")
        try:
            state = merge_slots(slot_state or {}, extracted)
        except ValueError:
            return {"reply": "出题要求包含无效题量、题型或难度，请更正后继续。",
                    "slot_state": dict(slot_state), "questions": [], "done": False}
        replace_scope = bool(
            str(extracted.get("scope") or "").strip()
            and state.get("scope") != slot_state.get("scope")
        )
        reference = screenshot_reference(message, current_images=bool(images))
        replaces_scope = reference is None and bool(
            extracted.get("scope") and _SCREENSHOT_REPLACEMENT.search(message)
        )
        if images or reference == "exclude" or replaces_scope:
            state.pop("image_exercise", None)
        if reference == "exclude" or replaces_scope:
            state.pop("image_note", None)
            state.pop("screenshot_scope", None)
        elif images or reference == "include":
            if images and not extracted.get("image_note"):
                state.pop("image_note", None)
            transcript = extracted.get("image_exercise") if images else state.get("image_exercise")
            if (isinstance(transcript, str) and len(transcript) <= 8000
                    and has_attachment_exercise(transcript)):
                state["image_exercise"] = transcript.strip()
                if reference == "include" or state.get("screenshot_scope"):
                    state["screenshot_scope"] = (
                        screenshot_message_id or state.get("screenshot_scope") or True
                    )
            elif images:
                state.pop("screenshot_scope", None)
        state.pop("original_shortage_message_id", None)
        stated_source = extracted.get("source_mode")
        disagrees_with_selection = source_mode and stated_source and stated_source != source_mode
        if stated_source == "conflict" or disagrees_with_selection:
            state["source_clarification_id"] = str(uuid4())
            state["source_clarification_pending"] = True
            state["source_conflict_message"] = message.strip()
        elif source_mode or stated_source or extracted.get("allowed_sources"):
            for key in (
                "source_clarification_pending", "source_clarification_id", "source_conflict_message",
            ):
                state.pop(key, None)
            if source_mode:
                state["source_mode"] = source_mode
                state["allowed_sources"] = [source_mode]
    state.pop("parent_confirmation_pending", None)
    state.pop("original_shortage_pending", None)
    source_conflict = bool(state.get("source_clarification_pending"))
    if source_conflict:
        state.pop("source_mode", None)
    else:
        _apply_default_source_policy(state)
    generation_state, generation_context = _with_document_scope(
        state, message, document_id, attachment_context, replace_scope=replace_scope,
    )
    if source_conflict:
        return _await_source(state, conflict=True)
    if transcript := state.get("image_exercise"):
        generation_context = f"{generation_context}\n【截图母题】\n{transcript}".strip()
        if not generation_state.get("scope") and state.get("screenshot_scope"):
            generation_state = {**generation_state, "scope": _SCREENSHOT_SCOPE}
    if state.get("planning_clarification") and not (shortage_choice or confirmed_parent):
        return {"reply": state["planning_clarification"], "slot_state": state,
                "questions": [], "done": False}
    requirements = requirements_from_state(generation_state)
    updates = {}
    if not requirements.scope and generation_state.get("scope"):
        updates["scope"] = generation_state["scope"]
    if requirements.allowed_sources is None and generation_state.get("allowed_sources"):
        updates["allowed_sources"] = generation_state["allowed_sources"]
    elif requirements.allowed_sources is None and generation_state.get("source_mode"):
        updates["allowed_sources"] = [generation_state["source_mode"]]
    if source_mode or confirmed_parent:
        updates["allowed_sources"] = ["new" if confirmed_parent else source_mode]
    if updates:
        requirements = requirements.model_copy(update=updates)
    state["question_requirements"] = requirements.model_dump(mode="json")
    generation_state["question_requirements"] = state["question_requirements"]
    missing = missing_keys(generation_state)
    if missing:
        reply = (
            build_natural_followup(
                message, generation_state, missing, api_key=api_key,
                **cancellation_kwargs((lambda: _guard(cancel_check)) if cancel_check else None),
            )
            or build_followup(missing, generation_state)
        )
        return {"reply": reply, "slot_state": state,
                "questions": [], "done": False}
    _guard(cancel_check)
    try:
        existing_plan = generation_state.get("question_plan")
        plan = finalize_plan(
            generation_state,
            QuestionPlan.model_validate(existing_plan) if existing_plan is not None else None,
            generation_state.pop("_planning_context", None),
        )
    except ValueError as exc:
        return {"reply": str(exc), "slot_state": state, "questions": [], "done": False}
    state.pop("_planning_context", None)
    state["question_plan"] = plan.model_dump(mode="json")
    generation_state["question_plan"] = state["question_plan"]
    params, scope = build_params(generation_state, bank_id, document_id)
    if document_id and not params.allowed_sources and "source_mode" not in params.model_fields_set:
        return _await_source(state, conflict=False)
    params = params.model_copy(update={
        "scope": scope, "existing_stems": list(existing_stems or []),
        "existing_questions": list(existing_questions or []),
        "original_shortage_choice": shortage_choice, "allow_knowledge_only": confirmed_parent,
    })
    if on_generate:
        on_generate(params)
    report(8, "出题需求已确认，交由策略安排首次生成")
    if scope != _SCREENSHOT_SCOPE:
        state["scope"] = scope
    return {
        "reply": f"计划共 {plan.total_count} 道。{plan.reason}",
        "generation_ready": True,
        "task_action": task_action,
        "question_task_action": task_action,
        "generation_params": params,
        "generation_attachment_context": generation_context,
        "generation_directive": creative_directive(params, state),
        "slot_state": state,
        "questions": [],
        "done": False,
    }


def creative_directive(params: GenerateParams, state: dict) -> str:
    """Keep innovation and image instructions consistent during generation and refill."""
    constraints = "\n".join(params.constraints)
    if params.maximum_original_percent is not None:
        constraints += f"\n最终交付的原题占比不得超过 {params.maximum_original_percent}%。"
    if params.maximum_original_count is not None:
        constraints += f"\n最终交付的原题最多 {params.maximum_original_count} 道。"
    if params.allow_knowledge_only:
        return CREATIVE_SYSTEM_EXTRA + ("\n" + constraints if constraints else "")
    if params.source_mode != "new":
        return constraints.strip()
    note = state.get("image_note")
    return (CREATIVE_SYSTEM_EXTRA + (f"\n参考图片的题型说明：{note}" if note else "")
            + ("\n" + constraints if constraints else ""))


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
    existing_questions: list[ExistingQuestion] | None = None,
    extracted_slots: dict | None = None,
    screenshot_message_id: str | None = None,
    source_mode: str | None = None,
    shortage_choice: OriginalShortageChoice | None = None,
) -> dict:
    """Continue legacy creative conversations using the shared quota and review flow."""
    return handle_chat(
        bank_id, document_id, doc_name, message, history,
        {**slot_state, "source_mode": slot_state.get("source_mode") or "new"},
        existing_stems=existing_stems, api_key=api_key, hyde_text=hyde_text, images=images,
        progress_cb=progress_cb, cancel_check=cancel_check, on_generate=on_generate,
        on_generation_failure=on_generation_failure, attachment_context=attachment_context,
        source_mode=source_mode, extracted_slots=extracted_slots, existing_questions=existing_questions,
        shortage_choice=shortage_choice, screenshot_message_id=screenshot_message_id,
    )
