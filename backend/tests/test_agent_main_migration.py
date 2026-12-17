"""各历史分支均可保留业务数据并升级至同一个 head。"""

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text

from app.config import settings
from test_ops_runs_migration import migration_config


@pytest.mark.parametrize("previous", [
    "base", "o0b1c2d34567", "j5f6g7h8i900", "q2d3e4f56789", "r3e4f5a67890", "u6b7c8d90123",
    "approval20261202", "retiregen20261204",
])
def test_upgrade_from_each_branch_preserves_history(tmp_path, monkeypatch, previous):
    url = f"sqlite:///{(tmp_path / 'branches.sqlite').as_posix()}"
    monkeypatch.setattr(settings, "database_url", url)
    config = migration_config()
    command.upgrade(config, previous)
    engine = create_engine(url)
    preserved = {}
    try:
        if previous != "base":
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO users (id,account,password_hash,role,identity,display_name,"
                    "status,created_at,updated_at) VALUES "
                    "('legacy','synthetic','synthetic-hash','teacher','教师','合成账号',"
                    "'active','2026-01-01','2026-01-01')"
                ))
                connection.execute(text(
                    "INSERT INTO user_model_settings (user_id, updated_at) "
                    "VALUES ('legacy', '2026-01-01')"
                ))
                if previous == "r3e4f5a67890":
                    connection.execute(text(
                        "UPDATE user_model_settings SET deepseek_base_url='https://model.invalid' "
                        "WHERE user_id='legacy'"
                    ))
                if previous in {"q2d3e4f56789", "u6b7c8d90123"}:
                    connection.execute(text(
                        "INSERT INTO chat_sessions "
                        "(id,user_id,bank_id,document_id,created_at,updated_at) VALUES "
                        "('s','legacy','b','d','2026-01-01','2026-01-01')"
                    ))
                    connection.execute(text(
                        "INSERT INTO chat_requests (session_id,request_id,status) "
                        "VALUES ('s','r','completed')"
                    ))
                if previous == "u6b7c8d90123":
                    connection.execute(text(
                        "UPDATE chat_sessions SET question_revision_json=:preview WHERE id='s'"
                    ), {"preview": '{"version": 2}'})
                    connection.execute(text(
                        "INSERT INTO chat_messages "
                        "(id,session_id,role,content,created_at,question_revision_json) "
                        "VALUES ('m','s','assistant','revised','2026-01-01',:preview)"
                    ), {"preview": '{"version": 1}'})
                if previous == "j5f6g7h8i900":
                    connection.execute(text(
                        "UPDATE platform_llm_settings SET model='synthetic-model', "
                        "encrypted_key='synthetic-ciphertext-not-a-real-credential' WHERE id=1"
                    ))
        if previous in {"approval20261202", "retiregen20261204"}:
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO generation_batches "
                    "(id,user_id,bank_id,document_id,mode,question_count,status,created_at) "
                    "VALUES ('batch','legacy','b','d','parametric',1,'done','2026-01-01')"
                ))
                connection.execute(text(
                    "INSERT INTO questions (id,batch_id,bank_id,document_id,type,score,"
                    "difficulty,difficulty_score,stem,answer,analysis,created_by,created_at,"
                    "updated_at) VALUES ('q','batch','b','d','single',5,'中',0,'历史题目',"
                    "'A','参考解析','legacy','2026-01-01','2026-01-01')"
                ))
                if previous == "approval20261202":
                    connection.execute(text(
                        "INSERT INTO generation_tasks "
                        "(id,user_id,bank_id,document_id,mode,params_json,run_id,request_id,status,"
                        "progress,stage,batch_id,created_at,updated_at) VALUES "
                        "('task_old','legacy','b','d','parametric','{}','run_old','request_old',"
                        "'done',100,'done','batch','2026-01-01','2026-01-01')"
                    ))
                connection.execute(text(
                    "INSERT INTO ops_runs "
                    "(run_id,entrypoint,status,owner_user_id,bank_id,document_id,task_id,batch_id,"
                    "requested_count,delivered_count,accepted_at,started_at,finished_at,"
                    "last_observed_at) VALUES ('run_old','parameterized','completed','legacy',"
                    "'b','d',:task_id,'batch',1,1,"
                    "'2026-01-01','2026-01-01','2026-01-01','2026-01-01')"
                ), {"task_id": "task_old" if previous == "approval20261202" else None})
                metadata = MetaData()
                for name in ("generation_batches", "questions", "ops_runs"):
                    table = Table(name, metadata, autoload_with=connection)
                    preserved[table] = connection.execute(select(table)).all()
                    assert len(preserved[table]) == 1
        command.upgrade(config, "head")
        assert ScriptDirectory.from_config(config).get_heads() == ["usage20261217"]
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert any(index["column_names"] == ["session_id", "execution_finished_at", "request_id"]
                   for index in inspector.get_indexes("chat_requests"))
        assert {
            "platform_llm_settings", "generation_batches", "ops_runs", "questions",
            "chat_requests", "chat_attachments", "chat_approvals", "data_results",
            "data_result_positions", "model_prices", "model_usage",
        } <= tables
        assert "deepseek_base_url" in {
            column["name"] for column in inspector.get_columns("user_model_settings")
        }
        assert tables.isdisjoint({"generation_tasks", "generation_shortages"})
        for table, column in (
            ("questions", "target_chapter_json"), ("generation_batches", "chapter_delivery_json"),
            ("chat_messages", "chapter_delivery_json"), ("documents", "chapter_contents_json"),
            ("chat_sessions", "context_summary_json"), ("chat_messages", "context_reply_to_id"),
            ("chat_messages", "mode"), ("chat_messages", "data_receipt_json"),
        ):
            assert any(
                item["name"] == column and item["nullable"]
                for item in inspector.get_columns(table)
            )
        with engine.connect() as connection:
            assert connection.execute(text(
                "SELECT version_num FROM alembic_version"
            )).scalars().all() == ["usage20261217"]
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
            assert connection.scalar(text(
                "SELECT COUNT(*) FROM ops_runs WHERE model_diagnostic IS NOT NULL"
            )) == 0
            for table, rows in preserved.items():
                assert connection.execute(select(table)).all() == rows
            if previous != "base":
                assert connection.execute(text(
                    "SELECT account,display_name FROM users WHERE id='legacy'"
                )).one() == ("synthetic", "合成账号")
                expected_url = "https://model.invalid" if previous == "r3e4f5a67890" else None
                assert connection.execute(text(
                    "SELECT deepseek_base_url FROM user_model_settings WHERE user_id='legacy'"
                )).scalar_one() == expected_url
            if previous in {"q2d3e4f56789", "u6b7c8d90123"}:
                assert connection.execute(text(
                    "SELECT status,user_message_id,input_json,error_json,retry_of "
                    "FROM chat_requests WHERE session_id='s' AND request_id='r'"
                )).one() == ("completed", None, None, None, None)
                expected_preview = '{"version": 2}' if previous == "u6b7c8d90123" else None
                assert connection.execute(text(
                    "SELECT question_revision_json,pending_user_message_id "
                    "FROM chat_sessions WHERE id='s'"
                )).one() == (expected_preview, None)
            if previous == "u6b7c8d90123":
                assert connection.execute(text(
                    "SELECT content,question_revision_json FROM chat_messages WHERE id='m'"
                )).one() == ("revised", '{"version": 1}')
            if previous == "j5f6g7h8i900":
                assert connection.execute(text(
                    "SELECT model,encrypted_key FROM platform_llm_settings WHERE id=1"
                )).one() == (
                    "synthetic-model", "synthetic-ciphertext-not-a-real-credential",
                )
    finally:
        engine.dispose()
