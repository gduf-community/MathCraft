"""Exercise question planning through HTTP, the real SDK tools and isolated storage."""

import json
from collections import Counter
from itertools import count
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import ChatMessage, ChatRequest, ChatSession, Document, GenerationBatch
from app.models.base import new_id
from app.models.bank import DocumentChunk
from app.models.question import Question as SavedQuestion
from app.services.rag import chapter_material, chat_flow, material_retrieval
from app.services import question_turn
from app.services.rag.llm import LLMError
from sdk_model_support import FakeSdkModel, SdkCall, question_strategy_state
from test_chat_modes import chat_context as chat_context


_INTERNAL_SLOTS = {
    "question_requirements", "question_plan", "question_progress", "pending_question_batch",
    "_planning_context",
}
_PRIVATE_EVIDENCE = "private-parent-evidence-not-for-public-responses"


@pytest.fixture
def published_context(chat_context):
    """Publish synthetic chapter evidence without replacing the generation pipeline."""
    bank, doc, session_id, owner = chat_context
    chapters = [
        ("第一章 导数", "1. 求函数 $f(x)=2x$ 的导数。\n2. 求函数 $f(x)=x^2$ 的导数。"),
        ("第二章 积分", "1. 计算定积分 $\\int_0^1 x\\,dx$。\n2. 计算不定积分 $\\int x^2\\,dx$。"),
    ]
    with SessionLocal.begin() as db:
        document = db.get(Document, doc.id)
        document.original_version = "plan-source-v1"
        document.chapter_contents_json = json.dumps([title for title, _ in chapters])
        for index, (title, exercises) in enumerate(chapters):
            text = f"## {title}\n\n### 计算题\n\n{exercises}\n"
            db.add(DocumentChunk(
                id=f"plan-chapter-{index}", bank_id=bank["id"], document_id=doc.id,
                source_version="plan-source-v1", has_original=True, has_simplified=False,
                page=index + 1, paragraph=1, chunk_index=index, chunk_type="question",
                section=title, text=text, tokens="", char_count=len(text),
            ))
    return bank, doc, session_id, owner


def _assert_public(payload: dict) -> None:
    assert not _INTERNAL_SLOTS.intersection(payload.get("slot_state", {}))
    assert _PRIVATE_EVIDENCE not in json.dumps(payload, ensure_ascii=False)
    if payload.get("question_plan") is not None:
        assert set(payload["question_plan"]) == {"total_count", "reason", "allocations"}
        for allocation in payload["question_plan"]["allocations"]:
            assert set(allocation) == {"target_chapter", "type", "difficulty", "count"}


def _saved_plan() -> dict:
    return {
        "requirements": {"scope": "导数", "total_count": 3,
                         "constraints": [{"id": "private", "text": _PRIVATE_EVIDENCE}]},
        "allocations": [
            {"target_chapter": None, "type": "single", "difficulty": "中", "count": 2},
            {"target_chapter": None, "type": "compute", "difficulty": "高", "count": 1},
        ],
        "reason": "先练习基础概念，再安排一道综合计算。",
        "original_version": "internal-version", "simplified_version": None,
        "catalog": [], "catalog_complete": False,
    }


def test_session_recovers_read_only_plan_without_exposing_or_rewriting_evidence(
    client, teacher, student, chat_context, sdk_model,
) -> None:
    """Reload projects saved quotas and never returns candidate or material evidence."""
    _, _, session_id, _ = chat_context
    plan = _saved_plan()
    stored = {
        "scope": "导数", "question_plan": plan,
        "question_requirements": plan["requirements"],
        "question_progress": {"published_questions": [{"parent": _PRIVATE_EVIDENCE}]},
        "pending_question_batch": {"candidates": [{"parent": _PRIVATE_EVIDENCE}]},
    }
    serialized = json.dumps(stored, ensure_ascii=False)
    with SessionLocal.begin() as db:
        db.get(ChatSession, session_id).slot_state_json = serialized
    calls_before = len(sdk_model.calls)
    base = f"/api/chat/sessions/{session_id}"
    response = client.get(base, headers=teacher)
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["question_plan"] == {
        "total_count": 3, "reason": plan["reason"], "allocations": plan["allocations"],
    }
    _assert_public(detail)
    assert client.get(base, headers=student).status_code == 404
    assert len(sdk_model.calls) == calls_before
    with SessionLocal() as db:
        assert db.get(ChatSession, session_id).slot_state_json == serialized


