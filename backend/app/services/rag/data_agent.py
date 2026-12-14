"""数据管理按账号归属和白名单查询，写操作由原会话审批冻结目标。"""
from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import (
    ChatMessage,
    ChatSession,
    Favorite,
    Paper,
    User,
)
from app.models.base import new_id, utcnow
from app.schemas.api import ChatConfirmResponse, ChatOperationTarget
from app.services import papers
from app.services.rag.data_rows import collect_rows as _collect_rows, row_limit as _row_limit
from app.services.rag import data_approvals
from app.services.paper_state import lock_paper

ENTITY_LABELS = {"favorites": "题目收藏", "questions": "我出的题", "papers": "我的试卷",
                 "spaces": "学习空间", "attempts": "学生做题记录"}


def _aggregate(rows: list[dict], aggregate: str) -> str:
    if aggregate == "count":
        return f"共 {len(rows)} 条记录。"
    if aggregate.startswith(("avg:", "max:", "min:")):
        field = aggregate.split(":", 1)[1]
        if field not in ("score", "difficulty_score") or any(
            field not in row["raw"] for row in rows
        ):
            raise AppError("DATA_AGGREGATE", "该类数据不支持指定的数值统计字段", status_code=400)
        meta = {"score": "得分", "difficulty_score": "难度分"}.get(field, field)
        numbers = [float(row["raw"][field]) for row in rows
                   if isinstance(row["raw"].get(field), (int, float))
                   and row["raw"][field] >= 0]
        if not numbers:
            return f"没有可用于{meta}聚合的数值。"
        if aggregate.startswith("avg:"):
            return f"共 {len(numbers)} 条，{meta}平均 {sum(numbers) / len(numbers):.2f}。"
        extreme = max(numbers) if aggregate.startswith("max:") else min(numbers)
        best = next((row for row in rows if isinstance(row["raw"].get(field), (int, float))
                     and abs(float(row["raw"][field]) - extreme) < 1e-9), None)
        detail = "；".join(f"{k}：{v}" for k, v in best["cells"].items()) if best else ""
        return f"{meta}最{'高' if aggregate.startswith('max:') else '低'}为 {extreme}。明细：{detail}"
    return ""


def _preview(db: Session, user: User, entity: str, dsl: dict) -> tuple[list[str], list[str]]:
    rows = _collect_rows(db, user, entity, {**dsl, "action": "select", "aggregate": "none"})
    return [row["id"] for row in rows], [
        "；".join(f"{k}：{v}" for k, v in row["cells"].items()) for row in rows[:5]
    ]


def execute_data_plan(
    db: Session, user: User, dsl: dict, *, session_id: str | None = None,
    task_id: str | None = None,
) -> dict:
    """Execute an account-scoped query or stage a write preview in the caller transaction."""
    if not isinstance(dsl, dict):
        return {"reply": "我没理解你要查哪类数据。目前支持：题目收藏、我出的题、我的试卷、学习空间、空间内学生做题情况（教师）。",
                "questions": [], "done": True}

    # 一次询问多类数据：逐实体执行，合并回复
    multi = dsl.get("entities") if isinstance(dsl.get("entities"), list) else None
    if multi:
        parts = []
        for sub in multi[:3]:
            if not isinstance(sub, dict) or sub.get("entity") in (None, "", "unknown"):
                continue
            sub_entity = str(sub["entity"])
            label = ENTITY_LABELS.get(sub_entity, sub_entity)
            aggregate = str(sub.get("aggregate") or "count")
            try:
                rows = _collect_rows(db, user, sub_entity, sub, apply_limit=aggregate == "none")
                agg = _aggregate(rows, aggregate)
            except AppError as exc:
                parts.append(f"{label}：{exc.message}")
                continue
            parts.append(f"{label}：{agg or f'共 {len(rows)} 条记录。'}")
        if not parts:
            return {"reply": "这几类数据我暂时没能对应上，请换个说法再问一次。", "questions": [], "done": True}
        return {"reply": "一次回答你问的几项数据：\n" + "\n".join(parts), "questions": [], "done": True}

    if dsl.get("entity") in (None, "", "unknown"):
        return {"reply": "我没理解你要查哪类数据。目前支持：题目收藏、我出的题、我的试卷、学习空间、空间内学生做题情况（教师）。",
                "questions": [], "done": True}

    entity = str(dsl.get("entity"))
    action = str(dsl.get("action") or "select")
    explanation = str(dsl.get("explanation") or "")
    delete_mode = "paper" if dsl.get("mode") == "paper" else "record"

    if action == "select":
        aggregate = str(dsl.get("aggregate") or "none")
        rows = _collect_rows(db, user, entity, dsl, apply_limit=aggregate == "none")
        head = _aggregate(rows, aggregate)
        shown = rows[:min(_row_limit(dsl), 10)]
        detail = "\n".join(f"{i}. " + "；".join(f"{k}：{v}" for k, v in r["cells"].items())
                           for i, r in enumerate(shown, 1))
        more = f"\n…还有 {len(rows) - len(shown)} 条未展示。" if len(rows) > len(shown) else ""
        parts = [head or f"共 {len(rows)} 条记录。"]
        if rows:
            parts.append(detail + more)
        if explanation:
            parts.append(f"（{explanation}）")
        return {"reply": "\n".join(parts), "questions": [], "done": True}

    if action not in ("delete", "update"):
        return {"reply": "暂不支持这类操作。", "questions": [], "done": True}
    if action == "delete" and entity not in ("favorites", "papers"):
        return {"reply": "目前只支持删除收藏和试卷，其他数据不提供删除。", "questions": [], "done": True}
    if action == "update" and entity != "papers":
        return {"reply": "目前只支持修改试卷名称，其他数据不提供修改。", "questions": [], "done": True}
    new_name = str(dsl.get("set_name") or "").strip()
    if action == "update" and not new_name:
        return {"reply": "请告诉我试卷要改成什么名字。", "questions": [], "done": True}
    if action == "update" and len(new_name) > 128:
        return {"reply": "试卷名称不能超过 128 个字符。", "questions": [], "done": True}

    target_ids, samples = _preview(db, user, entity, dsl)
    affected = len(target_ids)
    if affected == 0:
        return {"reply": "没有找到符合条件的数据，无需执行该操作。", "questions": [], "done": True}

    operation = data_approvals.FrozenOperation.model_validate({
        "action": action, "entity": entity, "target_ids": target_ids, "set_name": new_name,
        "mode": delete_mode, "samples": samples, "explanation": explanation,
        "task_id": task_id,
    })
    explanation = f"{data_approvals.operation_impact(operation)} {explanation}".strip()
    operation = operation.model_copy(update={"explanation": explanation})
    preview = data_approvals.prepare_preview(db, user.id, session_id, operation)
    verb = {"remove_favorite": "取消收藏", "remove_record": "移除组卷记录",
            "delete_paper": "整卷删除", "rename_paper": "改名"}[data_approvals.operation_name(operation)]
    preview_text = (f"该操作将{verb} {affected} 条{ENTITY_LABELS.get(entity, entity)}记录，影响范围如下：\n"
                    + "\n".join(f"{i}. {s}" for i, s in enumerate(samples, 1))
                    + (f"\n（{explanation}）" if explanation else ""))
    return {"reply": preview_text, "questions": [], "done": False,
            "confirm": preview.model_dump(mode="json")}


