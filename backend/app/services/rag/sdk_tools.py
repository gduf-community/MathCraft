"""Mode-specific agent tools for the authenticated MathCraft conversation."""

import json
from collections.abc import Callable
from dataclasses import replace
from threading import Lock
from typing import Literal, TypedDict

from agents import FunctionTool, function_tool
from agents.items import TResponseInputItem
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.evaluation.question_trace import trace_stage
from app.db import SessionLocal
from app.schemas.question import QuestionRequest
from app.services.generation import require_material, validate_resources
from app.services.rag import llm, material_retrieval, pdf_context, sdk_runtime
from app.services.rag.chat_attachment_context import (
    AttachmentContext, attachment_reference_section, declines_all_attachments,
    search_authorized_attachments,
)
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


def attachment_search_tool(
    ctx: ChatContext, references: Callable[[], dict[str, str]] | None = None,
) -> FunctionTool | None:
    """Bind search to the selected files and optionally to the planner's live handles."""
    context = ctx.attachment_context
    if (not isinstance(context, AttachmentContext) or declines_all_attachments(ctx.message)
            or not (context.selected_ids or context.fresh_reads or context.carried_reads)):
        return None
    session_id, user_id = ctx.session.id, ctx.user.id

    def check() -> None:
        if ctx.cancel_check():
            raise ChatCanceled()
        if ctx.check_access:
            ctx.check_access()

    @function_tool(failure_error_function=None)
    def search_attachments(
        query: str, chapter: str | None = None, start_page: int | None = None,
        end_page: int | None = None, start_block: int | None = None, count: int = 5,
    ) -> dict:
        """检索本轮授权附件，可按章节、页码或片段起点筛选，返回带出处的片段，最多八条。"""
        check()
        handles = references() if references else None
        result = search_authorized_attachments(
            session_id, user_id, context, query,
            attachment_ids=list(handles) if handles is not None else None,
            chapter=chapter, start_page=start_page, end_page=end_page,
            start_block=start_block, count=count, cancel_check=check,
        )
        check()
        if handles is not None and references is not None:
            if handles != references():
                return {"status": "unavailable", "reason": "scope_changed"}
            items = result.get("items")
            if isinstance(items, list):
                for item in items:
                    item["reference_id"] = handles[item.pop("attachment_id")]
                    item["read"].pop("attachment_id", None)
        return result

    return search_attachments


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
        bank_id, document_id = require_material(ctx.session)
        user_id = ctx.user.id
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
        if ctx.check_access:
            ctx.check_access()
        content = ctx.attachment_context
        return content.text if isinstance(content, AttachmentContext) else content

    tools: list[FunctionTool] = []
    if ctx.session.bank_id and ctx.session.document_id:
        tools.extend([document_sources, search_material])
    context = ctx.attachment_context
    text = context.text if isinstance(context, AttachmentContext) else context
    if text.strip() and not declines_all_attachments(ctx.message):
        tools.append(read_chat_attachment)
    if search := attachment_search_tool(ctx):
        tools.append(search)
    return tools


