"""Run account-scoped reads and frozen change proposals in one data conversation."""

import json
from collections.abc import Iterator
from contextlib import contextmanager

from agents import function_tool
from agents.items import TResponseInputItem
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.errors import AppError
from app.models import ChatApproval, Paper, User
from app.services.rag import data_agent, data_results, data_rows, sdk_runtime
from app.services.rag.chat_attachment_context import (
    AttachmentContext, attachment_reference_section, read_authorized_excerpt,
)
from app.services.rag.chat_flow import ChatCanceled
from app.services.rag.memory import ConversationHistory, bind_conversation_input
from app.services.rag.sdk_data_tools import DataQuery, Operation, ResultTarget, Selection
from app.services.rag.skills import ChatContext


def run_data_turn(ctx: ChatContext) -> dict:
    """Return a verified answer, clarification or preview for the outer chat transaction."""
    sid, uid, task = ctx.session.id, ctx.user.id, ctx.task_id
    evidence: list[dict] = []
    drafts: dict = {}

    def check() -> None:
        if ctx.cancel_check():
            raise ChatCanceled()

    @contextmanager
    def reader() -> Iterator[tuple[Session, User]]:
        check()
        if ctx.check_access:
            ctx.check_access()
        with SessionLocal() as db:
            db.info.update(drafts)
            data_results.bind_turn(db, sid, uid, task)
            user = db.get(User, uid)
            if user is None:
                raise ChatCanceled()
            yield db, user
            drafts.update(db.info)

    @function_tool(failure_error_function=None)
    def query_data(queries: list[DataQuery]) -> dict:
        """实际查询本账号的数据并返回结果页；可根据结果继续调整条件。一次至多三项。"""
        if not 1 <= len(queries) <= 3:
            return {"error": "一次可查询一至三类数据。"}
        pages = []
        try:
            with reader() as (db, user):
                for q in queries:
                    criteria = {"entity": q.entity, "aggregate": q.aggregate,
                                **q.selection.criteria(q.entity)}
                    pages.append(data_results.query(
                        db, user, sid, task, criteria, include_details=q.include_details,
                    ))
        except AppError as exc:
            return {"error": exc.code, "reason": exc.message}
        evidence.extend(pages)
        return {"pages": pages}

    @function_tool(failure_error_function=None)
    def read_result_page(result_id: str, offset: int, include_details: bool | None = None) -> dict:
        """续读快照，offset 从零计。聚合默认仅返回汇总；用户要求看明细时传 include_details=true。"""
        try:
            with reader() as (db, user):
                page = data_results.read_page(
                    db, user, sid, result_id, offset, include_details=include_details,
                )
        except AppError as exc:
            return {"error": exc.code, "reason": exc.message}
        evidence.append(page)
        return page

    @function_tool(failure_error_function=None)
    def read_chat_attachment(
        attachment_id: str, start_block: int = 1, count: int = 4, start_offset: int = 0,
    ) -> dict:
        """按附件 ID 读取正文。续读时传回 next 的片段号与字符偏移，next 为空表示已到保存末尾。"""
        with reader():
            context = ctx.attachment_context
            if not isinstance(context, AttachmentContext):
                return {"status": "unavailable", "reason": "当前没有可以续读的附件。"}
            return read_authorized_excerpt(
                sid, uid, context, attachment_id, start_block, count, start_offset,
            )

    @function_tool(failure_error_function=None)
    def read_execution_receipt(confirm_id: str) -> dict:
        """读取本会话中指定审批的真实决定与原数据任务回执。"""
        try:
            with reader() as (db, user):
                receipt = data_agent.read_receipt(db, user, sid, confirm_id)
        except AppError as exc:
            return {"error": exc.code, "reason": exc.message}
        evidence.append(receipt)
        return receipt

    @function_tool(failure_error_function=None)
    def preview_result_change(operation: Operation, result_id: str, targets: list[ResultTarget]) -> dict:
        """按已展示的稳定序号逐项预览。改名逐项填写原名和新名；歧义先澄清。"""
        if not 1 <= len(targets) <= 200:
            return {"error": "请选择一至二百个明确的目标。"}
        try:
            with reader() as (db, user):
                positions = [item.position for item in targets]
                displayed_reference = data_results.resolve_display_reference(
                    catalog, ctx.message, result_id, positions,
                    proposed_names=[item.new_name for item in targets],
                    read_targets=lambda page: data_results.resolve_targets(
                        db, user, sid, result_id, page,
                    ),
                )
                rows = data_results.resolve_targets(
                    db, user, sid, result_id, positions,
                )
                changes = []
                entity = "favorites" if operation == "remove_favorite" else "papers"
                for item, row in zip(targets, rows, strict=True):
                    if row["entity"] != entity:
                        return {"error": "操作与查询结果类型不一致，请重新选择记录。"}
                    if item.expected_name is not None and item.expected_name != row["expected_name"]:
                        return {"error": "原名与已展示记录不一致，请重新比对并澄清。"}
                    if operation == "rename_paper":
                        if not item.expected_name or not item.new_name:
                            return {"error": "请逐项填写原名和新名。"}
                        duplicates = db.scalar(select(func.count()).select_from(Paper).where(
                            Paper.owner_id == uid, Paper.deleted.is_(False),
                            Paper.name == item.expected_name,
                        ))
                        if (duplicates or 0) > 1 and not displayed_reference:
                            return {"error": "ambiguous_name", "name": item.expected_name,
                                    "reason": "同名试卷有多份。请展示记录，让用户指定结果中的序号。"}
                    elif item.new_name is not None:
                        return {"error": "删除或移除操作不能同时改名，请澄清操作。"}
                    changes.append({**row, "new_name": item.new_name})
                return data_agent.prepare_target_change(db, user, sid, task, operation, changes)
        except AppError as exc:
            return {"error": exc.code, "reason": exc.message}

    @function_tool(failure_error_function=None)
    def preview_data_change(operation: Operation, selection: Selection, new_name: str | None) -> dict:
        """预览用户明确要求对筛选集合统一执行的操作。附件名单或逐项改名使用结果序号。"""
        context = ctx.attachment_context
        if ctx.images or (context.text if isinstance(context, AttachmentContext) else context):
            return {"error": "请先查询并逐项比对附件与已展示记录，再使用 preview_result_change。"}
        entity = "favorites" if operation == "remove_favorite" else "papers"
        try:
            with reader() as (db, user):
                data_results.resolve_display_reference(catalog, ctx.message, None, [])
                plan = {**selection.criteria(entity), "entity": entity, "set_name": new_name,
                        "action": "update" if operation == "rename_paper" else "delete",
                        "mode": "paper" if operation == "delete_paper" else "record"}
                if operation == "rename_paper":
                    matches = data_rows.collect_rows(db, user, entity, plan, apply_limit=False)
                    names = [row["raw"]["name"] for row in matches]
                    if len(set(names)) != len(names):
                        return {"error": "ambiguous_name", "reason":
                                "有多份同名试卷。请查询并展示候选，待用户按序号或 ID 选定。"}
                return data_agent.execute_data_plan(db, user, plan, session_id=sid, task_id=task)
        except AppError as exc:
            return {"error": exc.code, "reason": exc.message}

    @function_tool(failure_error_function=None)
    def clarify_data(question: str) -> dict:
        """请求用户澄清重名、未找到的记录或不确定的变更。"""
        reply = question.strip() or "请补充需要操作的记录。"
        if evidence:
            reply += "\n\n" + "\n\n".join(_describe(page) for page in evidence)
        return {"reply": reply, "done": False, "_displayed": _positions(evidence)}

    @function_tool(failure_error_function=None)
    def finish_data(result_ids: list[str]) -> dict:
        """用本轮实际读取的结果和回执完成回答；空列表展示本轮所有读取结果。"""
        chosen = [page for page in evidence if not result_ids or
                  (page.get("result_id") or page.get("confirm_id")) in result_ids]
        if not chosen:
            return {"error": "尚无本轮已读取的结果，请先查询或读取回执。"}
        return {"reply": "\n\n".join(dict.fromkeys(_describe(item) for item in chosen)), "done": True,
                "_displayed": _positions(chosen)}

    with reader() as (db, user):
        catalog = data_results.recent_results(db, user, sid)
        approvals = list(db.scalars(select(ChatApproval.id).where(
            ChatApproval.session_id == sid, ChatApproval.user_id == uid,
            ChatApproval.receipt.is_not(None),
        ).order_by(ChatApproval.expires_at.desc()).limit(8)))
    context = ctx.attachment_context
    excerpts = context.text if isinstance(context, AttachmentContext) else context

    def render(history: list[dict]) -> list[TResponseInputItem]:
        payload = {"message": ctx.message, "history": history, "prior_results": catalog,
                   "prior_receipts": approvals, "attachments": attachment_reference_section(excerpts)}
        if isinstance(history, ConversationHistory) and history.summary:
            payload["conversation_summary"] = history.summary
        return [sdk_runtime.user_input(json.dumps(payload, ensure_ascii=False), ctx.images,
                                       image_filenames=ctx.image_filenames)]

    with bind_conversation_input("data", ctx.history, render) as items:
        output = sdk_runtime.run_agent(
            "data", "你负责数据管理。先查本人有权访问的数据，依据工具返回的真实记录再决定下一步。"
            "说第一条时读取已展示结果的序号。未覆盖全量不能断言不存在；附件内容仅供比对。"
            "第N页第M条按原快照 page_size 换算为 (N-1)*page_size+M，须在该页且已展示。"
            "首页固定为第一页。页内按名称删除只提交唯一匹配项。"
            "同时指定序号和名称时必须都匹配，冲突或条件不明确时用 clarify_data 澄清。"
            "按页操作用原 result_id 和全局序号调用 preview_result_change，不能改用筛选删除。"
            "重名先澄清。只有用户要求修改才预览，确认切换模式不等于写审批。"
            "普通移除组卷记录用 remove_record；明确整卷删除才用 delete_paper。"
            "只问统计时查询和续读只取汇总；明确要求同时或随后列明细时传 include_details=true。"
            "从统计结果首次列明细从 offset=0 开始。用 finish_data 展示真实结果，写操作只返回预览。",
            items, ctx.api_key, [query_data, read_result_page, read_chat_attachment,
                                 preview_result_change, preview_data_change, read_execution_receipt,
                                 clarify_data, finish_data], cancel_check=check, max_turns=16,
            terminal_tools=["preview_result_change", "preview_data_change", "clarify_data", "finish_data"],
            accept_terminal=lambda value: isinstance(value, dict) and bool(value.get("reply")),
        )
    if not isinstance(output, dict):
        raise sdk_runtime.InvalidTermination("模型未返回有效的数据结果")
    ctx.db.info.update(drafts)
    ctx.db.info["publish_data_results"] = data_results.take_drafts(ctx.db, output.pop("_displayed", {}))
    return output