@pytest.mark.parametrize("invalid_plan", [
    "invalid historical state",
    {"allocations": [{"type": "compute", "difficulty": "中", "count": -1}],
     "reason": "损坏的旧计划"},
    {"allocations": [{"type": "unknown", "difficulty": "中", "count": 1}],
     "reason": "损坏的旧计划"},
])
def test_unreadable_saved_plan_does_not_break_session_recovery_or_leak_state(
    client, teacher, chat_context, invalid_plan,
) -> None:
    """Malformed historical plans remain private while the rest of the session loads."""
    _, _, session_id, _ = chat_context
    with SessionLocal.begin() as db:
        db.get(ChatSession, session_id).slot_state_json = json.dumps({
            "scope": "导数", "question_plan": invalid_plan,
            "question_requirements": {"constraints": [_PRIVATE_EVIDENCE]},
            "pending_question_batch": {"candidates": [_PRIVATE_EVIDENCE]},
        })
    response = client.get(f"/api/chat/sessions/{session_id}", headers=teacher)
    assert response.status_code == 200, response.text
    assert response.json().get("question_plan") is None
    _assert_public(response.json())


def _chapter_strategy(sdk_model: FakeSdkModel) -> None:
    def decide(call: SdkCall) -> dict:
        state = question_strategy_state(call)
        missing = [group for group in state["groups"] if group["missing"]
                   and group["remaining_generations"]]
        if not missing:
            return {"decision": {"action": "deliver"}}
        group = missing[0]
        return {"decision": {
            "action": "generate", "chapter_id": group.get("chapter_id"),
            "kind": group["type"], "difficulty": group["difficulty"],
            "count": group["missing"], "source_mode": "new",
        }}

    sdk_model.on_tool("question_strategy_step", decide)


def _assert_replay_and_recovery(client, teacher, session_id, body, delivery, sdk_model) -> None:
    base = f"/api/chat/sessions/{session_id}"
    calls_before = len(sdk_model.calls)
    replay = client.post(f"{base}/messages", headers=teacher, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json() == delivery
    receipt = client.get(f"{base}/requests/{body['request_id']}", headers=teacher)
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["status"] == "done"
    assert receipt.json()["result"] == delivery
    detail = client.get(base, headers=teacher)
    assert detail.status_code == 200, detail.text
    assert detail.json()["question_plan"] == delivery["question_plan"]
    assert len(detail.json()["messages"]) == 2
    _assert_public(detail.json())
    _assert_public(receipt.json()["result"])
    assert len(sdk_model.calls) == calls_before
    with SessionLocal() as db:
        questions = db.scalars(select(SavedQuestion)).all()
        assert Counter(question.id for question in questions) == Counter(
            question["id"] for question in delivery["questions"]
        )
        assert len(db.scalars(select(GenerationBatch)).all()) == 1
        assert len(db.scalars(select(ChatRequest)).all()) == 1


def test_message_persists_exact_type_and_difficulty_plan_and_replays_once(
    client, teacher, published_context, sdk_model,
) -> None:
    """An explicit legacy requirements tool call still uses the actual generation pipeline."""
    _, _, session_id, _ = published_context
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "source_mode": "new", "scope": "导数", "types": [
            {"type": "single", "difficulty": "中", "count": 2},
            {"type": "compute", "difficulty": "高", "count": 1},
        ],
    }})
    _chapter_strategy(sdk_model)
    body = {"request_id": str(uuid4()), "mode": "generate",
            "message": "出2道中等单选和1道高难计算，范围为导数，全部全新命题。"}
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher, json=body)
    assert response.status_code == 200, response.text
    delivery = response.json()
    assert delivery["done"] and delivery["delivery_status"] == "complete", delivery
    assert delivery["question_plan"]["total_count"] == 3
    assert delivery["question_plan"]["reason"]
    assert Counter((item["type"], item["difficulty"], item["count"])
                   for item in delivery["question_plan"]["allocations"]) == {
        ("single", "中", 2): 1, ("compute", "高", 1): 1,
    }
    with SessionLocal() as db:
        questions = db.scalars(select(SavedQuestion).where(
            SavedQuestion.batch_id == delivery["batch_id"],
        )).all()
        assert Counter((question.type, question.difficulty) for question in questions) == {
            ("single", "中"): 2, ("compute", "高"): 1,
        }
        assert all(question.source_mode == "new" and question.classification == "innovative"
                   and question.target_chapter_json is None for question in questions)
    _assert_public(delivery)
    _assert_replay_and_recovery(client, teacher, session_id, body, delivery, sdk_model)


