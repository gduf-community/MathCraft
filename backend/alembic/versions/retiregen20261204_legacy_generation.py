"""Retire the parameterized generation task and confirmation tables."""
import sqlalchemy as sa
from alembic import op

revision = "retiregen20261204"
down_revision = "approval20261202"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop legacy request state while keeping question batches and chat receipts."""
    op.drop_table("generation_shortages")
    op.drop_table("generation_tasks")


def downgrade() -> None:
    """Recreate empty legacy tables for the previous application version."""
    op.create_table(
        "generation_tasks",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("user_id", sa.String(40), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("bank_id", sa.String(40), nullable=False),
        sa.Column("document_id", sa.String(40), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("params_json", sa.Text(), nullable=False),
        sa.Column("run_id", sa.String(40), nullable=False),
        sa.Column("request_id", sa.String(36)),
        sa.Column("execution_finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(256), nullable=False),
        sa.Column("batch_id", sa.String(40)),
        sa.Column("result_json", sa.Text()),
        sa.Column("review_json", sa.Text()),
        sa.Column("error_json", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_generation_tasks_owner_status", "generation_tasks", ["user_id", "status"])
    op.create_index(
        "uq_generation_tasks_owner_request", "generation_tasks",
        ["user_id", "request_id"], unique=True,
    )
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
