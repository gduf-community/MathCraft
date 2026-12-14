"""聊天合并的事务、补齐配额与审批消费回归。"""
import json
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api import chat
from app.db import SessionLocal
from app.models import (
    BankMember, ChatApproval, ChatMessage, ChatRequest, ChatSession, Document, GenerationBatch,
    OpsRun, Paper, User,
)
from app.models import Question as SavedQuestion
from app.schemas.api import GenerationReviewGroup
from app.schemas.question import (
    Difficulty, GenerateParams, OptionItem, Question, QuestionProvenance,
    QuestionType, TypeCount,
)
from app.services import generation, question_review
from app.services.question_delivery import review_with_refill
from app.services.rag import chat_flow, question_gen, slots
from app.services.rag.original_source import original_candidate_id
from app.services.rag.question_gen import generate_questions as generate_from_material
from sdk_model_support import question_strategy_state
from test_generation_runs import post_chat
from test_generation_runs import resources as resources


def _question(stem: str, kind: str = "single") -> Question:
    options = [
        OptionItem(label="A", text="合成选项一"),
        OptionItem(label="B", text="合成选项二"),
    ] if kind == "single" else []
    return Question(
        type=QuestionType(kind), stem=stem, options=options, answer="A", analysis="合成解析",
        classification="variant",
    )


def test_refill_uses_per_type_deficits_and_excludes_attempted_originals():
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", source_mode="original", scope="导数",
        types=[TypeCount(type=QuestionType.single, count=2),
               TypeCount(type=QuestionType.blank, count=1)],
    )
    calls, percents = [], []
    reviewed = []

    def original(stem, kind="single"):
        return _question(stem, kind).model_copy(update={"classification": "original"})

    def review(pool, review_params, stems):
        reviewed.append(({item.type: item.count for item in review_params.types}, list(stems)))
        return pool, question_review.ReviewStats(duplicates=1, repaired=2, solved=len(pool))

    def generate(refill_params, stems, progress, on_failure):
        calls.append((refill_params, list(stems)))
        for percent in (0, 50, 100):
            progress(percent, "补齐")
        if len(calls) == 1:
            return [original("首题")]
        if len(calls) == 2:
            return [original("填空补题", "blank")]
        return [original("单选补题"), original("多余单选")]

    accepted, stats, groups = review_with_refill(
        [original("首题"), original("多余填空", "blank")], params, 3, ["已有题"],
        lambda pool, p, stems: review(
            [q for q in pool if q.stem != "多余填空"], p, stems,
        ), generate, progress_cb=lambda percent, stage: percents.append(percent),
    )
    assert groups == [
        GenerationReviewGroup(
            type=kind, difficulty=Difficulty.mid, requested=count, delivered=count, missing=0,
            rejections={"重复题目": 1} if kind == QuestionType.single else {},
            generation_events={"首轮候选产出不足": 1} if kind == QuestionType.single else {},
        )
        for kind, count in [(QuestionType.single, 2), (QuestionType.blank, 1)]
    ]
    assert [(q.type.value, q.stem) for q in accepted] == [
        ("single", "首题"), ("blank", "填空补题"), ("single", "单选补题"),
    ]
    assert [[(tc.type, tc.difficulty, tc.count) for tc in call[0].types] for call in calls] == [
        [(QuestionType.single, Difficulty.mid, 1)],
        [(QuestionType.blank, Difficulty.mid, 1)],
        [(QuestionType.single, Difficulty.mid, 1)],
    ]
    assert all(call[0].source_mode == "original" for call in calls)
    assert calls[-1][1] == ["已有题"]
    assert {question.stem for question in calls[-1][0].existing_questions} == {
        "首题", "多余填空", "填空补题",
    }
    assert [p.refill_reasons for p, _ in calls] == [(), (), ("重复题目",)]
    assert reviewed[-1][0] == {QuestionType.single: 1}
    assert stats.duplicates == 4 and stats.repaired == 6 and stats.solved == 4
    assert percents == sorted(percents) and min(percents) >= 0 and max(percents) <= 100


