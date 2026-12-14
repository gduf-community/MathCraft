"""Exercise data reads, attachment matching and approval through the chat boundary."""

import ast
import json
from uuid import uuid4

import pytest

from app.models import DataResult, DataResultPosition, Paper, User
from app.models.base import new_id
from test_chat_attachments_api import _markup, _png, _send
from test_data_agent import _aggregate_dataset
from test_generation_runs import resources as resources


def _script(model, monkeypatch, actions):
    original = model.get_response
    steps = iter(actions)

    async def choose(system_instructions, input, model_settings, tools, **kwargs):
        if any(tool.name == "query_data" for tool in tools):
            name, handler = next(steps)
            model.on_tool(name, handler)
            tools = [tool for tool in tools if tool.name == name]
        return await original(system_instructions, input, model_settings, tools, **kwargs)

    monkeypatch.setattr(model, "get_response", choose)


def _feedback(call):
    outputs = [item["output"] for item in call.input if item.get("type") == "function_call_output"]
    try:
        return json.loads(outputs[-1])
    except json.JSONDecodeError:
        return ast.literal_eval(outputs[-1])


def test_read_long_single_block_markdown_through_data_tool(
    client, teacher, resources, monkeypatch, sdk_model,
):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    source = "".join(f"试卷{n}📄\n" for n in range(2500)) + "末项：甲卷改名为乙卷"
    attachment = {}

    def first_page(call):
        excerpts = json.loads(call.input[-1]["content"])["attachments"]
        assert "末项" not in excerpts
        heading = next(line for line in excerpts.splitlines() if line.startswith("{"))
        attachment["attachment_id"] = json.loads(heading)["attachment_id"]
        return attachment.copy()

    def continue_page(call):
        page = _feedback(call)
        assert page["total_blocks"] == 1 and page["next"]["start_block"] == 1
        prefix = page["text"].split("[片段 1]\n")[1].removesuffix("\n[部分内容未展示]")
        assert prefix == source[:page["next"]["start_offset"]]
        attachment["prefix"] = prefix
        return {"attachment_id": attachment["attachment_id"], **page["next"]}

    def finish(call):
        page = _feedback(call)
        assert page["next"] is None
        assert attachment["prefix"] + page["text"].split("[片段 1]\n")[1] == source
        return {"question": "已读到名单末项，请确认原名。"}

    _script(sdk_model, monkeypatch, [("read_chat_attachment", first_page),
                                    ("read_chat_attachment", continue_page), ("clarify_data", finish)])
    response = _send(client, teacher, f"/api/chat/sessions/{resources['session_id']}", str(uuid4()),
                     [_markup("名单.md", source.encode())], "", "data")
    assert response.status_code == 200, response.text
    assert response.json()["reply"] == "已读到名单末项，请确认原名。"


@pytest.mark.parametrize("request_text", ["整卷删除第1页第2条", "整卷删除首页第二条"])
def test_delete_from_previous_page_checks_name_and_freezes_global_position(
    client, teacher, db, resources, monkeypatch, sdk_model, request_text,
):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    papers = [Paper(id=new_id("p"), name=name, owner_id=resources["owner"], closed=True)
              for name in ("A卷", "B卷", "C卷", "D卷")]
    db.add_all(papers)
    db.commit()
    selected = {}

    def next_page(call):
        page, = json.loads(call.input[-1]["content"])["prior_results"]
        assert page["last_shown_positions"] == [1, 2]
        selected["result_id"] = page["result_id"]
        return {**selected, "offset": 2}

    def wrong_name(call):
        page, = json.loads(call.input[-1]["content"])["prior_results"]
        assert page["last_shown_positions"] == [3, 4]
        assert page["shown_positions"] == [1, 2, 3, 4]
        return {**selected, "operation": "delete_paper",
                "targets": [{"position": 2, "expected_name": "D卷"}]}

    def retry(call):
        assert "原名" in _feedback(call)["error"]
        return {**selected, "operation": "delete_paper",
                "targets": [{"position": 2, "expected_name": "B卷"}]}

    _script(sdk_model, monkeypatch, [
        ("query_data", lambda _: {"queries": [
            {"entity": "papers", "selection": {"order_by": "name", "limit": 2}},
        ]}),
        ("finish_data", lambda _: {"result_ids": []}),
        ("read_result_page", next_page), ("finish_data", lambda _: {"result_ids": []}),
        ("preview_result_change", wrong_name), ("preview_result_change", retry),
    ])
    url = f"/api/chat/sessions/{resources['session_id']}/messages"
    for message in ("查询试卷，每页两份", "展示第二页", request_text):
        response = client.post(url, headers=teacher, json={"mode": "data", "message": message})
        assert response.status_code == 200, response.text
    target, = response.json()["confirm"]["targets"]
    assert (target["id"], target["expected_name"]) == (papers[1].id, "B卷")
    db.expire_all()
    assert not any(paper.deleted for paper in papers)