def prepare_target_change(
    db: Session, user: User, session_id: str, task_id: str,
    operation: str | dict, targets: list[dict],
) -> dict:
    """Stage explicitly selected, versioned targets without executing their changes."""
    operations = {
        "rename_paper": {"action": "update", "entity": "papers"},
        "delete_paper": {"action": "delete", "entity": "papers", "mode": "paper"},
        "remove_record": {"action": "delete", "entity": "papers", "mode": "record"},
        "remove_favorite": {"action": "delete", "entity": "favorites"},
    }
    plan = operations.get(operation) if isinstance(operation, str) else operation
    if not plan or not task_id or not 1 <= len(targets) <= 200:
        return {"reply": "请明确操作、原任务和一至二百个目标。", "questions": [], "done": False}
    try:
        if plan.get("entity") == "favorites":
            targets = [
                {**target, "expected_name": data_approvals.snapshot_target(
                    db, user.id, "favorites", str(target.get("id") or ""),
                ).expected_name} if "expected_name" not in target else target
                for target in targets
            ]
        frozen = [ChatOperationTarget.model_validate(target) for target in targets]
        if any(target.new_name is not None and not target.new_name.strip() for target in frozen):
            raise ValueError("新名称不能为空")
        payload = data_approvals.FrozenOperation.model_validate({
            **plan, "targets": frozen, "target_ids": [target.id for target in frozen],
            "task_id": task_id,
            "samples": [f"{target.id}：{target.expected_name}" for target in frozen[:5]],
        })
    except (ValidationError, ValueError):
        return {"reply": "目标、原名、版本或逐项新名称不明确，请重新核对。",
                "questions": [], "done": False}
    preview = data_approvals.prepare_preview(db, user.id, session_id, payload)
    return {"reply": (f"已冻结 {len(frozen)} 条记录的操作预览，请逐项核对后确认。\n"
                      + preview.explanation),
            "questions": [], "done": False, "confirm": preview.model_dump(mode="json")}


def read_receipt(db: Session, user: User, session_id: str, confirm_id: str) -> dict:
    """Read the original task receipt without executing an approval again."""
    return data_approvals.read_receipt(db, user, session_id, confirm_id)


def execute_confirmed(
    db: Session, user: User, confirm_id: str, accepted: bool, *, session_id: str,
) -> str:
    """为直接调用数据服务的既有客户端返回回执正文。"""
    return decide_operation(db, user, confirm_id, accepted, session_id=session_id).reply


