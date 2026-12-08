"""Frozen per-record changes and receipts stay bound to their original data task."""

from datetime import timedelta

import pytest

from app.errors import AppError
from app.models import ChatApproval, ChatMessage, ChatSession, Favorite, FavoriteGroup, Paper, User
from app.models.base import utcnow
from app.services.rag import data_agent, data_approvals
from conftest import make_questions


def test_explicit_targets_freeze_distinct_names_and_original_task(client, db):
    user = db.query(User).filter_by(account="teacher").one()
    session = ChatSession(id="target-session", user_id=user.id,
                          bank_id="test-bank", document_id="test-doc", run_id="original-task")
    papers = [Paper(id=f"target-{i}", owner_id=user.id, name=f"旧名{i}", closed=True)
              for i in range(2)]
    db.add_all([session, *papers])
    db.commit()
    targets = [{"id": p.id, "expected_name": p.name,
                "version": data_approvals.record_version(p), "new_name": f"新名{i}"}
               for i, p in enumerate(papers)]
    result = data_agent.prepare_target_change(
        db, user, session.id, "original-task", "rename_paper", targets,
    )
    preview = result["confirm"]
    assert preview["targets"] == targets
    assert preview["task_id"] == "original-task" and preview["session_id"] == session.id
    assert preview["expires_at"]
    assert [p.name for p in papers] == ["旧名0", "旧名1"]
    data_approvals.publish_preview(db, preview["id"], session.id, user.id)
    db.commit()
    pending = data_agent.read_receipt(db, user, session.id, preview["id"])
    assert pending["done"] is False and pending["accepted"] is None
    assert pending["targets"] == targets
    receipt = data_agent.decide_operation(db, user, preview["id"], True, session_id=session.id)
    assert receipt.task_id == "original-task" and receipt.confirm_id == preview["id"]
    assert [t.model_dump() for t in receipt.targets] == targets
    db.expire_all()
    assert [db.get(Paper, p.id).name for p in papers] == ["新名0", "新名1"]
    reread = data_approvals.read_receipt(db, user, session.id, preview["id"])
    assert reread["accepted"] is True and reread["task_id"] == "original-task"
    assert reread["targets"] == targets


@pytest.mark.parametrize("change", ["name", "version", "owner"])
def test_any_changed_target_rejects_whole_batch(client, db, change):
    user = db.query(User).filter_by(account="teacher").one()
    other = db.query(User).filter_by(account="student").one()
    session = ChatSession(id="conflict-session", user_id=user.id,
                          bank_id="test-bank", document_id="test-doc")
    rows = [Paper(id=f"conflict-{i}", owner_id=user.id, name=f"原名{i}") for i in range(2)]
    db.add_all([session, *rows])
    db.commit()
    targets = [{"id": row.id, "expected_name": row.name,
                "version": data_approvals.record_version(row), "new_name": f"新名{i}"}
               for i, row in enumerate(rows)]
    preview = data_agent.prepare_target_change(
        db, user, session.id, "original-task", "rename_paper", targets,
    )["confirm"]
    data_approvals.publish_preview(db, preview["id"], session.id, user.id)
    db.commit()
    if change == "name":
        rows[-1].name = "外部修改"
    elif change == "version":
        rows[-1].updated_at = utcnow() + timedelta(seconds=1)
    else:
        rows[-1].owner_id = other.id
    db.commit()
    with pytest.raises(AppError) as error:
        data_agent.decide_operation(db, user, preview["id"], True, session_id=session.id)
    assert error.value.code == "DATA_TARGET_CONFLICT" and error.value.status_code == 409
    db.commit()
    assert db.get(Paper, rows[0].id).name == "原名0"
    assert db.get(ChatApproval, preview["id"]).status == "pending"
    assert db.query(ChatMessage).count() == 0


def test_duplicate_targets_do_not_create_approval(client, db):
    user = db.query(User).filter_by(account="teacher").one()
    result = data_agent.prepare_target_change(db, user, "session", "task", "rename_paper", [
        {"id": "same", "expected_name": "原名", "version": "v1", "new_name": name}
        for name in ("新名1", "新名2")
    ])
    assert "confirm" not in result and result["done"] is False
    assert not db.info.get("approval_drafts")


