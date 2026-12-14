"""认领故障、认证撤销、结果失效与旧版本恢复的行为回归。"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.api import chat
from app.config import settings
from app.db import SessionLocal
from app.models import ChatSession, User
from app.services import cache
from app.services.rag import hyde
from test_chat_modes import PNG
from test_generation_acid import resources, session_for


def test_chat_rechecks_original_auth_version_before_starting_model(
    client, teacher, db, monkeypatch,
):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    original = chat.get_effective_deepseek_key

    def revoke(session, user_id):
        key = original(session, user_id)
        session.rollback()
        with SessionLocal() as other:
            other.get(User, user_id).auth_version += 1
            other.commit()
        return key

    detect = Mock()
    monkeypatch.setattr(chat, "get_effective_deepseek_key", revoke)
    monkeypatch.setattr(chat, "detect_intent", detect)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "继续出题"})
    assert response.status_code == 401, response.text
    detect.assert_not_called()
    db.expire_all()
    assert db.get(ChatSession, session_id).run_status == "idle"


def test_chat_with_existing_scope_never_calls_hyde(client, teacher, db, monkeypatch):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    s = db.get(ChatSession, session_id)
    s.mode, s.slot_state_json = "generate", json.dumps({"scope": "导数"})
    db.commit()

    def forbidden_hyde(*args, **kwargs):
        pytest.fail("对话链路不得调用 HyDE")

    monkeypatch.setattr(hyde, "generate_hyde", forbidden_hyde)
    seen = []

    def run(ctx):
        seen.append(ctx.hyde_text)
        return {"reply": "完成", "done": True}

    monkeypatch.setattr(chat, "get_skill", lambda mode: SimpleNamespace(run=run))
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "generate", "confidence": "high",
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "继续"})
    assert response.status_code == 200, response.text
    assert seen == [None]


def test_legacy_pending_chat_requires_explicit_resend_and_ignores_redis(
    client, teacher, db, monkeypatch,
):
    _, body = resources(client, teacher, db)
    session_id = session_for(client, teacher, body)
    s = db.get(ChatSession, session_id)
    s.run_status = "interrupted"
    s.run_stage = "服务已升级，旧待续需求请重新发送文字和图片"
    db.commit()
    # 与旧 HEAD 一致的待续字段名，尤其是 pending_images 而非 *_json。
    cache.get_redis().hset(chat._slot_key(session_id), mapping={
        "mode": "generate", "slot_state": "{}", "pending_message": "旧请求",
        "pending_images": json.dumps([PNG]),
    })
    detect = Mock()
    monkeypatch.setattr(chat, "detect_intent", detect)
    progress = client.get(f"/api/chat/sessions/{session_id}/progress", headers=teacher)
    assert progress.status_code == 200
    assert "重新" in progress.json()["stage"]
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "切换", "mode": "qa", "switch_only": True})
    assert response.status_code == 200, response.text
    assert "重新" in response.json()["reply"] and "图片" in response.json()["reply"]
    detect.assert_not_called()
    db.expire_all()
    assert db.get(ChatSession, session_id).pending_message is None


@pytest.fixture
def historical_database(tmp_path, monkeypatch):
    """在 conftest 的禁网、假配置上下文中执行真实迁移，不创建子进程。"""
    database = tmp_path / "legacy.sqlite"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{database.as_posix()}")
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    command.upgrade(config, "i4d5e6f7a890")
    historical = create_engine(settings.database_url)
    with historical.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id,account,password_hash,role,identity,display_name,status,"
            "created_at,updated_at) VALUES ('u','fake','fake','teacher','教师','合成教师',"
            "'active','2026-01-01','2026-01-01')",
        ))
        conn.execute(text(
            "INSERT INTO chat_sessions (id,user_id,bank_id,document_id,slot_state_json,"
            "created_at,updated_at) VALUES ('s','u','b','d','{\"scope\":\"导数\"}',"
            "'2026-01-01','2026-01-01')",
        ))
    yield config, historical
    historical.dispose()


def test_upgrade_marks_old_chat_interrupted_and_keeps_sql_slots(historical_database):
    config, historical = historical_database
    command.upgrade(config, "j5e6f7a8b901")
    with historical.connect() as conn:
        row = conn.execute(text(
            "SELECT slot_state_json,run_status,run_stage,pending_message,run_id FROM chat_sessions",
        )).one()
        assert json.loads(row[0]) == {"scope": "导数"}
        assert row[1] == "interrupted"
        assert "重新" in row[2] and "图片" in row[2]
        assert row[3:] == (None, None)
        assert conn.execute(text("SELECT COUNT(*) FROM generation_tasks")).scalar() == 0


@pytest.mark.parametrize("field,value", [
    ("mode", "qa"), ("pending_message", "待续需求"), ("pending_images_json", '["fake-image"]'),
    ("run_id", "run-old"), ("canceled_run_id", "run-canceled"), ("run_status", "running"),
    ("run_progress", 12), ("run_stage", "待恢复"),
])
def test_downgrade_refuses_chat_state_loss_before_dropping_any_schema(
    historical_database, field, value,
):
    config, historical = historical_database
    command.upgrade(config, "j5e6f7a8b901")
    with historical.begin() as conn:
        conn.execute(text("UPDATE chat_sessions SET run_status='idle',run_stage=''"))
        conn.execute(text(f"UPDATE chat_sessions SET {field}=:value"), {"value": value})
    with pytest.raises(RuntimeError, match="拒绝有损降级"):
        command.downgrade(config, "i4d5e6f7a890")
    with historical.connect() as conn:
        assert conn.execute(text(f"SELECT {field} FROM chat_sessions")).scalar() == value
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "j5e6f7a8b901"
        assert "generation_tasks" in inspect(conn).get_table_names()


def test_downgrade_without_new_chat_state_preserves_old_sql_slots(historical_database):
    config, historical = historical_database
    command.upgrade(config, "j5e6f7a8b901")
    with historical.begin() as conn:
        # 管理员已确认升级提示，不存在运行、模式或待续需求时可回退。
        conn.execute(text("UPDATE chat_sessions SET run_status='idle',run_stage=''"))
    command.downgrade(config, "i4d5e6f7a890")
    with historical.connect() as conn:
        assert json.loads(conn.execute(text("SELECT slot_state_json FROM chat_sessions")).scalar()) == {
            "scope": "导数",
        }
