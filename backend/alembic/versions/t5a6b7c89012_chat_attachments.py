"""对话附件及用户消息和执行请求之间的关联。"""

import sqlalchemy as sa
from alembic import op

revision = "t5a6b7c89012"
down_revision = "u6b7c8d90123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """添加附件表及可空的轮次字段，保留已有数据。"""
    op.add_column("chat_sessions", sa.Column("pending_user_message_id", sa.String(40)))
    op.add_column("chat_requests", sa.Column("user_message_id", sa.String(40)))
    op.add_column("chat_requests", sa.Column("input_json", sa.Text()))
    op.add_column("chat_requests", sa.Column("error_json", sa.Text()))
    op.add_column("chat_requests", sa.Column("retry_of", sa.String(36)))
    op.create_index(
        "ix_chat_messages_id_session", "chat_messages", ["id", "session_id"], unique=True,
    )
    op.create_table(
        "chat_attachments",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("session_id", sa.String(40), nullable=False),
        sa.Column("message_id", sa.String(40), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(128), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("storage_path", sa.String(100), nullable=False),
        sa.Column("extracted_blocks_json", sa.JSON(), nullable=False),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.ForeignKeyConstraint(["session_id"], ["chat_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["message_id", "session_id"],
            ["chat_messages.id", "chat_messages.session_id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "session_id", "message_id", "position", name="uq_chat_attachment_position",
        ),
        sa.CheckConstraint("kind IN ('document', 'image')", name="ck_chat_attachment_kind"),
        sa.CheckConstraint("size_bytes > 0", name="ck_chat_attachment_nonempty"),
    )


def downgrade() -> None:
    """撤回附件数据和新增的轮次字段。"""
    op.drop_table("chat_attachments")
    op.drop_index("ix_chat_messages_id_session", table_name="chat_messages")
    with op.batch_alter_table("chat_requests") as batch:
        batch.drop_column("retry_of")
        batch.drop_column("error_json")
        batch.drop_column("input_json")
        batch.drop_column("user_message_id")
    with op.batch_alter_table("chat_sessions") as batch:
        batch.drop_column("pending_user_message_id")