@pytest.mark.parametrize(("explicit_total", "require_parent"), [
    (True, False), (True, True), (False, False),
], ids=["eight-new", "eight-new-from-parent", "model-chooses-total"])
def test_model_allocates_missing_counts_and_difficulties_without_inventing_user_constraints(
    client, teacher, published_context, sdk_model, explicit_total, require_parent,
) -> None:
    """Model allocations execute immediately while user requirements retain their original scope."""
    _, _, session_id, _ = published_context
    requirements = {"scope": "导数的几何意义", "allowed_types": ["single", "compute"]}
    total = 8 if explicit_total else 3
    if explicit_total:
        requirements["total_count"] = total
        requirements["allowed_sources"] = ["new"]
    if require_parent:
        requirements["require_parent"] = True
    allocations = [
        {"target_chapter": None, "type": "single", "difficulty": "低", "count": 1},
        {"target_chapter": None, "type": "compute", "difficulty": "高", "count": total - 1},
    ]
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "requirement_updates": [{"action": "set", "requirements": requirements}],
        "question_plan": {"requirements": {}, "allocations": allocations,
                          "reason": "用一道基础单选检查概念，其余综合计算练习方法。"},
    }})
    _chapter_strategy(sdk_model)
    body = {"request_id": str(uuid4()), "mode": "generate",
            "message": ("按导数的几何意义出8道全新题，包含单选和计算，难度由你安排。" if explicit_total
                        else "按导数的几何意义出一些单选和计算题，数量和难度由你安排。")}
    if require_parent:
        body["message"] += "每题都必须基于母题。"
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher, json=body)
    assert response.status_code == 200, response.text
    delivery = response.json()
    if require_parent:
        assert delivery["delivery_reason"] == "parent_material_required"
        assert delivery["slot_state"]["parent_confirmation_pending"]
        assert delivery["questions"] == [] and delivery["batch_id"] is None
        return
    assert delivery["done"] and delivery["delivery_status"] == "complete", delivery
    assert delivery["question_plan"]["total_count"] == total
    assert delivery["question_plan"]["allocations"] == allocations
    with SessionLocal() as db:
        saved = json.loads(db.get(ChatSession, session_id).slot_state_json)["question_requirements"]
        assert saved["total_count"] == (total if explicit_total else None)
        assert saved["allowed_sources"] == (["new"] if explicit_total else None)
        assert saved["difficulties"] is None and saved["quotas"] == []
        questions = db.scalars(select(SavedQuestion)).all()
        assert Counter((question.type, question.difficulty) for question in questions) == {
            ("single", "低"): 1, ("compute", "高"): total - 1,
        }
        assert all(question.source_mode == "new" and question.classification == "innovative"
                   and question.provenance_json is None for question in questions)
    _assert_public(delivery)
    _assert_replay_and_recovery(client, teacher, session_id, body, delivery, sdk_model)


@pytest.mark.parametrize("capped_sources", [False, True], ids=["new-only", "chapter-original-caps"])
def test_multichapter_plan_persists_chapter_sources_and_counts_before_replay(
    client, teacher, published_context, sdk_model, capped_sources,
) -> None:
    """A total and chapter minimum become one finite, persisted cross-chapter delivery."""
    bank, doc, session_id, _ = published_context
    scope = material_retrieval.pin_material(bank["id"], doc.id)
    catalog, _ = chapter_material.load_snapshot(scope)
    assert catalog.complete, catalog.reason
    chapters = [{"id": chapter.id, "title": chapter.title} for chapter in catalog.chapters]
    assert [chapter["title"] for chapter in chapters] == ["第一章 导数", "第二章 积分"]
    requirements = {
        "scope": "整本教材", "all_chapters": True, "minimum_per_chapter": 1,
        "total_count": 4 if capped_sources else 3,
        "allowed_types": ["compute"], "difficulties": ["中"],
        "allowed_sources": ["original", "new"] if capped_sources else ["new"],
    }
    if capped_sources:
        requirements.update({"maximum_original_percent": 50, "chapter_sources": [
            {"target_chapter": chapters[0], "maximum_original_percent": 30},
            {"target_chapter": chapters[1], "maximum_original_percent": 50},
        ]})
    allocations = [
        {"target_chapter": chapters[0], "type": "compute", "difficulty": "中",
         "count": 2 if capped_sources else 1},
        {"target_chapter": chapters[1], "type": "compute", "difficulty": "中", "count": 2},
    ]
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "requirement_updates": [{"action": "set", "requirements": requirements}],
        "question_plan": {
            "requirements": requirements, "allocations": allocations,
            "reason": "先覆盖两章，按总量分配计算练习，并遵守各章取材要求。",
            "catalog": chapters, "catalog_complete": True,
            "original_version": scope.original_version,
            "simplified_version": scope.simplified_version,
        },
    }})
    prompts = []
    exponents = count(11)

    def generate(call: SdkCall) -> str:
        prompt = str(call.messages()[-1]["content"])
        prompts.append(prompt)
        exponent = next(exponents)
        stem = (f"计算定积分 $\\int_0^1 x^{exponent}\\,dx$。" if "第二章 积分" in prompt
                else f"求函数 $f(x)=x^{exponent}$ 的导数。")
        return json.dumps({"questions": [{"type": "compute", "stem": stem}]})

    sdk_model.on_reply("考研数学命题专家", generate)
    sdk_model.on_reply("duplicate_index", lambda _: '{"verdict":"distinct","duplicate_index":null}')
    _chapter_strategy(sdk_model)
    original_attempts = set()
    if capped_sources:
        def mix_sources(call: SdkCall) -> dict:
            state = question_strategy_state(call)
            groups = [group for group in state["groups"] if group["missing"]
                      and group["remaining_generations"]]
            if not groups:
                return {"decision": {"action": "deliver"}}
            group = groups[0]
            source = "new" if group["chapter_id"] in original_attempts else "original"
            original_attempts.add(group["chapter_id"])
            return {"decision": {
                "action": "generate", "chapter_id": group["chapter_id"],
                "kind": group["type"], "difficulty": group["difficulty"],
                "count": group["missing"], "source_mode": source,
            }}

        sdk_model.on_tool("question_strategy_step", mix_sources)
    body = {"request_id": str(uuid4()), "mode": "generate",
            "message": ("整本教材出4道中等计算题，每章至少1道。允许原题和创新，原题全局不超过50%，"
                        "导数章不超过30%，积分章不超过50%。" if capped_sources else
                        "整本教材出3道中等计算题，每章至少1道，全部全新命题。")}
    response = client.post(f"/api/chat/sessions/{session_id}/messages", headers=teacher, json=body)
    assert response.status_code == 200, response.text
    delivery = response.json()
    assert delivery["done"] and delivery["delivery_status"] == "complete", delivery
    assert delivery["question_plan"]["total_count"] == (4 if capped_sources else 3)
    assert delivery["question_plan"]["allocations"] == allocations
    with SessionLocal() as db:
        rows = db.scalars(select(SavedQuestion).where(
            SavedQuestion.batch_id == delivery["batch_id"],
        )).all()
        assert Counter(json.loads(row.target_chapter_json)["title"] for row in rows) == {
            "第一章 导数": 2 if capped_sources else 1, "第二章 积分": 2,
        }
        assert all(row.type == "compute" and row.difficulty == "中" for row in rows)
        sources = Counter((json.loads(row.target_chapter_json)["title"], row.source_mode)
                          for row in rows)
        if capped_sources:
            assert sources["第一章 导数", "new"] == 2
            assert sources["第一章 导数", "original"] == 0
            assert sources["第二章 积分", "original"] <= 1
            assert sources["第二章 积分", "new"] >= 1
            assert all(row.source_mode in ("original", "new") for row in rows)
        else:
            assert sources == {("第一章 导数", "new"): 1, ("第二章 积分", "new"): 2}
        assert all(
            row.classification == ("original" if row.source_mode == "original" else "innovative")
            for row in rows
        )
        assert all(json.loads(row.target_chapter_json) in chapters for row in rows)
        assert all("积分" not in row.stem for row in rows
                   if json.loads(row.target_chapter_json)["title"] == "第一章 导数")
        assert all("定积分" in row.stem for row in rows
                   if json.loads(row.target_chapter_json)["title"] == "第二章 积分")
    assert prompts
    assert all(not ("第一章 导数" in prompt and "第二章 积分" in prompt) for prompt in prompts)
    _assert_public(delivery)
    _assert_replay_and_recovery(client, teacher, session_id, body, delivery, sdk_model)


