"""数据审批的冻结快照、五分钟时限和旧凭证读取。"""
import json
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import ChatApproval, ChatSession, Favorite, FavoriteGroup, Paper, Question, User
from app.models.base import as_utc, new_id, utcnow
from app.schemas.api import (
    ChatApprovalReceipt, ChatConfirmResponse, ChatOperationPreview, ChatOperationTarget,
)
from app.services import cache
from app.services.generation import personal_question_access
from app.services.rag.data_rows import target_version as record_version

CONFIRM_TTL_SECONDS = 300


class FrozenOperation(BaseModel):
    """仅服务端保存完整目标集合。"""

    action: Literal["delete", "update"]
    entity: Literal["favorites", "papers"]
    target_ids: list[str] = Field(min_length=1, max_length=200)
    set_name: str = ""
    mode: str = "record"
    samples: list[str] = Field(default_factory=list, max_length=5)
    explanation: str = ""
    task_id: str | None = None
    targets: list[ChatOperationTarget] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def validate_targets(self) -> "FrozenOperation":
        if not all(self.target_ids) or len(set(self.target_ids)) != len(self.target_ids):
            raise ValueError("无效目标")
        if self.action == "update" and (
            self.entity != "papers" or (not self.targets and not self.set_name.strip())
            or len(self.set_name) > 128
        ):
            raise ValueError("无效改名")
        if self.action == "delete" and self.entity == "papers" and self.mode not in ("paper", "record"):
            raise ValueError("无效删除范围")
        if self.targets:
            if [target.id for target in self.targets] != self.target_ids:
                raise ValueError("冻结目标与预览目标不一致")
            if self.action == "update" and any(not target.new_name for target in self.targets):
                raise ValueError("每份试卷都须有明确的新名称")
        return self


def operation_name(
    operation: FrozenOperation,
) -> Literal["remove_record", "delete_paper", "remove_favorite", "rename_paper"]:
    """Expose the domain operation instead of the shared database verb."""
    if operation.entity == "favorites":
        return "remove_favorite"
    if operation.action == "update":
        return "rename_paper"
    return "delete_paper" if operation.mode == "paper" else "remove_record"


def operation_impact(operation: FrozenOperation) -> str:
    """Keep the existing deletion gates and history guarantees visible in every preview."""
    name = operation_name(operation)
    if name == "remove_favorite":
        return "取消收藏：只移除本人收藏记录，原题、题目来源及收藏分组保留。"
    if name == "rename_paper":
        return "试卷改名：仅修改预览所列试卷名称，历史题目、作答、答案与成绩保留。"
    if name == "delete_paper":
        return ("整卷删除：须先关闭试卷、停止所有发布空间的作答，且无正在批卷的作答。"
                "删除后保留历史题目、作答、答案与成绩。")
    return ("移除组卷记录：已发布且仍有发布关系的试卷仅从组卷记录隐藏，"
            "空间发布与历史作答继续保留；草稿等无有效发布的试卷按整卷删除处理，"
            "须先关闭、停止所有发布空间的作答，且无正在批卷的作答，历史数据保留。")


def snapshot_target(
    db: Session, user_id: str, entity: str, target_id: str, new_name: str | None = None,
) -> ChatOperationTarget:
    """Read the owned record whose content and version a new preview must freeze."""
    if entity == "papers":
        paper = db.get(Paper, target_id, populate_existing=True)
        if paper is None or paper.owner_id != user_id or paper.deleted:
            raise AppError("DATA_TARGET_CONFLICT", "目标已变化或不可访问，请重新查询并预览", 409)
        return ChatOperationTarget(id=paper.id, expected_name=paper.name,
                                   version=record_version(paper), new_name=new_name)
    row = db.execute(select(Favorite, Question).join(
        Question, Favorite.question_id == Question.id,
    ).join(FavoriteGroup, Favorite.group_id == FavoriteGroup.id).where(
        Favorite.id == target_id, Favorite.user_id == user_id, FavoriteGroup.user_id == user_id,
        personal_question_access(user_id),
    ).execution_options(populate_existing=True)).one_or_none()
    if row is None:
        raise AppError("DATA_TARGET_CONFLICT", "收藏已变化或不可访问，请重新查询并预览", 409)
    favorite, question = row
    return ChatOperationTarget(id=favorite.id, expected_name=question.stem,
                               version=record_version(favorite))


