"""对话出题会话测试。"""
from time import monotonic, sleep

import pytest

from app.services.rag.question_gen import generate_questions as nominate_from_material
from conftest import create_bank, upload_markdown
from test_generation_runs import resources as resources


def _setup(client, teacher):
    bank = create_bank(client, teacher)
    doc = upload_markdown(client, teacher, bank["id"])
    client.put(
        "/api/users/me/model-settings",
        json={"deepseek_api_key": "sk-test-deepseek"},
        headers=teacher,
    )
    return bank, doc


def test_create_and_delete_chat_session(client, teacher):
    bank, doc = _setup(client, teacher)
    resp = client.post(
        "/api/chat/sessions",
        json={"bank_id": bank["id"], "document_id": doc["document_id"]},
        headers=teacher,
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["session_id"]
    assert resp.json()["welcome"]

    detail = client.get(f"/api/chat/sessions/{session_id}", headers=teacher).json()
    assert detail["messages"] == []

    assert client.delete(f"/api/chat/sessions/{session_id}", headers=teacher).status_code == 204
    assert client.get(f"/api/chat/sessions/{session_id}", headers=teacher).status_code == 404


@pytest.mark.parametrize(
    ("mode", "expected_mode"),
    [
        (None, "generate"),
        ("invalid", "generate"),
        ("generate", "generate"),
        ("creative", "creative"),
        ("qa", "qa"),
        ("data", "data"),
    ],
)
def test_history_returns_mode_without_changing_slots(
    client, teacher, db, resources, mode: str | None, expected_mode: str,
) -> None:
    """列表和详情返回相同的模式，读取操作保留持久化会话状态。"""
    from app.models import ChatSession

    row = db.get(ChatSession, resources["session_id"])
    assert row is not None
    row.mode = mode
    row.slot_state_json = '{"scope":"导数","difficulty":"高"}'
    db.commit()

    response = client.get("/api/chat/sessions", headers=teacher)
    assert response.status_code == 200, response.text
    by_id = {item["session_id"]: item for item in response.json()["items"]}
    assert by_id[row.id]["mode"] == expected_mode

    response = client.get(f"/api/chat/sessions/{row.id}", headers=teacher)
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == expected_mode
    db.refresh(row)
    assert row.mode == mode
    assert row.slot_state_json == '{"scope":"导数","difficulty":"高"}'


def test_history_orders_a_turn_when_message_timestamps_match(client, teacher, db):
    from app.models import ChatMessage
    from app.models.base import utcnow

    bank, doc = _setup(client, teacher)
    session_id = client.post(
        "/api/chat/sessions", json={"bank_id": bank["id"], "document_id": doc["document_id"]},
        headers=teacher,
    ).json()["session_id"]
    timestamp = utcnow()
    for message_id, role in [("msg_z", "user"), ("msg_a", "assistant")]:
        db.add(ChatMessage(id=message_id, session_id=session_id, role=role,
                           content=role, created_at=timestamp))
    db.commit()
    response = client.get(f"/api/chat/sessions/{session_id}", headers=teacher)
    assert response.status_code == 200
    assert [message["role"] for message in response.json()["messages"]] == ["user", "assistant"]


@pytest.fixture
def variant_session(client, teacher, db, monkeypatch):
    """为连续出题提供同范围、可定位的计算题和选择题母题。"""
    from app.models import Document
    from app.models.bank import DocumentChunk
    from app.services.rag import question_gen

    bank, doc = _setup(client, teacher)
    doc_id = doc["document_id"]

    version = "variant-exercises-v1"
    db.get_one(Document, doc_id).original_version = version
    text = ("# 导数\n## 计算题\n1. 求函数 $f(x)=x^2$ 的导数。\n"
            "## 单项选择题\n2. 选择函数 $f(x)=x^2$ 的导数。\n"
            "A. $2x$ B. $x$ C. $2$ D. $0$")
    db.add(DocumentChunk(
        id="derivative-exercises", bank_id=bank["id"], document_id=doc_id,
        source_version=version, has_original=True, has_simplified=False,
        chunk_index=0, chunk_type="question", section="导数", page=1, paragraph=1,
        text=text, tokens="导数 计算题 单项选择题", char_count=len(text),
    ))
    db.commit()
    monkeypatch.setattr(question_gen, "is_source_variant", lambda q, parent, *_: q.type == parent.kind)
    response = client.post(
        "/api/chat/sessions", headers=teacher, json={"bank_id": bank["id"], "document_id": doc_id},
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def test_chat_message_generates_questions(client, teacher, variant_session):
    session_id = variant_session
    resp = client.post(
        f"/api/chat/sessions/{session_id}/messages",
        json={"message": "帮我出 2 道选择题，范围是导数，改数据，中等难度", "existing_stems": []},
        headers=teacher,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["done"] is True
    assert len(data["questions"]) == 2
    assert all(q["classification"] == "variant" for q in data["questions"])
    assert data["batch_id"].startswith("batch_")
    # 任务交付即清题型数量槽位：难度与范围保留作语境，types 不残留到下一轮
    assert data["slot_state"]["types"] == []
    assert data["slot_state"]["difficulty"] == "中"
    assert data["slot_state"]["scope"] == "导数"

    detail = client.get(f"/api/chat/sessions/{session_id}", headers=teacher).json()
    assert len(detail["messages"]) == 2
    assert detail["messages"][0]["role"] == "user"
    assert detail["messages"][1]["role"] == "assistant"
    assert detail["messages"][1]["batch_id"] == data["batch_id"]

    persisted = client.get(f"/api/questions?batch_id={data['batch_id']}", headers=teacher).json()
    assert persisted["total"] == 2
    assert len(persisted["items"]) == 2
    assert persisted["items"][0]["type"] == "single"
    assert persisted["items"][0]["knowledge_point"] == "导数"


def test_external_trace_binds_next_generation_after_smalltalk(
    client, teacher, variant_session, monkeypatch,
):
    """A watcher can read the delivered IDs across a real chat turn with stubbed models."""
    pytest.importorskip("deepeval")
    session = f"/api/chat/sessions/{variant_session}"
    armed = client.post(f"{session}/question-traces", headers=teacher)
    assert armed.status_code in (200, 201), armed.text
    url = f"/api/question-traces/{armed.json()['trace_id']}"
    with monkeypatch.context() as patch:
        patch.setattr("app.api.chat.detect_intent", lambda *args, **kwargs: {
            "intent": "smalltalk", "confidence": "high", "reply": "你好",
        })
        chat = client.post(f"{session}/messages", json={"message": "你好"}, headers=teacher)
        assert chat.status_code == 200, chat.text
    assert client.get(url, headers=teacher).json()["status"] == "armed"

    response = client.post(
        f"{session}/messages", headers=teacher,
        json={"message": "帮我出 2 道选择题，范围是导数，改数据，中等难度"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(result["questions"]) == 2
    deadline = monotonic() + 5
    snapshot = client.get(url, headers=teacher).json()
    while snapshot["status"] == "running" and monotonic() < deadline:
        sleep(0.02)
        snapshot = client.get(url, headers=teacher).json()
    assert snapshot["status"] == "completed" and snapshot["run_id"]
    spans = snapshot["spans"]
    commit = next(span for span in spans if span["name"] == "delivery.commit")
    assert commit["details"]["batch_id"] == result["batch_id"]
    assert {span["details"]["question_id"] for span in spans
            if span["name"] == "delivery.question"} == {q["id"] for q in result["questions"]}


def test_delivered_round_clears_type_slots_for_next_request(
    client, teacher, variant_session, monkeypatch, sdk_model,
):
    """已交付任务的题型数量槽位在交付时清空：换题型的下一轮严格按新数量出题。

    回归背景：旧实现里 compute:5 残留在槽位中，下一轮请求 12 道选择题时
    merge 把两个题型累加，实际生成 5+12=17 道。
    """
    url = f"/api/chat/sessions/{variant_session}/messages"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "compute", "count": 2}], "scope": "导数", "difficulty": "中", "source_mode": "variant_data",
    }})
    resp = client.post(
        url,
        json={"message": "改数据出 2 道计算题，范围是导数，中等难度", "existing_stems": []},
        headers=teacher,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["done"] is True

    assert resp.json()["slot_state"]["types"] == []
    assert [q["type"] for q in resp.json()["questions"]] == ["compute"] * 2
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "single", "count": 3}], "difficulty": "低",
    }})
    resp = client.post(
        url,
        json={"message": "帮我生成 3 道选择题，难度低", "existing_stems": []},
        headers=teacher,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["done"] is True
    # 第二轮只包含新请求的题型数量，旧任务题型不再累加
    assert [q["type"] for q in data["questions"]] == ["single"] * 3


def test_unknown_intent_gets_conversational_reply(client, teacher, variant_session, sdk_model):
    """回顾刚交付的任务时，一次意图调用带入历史并直接返回自然语言回复。"""
    url = f"/api/chat/sessions/{variant_session}/messages"
    message = "改数据出 2 道计算题，范围是导数，中等难度"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "compute", "count": 2}], "scope": "导数", "difficulty": "中", "source_mode": "variant_data",
    }})
    first = client.post(url, json={"message": message}, headers=teacher)
    assert first.status_code == 200, first.text
    delivered = first.json()
    assert delivered["done"] and [q["type"] for q in delivered["questions"]] == ["compute"] * 2

    followup = "我刚刚说了什么"
    reply = "你刚才让我生成 2 道中等难度的导数计算题。"
    sdk_model.on_tool("record_intent", lambda _: {
        "intent": "unknown", "confidence": "low", "need_confirm": True,
        "slots": None, "reason": "用户回顾上一轮请求", "reply": reply,
    })
    previous_calls = len(sdk_model.calls)
    resp = client.post(url, json={"message": followup}, headers=teacher)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert not data["done"] and data["kind"] == "reply" and data["reply"] == reply
    assert data["questions"] == [] and data["batch_id"] is None
    call, = sdk_model.calls[previous_calls:]
    assert call.tools == ("record_intent",) and "「出题」模式" in call.instructions
    assert [(item["role"], item["content"]) for item in call.input] == [
        ("user", message), ("assistant", delivered["reply"]), ("user", followup),
    ]


