"""通过聊天入口检验各模式交给 SDK 的工具、首轮材料和终止操作。"""

import json
from uuid import uuid4

import pytest

from app.models import Paper
from app.models.bank import DocumentChunk
from app.models.chat import ChatSession
from app.models.base import new_id
from app.schemas.question import Question
from app.services import question_turn
from app.services.question_review import ReviewStats
from app.services.rag import material_retrieval, qa, retrieval, sdk_runtime
from sdk_model_support import question_strategy_state
from test_chat_modes import chat_context as chat_context

MATERIAL_TOOLS = {"document_sources", "search_material", "read_chat_attachment"}
DATA_TOOLS = {"query_data", "read_result_page", "preview_data_change", "preview_result_change",
              "read_chat_attachment", "clarify_data", "read_execution_receipt", "finish_data"}


@pytest.mark.parametrize("status", ["complete", "partial", "budget_exhausted", "waiting_input", "failed"])
def test_delivery_outcome_is_preserved_in_first_response_and_request_replay(
    client, teacher, chat_context, sdk_model, monkeypatch, status,
):
    _, _, session_id, _ = chat_context
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "source_mode": "new", "scope": "导数", "difficulty": "中",
        "types": [{"type": "compute", "count": 2}],
    }})

    def deliver(_db, _user_id, _candidates, params, **kwargs):
        if status == "failed":
            raise sdk_runtime.InvalidTermination("fixture invalid termination")
        count = {"complete": 2, "partial": 1}.get(status, 0)
        questions = [Question(type="compute", difficulty="中", classification="innovative",
                              source_mode="new", stem=f"计算 {i}+2",
                              answer=str(i + 2), analysis="相加")
                     for i in range(count)]
        return question_turn.QuestionTurnResult(questions, ReviewStats(
            delivery_status=status, delivery_reason="fixture_reason", clarification="请补充材料。",
        ), [], 2)

    monkeypatch.setattr(question_turn, "approve_candidates", deliver)
    request_id = str(uuid4())
    url = f"/api/chat/sessions/{session_id}"
    payload = {"message": "出两道中难导数计算题，全新命题", "request_id": request_id}
    first = client.post(url + "/messages", headers=teacher, json=payload)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["delivery_status"] == status
    assert body["delivery_reason"] == ("MODEL_ERROR" if status == "failed" else "fixture_reason")
    assert body["done"] == (status in ("complete", "partial"))
    calls = len(sdk_model.calls)
    replay = client.post(url + "/messages", headers=teacher, json=payload)
    receipt = client.get(url + f"/requests/{request_id}", headers=teacher)
    assert replay.status_code == receipt.status_code == 200
    for result in (replay.json(), receipt.json()["result"]):
        assert result["delivery_status"] == body["delivery_status"]
        assert result["delivery_reason"] == body["delivery_reason"]
    assert len(sdk_model.calls) == calls


@pytest.mark.parametrize("error", [sdk_runtime.InvalidTermination, sdk_runtime.TurnBudgetExceeded])
def test_qa_protocol_failure_without_attachments_is_not_completed(
    client, teacher, chat_context, sdk_model, monkeypatch, error,
):
    """SDK 协议失败不能被无附件答疑降级伪装成成功。"""
    _, _, session_id, _ = chat_context
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        material_retrieval.MaterialHits("test-version", [{"text": "导数描述变化率。"}]),
        None,
    ))

    def fail(_call):
        raise error("fixture protocol failure")

    sdk_model.on_tool("answer_from_material", fail)
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "解释一下导数", "mode": "qa"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert not body["done"] and body["questions"] == []
    assert body["error"]["code"] == "MODEL_ERROR"
    assert any("answer_from_material" in call.tools for call in sdk_model.calls)


