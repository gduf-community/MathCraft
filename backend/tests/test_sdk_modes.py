"""通过聊天入口检验各模式交给 SDK 的工具、首轮材料和终止操作。"""

import json
from uuid import uuid4

import pytest

from app.models import Paper
from app.models.base import new_id
from app.services.rag import material_retrieval, qa, retrieval, slots
from test_chat_modes import chat_context as chat_context

MATERIAL_TOOLS = {"document_sources", "search_material", "read_chat_attachment"}
DATA_TOOLS = {"query_data", "preview_data_change", "clarify_data"}


@pytest.mark.parametrize("mode", ["generate", "creative"])
def test_generation_exposes_materials_and_preserves_partial_requirements(
    client, teacher, chat_context, sdk_model, monkeypatch, mode,
):
    _, _, session_id, _ = chat_context
    monkeypatch.setattr(slots, "chat_json", lambda *args, **kwargs: {
        "types": ["single", {"type": "judge", "count": 2}], "count": 5,
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "请帮我出题", "mode": mode})
    assert response.status_code == 200, response.text
    call = next(call for call in sdk_model.calls if "request_questions" in call.tools)
    assert set(call.tools) == MATERIAL_TOOLS | {"request_questions"}
    body = response.json()
    assert body["questions"] == [] and body["done"] is False
    assert body["slot_state"]["total_count"] == 5
    assert [(item["type"], item["count"]) for item in body["slot_state"]["types"]] == [
        ("single", None), ("judge", 2),
    ]


@pytest.mark.parametrize(("mode", "selected", "stated"), [
    ("generate", "original", "new"), ("creative", None, "conflict"),
])
def test_conflicting_sources_wait_for_choice_across_chat_turns(
    client, teacher, chat_context, sdk_model, mode, selected, stated,
):
    """Hold the quota until the user resolves competing delivery instructions."""
    _, _, session_id, _ = chat_context
    url = f"/api/chat/sessions/{session_id}/messages"
    quota = {"type": "compute", "count": 2, "difficulty": "中"}
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "source_mode": stated, "types": [quota], "scope": "导数",
    }})
    request = {"mode": mode, "message": "出两道中难导数计算题，全部全新命题"}
    if selected:
        request["source_mode"] = selected
    else:
        request["message"] += "，同时必须逐字照抄原题"
    first = client.post(url, headers=teacher, json=request)
    assert first.status_code == 200, first.text
    body = first.json()
    assert "取材要求有冲突" in body["reply"] and not body["done"]
    assert body["questions"] == [] and body.get("batch_id") is None
    assert body["slot_state"]["types"] == [quota]

    sdk_model.on_tool("request_questions", lambda _: {"requirements": {}})
    repeated = client.post(url, headers=teacher, json={"mode": mode, "message": "继续"})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["reply"] == body["reply"]

    resolve = {"mode": mode, "message": "取教材原题"}
    if selected:
        resolve.update(source_mode="original", message="按所选方式")
    else:
        sdk_model.on_tool(
            "request_questions", lambda _: {"requirements": {"source_mode": "original"}},
        )
    confirmed = client.post(url, headers=teacher, json=resolve)
    assert confirmed.status_code == 200, confirmed.text
    result = confirmed.json()
    assert result["slot_state"]["source_mode"] == "original"
    assert result["slot_state"]["types"] == [quota]
    group, = result["original_shortage"]["groups"]
    assert (group["type"], group["difficulty"], group["requested"]) == ("compute", "中", 2)


@pytest.mark.parametrize("action,second_groups,expected", [
    ("append", [("高", 1)], [("中", 2), ("高", 1)]),
    ("append", [("高", 1), ("低", 3)], [("中", 2), ("高", 1), ("低", 3)]),
    (None, [("高", 1), ("低", 3)], [("中", 2), ("高", 1), ("低", 3)]),
    ("replace", [("高", None)], [("高", 2)]),
])
def test_sdk_multi_turn_type_quotas(
    client, teacher, chat_context, sdk_model, action, second_groups, expected,
):
    _, _, session_id, _ = chat_context
    url = f"/api/chat/sessions/{session_id}/messages"
    single = {"type": "single", "count": 2, "difficulty": "中"}
    blank = {"type": "blank", "count": 1, "difficulty": "低"}
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {"types": [single, blank]}})
    first = client.post(url, headers=teacher, json={
        "mode": "generate", "message": "先要两道中难选择题和一道低难填空题",
    })
    assert first.status_code == 200, first.text
    assert first.json()["slot_state"]["types"] == [single, blank]
    incoming = [{"type": "single", "difficulty": tier, "count": count}
                for tier, count in second_groups]
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": incoming, "types_action": action,
    }})
    message = "把这两道选择题改成高难" if action == "replace" else "再加选择题，按新分组出"
    second = client.post(url, headers=teacher, json={"mode": "generate", "message": message})
    assert second.status_code == 200, second.text
    groups = second.json()["slot_state"]["types"]
    assert [(g["difficulty"], g["count"]) for g in groups if g["type"] == "single"] == expected
    assert [g for g in groups if g["type"] == "blank"] == [blank]