def public_preview(approval: ChatApproval) -> ChatOperationPreview:
    """生成允许展示的预览字段。"""
    op = FrozenOperation.model_validate(approval.operation)
    return ChatOperationPreview(
        id=approval.id, action=op.action, entity=op.entity,
        operation=operation_name(op),
        entity_label={"favorites": "题目收藏", "papers": "我的试卷"}[op.entity],
        affected=len(op.target_ids), samples=op.samples, explanation=op.explanation or operation_impact(op),
        new_name=(op.set_name or None) if op.action == "update" else None,
        targets=op.targets, task_id=op.task_id, session_id=approval.session_id,
        expires_at=as_utc(approval.expires_at),
    )


def prepare_preview(
    db: Session, user_id: str, session_id: str | None, operation: FrozenOperation,
) -> ChatOperationPreview:
    """在本轮 Session 暂存快照，等待聊天轮次重新取得写锁。"""
    if not session_id:
        raise AppError("CONFIRM_FORBIDDEN", "请在原会话发起操作", 403)
    session = db.get(ChatSession, session_id, populate_existing=True)
    if session is None or session.user_id != user_id:
        raise AppError("CONFIRM_FORBIDDEN", "该确认不属于当前对话", 403)
    targets = operation.targets or [snapshot_target(
        db, user_id, operation.entity, target_id,
        operation.set_name if operation.action == "update" else None,
    ) for target_id in operation.target_ids]
    for target in targets:
        current = snapshot_target(db, user_id, operation.entity, target.id)
        if current.version != target.version or current.expected_name != target.expected_name:
            raise AppError("DATA_TARGET_CONFLICT", "目标名称或版本已变化，请重新查询并预览", 409)
    operation = operation.model_copy(update={
        "task_id": operation.task_id or session.run_id or new_id("task"), "targets": targets,
        "explanation": operation.explanation or operation_impact(operation),
    })
    draft = ChatApproval(
        id=new_id("cfm"), session_id=session_id, user_id=user_id,
        operation=operation.model_dump(), expires_at=utcnow() + timedelta(seconds=CONFIRM_TTL_SECONDS),
    )
    db.info.setdefault("approval_drafts", {})[draft.id] = draft
    return public_preview(draft)


def publish_preview(db: Session, confirm_id: str, session_id: str, user_id: str) -> ChatOperationPreview:
    """将本轮选中的快照随预览回复一起提交。"""
    draft = db.info.get("approval_drafts", {}).pop(confirm_id, None)
    if draft is None or draft.session_id != session_id or draft.user_id != user_id:
        raise AppError("CONFIRM_FORBIDDEN", "该确认不属于当前对话", 403)
    require_valid(draft)
    db.add(draft)
    return public_preview(draft)


def expired() -> AppError:
    return AppError("CONFIRM_EXPIRED", "确认已过期，请重新发起该操作", 400)


def require_valid(approval: ChatApproval) -> None:
    if as_utc(approval.expires_at) <= utcnow():
        raise expired()


def _legacy(confirm_id: str) -> ChatApproval | None:
    """读取仍有效的旧凭证，保留原始截止时间。"""
    key = f"chat:confirm:{confirm_id}"
    now = utcnow()
    try:
        with cache.get_redis().pipeline(transaction=True) as pipe:
            pipe.get(key)
            pipe.pttl(key)
            raw, ttl = pipe.execute()
    except RedisError as exc:
        raise AppError("CONFIRM_UNAVAILABLE", "暂时无法读取旧确认，请重试", 503) from exc
    if not raw or not 0 < ttl <= CONFIRM_TTL_SECONDS * 1000:
        return None
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("confirm_id", confirm_id) != confirm_id:
            return None
        session_id = payload.get("thread_id") or payload.get("session_id")
        if not session_id or not payload.get("user_id") or payload.get("session_id", session_id) != session_id:
            return None
        operation = FrozenOperation.model_validate(payload)
        deadline = now + timedelta(milliseconds=ttl)
        if payload.get("sealed_at"):
            sealed = as_utc(datetime.fromisoformat(payload["sealed_at"]))
            deadline = min(deadline, sealed + timedelta(seconds=CONFIRM_TTL_SECONDS))
        return ChatApproval(
            id=confirm_id, session_id=session_id, user_id=payload["user_id"], status="pending",
            operation=operation.model_dump(), expires_at=deadline,
        )
    except (TypeError, ValueError, OverflowError):
        return None