def test_rejected_receipt_keeps_original_task_and_checks_session_owner(client, db):
    user = db.query(User).filter_by(account="teacher").one()
    other = db.query(User).filter_by(account="student").one()
    session = ChatSession(id="receipt-session", user_id=user.id,
                          bank_id="test-bank", document_id="test-doc")
    paper = Paper(id="receipt-paper", owner_id=user.id, name="原名")
    db.add_all([session, paper])
    db.commit()
    targets = [{"id": paper.id, "expected_name": paper.name,
                "version": data_approvals.record_version(paper), "new_name": "新名"}]
    preview = data_agent.prepare_target_change(
        db, user, session.id, "original-task", "rename_paper", targets,
    )["confirm"]
    data_approvals.publish_preview(db, preview["id"], session.id, user.id)
    db.commit()
    with pytest.raises(AppError) as forbidden:
        data_agent.read_receipt(db, other, session.id, preview["id"])
    assert forbidden.value.status_code == 403
    first = data_agent.decide_operation(db, user, preview["id"], False, session_id=session.id)
    session.run_id = "unrelated-task"
    db.get(ChatApproval, preview["id"]).expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    replay = data_agent.decide_operation(db, user, preview["id"], True, session_id=session.id)
    assert replay == first
    receipt = data_agent.read_receipt(db, user, session.id, preview["id"])
    assert receipt["task_id"] == "original-task" and receipt["status"] == "rejected"
    assert receipt["accepted"] is False and receipt["done"] is True
    assert paper.name == "原名" and db.query(ChatMessage).count() == 2


def test_selected_favorite_freezes_expected_content_without_deleting_question(client, db):
    user = db.query(User).filter_by(account="teacher").one()
    session = ChatSession(id="favorite-session", user_id=user.id,
                          bank_id="test-bank", document_id="test-doc")
    question_id = make_questions(db, user.id, [("single", "A", 5)])[0]
    group = FavoriteGroup(id="frozen-group", user_id=user.id, name="收藏组")
    db.add_all([session, group])
    db.flush()
    favorite = Favorite(id="frozen-favorite", user_id=user.id,
                        question_id=question_id, group_id=group.id)
    db.add(favorite)
    db.commit()
    result = data_agent.prepare_target_change(
        db, user, session.id, "favorite-task", "remove_favorite",
        [{"id": favorite.id, "version": data_approvals.record_version(favorite)}],
    )
    assert "confirm" in result, result
    preview = result["confirm"]
    assert preview["targets"][0]["expected_name"]
    data_approvals.publish_preview(db, preview["id"], session.id, user.id)
    db.commit()
    receipt = data_agent.decide_operation(db, user, preview["id"], True, session_id=session.id)
    assert receipt.accepted and receipt.task_id == "favorite-task"
    assert db.query(Favorite).count() == 0
    from app.models import Question
    assert db.get(Question, question_id) is not None
    assert db.get(FavoriteGroup, group.id) is not None


@pytest.mark.parametrize("operation,label", [
    ("remove_record", "移除组卷记录"), ("delete_paper", "整卷删除"),
])
def test_per_target_paper_preview_preserves_operation_and_historical_impact(
    client, db, operation, label,
):
    user = db.query(User).filter_by(account="teacher").one()
    session = ChatSession(id="impact-session", user_id=user.id,
                          bank_id="test-bank", document_id="test-doc")
    paper = Paper(id="impact-paper", owner_id=user.id, name="历史试卷", closed=True)
    db.add_all([session, paper])
    db.commit()
    result = data_agent.prepare_target_change(db, user, session.id, "impact-task", operation, [{
        "id": paper.id, "expected_name": paper.name, "version": data_approvals.record_version(paper),
    }])
    assert result["confirm"]["operation"] == operation
    assert label in result["confirm"]["explanation"] and label in result["reply"]
    assert "历史" in result["confirm"]["explanation"]
    data_approvals.publish_preview(db, result["confirm"]["id"], session.id, user.id)
    db.commit()
    receipt = data_agent.read_receipt(db, user, session.id, result["confirm"]["id"])
    assert receipt["operation"] == operation and label in receipt["explanation"]
