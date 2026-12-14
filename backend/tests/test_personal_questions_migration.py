"""个人题迁移保留历史、成对约束与附件标记的真实数据库验证。"""

from alembic import command
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from test_ops_runs_migration import historical_database  # noqa: F401

PREVIOUS = "chatmaterial20261214"
HEAD = "personalquestions20261214"
TABLES = ("generation_batches", "questions", "ops_runs")


def seed_history(config, engine) -> None:
    """从真实旧版本写入历史消息、题目与运行。"""
    command.upgrade(config, PREVIOUS)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO chat_sessions (id,user_id,bank_id,document_id,mode,created_at,"
            "updated_at) VALUES ('s','u_owner','bank_old','doc_old','data',"
            "'2026-01-01','2026-01-01')"
        ))
        connection.execute(text(
            "INSERT INTO chat_messages (id,session_id,role,content,created_at) "
            "VALUES ('m','s','user','历史附件消息','2026-01-01')"
        ))
        connection.execute(text(
            "INSERT INTO questions (id,batch_id,bank_id,document_id,type,score,difficulty,"
            "difficulty_score,stem,answer,analysis,created_by,created_at,updated_at) VALUES "
            "('q','batch_old','bank_old','doc_old','single',5,'中',0,'合成题','A','解析',"
            "'u_owner','2026-01-01','2026-01-01')"
        ))
        connection.execute(text(
            "INSERT INTO ops_runs (run_id,entrypoint,owner_user_id,session_id,bank_id,"
            "document_id,status,requested_count,accepted_at,last_observed_at) VALUES "
            "('r','conversation','u_owner','s','bank_old','doc_old','accepted',1,"
            "'2026-01-01','2026-01-01')"
        ))


@pytest.mark.parametrize("personal_table", TABLES)
def test_personal_pair_constraints_and_atomic_downgrade(historical_database, personal_table):
    config, engine, _sessions = historical_database
    seed_history(config, engine)
    with engine.connect() as connection:
        before = {table: connection.execute(text(f"SELECT * FROM {table}")).all()
                  for table in TABLES}
    indexes = {table: inspect(engine).get_indexes(table) for table in TABLES}
    command.upgrade(config, HEAD)
    with engine.connect() as connection:
        for table in TABLES:
            assert connection.execute(text(f"SELECT * FROM {table}")).all() == before[table]
            assert inspect(engine).get_indexes(table) == indexes[table]
        assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    for table in TABLES:
        columns = {column["name"]: column for column in inspect(engine).get_columns(table)}
        assert columns["bank_id"]["nullable"] and columns["document_id"]["nullable"]
        for field in ("bank_id", "document_id"):
            with pytest.raises(IntegrityError), engine.begin() as connection:
                connection.execute(text(f"UPDATE {table} SET {field}=NULL"))
    with engine.begin() as connection:
        connection.execute(text(
            f"UPDATE {personal_table} SET bank_id=NULL, document_id=NULL"
        ))
    with pytest.raises(RuntimeError, match="未绑定教材"):
        command.downgrade(config, PREVIOUS)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        assert connection.scalar(text("SELECT attachment_only FROM chat_messages")) == 0
        assert connection.scalar(text(f"SELECT bank_id FROM {personal_table}")) is None
    with engine.begin() as connection:
        connection.execute(text(
            f"UPDATE {personal_table} SET bank_id='bank_old', document_id='doc_old'"
        ))
    command.downgrade(config, PREVIOUS)
    assert "attachment_only" not in {
        column["name"] for column in inspect(engine).get_columns("chat_messages")
    }
    for table in TABLES:
        assert not next(column for column in inspect(engine).get_columns(table)
                        if column["name"] == "bank_id")["nullable"]
    command.upgrade(config, HEAD)
    with engine.connect() as connection:
        for table in TABLES:
            assert connection.execute(text(f"SELECT * FROM {table}")).all() == before[table]
        assert connection.execute(text("PRAGMA foreign_key_check")).all() == []


def test_attachment_only_backfill_default_and_nonnull(historical_database):
    config, engine, _sessions = historical_database
    seed_history(config, engine)
    command.upgrade(config, HEAD)
    column = next(column for column in inspect(engine).get_columns("chat_messages")
                  if column["name"] == "attachment_only")
    assert column["nullable"] is False
    assert column["default"] in ("0", "false", "FALSE")
    with engine.begin() as connection:
        assert connection.scalar(text("SELECT attachment_only FROM chat_messages")) == 0
        connection.execute(text(
            "INSERT INTO chat_messages (id,session_id,role,content,created_at) "
            "VALUES ('m2','s','user','新消息','2026-01-02')"
        ))
        assert connection.scalar(text(
            "SELECT attachment_only FROM chat_messages WHERE id='m2'"
        )) == 0
        connection.execute(text("UPDATE chat_messages SET attachment_only=1 WHERE id='m'"))
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text("UPDATE chat_messages SET attachment_only=NULL"))
    command.downgrade(config, PREVIOUS)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT content FROM chat_messages WHERE id='m'")) == "历史附件消息"
