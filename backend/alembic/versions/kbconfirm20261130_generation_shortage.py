"""Persist original-question shortage snapshots."""
import sqlalchemy as sa
from alembic import op

revision = "kbconfirm20261130"
down_revision = "kbfix20261130"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add message shortage details and owner-scoped generation snapshots."""
    op.add_column("chat_messages", sa.Column("original_shortage_json", sa.Text()))
    op.create_table(
        "generation_shortages",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("user_id", sa.String(40), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("document_id", sa.String(40),
                  sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("params_json", sa.Text(), nullable=False),
        sa.Column("approved_json", sa.Text(), nullable=False),
        sa.Column("source_version", sa.String(40)),
        sa.Column("simplified_version", sa.String(40)),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_generation_shortages_document_id", "generation_shortages", ["document_id"])


def downgrade() -> None:
    """Remove the persisted confirmation snapshots."""
    op.drop_table("generation_shortages")
    op.drop_column("chat_messages", "original_shortage_json")