def test_qa_first_model_call_contains_both_sources_and_answers_directly(
    client, teacher, chat_context, sdk_model, monkeypatch,
):
    bank_id, document_id, session_id, _ = chat_context
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        material_retrieval.MaterialHits("test-version", [
            {"doc_name": "教材", "section": "导数", "text": "切线斜率等于导数。"},
        ]), material_retrieval.MaterialScope(bank_id, document_id, simplified_version="test-version"),
    ))
    sdk_model.on_tool("answer_from_material", lambda _: {
        "related": True, "answer": "由教材与讲义可知，斜率为 4。", "coverage": "导数",
    })
    response = client.post(
        f"/api/chat/sessions/{session_id}/messages", headers=teacher,
        files={"files": ("讲义.md", b"The slope at x=2 is 4.", "text/markdown")},
        data={"payload": json.dumps({"request_id": str(uuid4()), "message": "讲解导数", "mode": "qa"})},
    )
    assert response.status_code == 200, response.text
    assert response.json()["reply"] == "由教材与讲义可知，斜率为 4。"
    call = next(call for call in sdk_model.calls if "answer_from_material" in call.tools)
    assert set(call.tools) == MATERIAL_TOOLS | {"answer_from_material"}
    prompt = call.input[-1]["content"]
    assert "切线斜率等于导数。" in prompt and "The slope at x=2 is 4." in prompt


def test_data_tools_query_then_preview_without_mutating_paper(
    client, teacher, chat_context, sdk_model, db,
):
    _, _, session_id, owner = chat_context
    paper = Paper(id=new_id("p"), owner_id=owner.id, name="导数测验", closed=True)
    db.add(paper)
    db.commit()
    url = f"/api/chat/sessions/{session_id}/messages"
    sdk_model.on_tool("query_data", lambda _: {
        "queries": [{"entity": "papers", "aggregate": "count", "selection": {}}],
    })
    query = client.post(url, headers=teacher, json={"message": "查询我的试卷", "mode": "data"})
    assert query.status_code == 200, query.text
    assert "共 1 条记录" in query.json()["reply"] and query.json()["confirm"] is None
    sdk_model.on_tool("preview_data_change", lambda _: {
        "operation": "rename_paper", "selection": {}, "new_name": "期末测验",
    })
    preview = client.post(url, headers=teacher, json={
        "message": "把我的试卷改名为期末测验", "mode": "data", "request_id": str(uuid4()),
    })
    assert preview.status_code == 200, preview.text
    assert preview.json()["confirm"]["id"] and preview.json()["done"] is False
    db.refresh(paper)
    assert paper.name == "导数测验"
    assert [set(call.tools) for call in sdk_model.calls] == [DATA_TOOLS, DATA_TOOLS]


def test_qa_uses_published_original_when_simplified_has_no_match(sdk_model, monkeypatch):
    sources = []

    def retrieve(*args, source, **kwargs):
        sources.append(source)
        hits = [{"text": "原文例题 f(x)=x²"}] if source == "original" else []
        return {"reranked": hits, "recall_incomplete": False}

    monkeypatch.setattr(material_retrieval, "pin_material", lambda *a, **kw: (
        material_retrieval.MaterialScope("bank", "doc", "original-v1", "simplified-v1")
    ))
    monkeypatch.setattr(retrieval, "hybrid_retrieve", retrieve)
    answer = qa.answer_question("bank", "doc", "解释原文例题", [], has_original=True)
    assert answer == "根据材料可知。"
    assert sources == ["simplified", "original"]
    assert "原文例题 f(x)=x²" in sdk_model.calls[0].input[-1]["content"]
