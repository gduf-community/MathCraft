"""从教师的聊天消息到题库批次，核对创新题的分组交付。"""

from collections import Counter

from conftest import create_bank
from sdk_model_support import question_strategy_state


def test_one_chat_message_persists_each_creative_quota(client, teacher, sdk_model) -> None:
    """一条消息申请两道中等单选和一道高难计算，按返回的批次独立回读。"""
    bank = create_bank(client, teacher)
    textbook = "# 导数\n\n## 计算题\n\n1. 求曲线 $y=x^2+3x$ 在 $x=1$ 处的切线斜率。\n"
    upload = client.post(
        f"/api/banks/{bank['id']}/documents", headers=teacher,
        files={"file": ("导数例题.md", textbook.encode(), "text/markdown")},
    )
    assert upload.status_code == 202, upload.text
    settings = client.put("/api/users/me/model-settings", headers=teacher,
                          json={"deepseek_api_key": "fake-key-for-chat-quota-test"})
    assert settings.is_success, settings.text
    session = client.post("/api/chat/sessions", headers=teacher, json={
        "bank_id": bank["id"], "document_id": upload.json()["document_id"],
    })
    assert session.status_code == 201, session.text
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "source_mode": "new", "scope": "导数", "types": [
            {"type": "single", "difficulty": "中", "count": 2},
            {"type": "compute", "difficulty": "高", "count": 1},
        ],
    }})
    response = client.post(
        f"/api/chat/sessions/{session.json()['session_id']}/messages", headers=teacher,
        json={"mode": "generate", "message": "参考导数例题，出2道中等单选和1道高难计算，全部创新。"},
    )
    assert response.status_code == 200, response.text
    delivery = response.json()
    assert delivery["done"] and delivery["batch_id"], delivery["reply"]
    strategy_calls = [call for call in sdk_model.calls if "question_strategy_step" in call.tools]
    assert strategy_calls
    initial = question_strategy_state(strategy_calls[0])
    assert initial["approved"] == [] and initial["missing"] == initial["requested"] == 3
    assert Counter((group["type"], group["difficulty"], group["missing"])
                   for group in initial["groups"]) == {
        ("single", "中", 2): 1, ("compute", "高", 1): 1,
    }
    assert initial["task"]["allowed_sources"] == ["new"]
    assert initial["task"]["scope"] == "导数"

    stored = client.get("/api/questions", headers=teacher, params={"batch_id": delivery["batch_id"]})
    assert stored.status_code == 200, stored.text
    batch = stored.json()
    assert batch["total"] == 3
    rows = batch["items"]
    assert Counter((q["type"], q["difficulty"]) for q in rows) == {
        ("single", "中"): 2, ("compute", "高"): 1,
    }
    assert all(q["classification"] == "innovative" for q in rows)
    assert Counter(q["id"] for q in rows) == Counter(q["id"] for q in delivery["questions"])
