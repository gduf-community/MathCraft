"""通过真实 HTTP 边界验证改题会话、草稿和题库原题的一致性。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from app.models import BankMember, Document, GenerationBatch, User
from app.models import Question as SavedQuestion
from app.models.base import new_id
from app.schemas.question import OptionItem, Question
from app.services.rag import llm, question_revision
from conftest import create_bank

SESSIONS = "/api/chat/sessions"
ORIGINAL_STEM = "求函数 $f(x)=x^2$ 在 $x=2$ 处的导数。"
FIRST_INSTRUCTION = "把原题改成求三次函数在指定点的导数"
SECOND_INSTRUCTION = "保留刚才的题干和选项，补充解析中的代入步骤"
FIRST_STEM = "求函数 $f(x)=x^3$ 在 $x=2$ 处的导数。"
SECOND_ANALYSIS = "先求得 $f'(x)=3x^2$，再代入 $x=2$，得到 $3×2^2=12$。"
FIRST_OPTIONS = [
    {"label": "A", "text": "$4$"},
    {"label": "B", "text": "$12$"},
    {"label": "C", "text": "$8$"},
    {"label": "D", "text": "$16$"},
]


def _json(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _saved_question(client, headers, question):
    items = _json(client.get(
        "/api/questions", headers=headers, params={"batch_id": question["batch_id"]},
    ))["items"]
    saved, = items
    return saved


def _open_revision(client, headers, question):
    opened = _json(client.post(
        f"{SESSIONS}/question-revision", headers=headers, json={"question_id": question["id"]},
    ), 201)
    assert opened["bank_id"] == question["bank_id"]
    assert opened["document_id"] == question["document_id"]
    assert opened["welcome"].strip()
    return f"{SESSIONS}/{opened['session_id']}"


def _turn(message, version):
    return {"message": message, "revision_version": version, "request_id": str(uuid4())}


def _send(client, headers, session, body):
    return _json(client.post(f"{session}/messages", headers=headers, json=body))


def _poll(client, headers, session, body):
    return _json(client.get(f"{session}/requests/{body['request_id']}", headers=headers))


def _decision(client, headers, session, decision, version):
    return client.post(
        f"{session}/question-revision/{decision}", headers=headers, json={"version": version},
    )


def _accepted_edit(*_, base: Question, instruction: str, **_context):
    if instruction == FIRST_INSTRUCTION:
        return base.model_copy(update={
            "stem": FIRST_STEM,
            "options": [OptionItem(**option) for option in FIRST_OPTIONS],
            "answer": "B",
            "analysis": "其导数在指定点的值为 $12$。",
            "difficultyScore": 3.4,
            "difficultyReview": {"tier": "中"},
        }), ""
    assert instruction == SECOND_INSTRUCTION
    return base.model_copy(update={
        "analysis": SECOND_ANALYSIS,
        "difficultyScore": 3.4,
        "difficultyReview": {"tier": "中"},
    }), ""


@pytest.fixture
def original_question(client, teacher, db):
    bank_id = create_bank(client, teacher)["id"]
    owner = db.query(User).filter_by(account="teacher").one()
    document_id = new_id("doc")
    batch_id = new_id("batch")
    db.add_all([
        Document(
            id=document_id, bank_id=bank_id, name="导数教材.md", format="MD", size_bytes=1,
            storage_path="synthetic-unused.md", status="ready", uploader_id=owner.id,
        ),
        GenerationBatch(
            id=batch_id, user_id=owner.id, bank_id=bank_id, document_id=document_id,
            mode="parametric", question_count=1,
        ),
    ])
    db.flush()
    db.add(SavedQuestion(
        id=new_id("q"), batch_id=batch_id, bank_id=bank_id, document_id=document_id,
        type="single", score=5, difficulty="中", stem=ORIGINAL_STEM,
        options_json=json.dumps([
            {"label": "A", "text": "$4$"},
            {"label": "B", "text": "$8$"},
            {"label": "C", "text": "$2$"},
            {"label": "D", "text": "$16$"},
        ]),
        answer="A", analysis="由 $f'(x)=2x$ 得 $4$。", knowledge_point="导数",
        source_mode="variant_data", created_by=owner.id,
    ))
    db.commit()
    _json(client.put("/api/users/me/model-settings", headers=teacher, json={
        "deepseek_api_key": "fake-key-for-question-revision-tests",
    }))
    return _saved_question(client, teacher, {"batch_id": batch_id})


@pytest.fixture
def revision_session(client, teacher, original_question, monkeypatch):
    monkeypatch.setattr(question_revision, "revise_question", _accepted_edit)
    return _open_revision(client, teacher, original_question)


def test_revision_uses_latest_draft_and_keeps_each_turn_snapshot(
    client, teacher, original_question, revision_session,
):
    session = revision_session
    initial = _json(client.get(session, headers=teacher))["revision"]
    assert initial == {"version": 0, "has_draft": False, "question": original_question}

    first_body = _turn(FIRST_INSTRUCTION, 0)
    first_result = _send(client, teacher, session, first_body)
    first = first_result["revision"]
    assert first["version"] == 1
    assert first["has_draft"] is True
    assert first["question"] == {
        **original_question,
        "stem": FIRST_STEM,
        "options": FIRST_OPTIONS,
        "answer": "B",
        "analysis": "其导数在指定点的值为 $12$。",
        "difficulty_score": 3.4,
        "difficulty_review": {"tier": "中"},
    }
    assert _saved_question(client, teacher, original_question) == original_question

    second_body = _turn(SECOND_INSTRUCTION, 1)
    second_result = _send(client, teacher, session, second_body)
    second = second_result["revision"]
    assert second == {
        "version": 2, "has_draft": True,
        "question": {**first["question"], "analysis": SECOND_ANALYSIS},
    }
    detail = _json(client.get(session, headers=teacher))
    assert detail["revision"] == second
    assistant = [item for item in detail["messages"] if item["role"] == "assistant"]
    assert [item["revision"] for item in assistant] == [first, second]
    for body, result in [(first_body, first_result), (second_body, second_result)]:
        polled = _poll(client, teacher, session, body)
        assert polled["status"] == "done"
        assert polled["execution_finished"] is True
        assert polled["result"] == result
    assert _send(client, teacher, session, first_body) == first_result
    assert _json(client.get(session, headers=teacher)) == detail
    assert _saved_question(client, teacher, original_question) == original_question

    saved = _json(_decision(client, teacher, session, "save", 2))
    revision_timestamp = saved["question"]["updated_at"]
    assert revision_timestamp != original_question["updated_at"]
    saved_question = {**second["question"], "updated_at": revision_timestamp}
    assert saved == {"version": 3, "has_draft": False, "question": saved_question}

    stale_edit = client.put(
        f"/api/questions/{original_question['id']}", headers=teacher,
        json={
            "expected_updated_at": original_question["updated_at"],
            "stem": "手动编辑旧题面",
            "analysis": original_question["analysis"],
        },
    )
    assert stale_edit.status_code == 409, stale_edit.text

    legacy_card = client.put(
        f"/api/questions/{original_question['id']}", headers=teacher,
        json={
            **{key: original_question[key] for key in ("stem", "options", "answer", "analysis")},
            "score": original_question["score"] + 1,
        },
    )
    assert legacy_card.status_code == 428, legacy_card.text
    assert _saved_question(client, teacher, original_question) == saved_question
    reloaded = _json(client.get(session, headers=teacher))
    assert reloaded["revision"] == saved
    assert reloaded["messages"] == detail["messages"]
    assert _send(client, teacher, session, first_body) == first_result


def test_original_deletion_preserves_revision_history(
    client, teacher, original_question, revision_session,
):
    body = _turn(FIRST_INSTRUCTION, 0)
    result = _send(client, teacher, revision_session, body)
    removed = client.delete(f"/api/questions/{original_question['id']}", headers=teacher)
    assert removed.status_code == 204, removed.text

    history = _json(client.get(revision_session, headers=teacher))
    assert history["revision"] == result["revision"]
    assert history["messages"][-1]["revision"] == result["revision"]
    assert _poll(client, teacher, revision_session, body)["result"] == result
    assert _send(client, teacher, revision_session, body) == result
    assert _decision(client, teacher, revision_session, "save", 1).status_code == 404
    next_turn = client.post(
        f"{revision_session}/messages", headers=teacher, json=_turn(SECOND_INSTRUCTION, 1),
    )
    assert next_turn.status_code == 404


def test_question_and_session_require_authentication_and_ownership(
    client, teacher, student, original_question, revision_session, auth, db,
):
    session = revision_session
    turn = _turn(FIRST_INSTRUCTION, 0)
    _send(client, teacher, session, turn)
    detail = _json(client.get(session, headers=teacher))
    start = {"question_id": original_question["id"]}
    assert client.post(f"{SESSIONS}/question-revision", json=start).status_code == 401
    denied_role = client.post(f"{SESSIONS}/question-revision", headers=student, json=start)
    assert denied_role.status_code == 403, denied_role.text

    owner = db.query(User).filter_by(account="teacher").one()
    peer_id = new_id("u")
    db.add(User(
        id=peer_id, account="peer_teacher", password_hash=owner.password_hash,
        role="teacher", identity="教师", display_name="李老师",
        email="peer.teacher@example.test", email_normalized="peer.teacher@example.test",
        email_verified=True, user_no="TK20240002",
    ))
    db.flush()
    db.add(BankMember(
        id=new_id("bm"), bank_id=original_question["bank_id"], user_id=peer_id, role="editor",
    ))
    db.commit()
    peer_teacher = auth("peer_teacher", "teacher")
    _json(client.get(f"/api/banks/{original_question['bank_id']}", headers=peer_teacher))
    foreign = client.post(f"{SESSIONS}/question-revision", headers=peer_teacher, json=start)
    assert foreign.status_code in (403, 404), foreign.text

    for headers, expected_status in [({}, 401), (peer_teacher, 404)]:
        assert client.get(session, headers=headers).status_code == expected_status
        assert client.get(
            f"{session}/requests/{turn['request_id']}", headers=headers,
        ).status_code == expected_status
        denied = client.post(f"{session}/messages", headers=headers, json=_turn(
            SECOND_INSTRUCTION, 1,
        ))
        assert denied.status_code == expected_status, denied.text
        for decision in ("save", "discard"):
            denied = _decision(client, headers, session, decision, 1)
            assert denied.status_code == expected_status, denied.text
    assert _json(client.get(session, headers=teacher)) == detail
    assert _saved_question(client, teacher, original_question) == original_question


def test_rejected_review_records_a_reply_and_preserves_the_accepted_draft(
    client, teacher, original_question, revision_session, monkeypatch,
):
    session = revision_session
    first = _send(client, teacher, session, _turn(FIRST_INSTRUCTION, 0))["revision"]
    reason = "审题未通过，修改后的题目无法确定唯一答案。"
    monkeypatch.setattr(question_revision, "revise_question", lambda *_, **_context: (None, reason))

    turn = _turn("改成有两个正确选项的单选题", 1)
    result = _send(client, teacher, session, turn)
    assert result["kind"] == "reply"
    assert reason in result["reply"]
    assert result.get("revision") is None
    polled = _poll(client, teacher, session, turn)
    assert polled["status"] == "done"
    assert polled["result"] == result

    detail = _json(client.get(session, headers=teacher))
    assert detail["revision"] == first
    accepted, rejected = [item for item in detail["messages"] if item["role"] == "assistant"]
    assert accepted["revision"] == first
    assert rejected["text"] == result["reply"]
    assert rejected.get("revision") is None
    assert _saved_question(client, teacher, original_question) == original_question


def test_independent_review_rejects_a_model_edit_with_the_wrong_answer(
    client, teacher, original_question, monkeypatch, sdk_model,
):
    def model_reply(messages, **_):
        if "数学题修订助手" in messages[0]["content"]:
            return {"answer": "B"}
        assert "数学解题专家" in messages[0]["content"]
        return {
            "status": "solved", "answer": "$4$", "confidence": "high",
            "evidence": "由导数 $2x$ 代入 $x=2$，得到 $4$。",
        }

    sdk_model.on_reply("数学题修订助手", lambda _call: '{"answer":"B"}')
    monkeypatch.setattr(llm, "chat_json", model_reply)
    session = _open_revision(client, teacher, original_question)
    initial = _json(client.get(session, headers=teacher))["revision"]
    result = _send(client, teacher, session, _turn("把正确选项改成 B", 0))
    assert result["kind"] == "reply"
    assert "答案不成立" in result["reply"]
    assert result.get("revision") is None
    assert _json(client.get(session, headers=teacher))["revision"] == initial
    assert _saved_question(client, teacher, original_question) == original_question


def test_canceled_turn_and_concurrent_send_preserve_the_accepted_draft(
    client, teacher, original_question, revision_session, monkeypatch,
):
    session = revision_session
    _send(client, teacher, session, _turn(FIRST_INSTRUCTION, 0))
    before = _json(client.get(session, headers=teacher))
    entered, release = Event(), Event()

    def slow_edit(*args, **kwargs):
        entered.set()
        assert release.wait(15), "测试未释放正在执行的改题请求"
        return _accepted_edit(*args, **kwargs)

    monkeypatch.setattr(question_revision, "revise_question", slow_edit)
    canceled_turn = _turn(SECOND_INSTRUCTION, 1)
    competing_turn = _turn(SECOND_INSTRUCTION, 1)
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(_send, client, teacher, session, canceled_turn)
        try:
            assert entered.wait(15), "改题请求未到达质量服务"
            assert _poll(client, teacher, session, canceled_turn)["status"] == "running"
            competing = executor.submit(
                client.post, f"{session}/messages", headers=teacher, json=competing_turn,
            ).result(timeout=5)
            assert competing.status_code == 409, competing.text
            for decision in ("save", "discard"):
                busy = _decision(client, teacher, session, decision, 1)
                assert busy.status_code == 409, busy.text
            canceled = _json(client.post(
                f"{session}/cancel", headers=teacher,
                params={"request_id": canceled_turn["request_id"]},
            ), 202)
            assert canceled["status"] == "canceled"
            assert canceled["execution_finished"] is False
            assert canceled["result"] is None
        finally:
            release.set()
        result = pending.result(timeout=15)
    assert result["done"] is False
    assert result.get("revision") is None
    polled = _poll(client, teacher, session, canceled_turn)
    assert polled["status"] == "canceled"
    assert polled["execution_finished"] is True
    assert polled["result"] is None
    assert _json(client.get(session, headers=teacher)) == before
    assert _saved_question(client, teacher, original_question) == original_question


def test_stale_versions_cannot_mutate_draft_and_discard_survives_reload(
    client, teacher, original_question, revision_session,
):
    session = revision_session
    turn = _turn(FIRST_INSTRUCTION, 0)
    result = _send(client, teacher, session, turn)
    before = _json(client.get(session, headers=teacher))
    stale = client.post(f"{session}/messages", headers=teacher, json=_turn(SECOND_INSTRUCTION, 0))
    assert stale.status_code == 409, stale.text
    for decision in ("save", "discard"):
        stale = _decision(client, teacher, session, decision, 0)
        assert stale.status_code == 409, stale.text
    assert _json(client.get(session, headers=teacher)) == before
    assert _saved_question(client, teacher, original_question) == original_question

    discarded = _json(_decision(client, teacher, session, "discard", 1))
    assert discarded == {"version": 2, "has_draft": False, "question": original_question}
    reloaded = _json(client.get(session, headers=teacher))
    assert reloaded["revision"] == discarded
    assert reloaded["messages"] == before["messages"]
    assert _poll(client, teacher, session, turn)["result"] == result
    assert _saved_question(client, teacher, original_question) == original_question


def test_original_edit_rejects_incomplete_options(client, teacher, original_question, db):
    row = db.get(SavedQuestion, original_question["id"])
    row.classification = "original"
    db.commit()
    url = f"/api/questions/{row.id}"
    before = _saved_question(client, teacher, original_question)
    response = client.put(url, headers=teacher, json={"options": [{}]})
    assert response.status_code == 422, response.text
    assert _saved_question(client, teacher, original_question) == before
    saved = _json(client.put(url, headers=teacher, json={"options": FIRST_OPTIONS}))
    assert saved["options"] == FIRST_OPTIONS
    assert saved["classification"] == "variant"


def test_manual_question_edit_conflicts_with_draft_save(
    client, teacher, original_question, revision_session,
):
    session = revision_session
    _send(client, teacher, session, _turn(FIRST_INSTRUCTION, 0))
    before = _json(client.get(session, headers=teacher))
    manual_analysis = "手工补充：将 $x=2$ 代入导函数 $2x$，得 $4$。"
    edited = _json(client.put(
        f"/api/questions/{original_question['id']}", headers=teacher,
        json={
            "analysis": manual_analysis,
            "expected_updated_at": original_question["updated_at"],
        },
    ))
    assert edited["updated_at"] != original_question["updated_at"]

    conflict = _decision(client, teacher, session, "save", 1)
    assert conflict.status_code == 409, conflict.text
    assert _json(client.get(session, headers=teacher)) == before
    manually_saved = {
        **original_question, "analysis": manual_analysis, "updated_at": edited["updated_at"],
    }
    assert _saved_question(client, teacher, original_question) == manually_saved
    discarded = _json(_decision(client, teacher, session, "discard", 1))
    assert discarded == {"version": 2, "has_draft": False, "question": manually_saved}


def test_ordinary_chat_accepts_existing_message_body_without_revision(
    client, teacher, original_question,
):
    context = {key: original_question[key] for key in ("bank_id", "document_id")}
    opened = _json(client.post(SESSIONS, headers=teacher, json=context), 201)
    session = f"{SESSIONS}/{opened['session_id']}"
    turn = {
        "message": "切换到答疑", "mode": "qa", "switch_only": True, "request_id": str(uuid4()),
    }
    result = _send(client, teacher, session, turn)
    assert result["mode"] == "qa"
    assert result["reply"]
    assert result.get("revision") is None
    assert _poll(client, teacher, session, turn)["result"] == result
    detail = _json(client.get(session, headers=teacher))
    assert detail.get("revision") is None
    assistant, = [item for item in detail["messages"] if item["role"] == "assistant"]
    assert assistant["text"] == result["reply"]
    assert assistant.get("revision") is None