@pytest.mark.parametrize("phase", ["review", "generate"])
def test_refill_propagates_cancellation_without_partial_delivery(phase):
    params = GenerateParams(kb_id="fake-bank", doc_id="fake-doc",
                            types=[TypeCount(type=QuestionType.single, count=2)])

    def review(*args):
        if phase == "review":
            raise chat_flow.ChatCanceled
        return [], question_review.ReviewStats()

    def generate(*args):
        raise chat_flow.ChatCanceled

    with pytest.raises(chat_flow.ChatCanceled):
        review_with_refill([_question("合成题")], params, 2, [], review, generate)


def test_smalltalk_sql_failure_rolls_back_messages_and_slot_state(
    client, teacher, resources, monkeypatch,
):
    with SessionLocal.begin() as db:
        db.get(ChatSession, resources["session_id"]).slot_state_json = '{"scope":"旧范围"}'
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": "smalltalk", "confidence": "high",
    })
    monkeypatch.setattr(chat, "answer_casually", lambda *a, **k: "合成闲聊回复")
    original_commit = Session.commit

    def fail_messages(db):
        if any(isinstance(row, ChatSession) and row.run_status == "done"
               for row in db.identity_map.values()):
            raise SQLAlchemyError("synthetic message commit failure")
        return original_commit(db)

    monkeypatch.setattr(Session, "commit", fail_messages)
    response = post_chat(client, teacher, resources, message="你好")
    assert response.status_code == 503
    with SessionLocal() as db:
        session = db.get(ChatSession, resources["session_id"])
        assert session.slot_state_json == '{"scope":"旧范围"}'
        assert session.run_status == "failed"
        assert db.scalar(select(func.count()).select_from(ChatMessage)) == 0
        assert db.scalar(select(func.count()).select_from(OpsRun)) == 0


def _approval(client, teacher, resources, monkeypatch, sdk_model, action, **request):
    with SessionLocal.begin() as db:
        paper = Paper(id="synthetic-approval-paper", owner_id=resources["owner"],
                      name="审批原名", closed=True)
        db.add(paper)
    monkeypatch.setattr(chat, "detect_intent", lambda *a, **k: {
        "intent": "data", "confidence": "high",
    })
    if action == "update":
        operation, new_name, message = "rename_paper", "审批新名", "试卷改名为审批新名"
    else:
        operation, new_name, message = "delete_paper", None, "整卷删除我的试卷"
    sdk_model.on_tool("preview_data_change", lambda _: {
        "operation": operation, "selection": {}, "new_name": new_name,
    })
    response = post_chat(client, teacher, resources, mode="data", message=message, **request)
    assert response.status_code == 200, response.text
    confirm = response.json()["confirm"]
    assert confirm is not None, response.text
    return confirm["id"]


@pytest.mark.parametrize("action", ["update", "delete"])
def test_approval_business_and_messages_rollback_together_and_retry(
    client, teacher, resources, monkeypatch, sdk_model, action,
):
    confirm_id = _approval(client, teacher, resources, monkeypatch, sdk_model, action)
    with SessionLocal() as db:
        approval = db.get(ChatApproval, confirm_id)
        assert approval.session_id == resources["session_id"]
        assert approval.operation["target_ids"] == ["synthetic-approval-paper"]
        assert approval.operation["action"] == action
        assert "审批原名" in approval.operation["samples"][0]
        if action == "delete":
            assert "整卷删除" in approval.operation["explanation"]
    original_commit = Session.commit

    def fail_messages(db):
        if any(isinstance(row, ChatMessage) for row in db.new):
            db.flush()
            raise SQLAlchemyError("synthetic confirmation message failure")
        return original_commit(db)

    monkeypatch.setattr(Session, "commit", fail_messages)
    endpoint = f"/api/chat/sessions/{resources['session_id']}/confirm"
    response = client.post(endpoint, headers=teacher,
                           json={"confirm_id": confirm_id, "accepted": True})
    assert response.status_code == 503
    with SessionLocal() as db:
        paper = db.get(Paper, "synthetic-approval-paper")
        assert paper.name == "审批原名" and not paper.deleted
        assert db.scalar(select(func.count()).select_from(ChatMessage)) == 2
        approval = db.get(ChatApproval, confirm_id)
        assert approval.status == "pending" and approval.receipt is None
    monkeypatch.setattr(Session, "commit", original_commit)
    replay = client.post(endpoint, headers=teacher,
                         json={"confirm_id": confirm_id, "accepted": True})
    assert replay.status_code == 200, replay.text
    assert replay.json()["accepted"] is True
    assert client.post(endpoint, headers=teacher, json={
        "confirm_id": confirm_id, "accepted": True,
    }).json() == replay.json()
    with SessionLocal() as db:
        paper = db.get(Paper, "synthetic-approval-paper")
        assert paper.deleted if action == "delete" else paper.name == "审批新名"
        assert db.get(ChatApproval, confirm_id).status == "accepted"
        assert db.get(ChatApproval, confirm_id).receipt == replay.json()["reply"]
        assert db.scalar(select(func.count()).select_from(ChatMessage)) == 4