def test_old_pending_chapter_request_clarifies_missing_catalog_without_losing_requirements(
    client, teacher, chat_context, sdk_model, db,
):
    """缺少真实目录时只澄清材料，保留旧章节要求和已保存的对话。"""
    _, _, session_id, _ = chat_context
    session = db.get(ChatSession, session_id)
    legacy = {
        "chapter_requirements": {"chapters": ["第三章"], "minimum_per_chapter": 6,
                                 "maximum_original_percent": 30,
                                 "required_types": ["compute"], "allowed_sources": ["new"]},
        "chapter_difficulty": "高",
    }
    session.slot_state_json = json.dumps(legacy, ensure_ascii=False)
    db.commit()
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {}})
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "继续出题", "mode": "generate"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert not body["done"] and body["questions"] == []
    assert "目录" in body["reply"] and "重新发送" not in body["reply"]
    assert "question_requirements" not in body["slot_state"]
    db.refresh(session)
    saved = json.loads(session.slot_state_json)
    assert saved["chapter_requirements"] == legacy["chapter_requirements"]
    assert saved["chapter_difficulty"] == "高"
    assert not saved.get("question_plan")
    history = client.get(f"/api/chat/sessions/{session_id}", headers=teacher).json()["messages"]
    assert history[-2]["text"] == "继续出题"


def test_old_pending_chapter_request_routes_cross_mode_then_plans_from_real_catalog(
    client, teacher, chat_context, sdk_model, db, monkeypatch,
):
    """模式纠正不丢要求；继续时按已发布目录迁移，而非要求用户重述。"""
    from app.api import chat

    bank, document, session_id, _ = chat_context
    session = db.get(ChatSession, session_id)
    legacy = {"chapters": ["第三章"], "minimum_per_chapter": 6,
              "maximum_original_percent": 30, "required_types": ["compute"],
              "allowed_sources": ["new"]}
    session.slot_state_json = json.dumps({
        "chapter_requirements": legacy, "chapter_difficulty": "高",
    })
    db.commit()
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "data", "confidence": "high", "reason": "查询试卷",
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "查询我的试卷", "mode": "generate"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "mode_mismatch" and body["suggested_template"] == "data"
    assert "重新发送" not in body["reply"]
    db.refresh(session)
    assert json.loads(session.slot_state_json)["chapter_requirements"] == legacy
    assert not any("request_questions" in call.tools for call in sdk_model.calls)

    document.original_version = "legacy-source-v1"
    titles = ["第三章 导数", "第四章 积分"]
    document.chapter_contents_json = json.dumps(titles, ensure_ascii=False)
    for index, title in enumerate(titles):
        exercise = ("求函数 $f(x)=x^3$ 的导数。" if index == 0
                    else "计算定积分 $\\int_0^1 x^2\\,dx$。")
        text = f"## {title}\n\n### 计算题\n\n1. {exercise}\n"
        db.add(DocumentChunk(
            id=new_id("chunk"), bank_id=bank["id"], document_id=document.id,
            source_version="legacy-source-v1", has_original=True, has_simplified=False,
            page=index + 1, paragraph=1, chunk_index=index, chunk_type="question",
            section=title, text=text, tokens="", char_count=len(text),
        ))
    db.commit()
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "generate", "confidence": "high", "reason": "继续旧章节要求",
    })

    def plan(call):
        context = json.loads(call.input[0]["content"])
        requirements = context["current_requirements"]
        chapter, = requirements["chapters"]
        assert chapter in context["planning_material"]["catalog"]
        assert chapter["title"] == "第三章 导数"
        assert requirements["minimum_per_chapter"] == 6
        assert requirements["total_count"] is None
        assert requirements["difficulties"] == ["高"]
        assert requirements["allowed_sources"] is None
        assert requirements["maximum_original_percent"] is None
        quota, = requirements["quotas"]
        assert (quota["target_chapter"], quota["type"], quota["minimum"]) == (
            chapter, "compute", 1,
        )
        source, = requirements["chapter_sources"]
        assert source["target_chapter"] == chapter
        assert source["maximum_original_percent"] == 30
        assert source["allowed_sources"] == ["new"]
        return {"requirements": {"question_plan": {
            "requirements": {}, "allocations": [{
                "target_chapter": chapter, "type": "compute", "difficulty": "高", "count": 7,
            }], "reason": "保留每章至少六题的旧要求，为指定章节安排七道高难计算练习。",
        }}}

    def strategy(call):
        state = question_strategy_state(call)
        missing = [group for group in state["groups"] if group["missing"]
                   and group["remaining_generations"]]
        if not missing:
            return {"decision": {"action": "deliver"}}
        group = missing[0]
        return {"decision": {
            "action": "generate", "chapter_id": group["chapter_id"], "kind": group["type"],
            "difficulty": group["difficulty"], "count": group["missing"], "source_mode": "new",
        }}

    sdk_model.on_tool("request_questions", plan)
    sdk_model.on_tool("question_strategy_step", strategy)
    resumed = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                          json={"message": "继续出题", "mode": "generate"})
    assert resumed.status_code == 200, resumed.text
    result = resumed.json()
    assert result["done"] and len(result["questions"]) == 7, result
    assert {q["target_chapter"]["title"] for q in result["questions"]} == {"第三章 导数"}
    assert {(q["type"], q["difficulty"], q["source_mode"]) for q in result["questions"]} == {
        ("compute", "高", "new"),
    }
    assert "重新发送" not in result["reply"]
    assert "chapter_requirements" not in result["slot_state"]
    assert "question_requirements" not in result["slot_state"]
    db.refresh(session)
    saved = json.loads(session.slot_state_json)
    assert "chapter_requirements" not in saved
    assert saved["question_requirements"]["minimum_per_chapter"] == 6
    assert saved["question_requirements"]["total_count"] is None
    assert saved["question_requirements"]["allowed_sources"] is None
    source, = saved["question_requirements"]["chapter_sources"]
    assert source["allowed_sources"] == ["new"]
    assert source["maximum_original_percent"] == 30


