"""Persist chat context summaries and message metadata."""

import sqlalchemy as sa
from alembic import op

revision = "chatcontext20261207"
down_revision = "chaptergen20261207"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add context fields and include existing messages by default."""
    op.add_column("chat_sessions", sa.Column("context_summary_json", sa.Text(), nullable=True))
    op.add_column(
        "chat_messages",
        sa.Column("context_included", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column("chat_messages", sa.Column("context_reply_to_id", sa.String(40), nullable=True))


def downgrade() -> None:
    """Remove the persisted context fields."""
    op.drop_column("chat_messages", "context_reply_to_id")
    op.drop_column("chat_messages", "context_included")
    op.drop_column("chat_sessions", "context_summary_json")