def plan_turn(ctx: ChatContext, mode: str) -> dict:
    """Choose tools within this mode and hand a validated operation to the domain layer."""
    def check() -> None:
        if ctx.cancel_check():
            raise ChatCanceled()

    from app.services.question_planning import (
        bind_planning_submission, bind_requested_chapters, finalize_plan, migrate_legacy_requirements,
        prepare_planning_context,
        prepare_planning_state, requirement_conflicts, requirements_from_state,
    )
    from app.schemas.question import ChapterReference
    from app.services.rag import chapter_material
    from app.services.rag.planning_sources import PlanningSources
    from app.services.rag.chat_flow import _with_document_scope
    from app.services.rag.slots import merge_slots

    if declines_all_attachments(ctx.message):
        ctx = replace(ctx, attachment_context=AttachmentContext(), images=[], image_filenames=())
    retry_scope = None
    if ctx.session.document_id and ctx.restoring_pdf_evidence and ctx.pdf_evidence:
        retry_scope = pdf_context.restored_scope(material_retrieval.pin_material(
            *require_material(ctx.session), user_id=ctx.user.id,
        ), ctx.pdf_evidence)
    facts = prepare_planning_context(ctx, force_catalog=True, pinned_scope=retry_scope)

    migration_error = None
    had_legacy = isinstance(ctx.slot_state.get("chapter_requirements"), dict)
    try:
        ctx = replace(ctx, slot_state=migrate_legacy_requirements(ctx.slot_state, facts))
    except ValueError as exc:
        migration_error = str(exc)
    pinned = material_retrieval.MaterialScope(
        ctx.session.bank_id or "", ctx.session.document_id or "",
        facts.get("original_version"), facts.get("simplified_version"),
    )
    restoring_previous = isinstance(prepare_planning_state(ctx.slot_state).get("question_plan"), dict)

    sources = PlanningSources(ctx, pinned, facts)
    started_new = False

    def material_context() -> dict:
        if not pinned.document_id or facts.get("catalog_complete"):
            return facts
        titles = {row["title"] for row in facts.get("catalog", [])}
        hints = chapter_material.chapter_reading_hints(pinned, titles)
        return {**facts, "simplified_reading_hints": hints} if hints else facts

    def select_task(action: str | None) -> bool:
        nonlocal ctx, pinned, restoring_previous, started_new
        if action != "new" or not restoring_previous:
            return False
        ctx = replace(ctx, slot_state=prepare_planning_state(ctx.slot_state, new_task=True))
        facts.clear()
        facts.update(prepare_planning_context(ctx, force_catalog=True))
        pinned = material_retrieval.MaterialScope(
            ctx.session.bank_id or "", ctx.session.document_id or "",
            facts.get("original_version"), facts.get("simplified_version"),
        )
        sources.reset(pinned, facts)
        restoring_previous = False
        started_new = True
        return True

    submission_lock = Lock()

    @function_tool(failure_error_function=None)
    def request_questions(requirements: QuestionRequest) -> dict:
        """提交明确要求变更与有限计划；配额不符时返回反馈供当前规划 Agent 修正。"""
        # The SDK offloads synchronous tools. Serialize changes to the pinned task and sources.
        with submission_lock:
            return submit(requirements)

    def submit(requirements: QuestionRequest) -> dict:
        check()
        try:
            if select_task(requirements.task_action):
                return {"validation_errors": ["新任务已重新固定当前教材，旧临时范围不会继承。"],
                        "planning_material": material_context(), "source_index": sources.index(),
                        "instruction": "使用新任务的目录和来源引用提交计划。"}
            requirements, submission_facts = bind_planning_submission(requirements, facts, check)
            payload = requirements.model_dump(mode="json", exclude_none=True, exclude_unset=True)
            if started_new:
                payload["task_action"] = "new"
            corrections = payload.pop("pdf_corrections", [])
            state = merge_slots(ctx.slot_state, payload)
            try:
                state = migrate_legacy_requirements(state, submission_facts)
            except ValueError as exc:
                payload.pop("question_plan", None)
                payload["clarification"] = str(exc)
                return payload
            if had_legacy:
                payload["_legacy_requirements_migrated"] = True
            scoped, _reference = _with_document_scope(
                state, ctx.message, ctx.session.document_id or "", ctx.attachment_context,
                replace_scope=bool(
                    state.get("scope") and state["scope"] != ctx.slot_state.get("scope")
                ),
            )
            canonical = requirements_from_state(state)
            if not canonical.scope and scoped.get("scope"):
                canonical = canonical.model_copy(update={"scope": scoped["scope"]})
            try:
                canonical = bind_requested_chapters(canonical, submission_facts)
            except ValueError as exc:
                payload.pop("question_plan", None)
                if requirements.clarification_reason != "scope_unresolved" or not requirements.clarification:
                    permissions = set(canonical.allowed_sources or [])
                    has_material = (pinned.original_version or pinned.simplified_version
                                    or ctx.images or state.get("image_exercise")
                                    or any(item["kind"] == "attachment" for item in sources.index()))
                    if not has_material and permissions and permissions <= {"variant_context", "variant_data"}:
                        change = "或".join(label for mode, label in (
                            ("variant_context", "换背景"), ("variant_data", "改数据"),
                        ) if mode in permissions)
                        payload["clarification"] = (
                            f"请提供用于{change}的母题。请一并标明母题所在章节和可核验的章界。"
                        )
                    else:
                        payload["clarification"] = str(exc) + "。请补充章界，或确认是否改按知识点出题。"
                payload["clarification_reason"] = "scope_unresolved"
                payload["_canonical_requirements"] = canonical.model_dump(mode="json")
                payload["_planning_context"] = submission_facts
                return payload
            state["question_requirements"] = canonical.model_dump(mode="json")
            payload["_canonical_requirements"] = state["question_requirements"]
            payload["_planning_context"] = submission_facts
            chapter_request = canonical.all_chapters or bool(canonical.chapters)
            conflicts = requirement_conflicts(canonical, [
                ChapterReference.model_validate(row) for row in submission_facts.get("catalog", [])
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
                or chapter_request and not submission_facts.get("catalog")
                or (
                    requirements.clarification_reason == "scope_unresolved"
                    and submission_facts.get("catalog_loaded")
                    and not submission_facts.get("catalog_complete")
                    and submission_facts.get("catalog_issues")
                )
                or payload.get("source_mode") == "conflict"
            ):
                payload.pop("question_plan", None)
                return payload
            proposal = requirements.question_plan
            if proposal is not None:
                proposed_sources = proposal.requirements.allowed_sources
                if proposed_sources and set(proposed_sources) != set(canonical.allowed_sources or []):
                    return {
                        "validation_errors": ["计划声明的来源与规范需求中的允许来源不一致。"],
                        "instruction": "对照用户原话：明确指定的来源写入 requirement_updates；"
                                       "若只是规划建议，移除计划中的来源限制。混合许可保留全部来源。",
                    }
            if proposal is None and payload.get("task_action") != "new":
                from app.schemas.question import QuestionPlan

                prior_plan = state.get("question_plan")
                if isinstance(prior_plan, dict):
                    proposal = QuestionPlan.model_validate(prior_plan)
            plan = finalize_plan(state, proposal, submission_facts)
            try:
                sources.apply_corrections(corrections)
            except ValueError as exc:
                return {"validation_errors": [str(exc)],
                        "instruction": "核对 PDF 物理起页和页数，使用对应读页回执的 reference_id "
                                       "提交纠错，保留原计划。"}
            payload["question_plan"] = plan.model_dump(mode="json")
            payload.pop("clarification", None)
            payload.pop("clarification_reason", None)
            payload.pop("clarification_requirement_refs", None)
            return payload
        except (ValueError, ValidationError) as exc:
            return {"validation_errors": [str(exc)],
                    "instruction": "保留用户硬要求，仅修正自动计划后再次提交。"}

    instruction = QUESTION_PLANNING_SYSTEM
    if not pinned.document_id:
        instruction += "\n本轮仅使用会话附件及图片。不要要求选择教材，不得编造未读材料。"
    tools = [*sources.tools(), request_questions]
    if any(tool.name == "search_attachments" for tool in tools):
        instruction += (
            "\n附件摘录不足时用 search_attachments 按关键词、章节或页码检索。"
            "用返回的 reference_id 和 read.start_block 作为 read_source 的引用和起始段号，"
            "按 read.start_offset 续读。未命中或提取截断时不要推断原件没有相关内容。"
        )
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
        if clarification := ctx.slot_state.get("planning_clarification"):
            context["pending_clarification"] = clarification
        context["task_state"] = "continuing" if clarification or (
            isinstance(progress, dict) and progress.get("active") is True
        ) else "new"
        context["planning_material"] = material_context()
        context["source_index"] = sources.index()
        if migration_error:
            context["legacy_chapter_requirements"] = ctx.slot_state.get("chapter_requirements")
            context["catalog_clarification"] = migration_error
        payload = json.dumps(context, ensure_ascii=False)
        return [sdk_runtime.user_input(payload, ctx.images, image_filenames=ctx.image_filenames)]

    with (bind_conversation_input(mode, ctx.history, render) as items,
          trace_stage("planning.request") as details):
        result = sdk_runtime.run_agent(mode, instruction, items, ctx.api_key, tools,
                                       max_turns=100,
                                       terminal_tools=final, cancel_check=check,
                                       accept_terminal=lambda output: (
                                           isinstance(output, dict)
                                           and "validation_errors" not in output
                                       ))
        if isinstance(result, dict):
            plan = result.get("question_plan")
            if isinstance(plan, dict) and isinstance(plan.get("allocations"), list):
                allocations = plan["allocations"]
                counts: list[int] = []
                for row in allocations:
                    count = row.get("count") if isinstance(row, dict) else None
                    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
                        break
                    counts.append(count)
                if len(counts) == len(allocations):
                    details.update(count=sum(counts), allocation_count=len(counts))
    if not isinstance(result, dict):
        raise llm.LLMError("模型未返回有效的操作")
    if ctx.on_plan is not None:
        ctx.on_plan(result)
    return result
