"""Persist each question's classification and source location."""

import sqlalchemy as sa
from alembic import op

revision = "w8d9e0f12345"
down_revision = "v7c8d9e01234"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("questions", "paper_questions"):
        op.add_column(table, sa.Column("classification", sa.String(16), nullable=True))
        op.add_column(table, sa.Column("provenance_json", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in ("paper_questions", "questions"):
        op.drop_column(table, "provenance_json")
        op.drop_column(table, "classification")
