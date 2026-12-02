"""在服务层回归中模拟聊天轮次发布预览。"""
from app.models import ChatSession
from app.services.rag import data_agent, data_approvals

SESSION_ID = "test-data-approval-session"


def published_preview(db, user, message, api_key):
    if db.get(ChatSession, SESSION_ID) is None:
        db.add(ChatSession(id=SESSION_ID, user_id=user.id, bank_id="test-bank", document_id="test-doc"))
        db.flush()
    result = data_agent.run_data_request(db, user, message, api_key, session_id=SESSION_ID)
    data_approvals.publish_preview(db, result["confirm"]["id"], SESSION_ID, user.id)
    db.commit()
    return result


def stub_data_model(monkeypatch, dsl):
    """给定确定的模型计划，通过真实会话和数据服务生成预览。"""
    from dataclasses import replace

    from app.api import chat

    get_skill = chat.get_skill

    def run(ctx):
        return data_agent.run_data_request(
            ctx.db, ctx.user, ctx.message, ctx.api_key, session_id=ctx.session.id,
        )

    skill = replace(get_skill("data"), run=run)
    monkeypatch.setattr(data_agent, "chat_json", lambda *args, **kwargs: dsl)
    monkeypatch.setattr(chat, "get_skill", lambda mode: skill if mode == "data" else get_skill(mode))