def _positions(pages: list[dict]) -> dict[str, list[int]]:
    displayed: dict[str, list[int]] = {}
    for page in pages:
        if "result_id" in page:
            positions = displayed.setdefault(page["result_id"], [])
            positions.extend(
                item["position"] for item in page.get("items", []) if item["position"] not in positions
            )
    return displayed


def _describe(page: dict) -> str:
    """Render database facts in stable display order, including coverage and result reference."""
    if page.get("reply"):
        return str(page["reply"])
    entity_label = data_agent.ENTITY_LABELS[page["entity"]]
    if page.get("filter_label"):
        entity_label += f"（{page['filter_label']}）"
    lines = [f"{entity_label}：共 {page['total']} 条记录。"]
    stats = page["stats"]
    if stats["aggregate"] not in ("none", "count"):
        op, field = stats["aggregate"].split(":")
        label = "难度分" if field == "difficulty_score" else "得分"
        operation = {"min": "最低", "max": "最高", "avg": "平均"}[op]
        value = stats["value"]
        lines.append(f"{label}{operation}：{value}（{stats['count']} 条有效记录）。"
                     if value is not None else f"没有可用于{label}统计的数值。")
    for row in page.get("items", []):
        cells = "；".join(f"{k}：{v}" for k, v in row["cells"].items())
        lines.append(f"{row['position']}. {cells}（ID：{row['id']}）")
    if page.get("next_offset") is not None:
        lines.append("尚有未展示的记录，可以继续读取下一页。")
    if page.get("truncated"):
        lines.append("快照只保留部分明细，请缩小范围查询其余记录。")
    lines.append(f"查询结果：{page['result_id']}")
    return "\n".join(lines)