@pytest.mark.parametrize("partial_catalog", [False, True], ids=["missing-scope", "missing-chapter"])
def test_latest_constraint_replaces_prior_instruction_without_resetting_source_permission(
    client, teacher, published_context, sdk_model, partial_catalog,
) -> None:
    """A later edit changes the solver instruction and retains unrelated confirmed requirements."""
    _, doc, session_id, _ = published_context
    base = f"/api/chat/sessions/{session_id}"
    scope_edit = {}
    clarification = "请补充考查范围。"
    first_scope = "范围稍后补充"
    if partial_catalog:
        with SessionLocal.begin() as db:
            db.get(Document, doc.id).chapter_contents_json = json.dumps(
                ["第一章 导数", "第二章 积分", "第三章 级数"], ensure_ascii=False,
            )
        scope_edit = {"scope": "第三章 级数"}
        clarification = "第三章的正文边界无法核验，可以改按已定位的导数知识点出题吗？"
        first_scope = "范围为第三章级数"
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "requirement_updates": [{"action": "set", "requirements": {
            **scope_edit,
            "total_count": 1, "allowed_types": ["compute"],
            "allowed_sources": ["new"], "maximum_original_count": 0,
            "constraints": [{"id": "solution-methods", "text": "解析给出两种解法"}],
        }}],
        "clarification": clarification, "clarification_reason": "scope_unresolved",
    }})
    first = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()), "mode": "generate",
        "message": f"先记录一道计算题，只允许全新命题，解析给出两种解法，{first_scope}。",
    })
    assert first.status_code == 200, first.text
    assert first.json()["reply"] == clarification and not first.json()["done"]
    assert first.json()["questions"] == [] and first.json()["batch_id"] is None
    if partial_catalog:
        with SessionLocal() as db:
            state = json.loads(db.get(ChatSession, session_id).slot_state_json)
            assert state["question_requirements"]["scope"] == "第三章 级数"
            assert "question_plan" not in state
    _assert_public(first.json())
    def replan(call: SdkCall) -> dict:
        context = question_strategy_state(call)
        assert context["task_state"] == "continuing"
        assert context["pending_clarification"] == clarification
        assert context["current_requirements"]["allowed_sources"] == ["new"]
        if partial_catalog:
            assert context["current_requirements"]["scope"] == "第三章 级数"
            assert context["planning_material"]["catalog"]
            assert not context["planning_material"]["catalog_complete"]
        return {"requirements": {
            "task_action": "continue",
            "requirement_updates": [{"action": "replace", "requirements": {
                "scope": "导数",
                "constraints": [{"id": "solution-methods", "text": "解析只给出一种解法"}],
            }}],
            "question_plan": {
                "requirements": {}, "reason": "保留一道计算题，按常规中等难度执行最新解析要求。",
                "allocations": [{"target_chapter": None, "type": "compute",
                                 "difficulty": "中", "count": 1}],
            },
        }}

    sdk_model.on_tool("request_questions", replan)
    _chapter_strategy(sdk_model)
    second = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": str(uuid4()),
        "message": ("就按你建议的范围，解析改为一种解法。" if partial_catalog else
                    "范围为导数，解析改为一种解法，其他要求不变。"),
    })
    assert second.status_code == 200, second.text
    delivery = second.json()
    feedback = [item["output"] for call in sdk_model.calls if isinstance(call.input, list)
                for item in call.input if item.get("type") == "function_call_output"]
    assert delivery["done"] and delivery["delivery_status"] == "complete", (delivery, feedback)
    assert delivery["question_plan"]["total_count"] == 1
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        requirements = json.loads(session.slot_state_json)["question_requirements"]
        assert requirements["scope"] == "导数"
        assert requirements["constraints"] == [
            {"id": "solution-methods", "text": "解析只给出一种解法"},
        ]
        assert requirements["allowed_sources"] == ["new"]
        assert requirements["maximum_original_count"] == 0
        row, = db.scalars(select(SavedQuestion)).all()
        assert row.source_mode == "new" and row.classification == "innovative"
    generation_calls = [call for call in sdk_model.calls if "考研数学命题专家" in call.instructions]
    assert generation_calls
    assert all("解析只给出一种解法" in str(call.messages()) for call in generation_calls)
    assert all("解析给出两种解法" not in str(call.messages()) for call in generation_calls)
    _assert_public(delivery)


