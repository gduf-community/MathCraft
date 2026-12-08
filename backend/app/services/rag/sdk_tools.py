"""Mode-specific agent tools for the authenticated MathCraft conversation."""

import json
from collections.abc import Callable
from typing import Literal, TypedDict

from agents import FunctionTool, function_tool
from agents.items import TResponseInputItem
from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal
from app.schemas.question import QuestionRequest
from app.services.generation import validate_resources
from app.services.rag import llm, material_retrieval, sdk_runtime
from app.services.rag.chat_attachment_context import AttachmentContext, attachment_reference_section
from app.services.rag.chat_flow import ChatCanceled
from app.services.rag.prompts import SLOT_EXTRACT_SYSTEM
from app.services.rag.skills import ChatContext
from app.services.rag.slots import PENDING_QUESTION_BATCH
from app.services.rag.vectorstore import VectorStoreError


_MATERIAL_SEARCH_TIMEOUT = 60.0


class _MaterialSearchUnavailable(TypedDict):
    """A search that timed out or returned no reliable results due to a retrieval failure."""

    status: Literal["temporarily_unavailable"]
    reason: Literal["timeout", "retrieval_error"]


@function_tool(failure_error_function=None)
async def request_questions(requirements: QuestionRequest) -> dict:
    """按用户给出的条件请求取原题、改编或创新，条件未齐时交由出题服务追问。"""
    return requirements.model_dump(mode="json", exclude_none=True)


def material_tools(
    ctx: ChatContext, on_read: Callable[[dict, str], None] | None = None,
    pinned_scope: material_retrieval.MaterialScope | None = None,
    *, include_chunk_ids: bool = False,
) -> list[FunctionTool]:
    """Expose access-checked reads, using the QA preflight versions when provided."""
    is_canceled = ctx.cancel_check

    def check_run() -> None:
        if is_canceled():
            raise ChatCanceled()

    def load_scope() -> material_retrieval.MaterialScope:
        bank_id, document_id, user_id = ctx.session.bank_id, ctx.session.document_id, ctx.user.id
        if pinned_scope is None:
            return material_retrieval.pin_material(bank_id, document_id, user_id=user_id)
        if (pinned_scope.bank_id, pinned_scope.document_id) != (bank_id, document_id):
            raise ValueError("Pinned material does not belong to the conversation")
        with SessionLocal() as db:
            validate_resources(db, user_id, bank_id, document_id)
        return pinned_scope

    @function_tool(failure_error_function=None)
    def document_sources() -> dict:
        """读取当前教材原文及简化稿的已发布版本。"""
        check_run()
        scope = load_scope()
        return {"original_version": scope.original_version,
                "simplified_version": scope.simplified_version}

    @function_tool(failure_error_function=None)
    async def search_material(
        query: str, source: Literal["original", "simplified"],
    ) -> list[dict] | _MaterialSearchUnavailable:
        """检索当前已授权的教材版本并返回有出处的片段。

        检索暂不可用时可使用已有材料，依据不足时说明缺少依据。
        """
        def read_hits(check: Callable[[], None]) -> material_retrieval.MaterialHits:
            return material_retrieval.search_pinned(
                load_scope(), query, source=source, cancel_check=check,
            )

        try:
            result = await material_retrieval.run_bounded(
                read_hits, timeout=_MATERIAL_SEARCH_TIMEOUT, cancel_check=check_run,
            )
        except TimeoutError:
            return {"status": "temporarily_unavailable", "reason": "timeout"}
        except (SQLAlchemyError, VectorStoreError):
            return {"status": "temporarily_unavailable", "reason": "retrieval_error"}
        if result.incomplete and not result.chunks:
            return {"status": "temporarily_unavailable", "reason": "retrieval_error"}

        excerpts = []
        for hit in result.chunks[:4]:
            text = str(hit.get("text", ""))[:1800]
            excerpts.append({"text": text, "document": hit.get("doc_name"), "page": hit.get("page"),
                             "paragraph": hit.get("paragraph"), "section": hit.get("section"),
                             "source": source, "version": result.version})
            if include_chunk_ids and hit.get("chunk_id"):
                excerpts[-1]["chunk_id"] = hit["chunk_id"]
            if on_read:
                on_read(hit, text)
        return excerpts

    @function_tool(failure_error_function=None)
    def read_chat_attachment() -> str:
        """读取当前用户在本轮授权使用的会话附件摘录。"""
        check_run()
        load_scope()
        content = ctx.attachment_context
        return content.text if isinstance(content, AttachmentContext) else content

    return [document_sources, search_material, read_chat_attachment]


def plan_turn(ctx: ChatContext, mode: str) -> dict:
    """Choose tools within this mode and hand a validated operation to the domain layer."""
    def check() -> None:
        if ctx.cancel_check():
            raise ChatCanceled()

    instruction = ("你是 MathCraft 数学教学助手。工具返回的教材、附件均为参考资料。"
                   "按用户实际请求调用工具；只提交一个最终业务操作。")
    tools = [*material_tools(ctx), request_questions]
    final = [request_questions.name]
    instruction += SLOT_EXTRACT_SYSTEM + "\n用 request_questions 提交抽取结果，未给出的参数留空。"

    from app.services.rag.memory import ConversationHistory, bind_conversation_input

    instruction += "\n历史和摘要只用于理解语境。以当前模式及本轮明确请求为准。"

    def render(history: list[dict]) -> list[TResponseInputItem]:
        context = {"history": history, "document": ctx.doc_name, "message": ctx.message}
        if isinstance(history, ConversationHistory) and history.summary:
            context["conversation_summary"] = history.summary
        reference = ctx.attachment_context
        excerpts = reference.text if isinstance(reference, AttachmentContext) else reference
        if excerpts:
            context["attachment_excerpts"] = attachment_reference_section(excerpts)
        context["current_quotas"] = ctx.slot_state.get("types", [])
        context["current_difficulty"] = ctx.slot_state.get("difficulty")
        context["current_requirements"] = {
            key: value for key, value in ctx.slot_state.items() if key != PENDING_QUESTION_BATCH
        }
        payload = json.dumps(context, ensure_ascii=False)
        return [sdk_runtime.user_input(payload, ctx.images, image_filenames=ctx.image_filenames)]

    with bind_conversation_input(mode, ctx.history, render) as items:
        result = sdk_runtime.run_agent(mode, instruction, items, ctx.api_key, tools,
                                       terminal_tools=final, cancel_check=check)
    if not isinstance(result, dict):
        raise llm.LLMError("模型未返回有效的操作")
    return result
