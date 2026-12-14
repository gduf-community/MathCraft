"""Data SDK observations and published references use separate transactions and visibility."""
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select

from app.db import SessionLocal
from app.errors import AppError
from app.models import BankMember, ChatSession, DataResult, Favorite, FavoriteGroup, Paper, User
from app.models import PaperAttempt, Question, SpaceMember, StudySpace
from app.models.base import utcnow
from app.services.rag import context_budget
from app.services.rag import data_results as results
from app.services.rag.data_rows import target_version
from conftest import create_bank, make_questions


@pytest.fixture
def scope(client, teacher, db):
    owner = db.scalar(select(User).where(User.account == "teacher"))
    bank = create_bank(client, teacher)["id"]
    for sid in ("session-a", "session-b"):
        db.add(ChatSession(id=sid, user_id=owner.id, bank_id=bank, document_id="test-doc"))
    db.add_all(Paper(id=f"paper-{n}", owner_id=owner.id, name=f"P{n}") for n in range(4))
    db.commit()
    return owner, "session-a"


def denied(code, fn, *args):
    with pytest.raises(AppError) as exc:
        fn(*args)
    assert exc.value.code == code


def papers(db, user, sid, limit=1, aggregate="none"):
    return results.query(db, user, sid, "original", {
        "entity": "papers", "order_by": "name", "aggregate": aggregate, "limit": limit,
    }, include_details=True)


def test_only_reply_evidence_is_published_atomically(scope):
    user, sid = scope
    with SessionLocal() as reader:
        statements = []
        event.listen(reader.connection(), "before_cursor_execute",
                     lambda _c, _cur, sql, *_args: statements.append(sql))
        page = papers(reader, user, sid)
        rid = page["result_id"]
        internal = papers(reader, user, sid)["result_id"]
        assert page["items"][0]["expected_name"] == "P0"
        assert page["items"][0]["version"] == target_version(reader.get(Paper, "paper-0"))
        third = results.read_page(reader, user, sid, rid, 2)
        assert third["shown_positions"] == [1, 3]
        assert [r["id"] for r in results.resolve_targets(reader, user, sid, rid, [3, 1])] == [
            "paper-2", "paper-0",
        ]
        denied("DATA_POSITION", results.resolve_targets, reader, user, sid, rid, [2])
        assert results.recent_results(reader, user, sid) == []
        assert statements and all(s.lstrip().upper().startswith("SELECT") for s in statements)
        drafts = results.take_drafts(reader, {rid: [3]})

    with SessionLocal() as writer, SessionLocal() as observer:
        denied("DATA_PERMISSION", results.publish_results, writer, sid, user.id, "wrong", drafts)
        results.publish_results(writer, sid, user.id, "original", drafts)
        assert results.recent_results(observer, user, sid) == []
        writer.rollback()
        denied("DATA_RESULT_NOT_FOUND", results.read_page, observer, user, sid, rid, 0)
        results.publish_results(writer, sid, user.id, "original", drafts)
        writer.commit()
        old, = results.recent_results(observer, user, sid)
        assert old["shown_positions"] == old["last_shown_positions"] == [3]
        denied("DATA_RESULT_NOT_FOUND", results.read_page, observer, user, sid, internal, 0)
        denied("DATA_POSITION", results.resolve_targets, observer, user, sid, rid, [1])
        assert results.resolve_targets(observer, user, sid, rid, [3])[0]["id"] == "paper-2"

    # Two independent follow-up turns read disjoint pages before either publishes.
    updates = []
    for task, offset in [("next-a", 0), ("next-b", 3)]:
        with SessionLocal() as reader:
            results.bind_turn(reader, sid, user.id, task)
            assert results.read_page(reader, user, sid, rid, offset)["task_id"] == "original"
            updates.append(results.take_drafts(reader, {rid: [offset + 1]}))
    with SessionLocal.begin() as writer:
        results.publish_results(writer, sid, user.id, "next-b", updates[1])
        results.publish_results(writer, sid, user.id, "next-a", updates[0])
        results.publish_results(writer, sid, user.id, "next-b", updates[1])
    with SessionLocal() as reader:
        old, = results.recent_results(reader, user, sid)
        assert old["shown_positions"] == [1, 3, 4]
        assert old["last_shown_positions"] == [4]
        assert old["task_id"] == "original"