def test_chat_with_scope_uses_original_query_and_shares_review_run_identity(
    client, teacher, resources, monkeypatch,
):
    with SessionLocal.begin() as db:
        db.get(ChatSession, resources["session_id"]).slot_state_json = '{"scope":"导数"}'

    def forbidden_hyde(*args, **kwargs):
        pytest.fail("对话链路不得调用 HyDE")

    from app.services.rag import hyde

    monkeypatch.setattr(hyde, "generate_hyde", forbidden_hyde)
    observed = []

    def review(db, owner, pool, params, doc_name, key, hyde, **kwargs):
        assert not db.in_transaction()
        kwargs["cancel_check"]()
        with SessionLocal() as reader:
            session = reader.get(ChatSession, resources["session_id"])
            ledger = reader.get(OpsRun, session.run_id)
            observed.append((session.run_id, ledger.owner_user_id, ledger.session_id))
        assert hyde is None
        return pool, question_review.ReviewStats()

    monkeypatch.setattr(question_review, "review_questions", review)
    response = post_chat(client, teacher, resources)
    assert response.status_code == 200, response.text
    assert len(response.json()["questions"]) == 2
    assert observed[0][1:] == (resources["owner"], resources["session_id"])


def test_history_lists_only_current_owner_and_hides_revoked_material(
    client, teacher, student, resources,
):
    bank_id = resources["bank_id"]
    assert client.post(f"/api/banks/{bank_id}/members", headers=teacher,
                       json={"account": "student", "role": "readonly"}).status_code == 201
    response = client.post("/api/chat/sessions", headers=student, json={
        "bank_id": bank_id, "document_id": resources["document_id"],
    })
    student_session = response.json()["session_id"]
    items = client.get("/api/chat/sessions", headers=student).json()["items"]
    assert [item["session_id"] for item in items] == [student_session]
    assert [item["session_id"] for item in client.get(
        "/api/chat/sessions", headers=teacher,
    ).json()["items"]] == [resources["session_id"]]
    with SessionLocal.begin() as db:
        student_id = db.scalar(select(User.id).where(User.account == "student"))
        db.query(BankMember).filter_by(bank_id=bank_id, user_id=student_id).delete()
    response = client.get("/api/chat/sessions", headers=student)
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


