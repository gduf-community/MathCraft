"""按已确认的产品模式分发到出题、知识答疑或数据管理工作流；兼容旧创新会话。"""
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import partial
from typing import Callable

from sqlalchemy.orm import Session

from app.models import ChatSession, User
from app.models.bank import RetrievalSource
from app.models.ops_run import RunErrorCode
from app.schemas.question import ExistingQuestion, GenerateParams, OriginalShortageChoice
from app.services.generation_cancellation import GenerationCanceled, run_checked
from app.services.rag.chat_attachment_context import AttachmentContext, declines_all_attachments
from app.services.rag.chat_flow import ChatCanceled, confirms_knowledge_only, repeats_source_prompt
from app.services.rag.modes import MODES, mode_label
from app.services.rag.question_gen import FailureCB


@dataclass(frozen=True)
class ChatContext:
    """一次对话请求的全部执行要素；技能按需取用，多余字段忽略。"""

    db: Session
    user: User
    session: ChatSession
    doc_name: str
    message: str
    history: list[dict]
    slot_state: dict
    existing_stems: list[str] | None
    api_key: str | None
    hyde_text: str | None
    images: list[str] | None
    progress_cb: Callable[[int, str], None]
    cancel_check: Callable[[], bool]
    on_generate: Callable[[GenerateParams], None] | None = None
    on_plan: Callable[[dict], None] | None = None
    on_generation_failure: FailureCB | None = None
    attachment_context: str | AttachmentContext = ""
    source_mode: str | None = None
    shortage_choice: OriginalShortageChoice | None = None
    extracted_slots: dict | None = None
    qa_source: RetrievalSource = "simplified"
    has_original: bool = False
    source_selection: bool = False
    screenshot_message_id: str | None = None
    existing_questions: list[ExistingQuestion] | None = None
    task_id: str = ""
    check_access: Callable[[], None] | None = None
    image_filenames: tuple[str, ...] = ()
    pdf_evidence: list[dict] = field(default_factory=list)
    on_pdf_evidence: Callable[[list[dict]], None] | None = None
    restoring_pdf_evidence: bool = False

    @property
    def resuming_originals(self) -> bool:
        """已确认缺额的轮次直接恢复已冻结的原题。"""
        return self.shortage_choice is not None


def run_generate(ctx: ChatContext) -> dict:
    """快速出题：槽位齐备后走检索、生成与审核。"""
    from app.services.rag.chat_flow import handle_chat

    return handle_chat(
        ctx.session.bank_id or "", ctx.session.document_id or "",
        ctx.doc_name,
        ctx.message,
        ctx.history,
        ctx.slot_state,
        existing_stems=ctx.existing_stems,
        existing_questions=ctx.existing_questions,
        api_key=ctx.api_key,
        hyde_text=ctx.hyde_text,
        images=ctx.images,
        progress_cb=ctx.progress_cb,
        cancel_check=ctx.cancel_check,
        extracted_slots=ctx.extracted_slots,
        on_generate=ctx.on_generate,
        on_generation_failure=ctx.on_generation_failure,
        attachment_context=ctx.attachment_context,
        source_mode=ctx.source_mode,
        shortage_choice=ctx.shortage_choice,
        screenshot_message_id=ctx.screenshot_message_id,
    )


def run_creative(ctx: ChatContext) -> dict:
    """历史创新会话续聊，审核与快速出题共用。"""
    from app.services.rag.chat_flow import handle_creative

    return handle_creative(
        ctx.session.bank_id or "", ctx.session.document_id or "",
        ctx.doc_name,
        ctx.message,
        ctx.history,
        ctx.slot_state,
        existing_stems=ctx.existing_stems,
        existing_questions=ctx.existing_questions,
        api_key=ctx.api_key,
        hyde_text=ctx.hyde_text,
        images=ctx.images,
        progress_cb=ctx.progress_cb,
        cancel_check=ctx.cancel_check,
        extracted_slots=ctx.extracted_slots,
        on_generate=ctx.on_generate,
        on_generation_failure=ctx.on_generation_failure,
        attachment_context=ctx.attachment_context,
        source_mode=ctx.source_mode,
        shortage_choice=ctx.shortage_choice,
        screenshot_message_id=ctx.screenshot_message_id,
    )


