"""Bind data receipts and rendering mode to the actual message."""

import sqlalchemy as sa
from alembic import op

revision = "datareceipts20261208"
down_revision = "dataresults20261208"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep old messages intact and add nullable metadata for new data replies."""
    op.add_column("chat_messages", sa.Column("mode", sa.String(16), nullable=True))
    op.add_column("chat_messages", sa.Column("data_receipt_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Remove only the new message metadata."""
    with op.batch_alter_table("chat_messages") as batch:
        batch.drop_column("data_receipt_json")
        batch.drop_column("mode")
