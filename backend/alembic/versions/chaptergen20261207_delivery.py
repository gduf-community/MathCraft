"""Persist published chapter contents, assignment and delivery reports."""

import sqlalchemy as sa
from alembic import op

revision = "chaptergen20261207"
down_revision = "retiregen20261204"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add optional chapter metadata to publications and generation records."""
    op.add_column("documents", sa.Column("chapter_contents_json", sa.Text(), nullable=True))
    op.add_column("questions", sa.Column("target_chapter_json", sa.Text(), nullable=True))
    op.add_column("generation_batches", sa.Column("chapter_delivery_json", sa.Text(), nullable=True))
    op.add_column("chat_messages", sa.Column("chapter_delivery_json", sa.Text(), nullable=True))


def downgrade() -> None:
    """Remove chapter metadata while preserving the generated questions."""
    op.drop_column("documents", "chapter_contents_json")
    with op.batch_alter_table("chat_messages") as batch:
        batch.drop_column("chapter_delivery_json")
    with op.batch_alter_table("generation_batches") as batch:
        batch.drop_column("chapter_delivery_json")
    with op.batch_alter_table("questions") as batch:
        batch.drop_column("target_chapter_json")