def test_explicit_display_cannot_claim_unread_positions(scope):
    user, sid = scope
    with SessionLocal() as db:
        rid = papers(db, user, sid)["result_id"]
        denied("DATA_POSITION", results.take_drafts, db, {rid: [2]})
        papers(db, user, sid)
        assert results.take_drafts(db) is None


def test_private_group_uses_query_order_within_each_task(db, scope):
    user, sid = scope
    filtered = {"entity": "papers", "aggregate": "count",
                "filters": [{"field": "name", "op": "like", "value": "P"}]}
    papers(db, user, sid)
    second = results.query(db, user, sid, "original", filtered)
    assert second["filter_label"] == "条件组2"
    rid = second["result_id"]
    results.publish_results(db, sid, user.id, "original", results.take_drafts(db, {rid: []}))
    db.commit()

    assert results.read_page(db, user, sid, rid, 0) == second
    first = results.query(db, user, sid, "follow-up", filtered)
    assert first["filter_label"] == "条件组1"


def test_old_filtered_snapshot_without_group_number_keeps_a_private_label(db, scope):
    user, sid = scope
    page = results.query(db, user, sid, "original", {
        "entity": "papers", "aggregate": "count",
        "filters": [{"field": "name", "op": "like", "value": "P"}],
    })
    rid = page["result_id"]
    results.publish_results(db, sid, user.id, "original", results.take_drafts(db, {rid: []}))
    row = db.get(DataResult, rid)
    row.payload = {k: v for k, v in row.payload.items() if k != "condition_group"}
    db.commit()
    old = results.read_page(db, user, sid, rid, 0)
    assert old["filter_label"] == "已筛选"
    assert old["result_id"] == rid
    assert "items" not in old
    entry, = results.recent_results(db, user, sid)
    assert (entry["filter_label"], entry["result_id"]) == ("已筛选", rid)


def test_original_order_refresh_expiry_and_authorization(db, scope):
    user, sid = scope
    rid = papers(db, user, sid)["result_id"]
    drafts = results.take_drafts(db, {rid: [1]})
    results.publish_results(db, sid, user.id, "original", drafts)
    db.commit()
    student = db.scalar(select(User).where(User.account == "student"))
    with SessionLocal() as reader:
        denied("DATA_PERMISSION", results.read_page, reader, student, sid, rid, 0)
        denied("DATA_RESULT_NOT_FOUND", results.read_page, reader, user, "session-b", rid, 0)
        assert results.recent_results(reader, user, "session-b") == []
    with SessionLocal() as reader:
        db.scalar(select(BankMember).where(BankMember.user_id == user.id)).status = "removed"
        db.commit()
        assert results.recent_results(reader, user, sid)[0]["result_id"] == rid
        db.add(Paper(id="new-paper", owner_id=user.id, name="AAA"))
        db.commit()
        assert results.read_page(reader, user, sid, rid, 0)["items"][0]["id"] == "paper-0"
        db.get(Paper, "paper-0").name = "已经改变"
        db.commit()
        denied("DATA_RESULT_CHANGED", results.resolve_targets, reader, user, sid, rid, [1])
        assert results.recent_results(reader, user, sid) == []
        db.get(DataResult, rid).expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        denied("DATA_RESULT_EXPIRED", results.read_page, reader, user, sid, rid, 0)
        assert results.recent_results(reader, user, sid) == []


def test_deleted_or_reassigned_record_cannot_be_published(db, scope):
    user, sid = scope
    rid = papers(db, user, sid)["result_id"]
    drafts = results.take_drafts(db, {rid: [1]})
    db.get(Paper, "paper-0").deleted = True
    db.commit()
    denied("DATA_RESULT_CHANGED", results.publish_results, db, sid, user.id, "original", drafts)
    assert db.get(DataResult, rid) is None