def test_page_rename_requires_the_displayed_position_and_requested_title(
    client, teacher, db, resources, monkeypatch, sdk_model,
):
    """第二页首份须绑定全局第三份，校验新名且只生成预览。"""
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {
        "intent": "data", "confidence": "high",
    })
    names = ["A卷", "B卷", "C卷", "D卷"]
    papers = [Paper(id=new_id("p"), name=name, owner_id=resources["owner"], closed=True)
              for name in names]
    db.add_all(papers)
    db.commit()
    selected = {}

    def next_page(call):
        page, = json.loads(call.input[-1]["content"])["prior_results"]
        selected["result_id"] = page["result_id"]
        return {**selected, "offset": 2}

    def preview(position, title):
        return {**selected, "operation": "rename_paper", "targets": [{
            "position": position, "expected_name": names[position - 1], "new_name": title,
        }]}

    def retry(call, title):
        assert _feedback(call)["error"] == "DATA_DISPLAY_REFERENCE"
        return preview(3, title)

    _script(sdk_model, monkeypatch, [
        ("query_data", lambda _: {"queries": [
            {"entity": "papers", "selection": {"order_by": "name", "limit": 2}},
        ]}),
        ("finish_data", lambda _: {"result_ids": []}),
        ("read_result_page", next_page), ("finish_data", lambda _: {"result_ids": []}),
        ("preview_result_change", lambda _: preview(1, "期末 A 卷")),
        ("preview_result_change", lambda call: retry(call, "期末A卷")),
        ("preview_result_change", lambda call: retry(call, "期末 A 卷")),
    ])
    url = f"/api/chat/sessions/{resources['session_id']}/messages"
    for message in ("查询试卷，每页两份", "展示第二页", "把第2页第1份改名为期末 A 卷"):
        response = client.post(url, headers=teacher, json={"mode": "data", "message": message})
        assert response.status_code == 200, response.text
    target, = response.json()["confirm"]["targets"]
    assert (target["id"], target["expected_name"], target["new_name"]) == (
        papers[2].id, "C卷", "期末 A 卷",
    )
    db.expire_all()
    assert [paper.name for paper in papers] == names


@pytest.mark.parametrize("conflict", [False, True])
def test_named_page_delete_checks_all_conditions_before_preview(
    client, teacher, db, resources, monkeypatch, sdk_model, conflict,
):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    papers = [Paper(id=new_id("p"), name=name, owner_id=resources["owner"], closed=True)
              for name in ("A卷", "B卷")]
    db.add_all(papers)
    db.commit()
    selected = {"operation": "delete_paper"}

    def whole_page(call):
        page, = json.loads(call.input[-1]["content"])["prior_results"]
        selected["result_id"] = page["result_id"]
        return {**selected, "targets": [{"position": 1}, {"position": 2}]}

    def only_named(call):
        assert _feedback(call)["error"] == "DATA_DISPLAY_REFERENCE"
        return {**selected, "targets": [{"position": 1}]}

    def clarify(call):
        assert _feedback(call)["error"] == "DATA_DISPLAY_REFERENCE"
        return {"question": "第一条是A卷，请核对序号和试卷名。"}

    steps = [
        ("query_data", lambda _: {"queries": [
            {"entity": "papers", "selection": {"order_by": "name", "limit": 2}},
        ]}),
        ("finish_data", lambda _: {"result_ids": []}),
        ("preview_result_change", whole_page), ("preview_result_change", only_named),
    ]
    if conflict:
        steps.append(("clarify_data", clarify))
    _script(sdk_model, monkeypatch, steps)
    url = f"/api/chat/sessions/{resources['session_id']}/messages"
    request_text = "删除本页第一条名为B卷的试卷" if conflict else "删除本页名为A卷的试卷"
    for message in ("查询我的试卷", request_text):
        response = client.post(url, headers=teacher, json={"mode": "data", "message": message})
        assert response.status_code == 200, response.text
    if conflict:
        assert response.json()["confirm"] is None
        assert "请核对序号和试卷名" in response.json()["reply"]
        return
    target, = response.json()["confirm"]["targets"]
    assert target["id"] == papers[0].id


