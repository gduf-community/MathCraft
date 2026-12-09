"""Mode-specific agent tools for the authenticated MathCraft conversation."""

import json
from collections.abc import Callable
from typing import Literal, TypedDict

from agents import FunctionTool, function_tool
from agents.items import TResponseInputItem
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal
from app.schemas.question import QuestionRequest
from app.services.generation import validate_resources
from app.services.rag import llm, material_retrieval, pdf_context, sdk_runtime
from app.services.rag.chat_attachment_context import AttachmentContext, attachment_reference_section
from app.services.rag.chat_flow import ChatCanceled
from app.services.rag.prompts import QUESTION_PLANNING_SYSTEM
from app.services.rag.skills import ChatContext
from app.services.rag.vectorstore import VectorStoreError


_MATERIAL_SEARCH_TIMEOUT = 60.0


class _MaterialSearchUnavailable(TypedDict):
    """A search that timed out or returned no reliable results due to a retrieval failure."""

    status: Literal["temporarily_unavailable"]
    reason: Literal["timeout", "retrieval_error"]


@function_tool(failure_error_function=None)
async def request_questions(requirements: QuestionRequest) -> dict:
    """提交用户明确要求和自动计划；真实范围或硬要求冲突时窄澄清。"""
    return requirements.model_dump(mode="json", exclude_none=True, exclude_unset=True)