def decide_operation(
    db: Session, user: User, confirm_id: str, accepted: bool, *, session_id: str,
) -> ChatConfirmResponse:
    """会话行锁串行化首次决定，业务、终态与两条回执消息共用事务。"""
    try:
        run_status = db.scalar(update(ChatSession).where(
            ChatSession.id == session_id, ChatSession.user_id == user.id,
        ).values(last_message_at=ChatSession.last_message_at).returning(ChatSession.run_status))
        if run_status is None:
            raise AppError("CONFIRM_FORBIDDEN", "该确认不属于当前对话", 403)
        approval = data_approvals.load_approval(db, confirm_id, session_id, user.id)
        if approval.receipt is None:
            data_approvals.require_valid(approval)
            if run_status == "running":
                raise AppError("CHAT_BUSY", "本对话已有进行中的请求，请稍后再确认", 409)
            reply = (
                _apply_operation(db, user, approval.operation) if accepted
                else "已取消该操作，数据未做任何改动。"
            )
            approval.status = "accepted" if accepted else "rejected"
            approval.receipt = reply
            db.add(approval)
            decided_at = utcnow()
            replied_at = decided_at + timedelta(microseconds=1)
            db.add_all([
                ChatMessage(id=new_id("msg"), session_id=session_id, role="user",
                            content="接受操作" if accepted else "拒绝操作", created_at=decided_at,
                            mode="data"),
                ChatMessage(id=new_id("msg"), session_id=session_id, role="assistant",
                            content=reply, created_at=replied_at, mode="data",
                            data_receipt_json=data_approvals.receipt_payload(approval)),
            ])
            db.execute(update(ChatSession).where(ChatSession.id == session_id).values(
                last_message_at=replied_at,
            ))
        else:
            reply = approval.receipt
        receipt = data_approvals.confirmation_response(approval)
        db.commit()
        return receipt
    except BaseException:
        db.rollback()
        raise


def _apply_operation(db: Session, user: User, payload: dict) -> str:
    operation = data_approvals.FrozenOperation.model_validate(payload)
    if operation.targets:
        return _apply_frozen(db, user, operation)
    target_ids = payload["target_ids"]
    entity = payload["entity"]
    if entity == "favorites":
        n = db.query(Favorite).filter(
            Favorite.id.in_(target_ids), Favorite.user_id == user.id,
        ).delete(synchronize_session=False)
        return f"已删除 {n} 条收藏记录。"
    if payload["action"] == "delete":
        rows = db.query(Paper).filter(
            Paper.id.in_(target_ids), Paper.owner_id == user.id, Paper.deleted.is_(False),
        ).order_by(Paper.id).with_for_update().all()
        mode = "paper" if payload["mode"] == "paper" else "record"
        for paper in rows:
            papers.delete_paper(db, paper, mode, commit=False)
            db.flush()
        if mode == "paper":
            return f"已整卷删除 {len(rows)} 份试卷，历史题目、作答、答案与成绩已保留。"
        return f"已移除 {len(rows)} 份试卷的组卷记录；无有效发布的试卷按整卷删除，历史数据已保留。"
    new_name = payload["set_name"]
    rows = db.query(Paper.id).filter(
        Paper.id.in_(target_ids), Paper.owner_id == user.id,
    ).order_by(Paper.id).all()
    renamed = 0
    for (paper_id,) in rows:
        paper = lock_paper(db, paper_id)
        if paper.owner_id == user.id:
            paper.name = new_name
            renamed += 1
    return f"已把 {renamed} 份试卷改名为「{new_name}」。"


def _apply_frozen(db: Session, user: User, operation: data_approvals.FrozenOperation) -> str:
    """Lock and validate the complete frozen batch before changing any record."""
    locked: dict[str, Paper | Favorite] = {}
    for target in sorted(operation.targets, key=lambda item: item.id):
        if operation.entity == "papers":
            record = lock_paper(db, target.id)
        else:
            db.execute(update(Favorite).where(Favorite.id == target.id).values(
                group_id=Favorite.group_id,
            ), execution_options={"synchronize_session": False})
            record = db.get(Favorite, target.id, populate_existing=True)
        current = data_approvals.snapshot_target(db, user.id, operation.entity, target.id)
        if current.version != target.version or current.expected_name != target.expected_name:
            raise AppError("DATA_TARGET_CONFLICT", "目标名称或版本已变化，请重新查询并预览", 409)
        if record is None:
            raise AppError("DATA_TARGET_CONFLICT", "目标已变化，请重新查询并预览", 409)
        locked[target.id] = record
    for target in operation.targets:
        record = locked[target.id]
        if isinstance(record, Favorite):
            db.delete(record)
        elif operation.action == "update":
            record.name = target.new_name or operation.set_name
        else:
            papers.delete_paper(db, record, operation.mode, commit=False)
        db.flush()
    count = len(locked)
    if operation.entity == "favorites":
        return f"已删除 {count} 条收藏记录。"
    if operation.action == "update":
        names = {target.new_name for target in operation.targets}
        if len(names) == 1:
            return f"已把 {count} 份试卷改名为「{next(iter(names))}」。"
        return f"已按预览逐项修改 {count} 份试卷名称。"
    if operation.mode == "paper":
        return f"已整卷删除 {count} 份试卷，历史题目、作答、答案与成绩已保留。"
    return f"已移除 {count} 份试卷的组卷记录；无有效发布的试卷按整卷删除，历史数据已保留。"
