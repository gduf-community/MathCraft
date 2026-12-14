"""无教材原题的事务、本人可见性和现有收藏组卷数据链路。"""

import pytest
from sqlalchemy.exc import IntegrityError

from app.db import SessionLocal
from app.errors import AppError
from app.models import ChatSession, Document, Favorite, GenerationBatch, OpsRun, Question, User
from app.models.base import new_id
from app.models.ops_run import RunEntrypoint
from app.schemas.question import GenerateParams, TypeCount
from app.services import generation
from app.services.generation_lifecycle import GenerationRun
from app.services.ops_runs import RunConflictError, RunLedger
from app.services.rag.data_approvals import snapshot_target
from app.services.rag.data_rows import collect_rows
from conftest import create_bank
from test_favorites import _insert_questions
from test_generation_acid import one_question


@pytest.fixture
def personal(client, teacher, student, db):
    owner = db.query(User).filter_by(account="teacher").one()
    other = db.query(User).filter_by(account="student").one()
    ids = _insert_questions(db, owner.id, bank_id=None, document_id=None)
    foreign_ids = _insert_questions(db, other.id, bank_id=None, document_id=None)
    return owner.id, other.id, ids, foreign_ids


def test_personal_list_batch_and_foreign_operations(client, teacher, student, db, personal):
    _owner, _other, ids, foreign_ids = personal
    own = client.get("/api/questions", headers=teacher).json()
    assert {row["id"] for row in own["items"]} == set(ids)
    assert all(row["bank_id"] is None and row["document_id"] is None
               and row["doc_name"] == "" for row in own["items"])
    assert {row["id"] for row in client.get(
        "/api/questions", headers=student,
    ).json()["items"]} == set(foreign_ids)
    batch_id = db.get(Question, ids[0]).batch_id
    for path in (f"/api/generate/batches/{batch_id}", "/api/generate/batches/latest"):
        response = client.get(path, headers=teacher)
        assert response.status_code == 200, response.text
        assert {row["id"] for row in response.json()["questions"]} == set(ids)
    assert client.get(f"/api/generate/batches/{batch_id}", headers=student).status_code == 404
    for question_id in ids:
        assert client.put(f"/api/questions/{question_id}", json={"answer": "B"},
                          headers=student).status_code == 403
        assert client.delete(f"/api/questions/{question_id}", headers=student).status_code == 403
        assert client.post("/api/favorites", json={"question_id": question_id},
                           headers=student).status_code == 403
    assert client.post("/api/papers", json={"name": "越权", "questions": ids,
                       "is_published": False}, headers=student).status_code in (403, 404)
    assert client.post("/api/questions/batch-delete", json={"question_ids": ids},
                       headers=student).status_code in (204, 403)
    db.expire_all()
    assert all(db.get(Question, question_id) is not None for question_id in ids)


def test_personal_favorites_data_and_forged_relation(client, teacher, db, personal):
    owner, _other, ids, foreign_ids = personal
    group = client.post("/api/favorite-groups", json={"name": "个人题"}, headers=teacher).json()
    response = client.post("/api/favorites", json={"question_id": ids[0]}, headers=teacher)
    assert response.status_code == 201, response.text
    favorite = db.query(Favorite).filter_by(user_id=owner, question_id=ids[0]).one()
    db.add(Favorite(id="forged_personal", user_id=owner,
                    question_id=foreign_ids[0], group_id=favorite.group_id))
    db.commit()
    favorites = client.get("/api/favorites", headers=teacher).json()
    assert [row["id"] for row in favorites] == [ids[0]]
    assert sum(row["count"] for row in client.get(
        "/api/favorite-groups", headers=teacher,
    ).json()) == 1
    user = db.get(User, owner)
    assert {row["id"] for row in collect_rows(db, user, "questions", {})} == set(ids)
    assert [row["id"] for row in collect_rows(db, user, "favorites", {})] == [favorite.id]
    assert snapshot_target(db, owner, "favorites", favorite.id).id == favorite.id
    with pytest.raises(AppError, match="收藏已变化"):
        snapshot_target(db, owner, "favorites", "forged_personal")
    response = client.put(f"/api/favorites/{ids[0]}",
                          json={"group_id": group["id"]}, headers=teacher)
    assert response.status_code == 204, response.text
    assert client.delete(f"/api/favorites/{ids[0]}", headers=teacher).status_code == 204


