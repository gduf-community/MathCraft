"""Persist personal questions without material and mark attachment-only messages."""

from alembic import op
import sqlalchemy as sa

revision = "personalquestions20261214"
down_revision = "chatmaterial20261214"
branch_labels = None
depends_on = None

_PAIR = (
    "(bank_id IS NULL AND document_id IS NULL) OR "
    "(bank_id IS NOT NULL AND document_id IS NOT NULL)"
)
_IDENTIFIERS = (
    "length(run_id) BETWEEN 1 AND 40 AND length(owner_user_id) BETWEEN 1 AND 40 "
    "AND {material} "
    "AND (session_id IS NULL OR length(session_id) BETWEEN 1 AND 40) "
    "AND (task_id IS NULL OR length(task_id) BETWEEN 1 AND 40) "
    "AND (batch_id IS NULL OR length(batch_id) BETWEEN 1 AND 40)"
)
_MATERIAL = "length(bank_id) BETWEEN 1 AND 40 AND length(document_id) BETWEEN 1 AND 40"
_OPTIONAL_MATERIAL = (
    "(bank_id IS NULL OR length(bank_id) BETWEEN 1 AND 40) "
    "AND (document_id IS NULL OR length(document_id) BETWEEN 1 AND 40)"
)
_TABLES = (
    ("generation_batches", "ck_generation_batches_material_pair"),
    ("questions", "ck_questions_material_pair"),
    ("ops_runs", "ck_ops_material_pair"),
)


def upgrade() -> None:
    """Preserve historical source pairs and require new source IDs to be paired."""
    for table, constraint in _TABLES:
        with op.batch_alter_table(table) as batch:
            batch.alter_column("bank_id", existing_type=sa.String(40), nullable=True)
            batch.alter_column("document_id", existing_type=sa.String(40), nullable=True)
            batch.create_check_constraint(constraint, _PAIR)
            if table == "ops_runs":
                batch.drop_constraint("ck_ops_identifiers", type_="check")
                batch.create_check_constraint(
                    "ck_ops_identifiers", _IDENTIFIERS.format(material=_OPTIONAL_MATERIAL),
                )
    with op.batch_alter_table("chat_messages") as batch:
        batch.add_column(sa.Column(
            "attachment_only", sa.Boolean(), nullable=False, server_default=sa.false(),
        ))


def downgrade() -> None:
    """Reject loss of personal records before changing any table or revision marker."""
    connection = op.get_bind()
    for table, _constraint in _TABLES:
        if connection.scalar(sa.text(
            f"SELECT COUNT(*) FROM {table} WHERE bank_id IS NULL OR document_id IS NULL"
        )):
            raise RuntimeError("存在未绑定教材的个人题目、批次或运行，无法无损降级")
    with op.batch_alter_table("chat_messages") as batch:
        batch.drop_column("attachment_only")
    for table, constraint in reversed(_TABLES):
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(constraint, type_="check")
            if table == "ops_runs":
                batch.drop_constraint("ck_ops_identifiers", type_="check")
                batch.create_check_constraint(
                    "ck_ops_identifiers", _IDENTIFIERS.format(material=_MATERIAL),
                )
            batch.alter_column("bank_id", existing_type=sa.String(40), nullable=False)
            batch.alter_column("document_id", existing_type=sa.String(40), nullable=False)