@pytest.mark.parametrize("block_at", [None, "initial_review", "refill"])
def test_partial_publication_continues_from_saved_rows_without_republishing_first_chapter(
    client, teacher, published_context, sdk_model, monkeypatch, block_at,
) -> None:
    """A new HTTP turn fills the outstanding chapter and preserves the first batch's receipt."""
    bank, doc, session_id, _ = published_context
    scope = material_retrieval.pin_material(bank["id"], doc.id)
    catalog, _ = chapter_material.load_snapshot(scope)
    assert catalog.complete, catalog.reason
    chapters = [{"id": chapter.id, "title": chapter.title} for chapter in catalog.chapters]
    requirements = {"scope": "整本教材", "all_chapters": True, "total_count": 2,
                    "allowed_types": ["compute"], "difficulties": ["中"],
                    "allowed_sources": ["new"]}
    allocations = [{"target_chapter": chapter, "type": "compute", "difficulty": "中", "count": 1}
                   for chapter in chapters]
    plan = {"requirements": {}, "allocations": allocations,
            "reason": "每章安排一道中等计算题，合计两道。"}
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "requirement_updates": [{"action": "set", "requirements": requirements}],
        "question_plan": plan,
    }})
    generated = []
    integral_chapter_available = False
    balance_failures = []

    def balance_error(*_args, **_kwargs):
        from app.schemas.model_diagnostic import ModelDiagnostic

        balance_failures.append(402)
        raise LLMError("private-provider-body", diagnostic=ModelDiagnostic(kind="http", http_status=402))

    if block_at == "initial_review":
        from app.services import question_review

        monkeypatch.setattr(question_review, "_review_json", balance_error)
    elif block_at == "refill":
        from app.services.rag import question_gen

        real_generate = question_gen.generate_questions
        integral_rounds = 0

        def refill(params, *args, **kwargs):
            nonlocal integral_rounds
            if params.target_chapter.title == "第二章 积分" and not integral_chapter_available:
                integral_rounds += 1
                if integral_rounds > 1:
                    balance_error()
            return real_generate(params, *args, **kwargs)

        monkeypatch.setattr(question_gen, "generate_questions", refill)

    def generate(call: SdkCall) -> str:
        prompt = str(call.messages()[-1]["content"])
        chapter = "第二章 积分" if "第二章 积分" in prompt else "第一章 导数"
        generated.append(chapter)
        if chapter == "第二章 积分" and not integral_chapter_available:
            return '{"questions":[]}'
        stem = ("计算定积分 $\\int_0^1 x^{29}\\,dx$。" if chapter == "第二章 积分"
                else "求函数 $f(x)=x^{17}$ 的导数。")
        return json.dumps({"questions": [{"type": "compute", "stem": stem}]})

    sdk_model.on_reply("考研数学命题专家", generate)
    sdk_model.on_reply("duplicate_index", lambda _: '{"verdict":"distinct","duplicate_index":null}')

    base = f"/api/chat/sessions/{session_id}"
    first_body = {"request_id": str(uuid4()), "mode": "generate",
                  "message": "整本教材每章出1道中等计算题，总共2道，全部全新命题。"}
    first = client.post(f"{base}/messages", headers=teacher, json=first_body)
    assert first.status_code == 200, first.text
    partial = first.json()
    if block_at:
        assert balance_failures == [402]
        assert partial["delivery_reason"] == "model_balance", partial
        assert "余额不足" in partial["reply"]
        assert "private-provider-body" not in str(partial)
    if block_at == "initial_review":
        assert partial["delivery_status"] == "failed" and not partial["batch_id"]
        assert not partial["questions"] and "余额不足" in partial["error"]["message"]
        return
    assert partial["delivery_status"] == "partial" and partial["batch_id"], partial
    if block_at is None:
        assert partial["delivery_reason"] == "generation_budget_exhausted"
    assert "第二章 积分" in generated
    first_question, = partial["questions"]
    assert first_question["target_chapter"] == chapters[0]
    _assert_public(partial)
    with SessionLocal() as db:
        saved, = db.scalars(select(SavedQuestion)).all()
        assert saved.id == first_question["id"] and saved.batch_id == partial["batch_id"]
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "task_action": "continue",
    }})
    integral_chapter_available = True
    generated.clear()
    second_body = {"request_id": str(uuid4()), "message": "继续补足尚未完成的章节，其他要求不变。"}
    second = client.post(f"{base}/messages", headers=teacher, json=second_body)
    assert second.status_code == 200, second.text
    complete = second.json()
    assert complete["done"] and complete["delivery_status"] == "complete", complete
    second_question, = complete["questions"]
    assert second_question["target_chapter"] == chapters[1]
    assert second_question["id"] != first_question["id"]
    assert complete["batch_id"] != partial["batch_id"]
    assert generated == ["第二章 积分"]
    _assert_public(complete)
    calls_before = len(sdk_model.calls)
    assert client.post(f"{base}/messages", headers=teacher, json=first_body).json() == partial
    assert client.post(f"{base}/messages", headers=teacher, json=second_body).json() == complete
    assert len(sdk_model.calls) == calls_before
    with SessionLocal() as db:
        rows = db.scalars(select(SavedQuestion)).all()
        assert {row.id for row in rows} == {first_question["id"], second_question["id"]}
        assert len(db.scalars(select(GenerationBatch)).all()) == 2
        assert len(db.scalars(select(ChatRequest)).all()) == 2
        progress = json.loads(db.get(ChatSession, session_id).slot_state_json)["question_progress"]
        assert set(progress["published_question_ids"]) == {row.id for row in rows}
    detail = client.get(base, headers=teacher)
    assert detail.status_code == 200, detail.text
    assert detail.json()["question_plan"] == complete["question_plan"]
    _assert_public(detail.json())


