"""对话会话与消息。"""
from datetime import datetime
from typing import Literal, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.base import StrPK, TimestampMixin, utcnow


class ChatSession(Base, TimestampMixin):
    __tablename__ = "chat_sessions"
    __table_args__ = (
        CheckConstraint(
            "(bank_id IS NULL AND document_id IS NULL) OR "
            "(bank_id IS NOT NULL AND document_id IS NOT NULL)",
            name="ck_chat_session_material_pair",
        ),
    )

    id: Mapped[StrPK]
    user_id: Mapped[str] = mapped_column(String(40), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    bank_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    document_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    slot_state_json: Mapped[Optional[str]] = mapped_column(Text)     # 槽位持久化快照
    mode: Mapped[str | None] = mapped_column(String(16))
    pending_message: Mapped[str | None] = mapped_column(Text)
    pending_images_json: Mapped[str | None] = mapped_column(Text)
    question_revision_json: Mapped[str | None] = mapped_column(Text)
    pending_user_message_id: Mapped[str | None] = mapped_column(String(40))
    context_summary_json: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[str | None] = mapped_column(String(40))
    canceled_run_id: Mapped[str | None] = mapped_column(String(40))
    run_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="idle", server_default="idle",
    )
    run_progress: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0",
    )
    run_stage: Mapped[str] = mapped_column(
        String(256), nullable=False, default="", server_default="",
    )
    last_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        Index("ix_chat_messages_session", "session_id", "created_at"),
        Index("ix_chat_messages_id_session", "id", "session_id", unique=True),
    )

    id: Mapped[StrPK]
    session_id: Mapped[str] = mapped_column(String(40), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(8), nullable=False)      # user / assistant
    content: Mapped[str] = mapped_column(Text, nullable=False)
    batch_id: Mapped[Optional[str]] = mapped_column(String(40))
    question_revision_json: Mapped[str | None] = mapped_column(Text)
    original_shortage_json: Mapped[str | None] = mapped_column(Text)
    chapter_delivery_json: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str | None] = mapped_column(String(16))
    data_receipt_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    attachment_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false(),
    )
    context_included: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true(),
    )
    context_reply_to_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


ChatAttachmentKind = Literal["document", "image"]


class ChatAttachment(Base):
    """存储一条用户消息中原始附件的位置和提取结果。"""

    __tablename__ = "chat_attachments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "session_id"],
            ["chat_messages.id", "chat_messages.session_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "session_id", "message_id", "position", name="uq_chat_attachment_position",
        ),
        CheckConstraint("kind IN ('document', 'image')", name="ck_chat_attachment_kind"),
        CheckConstraint("size_bytes > 0", name="ck_chat_attachment_nonempty"),
    )

    id: Mapped[StrPK]
    session_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False,
    )
    message_id: Mapped[str] = mapped_column(String(40), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[ChatAttachmentKind] = mapped_column(String(8), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_path: Mapped[str] = mapped_column(String(100), nullable=False)
    extracted_blocks_json: Mapped[list[dict[str, str | int]]] = mapped_column(
        JSON, nullable=False, default=list, deferred=True,
    )
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false(),
    )


ChatRequestStatus = Literal["running", "canceled", "done", "failed", "interrupted"]


class ChatRequest(Base):
    """持久化客户端轮次的取消、发布与执行退出事实。"""

    __tablename__ = "chat_requests"
    __table_args__ = (
        Index("ix_chat_requests_session_finished", "session_id", "execution_finished_at", "request_id"),
    )

    session_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("chat_sessions.id", ondelete="CASCADE"), primary_key=True,
    )
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    status: Mapped[ChatRequestStatus] = mapped_column(String(16), nullable=False)
    execution_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    batch_id: Mapped[str | None] = mapped_column(String(40))
    result_json: Mapped[str | None] = mapped_column(Text)
    user_message_id: Mapped[str | None] = mapped_column(String(40))
    input_json: Mapped[str | None] = mapped_column(Text)
    error_json: Mapped[str | None] = mapped_column(Text)
    retry_of: Mapped[str | None] = mapped_column(String(36))


class ChatApproval(Base):
    """冻结数据操作预览，并保存首次提交的审批决定与回执。"""

    __tablename__ = "chat_approvals"
    __table_args__ = (
        CheckConstraint(
            "(status = 'pending' AND receipt IS NULL) OR "
            "(status IN ('accepted', 'rejected') AND receipt IS NOT NULL)",
            name="ck_chat_approval_receipt",
        ),
    )

    id: Mapped[StrPK]
    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True,
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    operation: Mapped[dict] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(8), default="pending", server_default="pending")
    receipt: Mapped[str | None] = mapped_column(Text)