@pytest.mark.parametrize(("message", "extracted_source", "expected_source"), [
    ("出一道图像导数单选题", None, "new"),
    ("从教材原题中选一道图像导数单选题", "original", "original"),
])
def test_creative_refill_retains_source_scope_image_directive_and_run(
    client, teacher, resources, monkeypatch, sdk_model, message, extracted_source, expected_source,
):
    requirements = {
        "types": [{"type": "single", "count": 1}], "scope": "图像导数",
        "difficulty": "中", "image_note": "参考图片的切线构型",
    }
    if extracted_source:
        requirements["source_mode"] = extracted_source
    sdk_model.on_tool("request_questions", lambda call: {"requirements": requirements})
    captured = []

    def generate(params, doc_name, **kwargs):
        captured.append((params, kwargs))
        kwargs["cancel_check"]()
        index = len(captured)
        question = _question(f"求曲线在横坐标为 {index} 的点处的切线斜率")
        if expected_source == "original":
            question.classification = "original"
            question.provenance = QuestionProvenance(
                source_role="original", document_id=resources["document_id"],
                chunk_ids=[f"chunk-{index}"], page=index,
            )
        else:
            question.classification = "innovative"
        return [question]

    reviews = []

    def review(db, owner, questions, params, *args, **kwargs):
        reviews.append(params)
        kwargs["cancel_check"]()
        return (questions if len(reviews) > 1 else []), question_review.ReviewStats()

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    monkeypatch.setattr(question_review, "review_questions", review)
    response = post_chat(client, teacher, resources, mode="creative", message=message)
    assert response.status_code == 200, response.text
    body = response.json()
    question, = body["questions"]
    assert len(captured) == len(reviews) == 2
    for params, kwargs in captured:
        assert params.source_mode == expected_source and params.scope == "图像导数"
        if expected_source == "new":
            assert "参考图片的切线构型" in kwargs["directive"]
        else:
            assert kwargs["directive"] == ""
        assert kwargs.get("hyde_text") is None
    assert all(params.source_mode == expected_source for params in reviews)
    if expected_source == "original":
        assert question["classification"] == "original" and question["provenance"]["page"] == 2
    else:
        assert question["classification"] == "innovative"
    with SessionLocal() as db:
        batch = db.get(GenerationBatch, body["batch_id"])
        assert json.loads(batch.params_json)["source_mode"] == expected_source
        run, = db.scalars(select(OpsRun)).all()
        assert run.status == "completed" and run.batch_id == batch.id and run.delivered_count == 1


def test_initial_original_shortage_keeps_need_confirm_classification(
    client, teacher, resources, monkeypatch,
):
    monkeypatch.setattr(slots, "chat_json", lambda *a, **k: {
        "types": [{"type": "single", "count": 2}], "scope": "导数",
        "source_mode": "original", "difficulty": "中",
    })

    monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *a, **kw: [{
        "document_id": resources["document_id"], "source": "original", "page": 1,
        "chunk_id": "incomplete-choice", "text": "# 导数\n## 选择题\n1. 求导数。\nA. 1 C. 3",
    }])
    monkeypatch.setattr(question_gen, "generate_questions", generate_from_material)
    response = post_chat(client, teacher, resources, message="从教材取两道导数原题，单选，中等难度")
    assert response.status_code == 200, response.text
    assert response.json()["questions"] == [] and response.json()["batch_id"] is None
    assert not response.json()["done"] and "可用 0/2 道" in response.json()["reply"]
    history = client.get(f"/api/chat/sessions/{resources['session_id']}", headers=teacher)
    assert history.status_code == 200, history.text
    assert history.json()["original_shortage"] == response.json()["original_shortage"]
    assistant_id = response.json()["assistant_message_id"]
    assert history.json()["pending_original_shortage_message_id"] == assistant_id
    assert history.json()["messages"][-1]["id"] == assistant_id
    assert history.json()["messages"][-1]["original_shortage"] == response.json()["original_shortage"]
    with SessionLocal() as db:
        ledger = db.scalar(select(OpsRun))
        assert ledger.status == "failed" and ledger.error_code == "NEED_CONFIRM"
        assert db.scalar(select(func.count()).select_from(GenerationBatch)) == 0