@pytest.mark.parametrize("resume_mode", ["continue", "failed", "canceled"])
def test_sdk_temporary_chapter_submission_executes_and_continues_on_pinned_original(
    client, teacher, chat_context, sdk_model, monkeypatch, resume_mode,
) -> None:
    """Bind a missing chapter on submission and reuse that version on continuation or retry."""
    bank, doc, session_id, _ = chat_context
    texts = [
        ("1.1 导数", "### 1.1 导数\n导数表示瞬时变化率。\n1. 求函数的导数。"),
        ("2.1 尚未定位的小节", "### 2.1 尚未定位的小节\n这部分正文不属于已定位的第一章。"),
        ("第五章 积分", "## 第五章 积分\n定积分用于计算面积。\n1. 计算定积分。"),
    ]
    with SessionLocal.begin() as db:
        document = db.get(Document, doc.id)
        document.original_version = "temporary-v1"
        document.chapter_contents_json = None
        for index, (section, text) in enumerate(texts):
            db.add(DocumentChunk(
                id=f"temporary-{index}", bank_id=bank["id"], document_id=doc.id,
                source_version="temporary-v1", has_original=True, has_simplified=False,
                page=index + 13, paragraph=index + 1, chunk_index=index, chunk_type="text",
                section=section, text=text, tokens="", char_count=len(text),
            ))
    pages_read = []
    root_reference = ""
    official = {}
    local = {"id": "local_1", "title": "第一章 导数"}
    submitted_anchors = []

    def submit(call):
        feedback = question_strategy_state(call)
        if not submitted_anchors:
            assert [row["paragraph"] for row in feedback["paragraphs"]] == [3]
            assert feedback["next_paragraph"] is None
            end_anchor = "不存在的章末"
        else:
            assert feedback["validation_errors"], feedback
            end_anchor = "求函数的导数。"
        submitted_anchors.append(end_anchor)
        return {"requirements": {
            "task_action": "new",
            "chapter_proposals": [{
                "local_id": local["id"], "title": local["title"],
                "start_paragraph": 1, "end_paragraph": 1,
                "start_anchor": "1.1 导数", "end_anchor": end_anchor,
                "basis": "第13页的导数小节在下一段小节重新起号前结束。",
            }],
            "requirement_updates": [{"action": "set", "requirements": {
                "scope": "整本教材", "all_chapters": True, "total_count": 2,
                "minimum_per_chapter": 1, "allowed_sources": ["new"],
                "allowed_types": ["compute"], "difficulties": ["中"],
            }}],
            "question_plan": {"requirements": {}, "reason": "先按已定位的两个章节安排练习。",
                              "allocations": [
                                  {"target_chapter": chapter, "type": "compute",
                                   "difficulty": "中", "count": 1} for chapter in (local, official)
                              ]},
        }}

    def read(call):
        nonlocal root_reference, official
        feedback = question_strategy_state(call)
        if not pages_read:
            assert set(call.tools) == {"search_material", "read_source", "request_questions"}
            official, = feedback["planning_material"]["catalog"]
            assert official["title"] == "第五章 积分"
            root_reference, = (row["reference_id"] for row in feedback["source_index"]
                               if row["kind"] == "textbook")
            start = 1
        else:
            assert [row["paragraph"] for row in feedback["paragraphs"]] == [pages_read[-1]]
            if pages_read[-1] == 1:
                assert feedback["paragraphs"][0]["pages"] == [13]
            start = feedback["next_paragraph"]
        pages_read.append(start)
        if start == 3:
            sdk_model.on_tool("request_questions", submit)
        return {"reference_id": root_reference, "mode": "text", "start_paragraph": start, "limit": 1}

    sdk_model.on_tool("read_source", read)
    prompts = []
    integral_chapter_available = resume_mode != "continue"

    def generate(call):
        prompt = str(call.messages()[-1]["content"])
        prompts.append(prompt)
        if "第五章 积分" in prompt and not integral_chapter_available:
            return '{"questions":[]}'
        stem = ("计算定积分 $\\int_0^1 x^{29}\\,dx$。" if "第五章 积分" in prompt
                else "求函数 $f(x)=x^{17}$ 的导数。")
        return json.dumps({"questions": [{"type": "compute", "stem": stem}]})

    sdk_model.on_reply("考研数学命题专家", generate)
    sdk_model.on_reply("duplicate_index", lambda _: '{"verdict":"distinct","duplicate_index":null}')

    base = f"/api/chat/sessions/{session_id}"
    first_id = str(uuid4())
    approve = question_turn.approve_candidates

    def interrupt(*args, **kwargs):
        monkeypatch.setattr(question_turn, "approve_candidates", approve)
        if resume_mode == "canceled":
            canceled = client.post(f"{base}/cancel", headers=teacher,
                                   params={"request_id": first_id})
            assert canceled.status_code == 202, canceled.text
            kwargs["cancel_check"]()
        raise LLMError("fake model failure after the plan was accepted")

    if resume_mode != "continue":
        monkeypatch.setattr(question_turn, "approve_candidates", interrupt)
    first = client.post(f"{base}/messages", headers=teacher, json={
        "request_id": first_id, "mode": "generate",
        "message": "整本教材每章出1道中等计算题，共2道，全部全新命题。",
    })
    assert first.status_code == 200, first.text
    delivery = first.json()
    if resume_mode == "canceled":
        assert delivery["reply"] == chat_flow.PAUSED_REPLY, delivery
    else:
        assert delivery["delivery_status"] == (
            "partial" if resume_mode == "continue" else "failed"
        ), delivery
    assert pages_read == [1, 2, 3]
    assert submitted_anchors == ["不存在的章末", "求函数的导数。"]
    if resume_mode == "continue":
        assert delivery["delivery_reason"] == "generation_budget_exhausted"
        assert "已定位范围出题，尚未确认全书覆盖" in delivery["reply"]
    _assert_public(delivery)
    with SessionLocal.begin() as db:
        source = db.get(ChatRequest, (session_id, first_id))
        assert source.status == ("done" if resume_mode == "continue" else resume_mode)
        frozen = json.loads(source.input_json)
        if resume_mode != "continue":
            assert source.user_message_id
        assert frozen["generation_plan"]["task_action"] == "new"
        assert "question_plan" not in frozen["slot_state"]
        saved = frozen["generation_plan"]["plan"]
        assert saved["temporary_chapters"][0]["end_paragraph"] == 1
        chapters = [row["target_chapter"] for row in saved["allocations"]]
        assert chapters[0]["title"] == local["title"] and chapters[0]["id"] != local["id"]
        assert chapters[1] == official
        if resume_mode == "continue":
            published, = delivery["questions"]
            assert published["target_chapter"] == chapters[0]
        assert saved["original_version"] == "temporary-v1"
        assert saved["requirements"]["all_chapters"] and not saved["catalog_complete"]
        db.get(Document, doc.id).original_version = "temporary-v2"
        newer = {"scope": "后来一轮的范围", "types": [{"type": "judge", "count": 3}]}
        if resume_mode != "continue":
            session = db.get(ChatSession, session_id)
            session.slot_state_json = json.dumps(newer)
            session.last_message_at = source.execution_finished_at + timedelta(seconds=1)
            db.add(ChatMessage(id=new_id("msg"), session_id=session_id, role="user",
                               content="后来一轮的新要求", created_at=session.last_message_at))
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {"task_action": "continue"}})
    integral_chapter_available = True
    retry_id = str(uuid4())
    planning_calls = sum("request_questions" in call.tools for call in sdk_model.calls)
    resumed = client.post(f"{base}/messages", headers=teacher, json=(
        {"request_id": retry_id, "message": "继续补足已定位范围，其他要求不变。"}
        if resume_mode == "continue" else {"request_id": retry_id, "retry_of": first_id}
    ))
    assert resumed.status_code == 200, resumed.text
    result = resumed.json()
    assert result["delivery_status"] == "complete", result
    assert [item["target_chapter"] for item in result["questions"]] == (
        chapters[1:] if resume_mode == "continue" else chapters
    )
    assert "已定位范围出题，尚未确认全书覆盖" in result["reply"]
    assert all("这部分正文不属于" not in prompt for prompt in prompts)
    with SessionLocal() as db:
        stored = json.loads(db.get(ChatSession, session_id).slot_state_json)
        again = json.loads(db.get(ChatRequest, (session_id, retry_id)).input_json)[
            "generation_plan"
        ]["plan"]
        assert again["temporary_chapters"] == saved["temporary_chapters"]
        assert again["original_version"] == "temporary-v1"
        if resume_mode != "continue":
            assert stored == newer
            assert sum("request_questions" in call.tools for call in sdk_model.calls) == planning_calls
            assert json.loads(db.get(ChatRequest, (session_id, retry_id)).input_json)[
                "slot_state"
            ] == frozen["slot_state"]
    _assert_public(result)

    if resume_mode == "continue":
        with SessionLocal.begin() as db:
            session = db.get(ChatSession, session_id)
            state = json.loads(session.slot_state_json)
            state["question_progress"]["active"] = True
            state["types"] = [{"type": "compute", "count": 1}]
            session.slot_state_json = json.dumps(state)

        def new_task(call):
            outputs = [item for item in call.input if item.get("type") == "function_call_output"]
            if outputs:
                feedback = question_strategy_state(call)
                assert feedback["planning_material"]["original_version"] == "temporary-v2"
                assert feedback["planning_material"]["temporary_chapters"] == []
                return {"requirements": {
                    "task_action": "new", "clarification": "当前版本尚无可核验正文。",
                    "clarification_reason": "material_missing",
                }}
            return {"requirements": {"task_action": "new"}}

        sdk_model.on_tool("request_questions", new_task)
        fresh = client.post(f"{base}/messages", headers=teacher, json={
            "request_id": str(uuid4()), "message": "重新开始一批，使用教材当前版本。",
        })
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["questions"] == [] and not fresh.json()["done"]
        with SessionLocal() as db:
            assert "question_plan" not in json.loads(db.get(ChatSession, session_id).slot_state_json)


