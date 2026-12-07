"""Exercise chapter generation and replay through the authenticated chat API."""

import json
from uuid import uuid4

import pytest

from app.db import SessionLocal
from app.models import Document, DocumentChunk
from app.models.base import new_id
from app.schemas.question import Question
from app.services import chapter_generation
from app.services.question_dedup import DedupOutcome
from app.services.rag import chapter_material, material_retrieval, question_gen
from conftest import create_bank
from test_generation_runs import post_chat
from test_generation_runs import resources as resources


def test_chapter_delivery_enforces_ratio_after_review(
    client, teacher, resources, sdk_model, monkeypatch,
):
    document_id = resources["document_id"]
    titles = ("第一章 导数", "第二章 积分")
    bodies = (
        "导数可以表示函数在一点的变化率。\n## 填空题\n1. 求 x² 在 x=1 处的导数。"
        "\n2. 已知 f(x)=3x，填出其导数：____。",
        "定积分可以计算曲边梯形的面积。积分与导数的关系由微积分基本定理刻画。",
    )
    with SessionLocal.begin() as db:
        doc = db.get(Document, document_id)
        assert doc is not None
        doc.original_version = "chapter-test"
        for index, (title, body) in enumerate(zip(titles, bodies, strict=True)):
            text = f"# {title}\n{body}"
            db.add(DocumentChunk(
                id=new_id("ch"), bank_id=resources["bank_id"], document_id=document_id,
                source_version="chapter-test", has_original=True, has_simplified=False,
                page=index + 1, chunk_index=index, chunk_type="general",
                section=title, text=text, tokens="", char_count=len(text),
            ))

    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "chapter_requirements": {
            "chapters": ["导数", "第2章"], "minimum_per_chapter": 3,
            "maximum_original_percent": 35, "required_types": ["blank", "proof"],
            "type_quotas": [{"type": "proof", "count": 2, "exact": True}],
            "detailed_analysis": True,
        },
    }})

    plan_attempts = []

    def allocate(_name, _instructions, payload, *_args, **_kwargs):
        planner_input = json.loads(payload)
        plan_attempts.append(planner_input)
        first, second = planner_input["chapters"]
        assert first["verified_original_counts"]["blank"] >= 1
        assert second["verified_original_counts"] == {}
        first_proof = 2 if len(plan_attempts) > 1 else 3
        return {"groups": [
            {"chapter_id": chapter["id"], "type": kind, "difficulty": "中",
             "source_mode": source, "count": count}
            for chapter, kind, source, count in (
                (first, "blank", "original", 1), (first, "proof", "new", first_proof),
                (second, "blank", "new", 1), (second, "proof", "new", 2),
            )
        ]}

    calls = []

    def generate(params, *_args, chapter_original_blocks_fn, **_kwargs):
        assert params.target_chapter is not None
        chapter_title = params.target_chapter.title
        blocks, _ = chapter_original_blocks_fn(params)
        assert all(text not in block["text"] for block in blocks
                   for text in titles if text != chapter_title)
        assert params.detailed_analysis
        kind = params.types[0].type
        calls.append((chapter_title, kind, params.source_mode))
        if chapter_title == titles[0] and kind == "proof" and params.types[0].count == 1:
            return []
        count = (1 if chapter_title == titles[0] else params.types[0].count)
        return [Question(
            type=kind, difficulty=params.difficulty, stem=f"{chapter_title} {kind.value} {index}", answer="参考答案",
            analysis="由条件逐步推导结论。",
            classification="original" if params.source_mode == "original" else "innovative",
        ) for index in range(count)]

    monkeypatch.setattr(chapter_generation.sdk_runtime, "run_json_agent", allocate)
    monkeypatch.setattr(question_gen, "generate_questions", generate)
    monkeypatch.setattr(chapter_generation.QuestionDeduper, "check", lambda *_: DedupOutcome())
    request_id = str(uuid4())
    response = post_chat(client, teacher, resources, request_id=request_id,
                         message="按章出题，每章至少三道，原题不超过35%，含填空和证明，附详细解析")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "chapter_delivery" in payload, payload["reply"]
    first, second = payload["chapter_delivery"]["chapters"]
    assert (first["delivered"], first["original"], first["missing_types"]) == (1, 0, ["blank", "proof"])
    assert not first["complete"]
    assert second["delivered"] == 3 and second["complete"]
    assert {question["target_chapter"]["title"] for question in payload["questions"]} == set(titles)
    assert all(question["source_mode"] == "new" for question in payload["questions"])
    base = f"/api/chat/sessions/{resources['session_id']}"
    recovered = client.get(f"{base}/requests/{request_id}", headers=teacher).json()["result"]
    assert recovered["chapter_delivery"] == payload["chapter_delivery"]
    assert len(calls) == 7
    assert "题型数量" in plan_attempts[1]["previous_error"]
    history = client.get(base, headers=teacher).json()["messages"]
    assert history[-1]["chapter_delivery"] == payload["chapter_delivery"]
    latest = client.get("/api/generate/batches/latest", headers=teacher).json()
    assert latest["chapter_delivery"] == payload["chapter_delivery"]
    batch_path = f"/api/generate/batches/{payload['batch_id']}"
    stored = client.get(batch_path, headers=teacher)
    assert stored.status_code == 200
    assert stored.json() == latest


@pytest.mark.parametrize("missing_chapter", [False, True])
def test_native_publication_keeps_contents_for_whole_book_checks(client, teacher, missing_chapter):
    bank_id = create_bank(client, teacher)["id"]
    contents = "- 第一章 导数\n- 第二章 积分\n"
    if missing_chapter:
        contents += "- 第三章 级数\n"
    source = f"""## 目录

{contents}

## 第一章 导数

导数表示函数在一点的瞬时变化率。

## 第二章 积分

定积分用于计算曲线下的净面积。

## 附录A常用公式

这里的附录材料不属于积分章。
"""
    response = client.post(
        f"/api/banks/{bank_id}/documents", headers=teacher,
        files={"file": ("textbook.md", source.encode("utf-8"), "text/markdown")},
    )
    assert response.status_code == 202, response.text
    scope = material_retrieval.pin_material(bank_id, response.json()["document_id"])
    assert scope.original_version
    catalog, materials = chapter_material.load_snapshot(scope)
    assert catalog.complete is not missing_chapter, catalog.reason
    assert [chapter.title for chapter in catalog.chapters] == ["第一章 导数", "第二章 积分"]
    assert all(
        "附录材料" not in block["text"]
        for material in materials.values() for block in material.original_blocks
    )
