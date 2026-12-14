"""允许数据会话不绑定教材，保留已有会话和关联数据。"""

from alembic import op
import sqlalchemy as sa

revision = "chatmaterial20261214"
down_revision = "modeldiag20261211"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """放宽教材绑定列并要求题库和文档同时为空或同时存在。"""
    with op.batch_alter_table("chat_sessions") as batch_op:
        batch_op.alter_column("bank_id", existing_type=sa.String(40), nullable=True)
        batch_op.alter_column("document_id", existing_type=sa.String(40), nullable=True)
        batch_op.create_check_constraint(
            "ck_chat_session_material_pair",
            "(bank_id IS NULL AND document_id IS NULL) OR "
            "(bank_id IS NOT NULL AND document_id IS NOT NULL)",
        )


def downgrade() -> None:
    """无未绑定会话时恢复必填列，否则阻止有损降级。"""
    connection = op.get_bind()
    if connection.scalar(sa.text(
        "SELECT COUNT(*) FROM chat_sessions WHERE bank_id IS NULL OR document_id IS NULL"
    )):
        raise RuntimeError("存在未绑定教材的会话，无法恢复题库和文档必填约束")
    with op.batch_alter_table("chat_sessions") as batch_op:
        batch_op.drop_constraint("ck_chat_session_material_pair", type_="check")
        batch_op.alter_column("bank_id", existing_type=sa.String(40), nullable=False)
        batch_op.alter_column("document_id", existing_type=sa.String(40), nullable=False)