def test_uploaded_parent_cannot_be_promoted_to_textbook_original_or_broaden_sources(
    client, teacher, student, chat_context, sdk_model,
) -> None:
    """An upload supplies reference material without authorizing new or invented originals."""
    _, doc, session_id, _ = chat_context
    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "scope": "导数", "source_mode": "original",
        "types": [{"type": "compute", "count": 1, "difficulty": "中"}],
    }})
    base = f"/api/chat/sessions/{session_id}"
    response = client.post(f"{base}/messages", headers=teacher, files={
        "files": ("参考母题.md", "1. 求函数 $f(x)=99x$ 的导数。".encode(), "text/markdown"),
    }, data={"payload": json.dumps({
        "request_id": str(uuid4()), "mode": "generate",
        "message": "出一道中等导数计算题，只取当前教材原题，附件仅作参考，不允许改编或创新。",
    })})
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result["done"] and result["questions"] == [] and result["batch_id"] is None
    _assert_public(result)
    with SessionLocal() as db:
        assert db.scalars(select(SavedQuestion)).all() == []
        assert db.scalars(select(GenerationBatch)).all() == []
        requirements = json.loads(db.get(ChatSession, session_id).slot_state_json)[
            "question_requirements"
        ]
        assert requirements["allowed_sources"] == ["original"]
        assert db.get(Document, doc.id).original_version is None
    assert not any("考研数学命题专家" in call.instructions for call in sdk_model.calls)
    detail = client.get(base, headers=teacher)
    assert detail.status_code == 200, detail.text
    _assert_public(detail.json())
    attachment, = detail.json()["messages"][0]["attachments"]
    assert client.get(attachment["download_url"], headers=teacher).status_code == 200
    assert client.get(attachment["download_url"], headers=student).status_code == 404
