"""验证教材可空契约、真实迁移约束及无损降级边界。"""

from datetime import datetime, timezone

from alembic import command
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import Base
from app.schemas.api import (
    ChatSessionCreateBody, ChatSessionDetailResponse, ChatSessionSummaryResponse,
)
from test_ops_runs_migration import migration_config

PREVIOUS = "modeldiag20261211"
HEAD = "chatmaterial20261214"


@pytest.mark.parametrize("mode", [None, "generate", "creative", "qa", "data"])
@pytest.mark.parametrize("binding", [{}, {"bank_id": "b"}, {"document_id": "d"}, {
    "bank_id": "b", "document_id": "d",
}, {"bank_id": None, "document_id": None}, {"bank_id": "", "document_id": "d"}])
def test_create_requires_paired_material_except_data(mode, binding):
    body = {**binding, **({"mode": mode} if mode is not None else {})}
    paired = bool(binding.get("bank_id") and binding.get("document_id"))
    unbound_data = mode == "data" and all(value is None for value in binding.values())
    if paired or unbound_data:
        result = ChatSessionCreateBody.model_validate(body)
        assert result.mode == (mode or "generate")
        assert result.bank_id == binding.get("bank_id")
        assert result.document_id == binding.get("document_id")
    else:
        with pytest.raises(ValidationError):
            ChatSessionCreateBody.model_validate(body)


def test_material_free_session_response_contracts():
    now = datetime.now(timezone.utc)
    common = dict(session_id="s", bank_id=None, document_id=None, mode="data")
    summary = ChatSessionSummaryResponse(
        **common, title="数据管理", document_name=None, last_message_at=None, created_at=now,
    )
    detail = ChatSessionDetailResponse(**common, messages=[])
    for response in (summary, detail):
        assert response.model_dump()["bank_id"] is None
        assert response.model_dump()["document_id"] is None


@pytest.mark.parametrize("migrated", [True, False], ids=["alembic", "metadata"])
def test_material_constraints_preserve_history_and_block_lossy_downgrade(
    tmp_path, monkeypatch, migrated,
):
    url = f"sqlite:///{(tmp_path / 'material.sqlite').as_posix()}"
    monkeypatch.setattr(settings, "database_url", url)
    config = migration_config()
    engine = create_engine(url)
    try:
        if migrated:
            command.upgrade(config, PREVIOUS)
        else:
            Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO users (id,account,password_hash,role,identity,display_name,status,"
                "email_verified,auth_version,created_at,updated_at) VALUES "
                "('u','synthetic','fake-hash','teacher','教师','合成账号','active',0,0,"
                "'2026-01-01','2026-01-01')"
            ))
            connection.execute(text(
                "INSERT INTO chat_sessions (id,user_id,bank_id,document_id,mode,created_at,"
                "updated_at) VALUES ('s','u','b','d','data','2026-01-01','2026-01-01')"
            ))
            connection.execute(text(
                "INSERT INTO chat_messages (id,session_id,role,content,created_at) "
                "VALUES ('m','s','user','历史消息','2026-01-01')"
            ))
            connection.execute(text(
                "INSERT INTO ops_runs (run_id,entrypoint,owner_user_id,session_id,bank_id,"
                "document_id,status,requested_count,accepted_at,last_observed_at) VALUES "
                "('r','conversation','u','s','b','d','accepted',1,'2026-01-01','2026-01-01')"
            ))
            snapshots = {
                table: connection.execute(text(f"SELECT * FROM {table}")).all()
                for table in ("chat_sessions", "chat_messages", "ops_runs")
            }
        if migrated:
            command.upgrade(config, HEAD)
        columns = {column["name"]: column for column in inspect(engine).get_columns("chat_sessions")}
        assert columns["bank_id"]["nullable"] and columns["document_id"]["nullable"]
        ops_columns = {column["name"]: column for column in inspect(engine).get_columns("ops_runs")}
        assert ops_columns["bank_id"]["nullable"] is (not migrated)
        assert ops_columns["document_id"]["nullable"] is (not migrated)
        with engine.connect() as connection:
            for table, rows in snapshots.items():
                assert connection.execute(text(f"SELECT * FROM {table}")).all() == rows
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
        for table in ("chat_sessions", "ops_runs"):
            for bank_id, document_id in ((None, "d"), ("b", None)):
                with pytest.raises(IntegrityError), engine.begin() as connection:
                    connection.execute(text(
                        f"UPDATE {table} SET bank_id=:bank_id, document_id=:document_id"
                    ), {"bank_id": bank_id, "document_id": document_id})
        with engine.begin() as connection:
            connection.execute(text("UPDATE chat_sessions SET bank_id=NULL, document_id=NULL"))
        if migrated:
            with pytest.raises(RuntimeError, match="未绑定教材"):
                command.downgrade(config, PREVIOUS)
            with engine.connect() as connection:
                assert connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
                assert connection.scalar(text("SELECT bank_id FROM chat_sessions")) is None
                assert connection.scalar(text("SELECT content FROM chat_messages")) == "历史消息"
        with engine.begin() as connection:
            connection.execute(text("UPDATE chat_sessions SET bank_id='b', document_id='d'"))
        if migrated:
            command.downgrade(config, PREVIOUS)
            columns = {
                column["name"]: column for column in inspect(engine).get_columns("chat_sessions")
            }
            assert not columns["bank_id"]["nullable"]
            assert not columns["document_id"]["nullable"]
            command.upgrade(config, HEAD)
        with engine.connect() as connection:
            for table, rows in snapshots.items():
                assert connection.execute(text(f"SELECT * FROM {table}")).all() == rows
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        engine.dispose()
