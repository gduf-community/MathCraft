"""Persist chat approval snapshots and final receipts."""
import sqlalchemy as sa
from alembic import op

revision = "approval20261202"
down_revision = "kbconfirm20261130"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Store the original scope and the first committed decision."""
    op.create_table(
        "chat_approvals",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("session_id", sa.String(40),
                  sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(40), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("operation", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(8), nullable=False, server_default="pending"),
        sa.Column("receipt", sa.Text()),
        sa.CheckConstraint(
            "(status = 'pending' AND receipt IS NULL) OR "
            "(status IN ('accepted', 'rejected') AND receipt IS NOT NULL)",
            name="ck_chat_approval_receipt",
        ),
    )
    op.create_index("ix_chat_requests_session_finished", "chat_requests",
                    ["session_id", "execution_finished_at", "request_id"])
    op.create_index("ix_chat_approvals_session_id", "chat_approvals", ["session_id"])


def downgrade() -> None:
    """Drop chat approval state."""
    op.drop_index("ix_chat_requests_session_finished", table_name="chat_requests")
    op.drop_table("chat_approvals")
