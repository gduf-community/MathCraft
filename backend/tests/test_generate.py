"""读取已保存的批次并修改或删除其中的题目。"""
from test_deletion_retry_acid import material
from test_latest_batch_resource_gate import seed_batch


def test_question_update_and_delete(client, teacher, db, material):
    bank_id, document_id, _ = material
    batch_id = seed_batch(db, bank_id, document_id, count=2)
    response = client.get("/api/generate/batches/latest", headers=teacher)
    assert response.status_code == 200, response.text
    latest = response.json()
    assert latest["batch_id"] == batch_id
    q = latest["questions"][0]

    resp = client.put(
        f"/api/questions/{q['id']}",
        json={"score": 10, "stem": "修改后的题干"},
        headers=teacher,
    )
    assert resp.status_code == 200
    assert resp.json()["score"] == 10
    assert resp.json()["stem"] == "修改后的题干"

    assert client.delete(f"/api/questions/{q['id']}", headers=teacher).status_code == 204
    remaining = client.get("/api/questions", headers=teacher).json()["items"]
    assert all(item["id"] != q["id"] for item in remaining)


def test_batch_delete_questions(client, teacher, db, material):
    bank_id, document_id, _ = material
    batch_id = seed_batch(db, bank_id, document_id, count=2)
    response = client.get("/api/generate/batches/latest", headers=teacher)
    assert response.status_code == 200, response.text
    latest = response.json()
    assert latest["batch_id"] == batch_id
    ids = [q["id"] for q in latest["questions"]]
    assert len(ids) == 2

    resp = client.post("/api/questions/batch-delete", json={"question_ids": ids}, headers=teacher)
    assert resp.status_code == 204
    assert client.get("/api/questions", headers=teacher).json()["total"] == 0