def test_original_shortage_confirmation_binds_snapshot_and_replays_after_new_card(
    client, teacher, resources, monkeypatch,
):
    session_id = resources["session_id"]
    document_id = resources["document_id"]
    history_url = f"/api/chat/sessions/{session_id}"

    def set_version(version):
        with SessionLocal.begin() as db:
            db.get(Document, document_id).original_version = version

    def extract(message, *args, **kwargs):
        return {"types": [{"type": "single", "count": 2}], "scope": message,
                "source_mode": "original", "difficulty": "中"}

    def available_original(params, *args, **kwargs):
        question = _question(f"合成原题：{params.scope}")
        question.difficulty = Difficulty.mid
        question.classification = "original"
        question.knowledgePoint = params.scope
        question.provenance = QuestionProvenance(
            source_role="original", document_id=document_id, source_version=params.source_version,
            chunk_ids=["original-page-1"], page=1,
        )
        question.id = original_candidate_id(
            params.kb_id, params.scope, question.type, question.stem, question.options, question.provenance,
        )
        return [question] if not params.existing_questions else []

    monkeypatch.setattr(slots, "extract_slots", extract)
    monkeypatch.setattr(question_gen, "generate_questions", available_original)

    def issue_card(scope):
        result = post_chat(client, teacher, resources, message=scope, request_id=str(uuid4()))
        assert result.status_code == 200, result.text
        assert result.json()["original_shortage"]["scope"] == scope
        return result.json()["assistant_message_id"]

    def confirm(card_id, request_id):
        return post_chat(client, teacher, resources, message="", request_id=request_id,
                         original_shortage_confirmation={"message_id": card_id, "choice": "original_only"})

    set_version("source-old")
    obsolete = issue_card("导数")
    set_version("source-confirmed")
    active = issue_card("积分")
    set_version("source-current")
    rejected_ids = []
    for confirmation_id, message, expected_code in (
        (obsolete, "", "CHAT_ORIGINAL_SHORTAGE_STALE"),
        (None, "2", "CHAT_ORIGINAL_SHORTAGE_REQUIRED"),
        (None, "只交付可用原题", "CHAT_ORIGINAL_SHORTAGE_REQUIRED"),
        (None, "同意用变式题补齐缺额", "CHAT_ORIGINAL_SHORTAGE_REQUIRED"),
    ):
        request_id = str(uuid4())
        rejected_ids.append(request_id)
        refused = confirm(confirmation_id, request_id) if confirmation_id else post_chat(
            client, teacher, resources, message=message, request_id=request_id,
        )
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == expected_code, refused.text
        if confirmation_id is None:
            assert "刷新页面" in refused.json()["detail"]["message"]
    detail = client.get(history_url, headers=teacher).json()
    assert detail["pending_original_shortage_message_id"] == active
    assert len(detail["messages"]) == 4
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(OpsRun)) == 2
        assert db.scalar(select(func.count()).select_from(GenerationBatch)) == 0
        assert all(db.get(ChatRequest, (session_id, request_id)) is None for request_id in rejected_ids)

    request_id = str(uuid4())
    delivered = confirm(detail["pending_original_shortage_message_id"], request_id)
    assert delivered.status_code == 200, delivered.text
    committed = delivered.json()
    question, = committed["questions"]
    assert question["stem"] == "合成原题：积分"
    assert question["provenance"]["source_version"] == "source-confirmed"
    assert committed["user_message"]["text"] == "只交付可用原题"
    assert confirm(active, str(uuid4())).status_code == 409
    later = issue_card("函数")
    assert confirm(active, request_id).json() == committed
    legacy = post_chat(client, teacher, resources, message="只交付可用原题", request_id=request_id,
                       source_mode="original")
    assert legacy.status_code == 200 and legacy.json() == committed
    receipt = client.get(f"{history_url}/requests/{request_id}", headers=teacher)
    assert receipt.status_code == 200 and receipt.json()["result"] == committed
    assert client.get(history_url, headers=teacher).json()["pending_original_shortage_message_id"] == later
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(GenerationBatch)) == 1
        ledger = db.scalar(select(OpsRun).where(OpsRun.batch_id == committed["batch_id"]))
        assert ledger.status == "completed" and ledger.delivered_count == 1
        assert db.scalar(select(func.count()).select_from(OpsRun)) == 4


