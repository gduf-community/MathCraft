"""Persist the current question revision and accepted turn snapshots."""

import sqlalchemy as sa

from alembic import op

revision = "u6b7c8d90123"
down_revision = "s4f5a6b78901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_sessions", sa.Column("question_revision_json", sa.Text(), nullable=True))
    op.add_column("chat_messages", sa.Column("question_revision_json", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_messages", "question_revision_json")
    op.drop_column("chat_sessions", "question_revision_json")
