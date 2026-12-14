"""真实 SDK 运行器上的闲聊、意图终止工具、故障与取消回归。"""
import pytest

from app.models import ChatMessage
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import chat_flow, intent, memory
from conftest import create_bank, upload_markdown


def _route(name, confidence, reply):
    return {"intent": name, "confidence": confidence, "slots": None, "need_confirm": False,
            "reason": "根据上下文判断", "reply": reply}


@pytest.mark.parametrize("name,confidence", [("smalltalk", "high"), ("unknown", "low")])
def test_conversation_uses_one_model_request_per_turn(client, teacher, db, sdk_model, name, confidence):
    sdk_model.on_tool("record_intent", lambda _: _route(name, confidence, "你刚才说了你好。"))
    bank = create_bank(client, teacher)
    doc = upload_markdown(client, teacher, bank["id"])
    client.put("/api/users/me/model-settings", headers=teacher,
               json={"deepseek_api_key": "fake-chat-test"})
    session = client.post("/api/chat/sessions", headers=teacher,
                          json={"bank_id": bank["id"], "document_id": doc["document_id"]}).json()
    url = f"/api/chat/sessions/{session['session_id']}/messages"
    greeting = client.post(url, json={"message": "你好"}, headers=teacher)
    assert greeting.status_code == 200, greeting.text
    assert greeting.json()["reply"] == "你好。"
    turn = db.query(ChatMessage).filter_by(session_id=session["session_id"])
    turn.update({ChatMessage.created_at: turn.filter_by(role="user").one().created_at})
    db.commit()
    response = client.post(url, json={"message": "我刚才说了什么？"}, headers=teacher)
    assert response.status_code == 200, response.text
    data = response.json()
    assert (data["kind"], data["reply"], data["questions"]) == ("reply", "你刚才说了你好。", [])
    assert data["confirm"] is None and data["batch_id"] is None
    assert [call.tools for call in sdk_model.calls] == [(), ("record_intent",)]
    assert [(m["role"], m["content"]) for m in sdk_model.calls[1].input] == [
        ("user", "你好"), ("assistant", greeting.json()["reply"]), ("user", "我刚才说了什么？"),
    ]


def test_invalid_intent_tool_arguments_resume_current_mode(sdk_model):
    sdk_model.on_tool("record_intent", lambda _: _route("invalid", "high", ""))
    detected = intent.detect_intent("再帮我看看", "qa")
    assert detected["intent"] == "qa" and not detected["need_confirm"]
    assert len(sdk_model.calls) == 1


@pytest.mark.parametrize("stage", ["intent", "smalltalk"])
def test_cancel_during_sdk_request_propagates(sdk_model, stage):
    def check():
        if sdk_model.calls:
            raise GenerationCanceled

    with pytest.raises(GenerationCanceled):
        if stage == "intent":
            intent.detect_intent("随便聊聊吧", "generate", cancel_check=check)
        else:
            memory.answer_casually("generate", "数学", [], "你好", cancel_check=check)
    assert len(sdk_model.calls) == 1


def test_review_with_refill_trims_to_requested_quota():
    """补齐轮次用尽后按题型配额截断：总量与分布都不超过请求。"""
    from app.schemas.question import Difficulty, GenerateParams, Question, QuestionType, TypeCount
    from app.services.question_review import ReviewStats

    params = GenerateParams(
        kb_id="kb", doc_id="doc",
        types=[TypeCount(type=QuestionType.single, count=35),
               TypeCount(type=QuestionType.blank, count=10),
               TypeCount(type=QuestionType.compute, count=15)],
        difficulty=Difficulty.low, scope="行列式",
    )

    def q(stem, qtype):
        return Question(
            id=stem[:6], type=qtype, difficulty=Difficulty.low,
            stem=stem, answer="A", analysis="解析",
        )

    # 模拟三轮审核累计 61+19+28 = 108（超出请求 60）
    first_pool = ([q(f"单选{i}", QuestionType.single) for i in range(61)]
                  + [q(f"填空{i}", QuestionType.blank) for i in range(19)]
                  + [q(f"计算{i}", QuestionType.compute) for i in range(28)])
    calls = []

    def review_fn(candidates, refill_params, stems):
        calls.append(list(candidates))
        return list(candidates), ReviewStats()

    accepted, _, groups = chat_flow.review_with_refill(
        first_pool, params, 60, [], review_fn, lambda *a, **kw: [],
    )
    assert all(group.missing == 0 for group in groups)
    assert len(accepted) == 60
    dist = {}
    for item in accepted:
        dist[item.type.value] = dist.get(item.type.value, 0) + 1
    assert dist == {"single": 35, "blank": 10, "compute": 15}
    assert len(calls) == 1  # 首轮已达配额上界，不再触发补齐