def test_attachment_query_pagination_and_later_rename(
    client, teacher, db, resources, monkeypatch, sdk_model,
):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    papers = [Paper(id=new_id("p"), name=f"单元卷{n}", owner_id=resources["owner"], closed=True)
              for n in (1, 2)]
    db.add_all(papers)
    db.commit()
    base = f"/api/chat/sessions/{resources['session_id']}"
    observed = {}

    def first_query(call):
        content = call.input[-1]["content"]
        assert "rename-sheet-marker" in content[0]["text"]
        assert any(item["type"] == "input_image" for item in content)
        return {"queries": [{"entity": "papers",
                             "selection": {"order_by": "name", "limit": 1}}]}

    def next_page(call):
        page, = _feedback(call)["pages"]
        assert page["total"] == 2 and page["items"][0]["id"] == papers[0].id
        observed["id"] = page["result_id"]
        return {"result_id": page["result_id"], "offset": page["next_offset"]}

    def finish(call):
        assert _feedback(call)["items"][0]["id"] == papers[1].id
        return {"result_ids": [observed["id"]]}

    def rename(call):
        prompt = json.loads(call.input[-1]["content"])
        assert prompt["prior_results"][0]["result_id"] == observed["id"]
        return {"operation": "rename_paper", "result_id": observed["id"],
                "targets": [{"position": n, "expected_name": f"单元卷{n}", "new_name": f"复习卷{n}"}
                            for n in (1, 2)]}

    def receipt(call):
        prompt = json.loads(call.input[-1]["content"])
        assert observed["approval"] in prompt["prior_receipts"]
        return {"confirm_id": observed["approval"]}

    _script(sdk_model, monkeypatch, [("query_data", first_query), ("read_result_page", next_page),
            ("finish_data", finish), ("preview_result_change", rename),
            ("read_execution_receipt", receipt), ("finish_data", lambda _: {"result_ids": []})])
    request = str(uuid4())
    files = [_markup(content="rename-sheet-marker 单元卷1→复习卷1，单元卷2→复习卷2".encode()),
             ("files", ("名单.png", _png(), "image/png"))]
    response = _send(client, teacher, base, request, files, "先列出名单涉及的试卷", "data")
    assert response.status_code == 200, response.text
    first = response.json()
    assert all(p.name in first["reply"] for p in papers) and first["confirm"] is None
    assert observed["id"] in first["reply"]
    preview = client.post(base + "/messages", headers=teacher, json={
        "mode": "data", "message": "把刚才两条按名单逐项改名", "request_id": str(uuid4()),
    })
    assert preview.status_code == 200, preview.text
    observed["approval"] = preview.json()["confirm"]["id"]
    db.expire_all()
    assert [p.name for p in papers] == ["单元卷1", "单元卷2"]
    decision = {"accepted": True, "confirm_id": observed["approval"]}
    approved = client.post(base + "/confirm", headers=teacher, json=decision)
    assert approved.status_code == 200, approved.text
    assert client.post(base + "/confirm", headers=teacher, json=decision).json() == approved.json()
    db.expire_all()
    assert [p.name for p in papers] == ["复习卷1", "复习卷2"]
    final = client.post(base + "/messages", headers=teacher, json={
        "mode": "data", "message": "刚才审批的结果是什么？", "request_id": str(uuid4()),
    })
    assert final.status_code == 200, final.text
    assert approved.json()["reply"] in final.json()["reply"] and final.json()["confirm"] is None


