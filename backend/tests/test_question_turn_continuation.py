"""Pending strategy approvals survive clarification without being published early."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models.bank import DocumentChunk
from app.models.chat import ChatSession
from app.models.question import Question as SavedQuestion
from app.schemas.question import Question
from app.services import question_review
from app.services.question_review import ReviewStats, review_questions as real_review
from app.services.rag import chat_attachment_context, question_gen
from sdk_model_support import question_strategy_state
from test_chat_modes import chat_context as chat_context


def _send(client, headers, session_id, message):
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=headers, json={
        "request_id": str(uuid4()), "message": message,
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert "pending_question_batch" not in result["slot_state"]
    assert "question_progress" not in result["slot_state"]
    return result


def _saved_slots(session_id):
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        return json.loads(session.slot_state_json)


def _strategy(sdk_model, *, clarify):
    def decide(call):
        state = question_strategy_state(call)
        if clarify and state["approved"] and state["missing"]:
            return {"decision": {"action": "clarify", "question": "请确认是否继续补足"}}
        if not state["missing"]:
            return {"decision": {"action": "deliver"}}
        group = next(group for group in state["groups"] if group["missing"])
        return {"decision": {
            "action": "generate", "kind": group["type"], "difficulty": group["difficulty"],
            "source_mode": state["task"]["allowed_sources"][0],
            "count": group["missing"],
        }}

    sdk_model.on_tool("question_strategy_step", decide)


def _publish(db, bank, doc, version, exercises):
    text = "# 导数\n## 计算题\n" + "\n".join(
        f"{i}. {stem}" for i, stem in enumerate(exercises, 1)
    )
    doc.original_version = version
    db.add(DocumentChunk(
        id=f"chunk-{version}", bank_id=bank["id"], document_id=doc.id, source_version=version,
        has_original=True, has_simplified=False, page=1, paragraph=1, chunk_index=0,
        chunk_type="question", section="导数", text=text, tokens="", char_count=len(text),
    ))
    db.commit()


@pytest.fixture
def derivative_review(monkeypatch, sdk_model):
    def solve(q, *args, **kwargs):
        coefficient = next(char for char in q.stem if char.isdigit())
        q.answer = coefficient
        q.analysis = f"一次函数的导数等于一次项系数 {coefficient}。"

    monkeypatch.setattr(question_review, "review_questions", real_review)
    monkeypatch.setattr(question_review, "_check_candidate", solve)
    sdk_model.on_reply("duplicate_index", lambda _: '{"verdict":"distinct","duplicate_index":null}')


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

    _strategy(sdk_model, clarify=True)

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
    body = _send(client, teacher, session_id, "出两道中难导数填空题，全新命题")
    assert body["delivery_status"] == "waiting_input" and body["questions"] == []
    saved = _saved_slots(session_id)
    assert saved.get("pending_question_batch", {}).get("signature")
    turn = 1
    _strategy(sdk_model, clarify=False)
    result = _send(client, teacher, session_id, "范围改成积分" if changed else "继续补足")
    assert result["done"] and len(result["questions"]) == 2
    assert "pending_question_batch" not in _saved_slots(session_id)
    assert generated == [("导数", 2), ("积分" if changed else "导数", 2 if changed else 1)]
    if changed:
        assert ("积分", ["pending-0-0"]) in reviewed
        assert all(q["stem"] != "计算0+3" for q in result["questions"])
    else:
        assert reviewed == [("导数", ["pending-0-0"]), ("导数", ["pending-1-0"])]


@pytest.mark.parametrize(("first_mode", "next_modes", "keep_original"), [
    pytest.param("variant_data", ["variant_context"], False, id="data-to-context"),
    pytest.param("variant_context", ["variant_data"], False, id="context-to-data"),
    pytest.param("original", ["original"], False, id="v2-replaces-original"),
    pytest.param("original", ["original"], True, id="v2-renumbers-original"),
    pytest.param("variant_data", ["variant_context", "variant_data"], False, id="allow-both"),
])
def test_continuation_persists_only_current_sources(
    client, teacher, db, chat_context, sdk_model, derivative_review, first_mode, next_modes,
    keep_original,
):
    bank, doc, session_id, _ = chat_context
    stems = {
        "original": ["求函数 $f(x)=2x$ 的导数。", "求函数 $f(x)=7x$ 的导数。", "求函数 $f(x)=8x$ 的导数。"],
        "variant_data": ["求函数 $f(x)=3x$ 的导数。", "求函数 $f(x)=4x$ 的导数。"],
        "variant_context": ["物体位移为 $s(t)=5t$，求速度。", "水量为 $V(t)=6t$，求流量。"],
    }

    def model_for(source, count):
        sdk_model.on_reply("考研数学命题专家", lambda _: json.dumps({
            "questions": [{"type": "compute", "stem": s} for s in stems[source][:count]],
        }))

    def judge_variant(call):
        payload = json.loads(call.messages()[-1]["content"])
        source = payload["requested_transformation"].split("（")[0]
        return json.dumps({"is_variant": payload["candidate"]["stem"] in stems[source]})

    sdk_model.on_reply("判断候选题是否由指定原题改编", judge_variant)
    _publish(db, bank, doc, "v1", stems["original"][:1])
    labels = {"original": "教材原题", "variant_data": "改数据", "variant_context": "换背景"}
    requirements = {"types": [{"type": "compute", "count": 2}], "scope": "导数",
                    "difficulty": "中", "source_mode": first_mode}
    sdk_model.on_tool("request_questions", lambda _: {"requirements": requirements})
    _strategy(sdk_model, clarify=True)
    model_for(first_mode, 1)
    first = _send(client, teacher, session_id, f"出两道中等导数计算题，只要{labels[first_mode]}")
    assert first["delivery_status"] == "waiting_input" and first["batch_id"] is None
    saved, = _saved_slots(session_id)["pending_question_batch"]["candidates"]
    assert saved["question"]["source_mode"] == first_mode
    assert saved["question"]["provenance"]["source_version"] == "v1"

    next_mode = next_modes[0]
    if first_mode == "original":
        original, replacement, other = stems["original"]
        assert saved["question"]["stem"] == original
        assert saved["question"]["provenance"]["chunk_ids"] == ["chunk-v1"]
        assert saved["question"]["provenance"]["question_number"] == "1"
        exercises = [replacement, original if keep_original else other]
        _publish(db, bank, doc, "v2", exercises)
        expected = [(s, "original") for s in exercises]
        requirements = {}
        message = "继续补足"
    elif len(next_modes) > 1:
        expected = [(stems[first_mode][0], first_mode), (stems[next_mode][0], next_mode)]
        requirements = {"allowed_sources": next_modes}
        message = "改数据和换背景都可以，继续补足"
        model_for(next_mode, 1)
    else:
        expected = [(s, next_mode) for s in stems[next_mode]]
        requirements = {"source_mode": next_mode}
        message = f"整批都改为{labels[next_mode]}"
        model_for(next_mode, 2)
    _strategy(sdk_model, clarify=False)
    final = _send(client, teacher, session_id, message)
    assert final["delivery_status"] == "complete" and final["batch_id"]
    persisted = db.scalars(select(SavedQuestion).where(
        SavedQuestion.batch_id == final["batch_id"],
    )).all()
    assert sorted((q.stem, q.source_mode) for q in persisted) == sorted(expected)
    for q in persisted:
        provenance = json.loads(q.provenance_json)
        if first_mode == "original":
            assert provenance["source_version"] == "v2"
            assert provenance["chunk_ids"] == ["chunk-v2"]
            assert provenance["question_number"] == str(exercises.index(q.stem) + 1)
        else:
            assert provenance["source_version"] == "v1"
    if len(next_modes) > 1:
        retained, = (q for q in persisted if q.source_mode == first_mode)
        assert retained.id == saved["question"]["id"]


@pytest.mark.parametrize("change", [
    "replace-book", "unpublish-book", "replace-scope", "exclude-attachment",
    "legacy-attachment", "keep-attachment",
])
def test_continuation_uses_current_variant_parent(
    client, teacher, db, chat_context, sdk_model, derivative_review, monkeypatch, change,
):
    bank, doc, session_id, _ = chat_context
    old_parent, new_parent, old_variant, *fresh = [
        f"求函数 $f(x)={n}x$ 的导数。" for n in (2, 7, 3, 8, 9)
    ]
    book = change in {"replace-book", "unpublish-book"}
    _publish(db, bank, doc, "v1", [old_parent if book else new_parent])
    requirements = {"source_mode": "variant_data", "difficulty": "中",
                    "types": [{"type": "compute", "count": 2}]}
    if book or change == "exclude-attachment":
        requirements["scope"] = "导数"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": requirements})
    nominations = [old_variant]
    sdk_model.on_reply("考研数学命题专家", lambda _: json.dumps({
        "questions": [{"type": "compute", "stem": stem} for stem in nominations],
    }))
    judged = []
    reviewed = []

    def review(db, user, pool, *args, **kwargs):
        reviewed.extend(q.id for q in pool)
        return real_review(db, user, pool, *args, **kwargs)

    def judge(call):
        payload = json.loads(call.messages()[-1]["content"])
        stem, parent = payload["candidate"]["stem"], payload["original"]["stem"]
        judged.append((stem, parent))
        uses_attachment = change in {"keep-attachment", "legacy-attachment"}
        expected = old_parent if stem == old_variant or uses_attachment else new_parent
        return json.dumps({"is_variant": parent == expected})

    sdk_model.on_reply("判断候选题是否由指定原题改编", judge)
    monkeypatch.setattr(question_review, "review_questions", review)
    monkeypatch.setattr(chat_attachment_context, "_run_selector",
                        lambda *a, **kw: {"read_chat_attachment": []})
    _strategy(sdk_model, clarify=True)
    if book:
        first = _send(client, teacher, session_id, "出两道中等导数计算题，只改数据")
    else:
        response = client.post(
            f"/api/chat/sessions/{session_id}/messages", headers=teacher,
            files={"files": ("A.md", old_parent.encode(), "text/markdown")},
            data={"payload": json.dumps({"request_id": str(uuid4()), "mode": "generate",
                                         "message": "按附件内容出两道中等计算题，只改数据"
                                         + ("，范围是导数" if change == "exclude-attachment" else "")})},
        )
        assert response.status_code == 200, response.text
        first = response.json()
    assert first["delivery_status"] == "waiting_input"
    first_state = _saved_slots(session_id)
    saved, = first_state["pending_question_batch"]["candidates"]
    assert saved["parent"]["stem"] == old_parent and saved["question"]["stem"] == old_variant
    assert (old_variant, old_parent) in judged
    judged.clear()
    reviewed.clear()

    requirements = {}
    message = "继续补足"
    expected_parent = new_parent
    if change == "replace-book":
        _publish(db, bank, doc, "v2", [new_parent])
    elif change == "unpublish-book":
        doc.original_version, doc.simplified_version = None, "summary-v1"
        db.commit()
    elif change == "replace-scope":
        message, requirements = "范围改考导数，继续补足", {"scope": "导数"}
    elif change == "exclude-attachment":
        message = "不要用附件 A.md，继续补足"
    else:
        expected_parent = old_parent
        if change == "legacy-attachment":
            session = db.get(ChatSession, session_id, populate_existing=True)
            slots = json.loads(session.slot_state_json)
            slots["pending_question_batch"].pop("attachment_fingerprint", None)
            session.slot_state_json = json.dumps(slots, ensure_ascii=False)
            db.commit()
    nominations = fresh[:1] if change == "keep-attachment" else fresh
    _strategy(sdk_model, clarify=False)
    sdk_model.calls.clear()
    final = _send(client, teacher, session_id, message)
    planner, = (call for call in sdk_model.calls if "request_questions" in call.tools)
    content = planner.input[-1]["content"]
    current = json.loads(content)["current_requirements"]
    assert current == first_state["question_requirements"]
    assert json.loads(content)["current_quotas"] == first["slot_state"]["types"]
    assert "pending_question_batch" not in current
    assert old_variant not in content and saved["question"]["id"] not in content
    if change == "exclude-attachment":
        assert old_parent not in content
    if change != "keep-attachment":
        assert saved["question"]["id"] not in reviewed
        assert (old_variant, old_parent) not in judged
    if change == "unpublish-book":
        assert final["delivery_reason"] == "parent_material_required"
        blocked = _saved_slots(session_id)
        assert "pending_question_batch" not in blocked
        assert blocked["parent_confirmation_pending"] is True
        assert not final["batch_id"] and not db.scalars(select(SavedQuestion)).all()
        return
    assert final["delivery_status"] == "complete", final["reply"]
    persisted = db.scalars(select(SavedQuestion).where(
        SavedQuestion.batch_id == final["batch_id"],
    )).all()
    assert all((stem, expected_parent) in judged for stem in nominations)
    expected_stems = [old_variant, *nominations] if change == "keep-attachment" else nominations
    assert sorted(q.stem for q in persisted) == sorted(expected_stems)
    if change == "keep-attachment":
        assert saved["question"]["id"] in {q.id for q in persisted}
    else:
        assert saved["question"]["id"] not in {q.id for q in persisted}
    for question in persisted:
        if expected_parent == old_parent:
            provenance = json.loads(question.provenance_json)
            assert provenance["source_version"].startswith("attachment:")
            assert provenance["document_name"] == "A.md"
        else:
            version = "v2" if change == "replace-book" else "v1"
            provenance = json.loads(question.provenance_json)
            assert provenance["source_version"] == version
            assert provenance["chunk_ids"] == [f"chunk-{version}"]