@pytest.mark.parametrize("has_original", [False, True])
def test_original_shortage_provider_failure_retries_only_without_delivery(
    client, teacher, resources, monkeypatch, has_original,
):
    session_id = resources["session_id"]
    document_id = resources["document_id"]
    url = f"/api/chat/sessions/{session_id}"
    with SessionLocal.begin() as db:
        db.get(Document, document_id).original_version = "frozen-source"
    monkeypatch.setattr(slots, "extract_slots", lambda *_a, **_kw: {
        "types": [{"type": "single", "count": 2}], "scope": "积分",
        "source_mode": "original", "difficulty": "中",
    })

    original = _question("合成原题")
    original.difficulty = Difficulty.mid
    original.classification = "original"
    original.knowledgePoint = "积分"
    original.provenance = QuestionProvenance(
        source_role="original", document_id=document_id, source_version="frozen-source",
        chunk_ids=["original-page-1"], page=1,
    )
    original.id = original_candidate_id(
        resources["bank_id"], "积分", original.type, original.stem, original.options, original.provenance,
    )
    recovered = False
    calls = []

    def refill(params, *_a, **_kw):
        if params.source_mode == "original":
            assert not params.variants_only
            inventory = question_gen.OriginalCandidates(has_source=True)
            if has_original:
                inventory.append(original)
                inventory.source_ids.add(original.id)
            return inventory
        assert params.variants_only and params.scope == "积分"
        assert params.original_version == "frozen-source"
        calls.append(params.types[0].count)
        if not recovered:
            raise question_gen.llm.LLMError("synthetic-provider-failure")
        variant = original.model_copy(update={"id": "synthetic-variant", "stem": "合成变式", "classification": "variant"})
        return [variant]

    monkeypatch.setattr(question_gen, "generate_questions", refill)
    monkeypatch.setattr(question_review, "review_questions", lambda _db, _user, pool, *_a, **_kw: (
        pool, question_review.ReviewStats(),
    ))
    initial = post_chat(client, teacher, resources, message="从教材取两道积分原题，单选，中等难度",
                        request_id=str(uuid4()))
    assert initial.status_code == 200, initial.text
    card_id = initial.json()["assistant_message_id"]
    request_id = str(uuid4())
    confirmation = {"message_id": card_id, "choice": "fill_with_variants"}
    failed = post_chat(client, teacher, resources, message="", request_id=request_id,
                       original_shortage_confirmation=confirmation)
    assert failed.status_code == 200, failed.text
    body = failed.json()
    receipt = client.get(f"{url}/requests/{request_id}", headers=teacher).json()
    detail = client.get(url, headers=teacher).json()
    assert calls
    if has_original:
        delivered, = body["questions"]
        assert delivered["stem"] == original.stem and body["batch_id"]
        assert receipt["status"] == "done" and not receipt.get("error")
        assert detail["pending_original_shortage_message_id"] is None
        assert detail["retryable_requests"] == []
        return

    assert receipt["status"] == "failed" and receipt["execution_finished"], receipt
    assert receipt["error"]["code"] == body["error"]["code"] == "MODEL_ERROR"
    assert body["questions"] == [] and body["batch_id"] is None and body["assistant_message_id"] is None
    assert detail["pending_original_shortage_message_id"] == card_id
    assert detail["original_shortage"] == initial.json()["original_shortage"]
    saved_user = body["user_message"]["id"]
    assert [(row["request_id"], row["user_message_id"]) for row in detail["retryable_requests"]] == [
        (request_id, saved_user),
    ]
    with SessionLocal.begin() as db:
        run_id = db.get(ChatRequest, (session_id, request_id)).run_id
        ledger = db.get(OpsRun, run_id)
        assert ledger.status == "failed" and ledger.error_code == "MODEL_ERROR"
        assert db.scalar(select(func.count()).select_from(GenerationBatch)) == 0
        db.get(Document, document_id).original_version = "new-source"

    calls_before_replay = len(calls)
    replay = post_chat(client, teacher, resources, message="", request_id=request_id,
                       original_shortage_confirmation=confirmation)
    assert replay.json() == body and len(calls) == calls_before_replay
    recovered = True
    retried = post_chat(client, teacher, resources, message="", request_id=str(uuid4()), retry_of=request_id)
    assert retried.status_code == 200, retried.text
    variant, = retried.json()["questions"]
    assert variant["stem"] == "合成变式" and retried.json()["user_message"]["id"] == saved_user
    detail = client.get(url, headers=teacher).json()
    assert detail["pending_original_shortage_message_id"] is None and detail["retryable_requests"] == []
    assert sum(msg["id"] == saved_user for msg in detail["messages"]) == 1