@pytest.mark.parametrize("terminal", ["finish_data", "clarify_data"])
def test_average_only_then_request_details(
    client, teacher, db, resources, monkeypatch, sdk_model, terminal,
):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    _aggregate_dataset(db, db.get(User, resources["owner"]), "attempts", 2)
    base = f"/api/chat/sessions/{resources['session_id']}"
    result_id = ""

    def finish_summary(call):
        nonlocal result_id
        page, = _feedback(call)["pages"]
        result_id = page["result_id"]
        assert page == {"result_id": result_id, "entity": "attempts", "total": 2,
                        "stats": {"aggregate": "avg:score", "count": 2, "value": 50}}
        return {"question": "还需要其他统计吗？"} if terminal == "clarify_data" else {"result_ids": []}

    def request_details(call):
        assert _feedback(call) == {"result_id": result_id, "entity": "attempts", "total": 2,
                                   "stats": {"aggregate": "avg:score", "count": 2, "value": 50}}
        return {"result_id": result_id, "offset": 0, "include_details": True}

    def finish_details(call):
        page = _feedback(call)
        assert page["result_id"] == result_id and page["next_offset"] == 1
        row, = page["items"]
        assert row["position"] == 1 and row["cells"]["得分"] == 0
        return {"result_ids": [result_id]}

    _script(sdk_model, monkeypatch, [
        ("query_data", lambda _: {"queries": [{"entity": "attempts", "aggregate": "avg:score",
                                               "selection": {"limit": 1}}]}),
        (terminal, finish_summary),
        ("read_result_page", lambda _: {"result_id": result_id, "offset": 0}),
        ("read_result_page", request_details),
        ("finish_data", finish_details),
    ])
    first = client.post(base + "/messages", headers=teacher, json={
        "mode": "data", "message": "只告诉我平均分，不要列明细。",
    })
    assert first.status_code == 200, first.text
    reply = first.json()["reply"]
    assert first.json()["done"] == (terminal == "finish_data")
    assert "得分平均：50" in reply and result_id in reply
    assert "学生做题记录：共 2 条记录。" in reply
    assert all(marker not in reply for marker in ("小明", "得分：", "att_", "ID："))
    history = client.get(base, headers=teacher).json()["messages"]
    assert history[-1]["text"] == reply
    assert db.get(DataResult, result_id).last_shown_positions == []
    assert db.query(DataResultPosition).filter_by(result_id=result_id).count() == 0

    followup = client.post(base + "/messages", headers=teacher, json={
        "mode": "data", "message": "现在列出明细，先看第一条。",
    })
    assert followup.status_code == 200, followup.text
    assert "得分：0" in followup.json()["reply"] and "得分：100" not in followup.json()["reply"]
    db.expire_all()
    assert db.get(DataResult, result_id).last_shown_positions == [1]
    assert db.query(DataResultPosition).filter_by(result_id=result_id).one().position == 1


def test_average_with_details_in_same_reply(client, teacher, db, resources, monkeypatch, sdk_model):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    _aggregate_dataset(db, db.get(User, resources["owner"]), "attempts", 2)

    def finish(call):
        page, = _feedback(call)["pages"]
        assert page["stats"]["value"] == 50
        assert [row["cells"]["得分"] for row in page["items"]] == [0, 100]
        return {"result_ids": [page["result_id"]]}

    _script(sdk_model, monkeypatch, [
        ("query_data", lambda _: {"queries": [{"entity": "attempts", "selection": {},
                                               "aggregate": "avg:score", "include_details": True}]}),
        ("finish_data", finish),
    ])
    result = client.post(f"/api/chat/sessions/{resources['session_id']}/messages", headers=teacher,
                         json={"mode": "data", "message": "告诉我平均分，并列出明细。"})
    assert result.status_code == 200, result.text
    reply = result.json()["reply"]
    assert all(marker in reply for marker in ("得分平均：50", "得分：0", "得分：100", "小明"))
    assert db.query(DataResult).one().last_shown_positions == [1, 2]


