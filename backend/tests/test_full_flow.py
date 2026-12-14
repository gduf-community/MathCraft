"""学生与教师全流程 E2E：建库 → 上传 → 出题 → 组卷发布 → 作答 → 统计。"""
from conftest import create_bank, upload_markdown


def _me(client, headers):
    return client.get("/api/auth/me", headers=headers).json()["user"]


def test_full_teacher_student_flow(client, teacher, student, sdk_model):
    # 1. 教师建库、上传文档、配置 DeepSeek 密钥
    bank = create_bank(client, teacher, "全流程题库")
    doc = upload_markdown(client, teacher, bank["id"])
    client.put(
        "/api/users/me/model-settings",
        json={"deepseek_api_key": "sk-test-teacher"},
        headers=teacher,
    )

    sdk_model.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "single", "count": 2}],
        "scope": "导数", "difficulty": "中", "source_mode": "variant_data",
    }})
    session = client.post("/api/chat/sessions", headers=teacher, json={
        "bank_id": bank["id"], "document_id": doc["document_id"],
    })
    assert session.status_code == 201, session.text
    session_id = session.json()["session_id"]
    url = f"/api/chat/sessions/{session_id}/messages"
    clarification = client.post(url, headers=teacher, json={
        "message": "改数据出两道中等难度的导数单选题", "mode": "generate",
    })
    assert clarification.status_code == 200, clarification.text
    assert clarification.json()["slot_state"]["parent_confirmation_pending"]
    response = client.post(url, headers=teacher, json={"message": "同意只按知识点创新。"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["done"] and len(result["questions"]) == 2, result
    question_ids = [q["id"] for q in result["questions"]]
    generated_answers = {q["id"]: q["answer"] for q in result["questions"]}

    # 3. 建空间，学生加入
    space_resp = client.post("/api/spaces", json={"name": "全流程班级", "capacity": 50}, headers=teacher)
    assert space_resp.status_code == 201
    space = space_resp.json()
    assert client.post("/api/spaces/join", json={"code": space["code"]}, headers=student).status_code == 200

    # 4. 教师组卷并发布
    paper_resp = client.post(
        "/api/papers",
        json={
            "name": "全流程试卷",
            "questions": question_ids,
            "space_ids": [space["id"]],
            "save_to_records": True,
            "is_published": True,
        },
        headers=teacher,
    )
    assert paper_resp.status_code == 201, paper_resp.text
    paper = paper_resp.json()
    assert paper["status"] == "published"
    assert paper["question_count"] == 2
    paper_answers = {
        q["paper_question_id"]: generated_answers[q["source_question_id"]]
        for q in paper["questions"]
    }
    assert all(q["answer"] == paper_answers[q["paper_question_id"]]
               for q in paper["questions"])

    # 5. 学生看到试卷并作答
    space_papers = client.get(f"/api/spaces/{space['id']}/papers", headers=student).json()
    assert len(space_papers) == 1
    assert space_papers[0]["id"] == paper["id"]

    attempt_resp = client.post(
        f"/api/papers/{paper['id']}/attempts",
        json={"space_id": space["id"]},
        headers=student,
    )
    assert attempt_resp.status_code == 201, attempt_resp.text
    attempt = attempt_resp.json()
    attempt_id = attempt["attempt"]["id"]
    assert all(q.get("answer") is None for q in attempt["questions"])
    answers = [
        {"paper_question_id": q["paper_question_id"],
         "choices": [paper_answers[q["paper_question_id"]]], "text": ""}
        for q in attempt["questions"]
    ]
    submit = client.post(
        f"/api/attempts/{attempt_id}/submit", json={"answers": answers}, headers=student
    )
    assert submit.status_code == 200, submit.text
    assert submit.json()["score"] == 10

    # 6. 学生复盘与空间试卷状态（组卷记录按账号隔离，不含该试卷）
    review = client.get(f"/api/attempts/{attempt_id}/review", headers=student)
    assert review.status_code == 200
    records = client.get("/api/papers", headers=student).json()
    assert all(p["id"] != paper["id"] for p in records)
    space_papers = client.get(f"/api/spaces/{space['id']}/papers", headers=student).json()
    assert next(p for p in space_papers if p["id"] == paper["id"])["answered"] is True

    # 7. 教师讲解统计
    stats = client.get(
        f"/api/papers/{paper['id']}/statistics?space_id={space['id']}", headers=teacher
    )
    assert stats.status_code == 200
    data = stats.json()
    assert data["submitted_count"] == 1
    assert data["student_count"] == 1
    assert len(data["questions"]) == 2
    for question in data["questions"]:
        correct_label = paper_answers[question["paper_question_id"]]
        assert {item["label"]: item["count"] for item in question["option_counts"]} == {
            label: int(label == correct_label) for label in "ABCD"
        }

    # 8. 教师停止作答，已交卷学生仍可复盘，但不能开始新作答
    assert client.post(
        f"/api/papers/{paper['id']}/publications/{space['id']}/stop", headers=teacher
    ).status_code == 204
    historical = client.get(
        f"/api/papers/{paper['id']}/attempt?space_id={space['id']}", headers=student
    )
    assert historical.status_code == 200, historical.text
    assert historical.json()["attempt"]["status"] == "submitted"
    blocked = client.post(
        f"/api/papers/{paper['id']}/attempts", headers=student, json={"space_id": space["id"]},
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "PAPER_STOPPED"

    # 9. 教师解散空间，学生空间列表清空
    assert client.delete(f"/api/spaces/{space['id']}", headers=teacher).status_code == 204
    assert client.get("/api/spaces", headers=student).json() == []

    # 10. 删除题库后历史试卷快照仍可打开
    assert client.delete(f"/api/banks/{bank['id']}", headers=teacher).status_code == 204
    paper_detail = client.get(f"/api/papers/{paper['id']}", headers=teacher)
    assert paper_detail.status_code == 200
    assert len(paper_detail.json()["questions"]) == 2
    assert all(q["source_question_id"] is None for q in paper_detail.json()["questions"])