def test_chat_requires_membership(client, teacher, student):
    bank, doc = _setup(client, teacher)
    resp = client.post(
        "/api/chat/sessions",
        json={"bank_id": bank["id"], "document_id": doc["document_id"]},
        headers=student,
    )
    assert resp.status_code == 404


def test_chat_requires_deepseek_key(client, teacher, student):
    bank, doc = _setup(client, teacher)
    assert client.post(f"/api/banks/{bank['id']}/members",
                       json={"account": "student", "role": "readonly"},
                       headers=teacher).status_code == 201
    session = client.post(
        "/api/chat/sessions",
        json={"bank_id": bank["id"], "document_id": doc["document_id"]},
        headers=student,
    )
    assert session.status_code == 201
    session_id = session.json()["session_id"]

    resp = client.post(
        f"/api/chat/sessions/{session_id}/messages",
        json={"message": "出 2 道选择题，导数，改数据，中等难度", "existing_stems": []},
        headers=student,
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "DEEPSEEK_KEY_MISSING"


def test_chat_cannot_access_other_session(client, teacher, student, db):
    bank, doc = _setup(client, teacher)
    session = client.post(
        "/api/chat/sessions",
        json={"bank_id": bank["id"], "document_id": doc["document_id"]},
        headers=teacher,
    ).json()
    resp = client.get(f"/api/chat/sessions/{session['session_id']}", headers=student)
    assert resp.status_code == 404


def test_reply_count_refills_after_review_drops(client, teacher, variant_session, monkeypatch):
    """审核剔除后自动补齐：最终数量严格达标，回复按审核后的真实道数汇报。"""
    from app.services import question_review

    reviewed_counts = []

    def drop_one(db, user_id, questions, *args, **kwargs):
        reviewed_counts.append(len(questions))
        kept = questions[:1]
        stats = question_review.ReviewStats(duplicates=len(questions) - 1)
        return kept, stats

    monkeypatch.setattr(question_review, "review_questions", drop_one)
    resp = client.post(
        f"/api/chat/sessions/{variant_session}/messages",
        json={"message": "帮我出 2 道选择题，范围是导数，改数据，中等难度", "existing_stems": []},
        headers=teacher,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert reviewed_counts == [2, 1]
    assert len(data["questions"]) == 2
    assert "共 2 道" in data["reply"]

    persisted = client.get("/api/questions", params={"batch_id": data["batch_id"]}, headers=teacher)
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["total"] == 2
    assert {q["id"] for q in persisted.json()["items"]} == {q["id"] for q in data["questions"]}


def test_build_result_reply_variants():
    from app.services import question_review
    from app.services.rag.chat_flow import build_result_reply

    assert "共 3 道" in build_result_reply(3, 3)
    short = build_result_reply(1, 3, question_review.ReviewStats(duplicates=2))
    assert "实际生成 1 道" in short and "再补 2 道" in short
    assert "没有可入库" in build_result_reply(0, 3)


@pytest.mark.parametrize("successor, complete", [
    (None, True), ("2. 求另一个函数的导数。", True), ("其中 x 满足下列条件。", False),
])
def test_strategy_can_use_the_selected_textbook_hit_as_original(
    client, teacher, resources, sdk_model, monkeypatch, db, successor, complete,
):
    import json

    from app.models import DocumentChunk
    from app.services.rag import material_retrieval, question_gen
    from sdk_model_support import question_strategy_state

    # This resource fixture replaces nomination; exercise the actual original extractor.
    monkeypatch.setattr(question_gen, "generate_questions", nominate_from_material)
    selected = "chosen-block"
    block = {
        "chunk_id": selected, "chunk_index": 0, "source": "original", "source_version": "legacy",
        "document_id": resources["document_id"], "doc_name": "教材", "page": 7, "paragraph": 1,
        "section": "导数", "text": "# 导数\n## 计算题\n1. 求函数 f(x)=8x 的导数。",
    }
    def add_chunk(identifier, index, version, text):
        db.add(DocumentChunk(
            id=identifier, bank_id=resources["bank_id"], document_id=resources["document_id"],
            chunk_index=index, source_version=version, chunk_type="question", page=7,
            text=text, tokens="", char_count=len(text),
        ))

    add_chunk(selected, 0, "legacy", block["text"])
    if successor:
        add_chunk("successor", 1, "legacy", successor)
    add_chunk("different-version", 1, "other", "本句不能用于判定旧版边界。")
    db.commit()
    monkeypatch.setattr(material_retrieval, "search_pinned", lambda *_a, **_kw:
                        material_retrieval.MaterialHits("legacy", [block]))
    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *_a, **_kw: [])
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "compute", "count": 1}], "scope": "导数", "difficulty": "中",
        "source_mode": "original",
    }})
    sdk_model.on_tool("search_material", lambda _: {"query": "导数", "source": "original"})
    sdk_model.on_tool("select_generation_material", lambda _: {"chunk_ids": [selected]})
    actions = iter(("search_material", "select_generation_material", "question_strategy_step",
                    "question_strategy_step"))
    original_response = sdk_model.get_response

    async def choose(system_instructions, input, model_settings, tools, **kwargs):
        if any(tool.name == "question_strategy_step" for tool in tools):
            name = next(actions, "question_strategy_step")
            tools = [tool for tool in tools if tool.name == name]
        elif any(tool.name == "request_questions" for tool in tools):
            tools = [tool for tool in tools if tool.name == "request_questions"]
        return await original_response(system_instructions, input, model_settings, tools, **kwargs)

    monkeypatch.setattr(sdk_model, "get_response", choose)
    def choose_step(call):
        feedback = question_strategy_state(call)
        if "groups" not in feedback:
            feedback = json.loads(call.input[0]["content"])
        group, = feedback["groups"]
        return {"decision": {
            "action": "generate" if group["missing"] and group["remaining_generations"] else "deliver",
            "kind": "compute", "difficulty": "中", "source_mode": "original",
        }}

    sdk_model.on_tool("question_strategy_step", choose_step)
    result = client.post(f"/api/chat/sessions/{resources['session_id']}/messages", headers=teacher,
                         json={"message": "从教材导数部分取一道中等计算原题"})
    assert result.status_code == 200, result.text
    if not complete:
        assert result.json()["questions"] == []
        assert result.json()["original_shortage"]["groups"][0]["available"] == 0
        return
    assert len(result.json()["questions"]) == 1, result.json()
    question, = result.json()["questions"]
    assert "8x" in question["stem"]
    assert question["provenance"]["chunk_ids"] == [selected]
    assert question["provenance"]["page"] == 7
