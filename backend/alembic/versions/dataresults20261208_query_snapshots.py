"""Persist data query snapshots and shown positions."""

import sqlalchemy as sa
from alembic import op

revision = "dataresults20261208"
down_revision = "chatcontext20261207"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add immutable results with session-scoped lifetime."""
    op.create_table(
        "data_results",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("session_id", sa.String(40),
                  sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(40),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("presented_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reply_order", sa.Integer(), nullable=False),
        sa.Column("last_shown_positions", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("ix_data_results_recent", "data_results", ["session_id", "user_id", "presented_at"])
    op.create_table(
        "data_result_positions",
        sa.Column("result_id", sa.String(40),
                  sa.ForeignKey("data_results.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
    )


def downgrade() -> None:
    """Remove only query history."""
    op.drop_table("data_result_positions")
    op.drop_table("data_results")