def material_tools(
    ctx: ChatContext, on_read: Callable[[dict, str], None] | None = None,
    pinned_scope: material_retrieval.MaterialScope | None = None,
    *, include_chunk_ids: bool = False,
    scope_provider: Callable[[], material_retrieval.MaterialScope] | None = None,
) -> list[FunctionTool]:
    """Expose access-checked reads, using the QA preflight versions when provided."""
    is_canceled = ctx.cancel_check

    def check_run() -> None:
        if is_canceled():
            raise ChatCanceled()

    def load_scope() -> material_retrieval.MaterialScope:
        bank_id, document_id, user_id = ctx.session.bank_id, ctx.session.document_id, ctx.user.id
        selected = scope_provider() if scope_provider is not None else pinned_scope
        if selected is None:
            selected = material_retrieval.pin_material(bank_id, document_id, user_id=user_id)
        if (selected.bank_id, selected.document_id) != (bank_id, document_id):
            raise ValueError("Pinned material does not belong to the conversation")
        with SessionLocal() as db:
            validate_resources(db, user_id, bank_id, document_id)
        pdf_context.set_scope(selected)
        return selected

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
            excerpts[-1].update(pdf_context.reference(hit))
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

    from app.services.question_planning import (
        finalize_plan, migrate_legacy_requirements, prepare_planning_context,
        prepare_planning_state, requirement_conflicts, requirements_from_state,
    )
    from app.schemas.question import ChapterReference, TemporaryChapterRange
    from app.services.rag import chapter_material
    from app.services.rag.chat_flow import _with_document_scope
    from app.services.rag.slots import merge_slots

    retry_scope = None
    if ctx.restoring_pdf_evidence and ctx.pdf_evidence:
        retry_scope = pdf_context.restored_scope(material_retrieval.pin_material(
            ctx.session.bank_id, ctx.session.document_id, user_id=ctx.user.id,
        ), ctx.pdf_evidence)
    facts = prepare_planning_context(ctx, pinned_scope=retry_scope)
    from dataclasses import replace

    migration_error = None
    had_legacy = isinstance(ctx.slot_state.get("chapter_requirements"), dict)
    try:
        ctx = replace(ctx, slot_state=migrate_legacy_requirements(ctx.slot_state, facts))
    except ValueError as exc:
        migration_error = str(exc)
    pinned = material_retrieval.MaterialScope(
        ctx.session.bank_id, ctx.session.document_id,
        facts.get("original_version"), facts.get("simplified_version"),
    )
    restoring_previous = isinstance(prepare_planning_state(ctx.slot_state).get("question_plan"), dict)

    def select_task(action: str | None) -> bool:
        nonlocal pinned, restoring_previous
        if action != "new" or not restoring_previous:
            return False
        pdf_context.reset_evidence()
        fresh = replace(ctx, slot_state=prepare_planning_state(ctx.slot_state, new_task=True))
        facts.clear()
        facts.update(prepare_planning_context(fresh, force_catalog=True))
        pinned = material_retrieval.MaterialScope(
            ctx.session.bank_id, ctx.session.document_id,
            facts.get("original_version"), facts.get("simplified_version"),
        )
        pdf_context.set_scope(pinned)
        restoring_previous = False
        return True

    @function_tool(failure_error_function=None)
    def read_chapter_catalog(task_action: Literal["continue", "new"] | None = None) -> dict:
        """读取当前授权教材真实目录、完整性问题和本轮固定版本，章节计划必须使用这些标识。"""
        check()
        select_task(task_action)
        if not facts.get("catalog_loaded"):
            facts.update(prepare_planning_context(ctx, force_catalog=True, pinned_scope=pinned))
        return facts

    def check_material_access() -> None:
        check()
        with SessionLocal() as db:
            validate_resources(db, ctx.user.id, pinned.bank_id, pinned.document_id)

    @function_tool(failure_error_function=None)
    def read_original_paragraphs(
        start_paragraph: int, limit: int, task_action: Literal["continue", "new"] | None = None,
    ) -> dict:
        """按一基段落顺序读取固定原文标题、小节、页码和正文，每次最多80段，可翻页确认章末。"""
        check_material_access()
        select_task(task_action)
        try:
            return chapter_material.read_original_paragraphs(pinned, start_paragraph, limit, check)
        except ValueError as exc:
            return {"validation_errors": [str(exc)]}

    @function_tool(failure_error_function=None)
    def register_temporary_chapter(
        title: str, start_paragraph: int, end_paragraph: int,
        start_anchor: str, end_anchor: str, basis: str,
    ) -> dict:
        """根据已读原文注册临时章名与一基闭区间，提供真实起止锚点及定位依据，不证明全书完整。"""
        check_material_access()
        try:
            if not facts.get("catalog_loaded"):
                facts.update(prepare_planning_context(ctx, force_catalog=True, pinned_scope=pinned))
            item = TemporaryChapterRange(
                bank_id=pinned.bank_id, document_id=pinned.document_id,
                original_version=pinned.original_version or "", title=title,
                start_paragraph=start_paragraph, end_paragraph=end_paragraph,
                start_anchor=start_anchor, end_anchor=end_anchor, basis=basis,
            )
            temporary = [TemporaryChapterRange.model_validate(row)
                         for row in facts.get("temporary_chapters", [])]
            temporary = [row for row in temporary if not (
                chapter_material.matches_chapter_selector(row.title, item.title)
                and chapter_material.matches_chapter_selector(item.title, row.title)
            )]
            temporary.append(item)
            catalog, _materials = chapter_material.load_snapshot(
                pinned, check, temporary_chapters=temporary,
            )
            facts.update({
                "temporary_chapters": [row.model_dump(mode="json") for row in temporary],
                "catalog": [{"id": chapter.id, "title": chapter.title}
                            for chapter in catalog.chapters],
                "catalog_complete": False, "catalog_issues": list(catalog.issues),
                "catalog_loaded": True,
            })
            return {"chapter": item.reference.model_dump(),
                    "temporary_chapters": facts["temporary_chapters"],
                    "catalog": facts["catalog"], "catalog_complete": False,
                    "notice": "已定位范围出题，尚未确认全书覆盖"}
        except ValueError as exc:
            return {"validation_errors": [str(exc)]}

    @function_tool(failure_error_function=None)
    async def request_questions(requirements: QuestionRequest) -> dict:
        """提交明确要求变更与有限计划；配额不符时返回反馈供当前规划 Agent 修正。"""
        check()
        payload = requirements.model_dump(mode="json", exclude_none=True, exclude_unset=True)
        try:
            if select_task(payload.get("task_action")):
                return {"validation_errors": ["新任务已重新固定当前教材，旧临时范围不会继承。"],
                        "planning_material": facts,
                        "instruction": "使用当前目录；如需临时章节，请重新读取原文并注册后再提交。"}
            state = merge_slots(ctx.slot_state, payload)
            try:
                state = migrate_legacy_requirements(state, facts)
            except ValueError as exc:
                payload.pop("question_plan", None)
                payload["clarification"] = str(exc)
                return payload
            if had_legacy:
                payload["_legacy_requirements_migrated"] = True
            scoped, _reference = _with_document_scope(
                state, ctx.message, ctx.session.document_id, ctx.attachment_context,
                replace_scope=bool(
                    payload.get("scope") and payload["scope"] != ctx.slot_state.get("scope")
                ),
            )
            canonical = requirements_from_state(state)
            if not canonical.scope and scoped.get("scope"):
                canonical = canonical.model_copy(update={"scope": scoped["scope"]})
            state["question_requirements"] = canonical.model_dump(mode="json")
            payload["_canonical_requirements"] = state["question_requirements"]
            payload["_planning_context"] = facts
            chapter_request = canonical.all_chapters or bool(canonical.chapters)
            if (chapter_request or requirements.question_plan is not None and any(
                row.target_chapter is not None for row in requirements.question_plan.allocations
            )) and not facts.get("catalog_loaded"):
                facts.update(prepare_planning_context(ctx, force_catalog=True, pinned_scope=pinned))
            conflicts = requirement_conflicts(canonical, [
                ChapterReference.model_validate(row) for row in facts.get("catalog", [])
            ])
            if conflicts:
                payload.pop("question_plan", None)
                payload["clarification"] = (
                    "明确要求存在冲突：" + "；".join(conflicts) + "。请明确调整哪项要求。"
                )
                return payload
            if (
                requirements.clarification
                and requirements.clarification_reason == "conflicting_requirements"
            ):
                known_refs = {key for key, value in canonical.model_dump(mode="json").items()
                              if key != "constraints" and value not in (None, "", [])
                              and value is not False}
                known_refs.update(item.id for item in canonical.constraints)
                refs = set(requirements.clarification_requirement_refs or [])
                if len(refs) >= 2 and refs <= known_refs:
                    payload.pop("question_plan", None)
                    return payload
                return {
                    "validation_errors": ["矛盾澄清需引用至少两项现存硬要求的字段名或文字约束 id。"],
                    "instruction": "说明所引用要求如何互相冲突；未指定题量或难度应自动安排，不能追问。",
                }
            if requirements.clarification and (
                not canonical.scope and not chapter_request
                or chapter_request and not facts.get("catalog")
                or payload.get("source_mode") == "conflict"
            ):
                payload.pop("question_plan", None)
                return payload
            proposal = requirements.question_plan
            if proposal is None and payload.get("task_action") != "new":
                from app.schemas.question import QuestionPlan

                prior_plan = state.get("question_plan") or ctx.slot_state.get("question_plan")
                if isinstance(prior_plan, dict):
                    proposal = QuestionPlan.model_validate(prior_plan)
            plan = finalize_plan(state, proposal, facts)
            payload["question_plan"] = plan.model_dump(mode="json")
            payload.pop("clarification", None)
            payload.pop("clarification_reason", None)
            payload.pop("clarification_requirement_refs", None)
            return payload
        except (ValueError, ValidationError) as exc:
            return {"validation_errors": [str(exc)],
                    "instruction": "保留用户硬要求，仅修正自动计划后再次提交。"}

    instruction = QUESTION_PLANNING_SYSTEM
    tools = [*material_tools(ctx, scope_provider=lambda: pinned), read_chapter_catalog,
             read_original_paragraphs, register_temporary_chapter, request_questions]
    final = [request_questions.name]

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
        context["current_requirements"] = requirements_from_state(ctx.slot_state).model_dump(
            mode="json",
        )
        progress = ctx.slot_state.get("question_progress")
        if isinstance(progress, dict):
            published = progress.get("published_question_ids", [])
            context["current_progress"] = {
                "published_count": len(published) if isinstance(published, list) else 0,
                "active": progress.get("active") is True,
            }
        context["task_state"] = "continuing" if (
            isinstance(progress, dict) and progress.get("active") is True
        ) else "new"
        context["planning_material"] = facts
        if migration_error:
            context["legacy_chapter_requirements"] = ctx.slot_state.get("chapter_requirements")
            context["catalog_clarification"] = migration_error
        payload = json.dumps(context, ensure_ascii=False)
        return [sdk_runtime.user_input(payload, ctx.images, image_filenames=ctx.image_filenames)]

    with bind_conversation_input(mode, ctx.history, render) as items:
        result = sdk_runtime.run_agent(mode, instruction, items, ctx.api_key, tools,
                                       max_turns=20,
                                       terminal_tools=final, cancel_check=check,
                                       accept_terminal=lambda output: (
                                           isinstance(output, dict)
                                           and "validation_errors" not in output
                                       ))
    if not isinstance(result, dict):
        raise llm.LLMError("模型未返回有效的操作")
    if ctx.on_plan is not None:
        ctx.on_plan(result)
    return result