def test_count_favorites_and_papers_keeps_labels_in_history(
    client, teacher, db, resources, monkeypatch, sdk_model,
):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    owner = db.get(User, resources["owner"])
    _aggregate_dataset(db, owner, "favorites", 1)
    _aggregate_dataset(db, owner, "papers", 2)
    result_ids = {}

    def finish(call):
        pages = _feedback(call)["pages"]
        assert [(p["entity"], p["total"]) for p in pages] == [("favorites", 1), ("papers", 2)]
        for page in pages:
            assert set(page) == {"entity", "result_id", "total", "stats"}
            result_ids[page["entity"]] = page["result_id"]
        return {"result_ids": []}

    _script(sdk_model, monkeypatch, [
        ("query_data", lambda _: {"queries": [
            {"entity": entity, "aggregate": "count", "selection": {}}
            for entity in ("favorites", "papers")
        ]}),
        ("finish_data", finish),
    ])
    base = f"/api/chat/sessions/{resources['session_id']}"
    response = client.post(base + "/messages", headers=teacher, json={
        "mode": "data", "message": "我的收藏和试卷各有多少？",
    })
    assert response.status_code == 200, response.text
    expected = (
        f"题目收藏：共 1 条记录。\n查询结果：{result_ids['favorites']}\n\n"
        f"我的试卷：共 2 条记录。\n查询结果：{result_ids['papers']}"
    )
    assert response.json()["reply"] == expected
    history = client.get(base, headers=teacher)
    assert history.status_code == 200
    assert history.json()["messages"][-1]["text"] == expected


@pytest.mark.parametrize("entity", ["papers", "attempts"])
def test_same_entity_filter_labels_survive_reread_and_history(
    client, teacher, db, resources, monkeypatch, sdk_model, entity,
):
    from app.api import chat

    monkeypatch.setattr(chat, "detect_intent", lambda *a, **kw: {"intent": "data", "confidence": "high"})
    owner = db.get(User, resources["owner"])
    _aggregate_dataset(db, owner, entity, 2)
    if entity == "papers":
        paper = db.query(Paper).filter_by(owner_id=owner.id).first()
        paper.status = "published"
        db.commit()
        conditions = [[{"field": "status", "op": "eq", "value": status}]
                      for status in ("draft", "published")]
        labels = ["草稿", "已发布"]
        totals = [1, 1]
        title = "我的试卷"
    else:
        student = db.query(User).filter_by(account="student").one()
        conditions = [
            [{"field": "student", "op": "eq", "value": name},
             {"field": "score", "op": "ge", "value": 80}]
            for name in (student.display_name, student.id)
        ]
        labels = ["得分≥80、条件组1", "得分≥80、条件组2"]
        totals = [1, 0]
        title = "学生做题记录"
    result_ids = []

    def finish_first(call):
        for page, label, total in zip(_feedback(call)["pages"], labels, totals, strict=True):
            rid = page["result_id"]
            assert page == {"entity": entity, "result_id": rid, "filter_label": label,
                            "total": total, "stats": {"aggregate": "count", "count": total,
                                                      "value": total}}
            result_ids.append(rid)
        return {"result_ids": []}

    def reread(call):
        catalog = json.loads(call.input[-1]["content"])["prior_results"]
        assert [(r["result_id"], r["filter_label"]) for r in catalog] == list(zip(result_ids, labels))
        return {"result_id": result_ids[1], "offset": 0}

    def finish_reread(call):
        assert _feedback(call)["filter_label"] == labels[1]
        assert "items" not in _feedback(call)
        return {"result_ids": [result_ids[1]]}

    _script(sdk_model, monkeypatch, [
        ("query_data", lambda _: {"queries": [
            {"entity": entity, "aggregate": "count", "selection": {"filters": filters}}
            for filters in conditions
        ]}),
        ("finish_data", finish_first), ("read_result_page", reread), ("finish_data", finish_reread),
    ])
    base = f"/api/chat/sessions/{resources['session_id']}"
    replies = []
    for message in ("分别统计两个条件的记录数量。", "再告诉我第二组的数量。"):
        response = client.post(base + "/messages", headers=teacher, json={"mode": "data", "message": message})
        assert response.status_code == 200, response.text
        replies.append(response.json()["reply"])
    groups = [f"{title}（{label}）：共 {n} 条记录。\n查询结果：{rid}"
              for label, n, rid in zip(labels, totals, result_ids, strict=True)]
    assert replies == ["\n\n".join(groups), groups[1]]
    history = client.get(base, headers=teacher).json()["messages"]
    assert [m["text"] for m in history if m["role"] == "assistant"] == replies
    assert db.query(DataResultPosition).count() == 0