def test_uncovered_qa_answer_can_complete_normally(
    client, teacher, chat_context, sdk_model, monkeypatch,
):
    _, _, session_id, _ = chat_context
    monkeypatch.setattr(qa, "_prefetch_material", lambda *a, **kw: (
        material_retrieval.MaterialHits("test-version", [{"text": "导数描述变化率。"}]), None,
    ))
    sdk_model.on_tool("answer_from_material", lambda _: {
        "related": False, "answer": "", "coverage": "导数",
    })
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "解释一下群论", "mode": "qa"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["done"] and body["delivery_status"] == "complete"
    assert "覆盖范围" in body["reply"] and not body.get("error")


def test_ordinary_message_ignores_legacy_source_override_and_keeps_stated_intent(
    client, teacher, chat_context, sdk_model, db,
):
    """普通发送不再由旧客户端下拉值覆盖文字中的来源要求。"""
    _, _, session_id, _ = chat_context
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "source_mode": "new", "scope": "导数",
        "types": [{"type": "proof", "count": None}], "difficulty": "高",
        "question_plan": {"requirements": {}, "allocations": [{
            "target_chapter": None, "type": "proof", "difficulty": "高", "count": 1,
        }], "reason": "未指定题量，先安排一道高难导数证明题。"},
    }})
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "出高难全新导数证明题", "source_mode": "original"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["slot_state"]["source_mode"] == "new"
    assert not body["done"] and body["questions"] == []
    assert body["question_plan"]["total_count"] == 1
    assert "同意只按知识点创新" in body["reply"]
    assert body.get("pending_source_clarification") is None
    session = db.get(ChatSession, session_id)
    db.refresh(session)
    requirements = json.loads(session.slot_state_json)["question_requirements"]
    assert requirements["total_count"] is None
    assert requirements["allowed_sources"] == ["new"]


