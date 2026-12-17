"""Store model cost snapshots separately from diagnostic events."""

import sqlalchemy as sa
from alembic import op

revision = "usage20261217"
down_revision = "personalquestions20261214"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create empty accounting tables without inventing historical usage."""
    op.create_table(
        "model_prices",
        sa.Column("model", sa.String(160), primary_key=True),
        sa.Column("input_price", sa.Numeric(18, 8), nullable=False),
        sa.Column("output_price", sa.Numeric(18, 8), nullable=False),
        sa.Column("cached_price", sa.Numeric(18, 8)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "model_usage",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.String(40)),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("model", sa.String(160), nullable=False),
        sa.Column("scene", sa.String(80), nullable=False),
        sa.Column("success", sa.Boolean, nullable=False),
        sa.Column("input_tokens", sa.Integer()),
        sa.Column("output_tokens", sa.Integer()),
        sa.Column("cached_tokens", sa.Integer()),
        sa.Column("total_tokens", sa.Integer()),
        sa.Column("input_price", sa.Numeric(18, 8)),
        sa.Column("output_price", sa.Numeric(18, 8)),
        sa.Column("cached_price", sa.Numeric(18, 8)),
        sa.Column("cost_cny", sa.Numeric(30, 14)),
    )
    op.create_index("ix_model_usage_created", "model_usage", ["created_at"])
    op.create_index("ix_model_usage_user_created", "model_usage", ["user_id", "created_at"])
    op.create_index("ix_model_usage_model_created", "model_usage", ["model", "created_at"])


def downgrade() -> None:
    """Remove only the accounting tables."""
    op.drop_table("model_usage")
    op.drop_table("model_prices")