def run_qa(ctx: ChatContext) -> dict:
    """知识答疑：检索当前文档作答，取消穿透所有降级分支交给运行控制器。"""
    from app.services.rag.llm import LLMError, friendly_error, observe_failure
    from app.services.rag.qa import answer_question
    from app.services.rag.sdk_tools import material_tools
    from app.services.rag import material_retrieval, pdf_context

    attachment_context = (
        ctx.attachment_context.text if isinstance(ctx.attachment_context, AttachmentContext)
        else ctx.attachment_context
    )

    def check() -> None:
        if ctx.cancel_check():
            raise ChatCanceled()

    try:
        check()
        scope = material_retrieval.pin_material(
            ctx.session.bank_id, ctx.session.document_id, user_id=ctx.user.id,
        ) if ctx.session.bank_id and ctx.session.document_id else None
        if scope and ctx.restoring_pdf_evidence:
            scope = pdf_context.restored_scope(scope, ctx.pdf_evidence)
        with (pdf_context.use_material(
            scope, ctx.user.id, check,
            saved=ctx.pdf_evidence if ctx.restoring_pdf_evidence else [],
            on_change=ctx.on_pdf_evidence,
        ) if scope else nullcontext()):
            reply = run_checked(
                check, answer_question,
                ctx.session.bank_id or "", ctx.session.document_id or "", ctx.message,
                ctx.history, api_key=ctx.api_key, progress_cb=ctx.progress_cb,
                mode="qa", doc_name=ctx.doc_name, cancel_check=check,
                images=ctx.images, attachment_context=attachment_context,
                material_source=ctx.qa_source, image_filenames=ctx.image_filenames,
                user_id=ctx.user.id if ctx.user else None,
                has_original=ctx.has_original, make_tools=partial(material_tools, ctx),
                pinned_scope=scope,
            )
    except ChatCanceled:
        raise
    except GenerationCanceled as exc:
        raise ChatCanceled() from exc
    except LLMError as exc:
        observe_failure(exc, "chat", terminal=True)
        return {"reply": friendly_error(exc), "done": False,
                "generation_error": RunErrorCode.MODEL_ERROR}
    except Exception:  # noqa: BLE001  答疑链路保持整段可用，不把内部异常抛给前端
        return {"reply": "答疑服务异常，请稍后再试。", "done": False,
                "generation_error": RunErrorCode.MODEL_ERROR}
    return {"reply": reply, "done": True}


def run_mode(ctx: ChatContext, mode: str) -> dict:
    """Run mode-scoped SDK tools, then execute the operation under the HTTP transaction owner."""
    from dataclasses import replace

    from app.services.rag.sdk_tools import plan_turn

    if ctx.resuming_originals:
        return run_generate(ctx)
    if mode == "qa":
        return run_qa(ctx)
    if mode == "data":
        from app.services.rag.data_workflow import run_data_turn

        return run_data_turn(ctx)
    if mode != "data" and (
        ctx.source_selection
        or confirms_knowledge_only(ctx.slot_state, ctx.message, ctx.source_mode)
        or repeats_source_prompt(ctx.slot_state, ctx.message, ctx.source_mode)
    ):
        execute = run_creative if mode == "creative" else run_generate
        return execute(replace(ctx, extracted_slots={}))
    if declines_all_attachments(ctx.message):
        ctx = replace(ctx, attachment_context=AttachmentContext())
    from app.services.question_planning import prepare_planning_state, requirements_from_state

    planning_state = prepare_planning_state(ctx.slot_state)
    if mode == "creative":
        requirements = requirements_from_state(planning_state)
        if requirements.allowed_sources is None and not requirements.chapter_sources:
            requirements = requirements.model_copy(update={"allowed_sources": ["new"]})
            planning_state["question_requirements"] = requirements.model_dump(mode="json")
    ctx = replace(ctx, slot_state=planning_state)
    plan = plan_turn(ctx, mode)
    execute = run_creative if mode == "creative" else run_generate
    return execute(replace(ctx, extracted_slots=plan))


@dataclass(frozen=True)
class ChatSkill:
    mode: str
    label: str
    run: Callable[[ChatContext], dict]


SKILLS: dict[str, ChatSkill] = {
    mode: ChatSkill(mode, mode_label(mode), partial(run_mode, mode=mode)) for mode in MODES
}


def get_skill(mode: str) -> ChatSkill:
    """按显式选择查表；未知模式回退快速出题。"""
    if mode in SKILLS:
        return SKILLS[mode]
    return SKILLS["generate"]


def skill_labels() -> dict[str, str]:
    """供 Router 或调试使用：mode → 中文名。"""
    return {mode: SKILLS[mode].label for mode in MODES}
