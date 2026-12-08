"""Exercise data reads, attachment matching and approval through the chat boundary."""

import ast
import json
from uuid import uuid4

from app.models import Paper
from app.models.base import new_id
from test_chat_attachments_api import _markup, _png, _send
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
        return {"queries": [{"entity": "papers", "aggregate": "count",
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