def test_full_statistics_truncation_and_empty_result(db, scope, monkeypatch):
    user, sid = scope
    monkeypatch.setattr(results, "RESULT_LIMIT", 2)
    page = papers(db, user, sid, aggregate="count")
    assert (page["stored_count"], page["total"], page["truncated"]) == (2, 4, True)
    assert page["stats"] == {"aggregate": "count", "count": 4, "value": 4}
    last = results.read_page(db, user, sid, page["result_id"], page["next_offset"], include_details=True)
    assert last["items"][0]["position"] == 2 and last["next_offset"] is None
    empty = results.query(db, user, sid, "original", {"entity": "papers", "filters": [
        {"field": "name", "op": "eq", "value": "no match"},
    ]})
    assert (empty["total"], empty["items"], empty["next_offset"]) == (0, [], None)
    handoff = results.take_drafts(db, {empty["result_id"]: [], page["result_id"]: [2]})
    results.publish_results(db, sid, user.id, "original", handoff)
    db.commit()
    first, second = results.recent_results(db, user, sid)
    assert first["result_id"] == empty["result_id"] and first["shown_positions"] == []
    assert second["result_id"] == page["result_id"] and second["shown_positions"] == [2]


def test_difficulty_equality_matches_numeric_values_in_questions_and_favorites(db, scope):
    user, sid = scope
    ids = make_questions(db, user.id, [("compute", "1", 5)] * 3)
    db.add(FavoriteGroup(id="group", user_id=user.id, name="考试"))
    db.flush()
    for i, score in enumerate((3.0, 3.1, 3.001)):
        db.get(Question, ids[i]).difficulty_score = score
        db.add(Favorite(id=f"fav-{i}", user_id=user.id, question_id=ids[i], group_id="group"))
    db.commit()
    for entity, keys in (("questions", ids), ("favorites", ["fav-0", "fav-1", "fav-2"])):
        for value, expected in (("3", [keys[0]]), (3, [keys[0]]), ("3.10", [keys[1]]), ("NaN", [])):
            page = results.query(db, user, sid, "original", {
                "entity": entity, "filters": [{"field": "difficulty_score", "op": "eq",
                                                "value": value}],
            })
            assert page["total"] == len(expected)
            assert [item["id"] for item in page["items"]] == expected


@pytest.mark.parametrize("wrapped", [True, False])
def test_tool_budget_keeps_page_identity_and_marks_partial_details(db, scope, wrapped):
    user, sid = scope
    page = papers(db, user, sid, limit=3)
    page["items"][1]["cells"]["试卷"] = "模拟试卷" * 500
    page["items"].append({"error": "DATA_CHANGED"})
    original = repr({"pages": [page]} if wrapped else page)
    call = {"type": "function_call_output", "call_id": "query", "output": original}
    budget = 650
    projected, saved = context_budget.trim_tool_outputs(
        [call], context_budget.estimate_text_tokens(original) - budget,
    )
    output = projected[0]["output"]
    assert saved > 0 and context_budget.estimate_text_tokens(output) <= budget
    parsed = json.loads(output)
    if wrapped:
        parsed, = parsed["pages"]
    assert parsed == {**page, "items": [page["items"][0], page["items"][-1]],
                      "context_truncated": True}
    assert call["output"] == original and projected[0]["call_id"] == "query"