@pytest.mark.parametrize("mode", ["generate", "creative"])
def test_generation_exposes_materials_and_preserves_partial_requirements(
    client, teacher, chat_context, sdk_model, db, mode,
):
    _, _, session_id, _ = chat_context
    allocations = [
        {"target_chapter": None, "type": "single", "difficulty": "中", "count": 3},
        {"target_chapter": None, "type": "judge", "difficulty": "低", "count": 2},
    ]
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "single", "count": None}, {"type": "judge", "count": 2}],
        "count": 5, "clarification": "请补充要考查的知识点范围。",
    }})
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                           json={"message": "出5题，含选择题和2道判断题，难度你安排", "mode": mode})
    assert response.status_code == 200, response.text
    call = next(call for call in sdk_model.calls if "request_questions" in call.tools)
    assert set(call.tools) == MATERIAL_TOOLS | {
        "read_chapter_catalog", "read_original_paragraphs", "register_temporary_chapter",
        "request_questions",
    }
    body = response.json()
    assert not body.get("error"), body
    assert body["questions"] == [] and body["done"] is False
    assert body["slot_state"].get("total_count") == 5, body
    assert [(item["type"], item["count"]) for item in body["slot_state"]["types"]] == [
        ("single", None), ("judge", 2),
    ]
    assert body["reply"] == "请补充要考查的知识点范围。"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "source_mode": "new", "scope": "导数",
        "question_plan": {"requirements": {}, "allocations": allocations,
                          "reason": "保留两道判断题，其余三题分配给选择题。"},
    }})
    resumed = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                          json={"message": "导数，全部全新命题", "mode": mode})
    assert resumed.status_code == 200, resumed.text
    assert "同意只按知识点创新" in resumed.json()["reply"]
    assert resumed.json()["question_plan"]["allocations"] == allocations
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {"task_action": "continue"}})
    resumed = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher,
                          json={"message": "同意只按知识点创新", "mode": mode})
    assert resumed.status_code == 200, resumed.text
    result = resumed.json()
    assert result["done"] and len(result["questions"]) == 5, result
    assert result["question_plan"]["allocations"] == allocations
    assert [(q["type"], q["difficulty"]) for q in result["questions"]].count(("single", "中")) == 3
    assert [(q["type"], q["difficulty"]) for q in result["questions"]].count(("judge", "低")) == 2
    assert {q["source_mode"] for q in result["questions"]} == {"new"}
    session = db.get(ChatSession, session_id)
    db.refresh(session)
    requirements = json.loads(session.slot_state_json)["question_requirements"]
    assert requirements["total_count"] == 5 and requirements["difficulties"] is None
    assert [(q["type"], q["count"]) for q in requirements["quotas"]] == [
        ("single", None), ("judge", 2),
    ]


@pytest.mark.parametrize("mode", ["generate", "creative"])
def test_conflicting_sources_wait_for_choice_across_chat_turns(
    client, teacher, chat_context, sdk_model, mode,
):
    """Hold the quota until the user resolves competing delivery instructions."""
    _, _, session_id, _ = chat_context
    url = f"/api/chat/sessions/{session_id}/messages"
    quota = {"type": "compute", "count": 2, "difficulty": "中"}
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "source_mode": "conflict", "types": [quota], "scope": "导数",
    }})
    request = {"mode": mode, "message": "出两道中难导数计算题，全部全新命题，同时必须逐字照抄原题"}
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
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [single, blank], "clarification": "请补充要考查的知识点范围。",
    }})
    first = client.post(url, headers=teacher, json={
        "mode": "generate", "message": "先要两道中难选择题和一道低难填空题",
    })
    assert first.status_code == 200, first.text
    assert not first.json().get("error"), first.json()
    assert first.json()["slot_state"].get("types") == [single, blank], first.json()
    incoming = [{"type": "single", "difficulty": tier, "count": count}
                for tier, count in second_groups]
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": incoming, "types_action": action, "clarification": "请补充要考查的知识点范围。",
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
    assert [set(call.tools) for call in sdk_model.calls] == [DATA_TOOLS] * 3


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
