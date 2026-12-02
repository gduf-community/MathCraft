"""Mode-specific agent tools for the authenticated MathCraft conversation."""

import json
from collections.abc import Callable
from typing import Literal

from agents import FunctionTool, function_tool
from pydantic import BaseModel, Field

from app.db import SessionLocal
from app.schemas.question import QuestionType
from app.services import generation
from app.services.rag import llm, retrieval, sdk_runtime
from app.services.rag.chat_attachment_context import AttachmentContext
from app.services.rag.chat_flow import ChatCanceled
from app.services.rag.prompts import SLOT_EXTRACT_SYSTEM
from app.services.rag.sdk_data_tools import preview_data_change, query_data
from app.services.rag.skills import ChatContext


class RequestedType(BaseModel):
    """A user-specified type, optionally qualified by quantity and difficulty."""

    type: QuestionType
    count: int | None = Field(default=None, ge=1, le=100)
    difficulty: str | None = None


class QuestionRequest(BaseModel):
    """Partial requirements as stated by the user; omissions trigger domain follow-ups."""

    types: list[RequestedType] | None = None
    types_action: Literal["append", "replace"] | None = None
    count: int | None = Field(default=None, ge=1, le=100)
    difficulty: str | None = None
    scope: str | None = None
    mixed_difficulty: bool | None = None
    image_note: str | None = None
    image_exercise: str | None = Field(default=None, max_length=8000)
    source_mode: Literal["original", "variant_data", "variant_context", "new"] | None = None


@function_tool(failure_error_function=None)
async def request_questions(requirements: QuestionRequest) -> dict:
    """按用户给出的条件请求取原题、改编或创新，条件未齐时交由出题服务追问。"""
    return requirements.model_dump(mode="json", exclude_none=True)


def material_tools(
    ctx: ChatContext, on_read: Callable[[dict, str], None] | None = None,
) -> list[FunctionTool]:
    """Expose reads scoped to the conversation's server-owned resource identifiers."""
    def versions() -> tuple[str | None, str | None]:
        if ctx.cancel_check():
            raise ChatCanceled()
        with SessionLocal() as db:
            doc = generation.validate_resources(db, ctx.user.id, ctx.session.bank_id,
                                                ctx.session.document_id)
            def published(source: Literal["original", "simplified"], version: str | None) -> str | None:
                if version or doc.status != "ready":
                    return version
                return retrieval.get_published_source_version(db, doc.bank_id, doc.id, source=source)

            return published("original", doc.original_version), published("simplified", doc.simplified_version)

    @function_tool(failure_error_function=None)
    def document_sources() -> dict:
        """读取当前教材原文及简化稿的已发布版本。"""
        original, simplified = versions()
        return {"original_version": original, "simplified_version": simplified}

    @function_tool(failure_error_function=None)
    def search_material(query: str, source: Literal["original", "simplified"]) -> list[dict]:
        """按知识点或母题线索检索当前已授权的教材版本，返回有出处的片段。"""
        original, simplified = versions()
        version = original if source == "original" else simplified
        if version is None:
            return []
        hits = retrieval.retrieve_for_generation(
            ctx.session.bank_id, query, ctx.session.document_id, None,
            source=source, source_version=version,
        )
        excerpts = []
        for hit in hits[:4]:
            text = str(hit.get("text", ""))[:1800]
            excerpts.append({"text": text, "document": hit.get("doc_name"), "page": hit.get("page"),
                             "paragraph": hit.get("paragraph"), "section": hit.get("section"),
                             "source": source, "version": version})
            if on_read:
                on_read(hit, text)
        return excerpts

    @function_tool(failure_error_function=None)
    def read_chat_attachment() -> str:
        """读取当前用户在本轮授权使用的会话附件摘录。"""
        versions()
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
    if mode == "data":
        tools = [query_data, preview_data_change]
        final = [tool.name for tool in tools]
        instruction += ("只使用已提供的工具表达请求。按字段筛选，计数和数值聚合覆盖全部匹配项。"
                        "只有明确要求整卷删除时选择 delete_paper，普通移除组卷记录使用 remove_record。"
                        "最难或最简单按难度分排序或聚合，历史地狱难度归为高。"
                        "明确要求修改时才调用写预览工具。"
                        "查询用 query_data；需澄清时调用 clarify_data。")

        @function_tool(failure_error_function=None)
        async def clarify_data(question: str) -> dict:
            """数据实体或意图不明确时向用户追问。"""
            return {"clarification": question}

        tools.append(clarify_data)
        final.append(clarify_data.name)
    else:
        tools = [*material_tools(ctx), request_questions]
        final = [request_questions.name]
        instruction += SLOT_EXTRACT_SYSTEM + "\n用 request_questions 提交抽取结果，未给出的参数留空。"

    context = {"history": ctx.history, "document": ctx.doc_name,
               "message": ctx.message, "selected_source": ctx.source_mode}
    if mode != "data":
        context["current_quotas"] = ctx.slot_state.get("types", [])
        context["current_difficulty"] = ctx.slot_state.get("difficulty")
    payload = json.dumps(context, ensure_ascii=False)
    items = [sdk_runtime.user_input(payload, ctx.images if mode != "data" else None)]
    result = sdk_runtime.run_agent(mode, instruction, items, ctx.api_key, tools,
                                   terminal_tools=final, cancel_check=check)
    if not isinstance(result, dict):
        raise llm.LLMError("模型未返回有效的操作")
    return result
