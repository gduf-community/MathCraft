"""在服务层回归中模拟聊天轮次发布预览。"""
from sqlalchemy.orm import Session

from app.models import ChatSession, User
from app.services.rag import data_agent, data_approvals

SESSION_ID = "test-data-approval-session"


def published_preview(db: Session, user: User, plan: dict) -> dict:
    """Execute a data plan and publish its preview as a completed chat turn would."""
    if db.get(ChatSession, SESSION_ID) is None:
        db.add(ChatSession(id=SESSION_ID, user_id=user.id, bank_id="test-bank", document_id="test-doc"))
        db.flush()
    result = data_agent.execute_data_plan(db, user, plan, session_id=SESSION_ID)
    data_approvals.publish_preview(db, result["confirm"]["id"], SESSION_ID, user.id)
    db.commit()
    return result