def load_approval(db: Session, confirm_id: str, session_id: str, user_id: str) -> ChatApproval:
    """SQL 终态有优先权。旧凭证只读，首次决定时与业务结果一起落库。"""
    approval = db.get(ChatApproval, confirm_id, populate_existing=True) or _legacy(confirm_id)
    if approval is None:
        raise expired()
    if approval.user_id != user_id or approval.session_id != session_id:
        raise AppError("CONFIRM_FORBIDDEN", "该确认不属于当前账号或对话", 403)
    return approval


def committed_receipt(
    db: Session, confirm_id: str, session_id: str, user_id: str,
) -> ChatConfirmResponse | None:
    """已授权的回执重读可在资料重建或会话运行期间完成。"""
    row = db.scalar(select(ChatApproval).where(
        ChatApproval.id == confirm_id, ChatApproval.session_id == session_id,
        ChatApproval.user_id == user_id, ChatApproval.receipt.is_not(None),
    ))
    return confirmation_response(row) if row else None


def confirmation_response(approval: ChatApproval) -> ChatConfirmResponse:
    """Return the first decision together with the original frozen task reference."""
    operation = FrozenOperation.model_validate(approval.operation)
    return ChatConfirmResponse(
        reply=approval.receipt or "", accepted=approval.status == "accepted",
        confirm_id=approval.id, task_id=operation.task_id, session_id=approval.session_id,
        targets=operation.targets,
        operation=operation_name(operation),
        explanation=operation.explanation or operation_impact(operation),
    )


def read_receipt(db: Session, user: User, session_id: str, confirm_id: str) -> dict:
    """Read a pending or final approval without replaying the mutation."""
    session = db.get(ChatSession, session_id, populate_existing=True)
    if session is None or session.user_id != user.id:
        raise AppError("CONFIRM_FORBIDDEN", "该确认不属于当前对话", 403)
    approval = load_approval(db, confirm_id, session_id, user.id)
    return receipt_payload(approval)


def receipt_payload(approval: ChatApproval) -> dict:
    """Serialize the approval's own immutable task reference for a receipt message."""
    operation = FrozenOperation.model_validate(approval.operation)
    decided = approval.receipt is not None
    status = ("accepted" if approval.status == "accepted" else "rejected") if decided else (
        "expired" if as_utc(approval.expires_at) <= utcnow() else "pending"
    )
    return ChatApprovalReceipt(
        confirm_id=approval.id, task_id=operation.task_id, session_id=approval.session_id,
        targets=operation.targets, reply=approval.receipt or (
            "确认已过期，请重新预览。" if status == "expired" else "等待用户确认。"
        ), done=decided, accepted=(approval.status == "accepted") if decided else None,
        status=status, expires_at=as_utc(approval.expires_at),
        operation=operation_name(operation),
        explanation=operation.explanation or operation_impact(operation),
    ).model_dump(mode="json")


def pending_preview(
    db: Session, confirm_id: str, session_id: str, user_id: str,
) -> ChatOperationPreview | None:
    """从获准访问且仍有效的冻结操作恢复确认卡。"""
    try:
        approval = load_approval(db, confirm_id, session_id, user_id)
    except AppError as exc:
        if exc.code in ("CONFIRM_FORBIDDEN", "CONFIRM_EXPIRED", "CONFIRM_UNAVAILABLE"):
            return None
        raise
    if approval.status == "pending" and as_utc(approval.expires_at) > utcnow():
        return public_preview(approval)
    return None


def latest_pending(db: Session, session_id: str, user_id: str) -> ChatOperationPreview | None:
    approval = db.scalar(select(ChatApproval).where(
        ChatApproval.session_id == session_id, ChatApproval.user_id == user_id,
        ChatApproval.status == "pending", ChatApproval.expires_at > utcnow(),
    ).order_by(ChatApproval.expires_at.desc(), ChatApproval.id.desc()).limit(1))
    return public_preview(approval) if approval else None