@pytest.mark.parametrize("punctuation", [".", "?", "。"])
def test_chat_refill_rejects_punctuation_variants_before_delivery_and_persistence(
    client, teacher, resources, monkeypatch, punctuation,
):
    stem = "求函数 $f(x)=x^2$ 的导数？"
    unique_stem = "求函数 $g(x)=x^3$ 在 $x=2$ 处的切线斜率？"
    reviews = []

    def review(db, owner, pool, params, *args, **kwargs):
        reviews.append(list(pool))
        return (pool[:1] if len(reviews) == 1 else pool), question_review.ReviewStats()

    refills = []

    def generate(params, doc_name, **kwargs):
        kwargs["cancel_check"]()
        if not reviews:
            assert sum(item.count for item in params.types) == 2
            return [_question(stem), _question("首轮未通过审核的合成题")]
        refills.append([question.stem for question in params.existing_questions])
        assert sum(item.count for item in params.types) == 1
        return [_question(stem[:-1] + punctuation), _question(unique_stem)]

    monkeypatch.setattr(question_review, "review_questions", review)
    monkeypatch.setattr(question_gen, "generate_questions", generate)
    response = post_chat(client, teacher, resources)
    assert response.status_code == 200, response.text
    result = response.json()
    assert [question["stem"] for question in result["questions"]] == [stem, unique_stem]
    assert len(refills) == 1 and stem in refills[0]
    with SessionLocal() as db:
        saved = db.scalars(select(SavedQuestion).where(
            SavedQuestion.batch_id == result["batch_id"],
        )).all()
        assert {question.stem for question in saved} == {stem, unique_stem}
        batch = db.get(GenerationBatch, result["batch_id"])
        assert batch.question_count == 2
        ledger = db.scalar(select(OpsRun))
        assert ledger.status == "completed" and ledger.delivered_count == 2


@pytest.mark.parametrize("phase", ["initial", "refill"])
def test_chat_generation_value_error_is_safe_in_response_history_and_ledger(
    client, teacher, resources, monkeypatch, sdk_model, phase,
):
    private_detail = "synthetic-private-generation-detail"
    attempts = 0

    def generate(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if phase == "refill" and attempts == 1:
            return [_question("未通过审核的候选题")]
        raise ValueError(private_detail)

    monkeypatch.setattr(question_gen, "generate_questions", generate)
    monkeypatch.setattr(question_review, "review_questions", lambda *a, **k: (
        [], question_review.ReviewStats(),
    ))
    response = post_chat(client, teacher, resources)
    assert response.status_code == 200, response.text
    body = response.json()
    assert not body["done"] and body["questions"] == [] and body["batch_id"] is None
    feedback = [question_strategy_state(call) for call in sdk_model.calls
                if "question_strategy_step" in call.tools]
    group, = feedback[-1]["groups"]
    assert group["requested"] == group["missing"] == 2
    assert group["remaining_generations"] == 0
    failures = attempts - int(phase == "refill")
    assert failures > 0 and group["generation_events"]["生成未返回可用候选题"] == failures
    assert private_detail not in response.text
    detail = client.get(f"/api/chat/sessions/{resources['session_id']}", headers=teacher)
    assert detail.status_code == 200 and private_detail not in detail.text
    with SessionLocal() as db:
        ledger = db.scalar(select(OpsRun))
        assert ledger.status == "failed" and ledger.error_code == "GENERATION_ERROR"
        assert ledger.delivered_count == 0 and ledger.batch_id is None
        assert db.scalar(select(func.count()).select_from(GenerationBatch)) == 0
