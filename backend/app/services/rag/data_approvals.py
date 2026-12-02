"""数据审批的冻结快照、五分钟时限和旧凭证读取。"""
import json
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import ChatApproval
from app.models.base import as_utc, new_id, utcnow
from app.schemas.api import ChatConfirmResponse, ChatOperationPreview
from app.services import cache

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

    @model_validator(mode="after")
    def validate_targets(self) -> "FrozenOperation":
        if not all(self.target_ids) or len(set(self.target_ids)) != len(self.target_ids):
            raise ValueError("无效目标")
        if self.action == "update" and (
            self.entity != "papers" or not self.set_name.strip() or len(self.set_name) > 128
        ):
            raise ValueError("无效改名")
        if self.action == "delete" and self.entity == "papers" and self.mode not in ("paper", "record"):
            raise ValueError("无效删除范围")
        return self


def public_preview(approval: ChatApproval) -> ChatOperationPreview:
    """生成允许展示的预览字段。"""
    op = FrozenOperation.model_validate(approval.operation)
    return ChatOperationPreview(
        id=approval.id, action=op.action, entity=op.entity,
        entity_label={"favorites": "题目收藏", "papers": "我的试卷"}[op.entity],
        affected=len(op.target_ids), samples=op.samples, explanation=op.explanation,
        new_name=op.set_name if op.action == "update" else None,
    )


def prepare_preview(
    db: Session, user_id: str, session_id: str | None, operation: FrozenOperation,
) -> ChatOperationPreview:
    """在本轮 Session 暂存快照，等待聊天轮次重新取得写锁。"""
    if not session_id:
        raise AppError("CONFIRM_FORBIDDEN", "请在原会话发起操作", 403)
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
    row = db.execute(select(ChatApproval.receipt, ChatApproval.status).where(
        ChatApproval.id == confirm_id, ChatApproval.session_id == session_id,
        ChatApproval.user_id == user_id, ChatApproval.receipt.is_not(None),
    )).one_or_none()
    return ChatConfirmResponse(reply=row.receipt, accepted=row.status == "accepted") if row else None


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