def test_favorite_version_and_full_precision_decimal_payload(db, scope, monkeypatch):
    user, sid = scope
    qid, = make_questions(db, user.id, [("compute", "1", 5)])
    group = FavoriteGroup(id="group", user_id=user.id, name="考试")
    db.add(group)
    db.flush()
    fav = Favorite(id="fav", user_id=user.id, question_id=qid, group_id=group.id)
    db.add(fav)
    db.commit()
    page = results.query(db, user, sid, "original", {"entity": "favorites"})
    rid = page["result_id"]
    target, = results.resolve_targets(db, user, sid, rid, [1])
    assert target["id"] == fav.id and target["version"] == target_version(fav)
    assert target["expected_name"] == "测试题目 1"

    # Decimal-returning drivers must preserve exact scores in the public and stored JSON.
    score = Decimal("9.87654321012345678")
    monkeypatch.setattr(results, "collect_rows", lambda *_a, **_kw: [
        {"id": "attempt", "version": "v1", "raw": {"score": score}, "cells": {"得分": score}},
        {"id": "pending", "version": "v2", "raw": {"score": None}, "cells": {"得分": "—"}},
    ])
    page = results.query(db, user, sid, "original", {"entity": "attempts", "aggregate": "avg:score"},
                         include_details=True)
    assert json.loads(json.dumps(page))["stats"] == {
        "count": 1, "value": str(score), "aggregate": "avg:score",
    }
    rid = page["result_id"]
    drafts = results.take_drafts(db, {rid: [1]})
    results.publish_results(db, sid, user.id, "original", drafts)
    db.commit()
    assert results.resolve_targets(db, user, sid, rid, [1])[0]["cells"] == {"得分": str(score)}


def test_grading_filter_and_detail_agree_until_submission(db, scope):
    owner, sid = scope
    student = db.scalar(select(User).where(User.account == "student"))
    db.add(StudySpace(id="space", code="SP12345678", creator_id=owner.id, capacity=10, name="课堂"))
    db.flush()
    attempt = PaperAttempt(id="grading-row", paper_id="paper-0", space_id="space",
                           student_id=student.id, total_score=100, status="grading")
    db.add(attempt)
    db.commit()
    page = results.query(db, owner, sid, "original", {
        "entity": "attempts", "filters": [{"field": "status", "op": "eq", "value": "grading"}],
    })
    cells = page["items"][0]["cells"]
    assert cells["状态"] == page["filter_label"] == "批改中"
    assert cells["得分"] == "—"
    attempt.status, attempt.score = "submitted", 80
    db.commit()
    denied("DATA_RESULT_CHANGED", results.read_page, db, owner, sid, page["result_id"], 0)


def test_revoked_space_membership_blocks_stale_targets_while_chat_remains_accessible(db, scope):
    owner, sid = scope
    bank_id = db.get(ChatSession, sid).bank_id
    student = db.scalar(select(User).where(User.account == "student"))
    db.add_all([
        BankMember(id="bank-member", bank_id=bank_id, user_id=student.id, role="readonly"),
        ChatSession(id="student-chat", user_id=student.id, bank_id=bank_id, document_id="test-doc"),
        StudySpace(id="space", code="SP12345678", creator_id=owner.id, capacity=10, name="课堂"),
    ])
    db.flush()
    member = SpaceMember(id="space-member", space_id="space", user_id=student.id, role="member")
    db.add(member)
    db.commit()
    with SessionLocal() as reader:
        denied("DATA_PERMISSION", results.query, reader, student, "student-chat", "turn",
               {"entity": "attempts"})
        page = results.query(reader, student, "student-chat", "turn", {"entity": "spaces"})
        rid = page["result_id"]
        assert results.resolve_targets(reader, student, "student-chat", rid, [1])[0]["id"] == "space"
        drafts = results.take_drafts(reader, {rid: [1]})
    results.publish_results(db, "student-chat", student.id, "turn", drafts)
    db.commit()
    with SessionLocal() as reader:
        assert results.recent_results(reader, student, "student-chat")[0]["result_id"] == rid
        member.status = "removed"
        db.commit()
        denied("DATA_RESULT_CHANGED", results.read_page, reader, student, "student-chat", rid, 0)
        denied("DATA_RESULT_CHANGED", results.resolve_targets, reader, student, "student-chat", rid, [1])
        assert results.recent_results(reader, student, "student-chat") == []