def test_personal_and_mixed_paper_snapshots_survive_source_delete(client, teacher, db, personal):
    owner, _other, ids, _foreign = personal
    bank = create_bank(client, teacher)
    document = Document(id=new_id("doc"), bank_id=bank["id"], name="合成教材.md", format="MD",
                        size_bytes=1, storage_path="synthetic-unused.md", status="ready",
                        uploader_id=owner)
    db.add(document)
    db.commit()
    material_ids = _insert_questions(db, owner, count=1, bank_id=bank["id"],
                                     document_id=document.id)
    snapshots = []
    for sources in ([ids[0]], [ids[1], *material_ids]):
        response = client.post("/api/papers", json={"name": "个人混合题", "questions": sources,
                               "is_published": False}, headers=teacher)
        assert response.status_code == 201, response.text
        paper_id = response.json()["id"]
        detail = client.get(f"/api/papers/{paper_id}", headers=teacher).json()
        assert len(detail["questions"]) == len(sources)
        snapshots.append((paper_id, detail["questions"]))
    response = client.put(f"/api/questions/{ids[0]}", json={"answer": "B"}, headers=teacher)
    assert response.status_code == 200, response.text
    assert response.json()["bank_id"] is None
    assert client.delete(f"/api/questions/{ids[0]}", headers=teacher).status_code == 204
    assert client.post("/api/questions/batch-delete", json={"question_ids": ids[1:]},
                       headers=teacher).status_code == 204
    for paper_id, questions in snapshots:
        current = client.get(f"/api/papers/{paper_id}", headers=teacher).json()["questions"]
        for before, after in zip(questions, current, strict=True):
            if before["source_question_id"] in ids:
                before["source_question_id"] = None
            assert after == before


@pytest.mark.parametrize("binding", [(None, None), ("bank", "doc")])
def test_personal_run_persistence_and_rollback(client, teacher, db, binding):
    owner = db.query(User).filter_by(account="teacher").one().id
    session = ChatSession(id="personal_chat", user_id=owner,
                          bank_id=binding[0], document_id=binding[1], mode="data")
    db.add(session)
    db.commit()
    params = GenerateParams(kb_id="", doc_id="", types=[TypeCount(type="single", count=1)])
    run = GenerationRun(RunEntrypoint.CONVERSATION, owner, binding[0], binding[1],
                        session_id=session.id)
    run.begin(params)
    batch = generation.persist_batch(db, owner, None, None, "chat", params, None,
                                     [one_question()], run=run, commit=False)
    batch_id = batch.id
    with SessionLocal() as other:
        assert other.get(GenerationBatch, batch_id) is None
    db.rollback()
    assert db.get(GenerationBatch, batch_id) is None
    assert db.get(OpsRun, run.run_id).status == "running"
    batch = generation.persist_batch(db, owner, None, None, "chat", params, None,
                                     [one_question()], run=run)
    record = db.get(OpsRun, run.run_id)
    assert record.status == "completed" and record.delivered_count == 1
    assert record.bank_id is None and record.document_id is None
    question = db.query(Question).filter_by(batch_id=batch.id).one()
    assert question.bank_id is None and question.document_id is None
    if binding[0] is None:
        with pytest.raises(AppError, match="需要先选择文档"):
            generation.require_material(session)


def test_personal_pair_and_chat_owner_guards(client, teacher, db, personal):
    owner, other, ids, _foreign = personal
    params = GenerateParams(kb_id="bank", doc_id="doc",
                            types=[TypeCount(type="single", count=1)])
    for bank, document in ((None, "doc"), ("bank", None), ("", "")):
        with pytest.raises(AppError, match="必须同时"):
            generation.persist_batch(db, owner, bank, document, "chat", params, None,
                                     [one_question()])
    for model, key in ((Question, ids[0]),
                       (GenerationBatch, db.get(Question, ids[0]).batch_id)):
        db.get(model, key).bank_id = "partial"
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
    db.add(ChatSession(id="foreign_chat", user_id=other, bank_id=None, document_id=None))
    db.commit()
    with pytest.raises(RunConflictError, match="会话"):
        RunLedger().accept(entrypoint=RunEntrypoint.CONVERSATION, owner_user_id=owner,
                           bank_id=None, document_id=None, requested_count=1,
                           session_id="foreign_chat")
