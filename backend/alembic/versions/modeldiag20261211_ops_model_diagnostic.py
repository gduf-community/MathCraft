"""Persist bounded model diagnostics alongside the terminal generation observation."""
from alembic import op
import sqlalchemy as sa

revision = "modeldiag20261211"
down_revision = "datareceipts20261208"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ops_runs", sa.Column("model_diagnostic", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("ops_runs", "model_diagnostic")
