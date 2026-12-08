"""Pending strategy approvals survive clarification without being published early."""

from uuid import uuid4

import pytest

from app.schemas.question import Question
from app.services import question_review
from app.services.question_review import ReviewStats
from app.services.rag import question_gen
from sdk_model_support import question_strategy_state
from test_chat_modes import chat_context as chat_context


@pytest.mark.parametrize("changed", [False, True])
def test_strategy_clarification_resumes_approved_partial_or_rechecks_changed_requirements(
    client, teacher, chat_context, sdk_model, monkeypatch, changed,
):
    _, _, session_id, _ = chat_context
    turn = 0
    generated = []
    reviewed = []
    sdk_model.on_tool("request_questions", lambda _: {"requirements": (
        {"source_mode": "new", "scope": "导数", "difficulty": "中",
         "types": [{"type": "blank", "count": 2}]} if turn == 0 else
        {"scope": "积分"} if changed else {}
    )})

    def decide(call):
        state = question_strategy_state(call)
        if turn == 0 and state["approved"]:
            return {"decision": {"action": "clarify", "question": "请确认是否继续补足"}}
        return {"decision": {"action": "generate", "kind": "blank", "difficulty": "中",
                             "source_mode": "new", "count": state["missing"]}} if state["missing"] else {
            "decision": {"action": "deliver"},
        }

    sdk_model.on_tool("question_strategy_step", decide)

    def generate(params, *_args, **_kwargs):
        count = params.types[0].count
        generated.append((params.scope, count))
        return [Question(
            id=f"pending-{turn}-{i}", type="blank", stem=f"计算{turn * 10 + i}+3",
            answer=str(turn * 10 + i + 3), analysis="两数相加", classification="innovative",
        ) for i in range(1 if turn == 0 else count)]

    def review(_db, _user, pool, params, *_args, **_kwargs):
        reviewed.append((params.scope, [q.id for q in pool]))
        return [q for q in pool if not (changed and turn == 1 and q.id == "pending-0-0")], ReviewStats()

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    monkeypatch.setattr(question_review, "review_questions", review)
    url = f"/api/chat/sessions/{session_id}/messages"
    first = client.post(url, headers=teacher, json={
        "request_id": str(uuid4()), "message": "出两道中难导数填空题，全新命题",
    })
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["delivery_status"] == "waiting_input" and body["questions"] == []
    saved = body["slot_state"]
    assert saved.get("pending_question_batch", {}).get("signature")
    turn = 1
    second = client.post(url, headers=teacher, json={
        "request_id": str(uuid4()), "message": "范围改成积分" if changed else "继续补足",
    })
    assert second.status_code == 200, second.text
    result = second.json()
    assert result["done"] and len(result["questions"]) == 2
    assert "pending_question_batch" not in result["slot_state"]
    assert generated == [("导数", 2), ("积分" if changed else "导数", 2 if changed else 1)]
    if changed:
        assert ("积分", ["pending-0-0"]) in reviewed
        assert all(q["stem"] != "计算0+3" for q in result["questions"])
    else:
        assert reviewed == [("导数", ["pending-0-0"]), ("导数", ["pending-1-0"])]
