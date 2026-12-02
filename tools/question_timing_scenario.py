"""Isolated HTTP timing scenario, copied beside the pinned conftest by question_timing.py."""

import json
import os
from collections import Counter
from contextlib import contextmanager
from functools import wraps
from itertools import cycle
from pathlib import Path
from threading import Lock
from time import perf_counter, sleep

import pytest
from httpx import TransportError
from sqlalchemy import event

from app.services import generation, question_review
from app.services.rag import llm, question_gen, retrieval
from conftest import create_bank, upload_markdown

# Capture the application implementation before pytest replaces it in the shared fixture.
REAL_REVIEW = question_review.review_questions
EXERCISES = (
    ("抛物线 $y=x^2$ 在横坐标为 2 的点处切线斜率是多少？", "4", "斜率等于导数 $2x$ 在 2 处的值。"),
    ("直线位移规律为 $s=7t+1$，质点的瞬时速度是多少？", "7", "位移对时间求导得到常数 7。"),
    ("已知 $f'(1)=3$，复合函数 $g(x)=f(2x+1)$ 在 0 处的导数是多少？", "6", "链式法则给出 $2f'(1)=6$。"),
)


def install_probes(monkeypatch, totals: Counter) -> None:
    """Time synthetic LLM boundaries and real retrieval, review and delivery transaction."""
    lock = Lock()
    exercises = cycle(EXERCISES)

    def add(stage, start):
        with lock:
            totals[stage] += perf_counter() - start

    @contextmanager
    def span(stage):
        start = perf_counter()
        try:
            yield
        finally:
            add(stage, start)

    def timed(stage, func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            with span(stage):
                return func(*args, **kwargs)
        return wrapped

    def stream(*args, **kwargs):
        with span("model"):
            with lock:
                stem = next(exercises)[0]
            payload = json.dumps({"questions": [{"type": "blank", "stem": stem, "score": 4,
                                                 "difficulty": "中", "knowledgePoint": "导数"}]})
            chunks = [payload[i:i + 24] for i in range(0, len(payload), 24)]
        yield from chunks

    def model_json(messages, **kwargs):
        prompt = messages[-1]["content"]
        for stem, answer, analysis in EXERCISES:
            if stem in prompt:
                return {"answer": answer, "status": "solved", "evidence": analysis,
                        "analysis": analysis, "conclusion": answer, "confidence": "high"}
        return {"points": ["切线斜率", "速度", "复合函数"]}

    def model_text(messages, **kwargs):
        if kwargs.get("response_format"):
            return json.dumps({"scores": {"knowledge": 4, "steps": 2, "abstraction": 2,
                               "computation": 2, "trap": 2, "unique": 5}, "methods": ["求导"],
                               "passed": True, "verifiable": True, "stemValid": True,
                               "optionsValid": True, "answerValid": True, "scopeValid": True,
                               "analysisValid": True, "evidence": "按求导法则核对计算结果。"})
        return "导数与切线、速度及链式法则。"

    persist = generation.persist_batch

    @wraps(persist)
    def timed_persist(db, *args, **kwargs):
        start = perf_counter()
        def finished(session):
            add("persistence", start)

        event.listen(db, "after_commit", finished, once=True)
        return persist(db, *args, **kwargs)

    monkeypatch.setattr(question_gen, "GEN_BATCH_WORKERS", 6)
    monkeypatch.setattr(question_review, "_THINK_WORKERS", 6)
    monkeypatch.setattr(llm, "chat_stream", stream)
    monkeypatch.setattr(llm, "chat_json", timed("model", model_json))
    monkeypatch.setattr(llm, "chat_text", timed("model", model_text))
    for name in ("retrieve_for_generation", "ordered_blocks"):
        monkeypatch.setattr(retrieval, name, timed("retrieval", getattr(retrieval, name)))
    monkeypatch.setattr(question_review, "review_questions", timed("review", REAL_REVIEW))
    monkeypatch.setattr(generation, "persist_batch", timed_persist)


def observe(client, teacher, body, sample):
    """Record the terminal client observation, then verify its approved IDs by a fresh read."""
    start = perf_counter()
    sample["submitted_s"] = start
    sample["outcome"] = "failed"
    sample["delivered"] = 0
    response = client.post("/api/generate/start", json=body, headers=teacher)
    sample["visible_s"] = perf_counter()
    if response.status_code != 202:
        sample["reason"] = f"start_http_{response.status_code}"
        return
    task = response.json()["task_id"]
    while True:
        progress = client.get(f"/api/generate/progress/{task}", headers=teacher)
        sample["visible_s"] = perf_counter()
        if progress.status_code != 200:
            sample["reason"] = f"progress_http_{progress.status_code}"
            return
        state = progress.json()
        if state["done"]:
            break
        if perf_counter() - start >= 120:
            sample["outcome"] = "timeout"
            return
        sleep(0.05)
    failed = bool(state["error"]) or state["status"] != "done"
    if failed:
        sample["reason"] = "task_" + state["status"]
        if state["status"] == "canceled":
            sample["outcome"] = "canceled"
        if not state["batch_id"]:
            return
    visible = {q["id"] for q in state["questions"] if q["difficultyReview"].get("passed") is True}
    if not state["batch_id"]:
        sample["reason"] = "missing_batch"
        return
    listing = client.get("/api/questions", params={"batch_id": state["batch_id"]}, headers=teacher)
    if listing.status_code != 200:
        sample["reason"] = f"verification_http_{listing.status_code}"
        return
    rows = listing.json()
    stored = {q["id"] for q in rows["items"] if (q["difficulty_review"] or {}).get("passed") is True
              and q["answer"] and q["analysis"]}
    sample["delivered"] = len(visible & stored)
    review_count = sum(g["delivered"] for g in (state["review"] or {}).get("groups") or [])
    if not (len(visible) == len(state["questions"]) == rows["total"] == review_count
            and visible == stored):
        sample["reason"] = "delivery_mismatch"
    elif not failed:
        sample["outcome"] = "completed"


@pytest.mark.parametrize("repeat", range(int(os.environ["MATHCRAFT_TIMING_REPEATS"])))
@pytest.mark.parametrize("count", [1, 3])
def test_collect(client, teacher, monkeypatch, repeat, count):
    """Prepare an independent bank and attempt before each timed submission."""
    bank = create_bank(client, teacher)
    doc = upload_markdown(client, teacher, bank["id"])
    settings = client.put("/api/users/me/model-settings", headers=teacher,
                          json={"deepseek_api_key": "fake-offline-benchmark"})
    settings.raise_for_status()
    body = {"bank_id": bank["id"], "document_id": doc["document_id"], "difficulty": "中",
            "scope": "导数", "source_mode": "new", "allow_knowledge_only": True,
            "types": [{"type": "blank", "count": count}]}
    totals = Counter()
    install_probes(monkeypatch, totals)
    sample = {"attempt": f"{count}-{repeat + 1}", "requested": count, "human_waits": []}
    try:
        observe(client, teacher, body, sample)
    except TransportError:
        sample.update(visible_s=perf_counter(), reason="transport_error")
    sample["stages_s"] = dict(totals)
    with Path("samples.jsonl").open("a", encoding="ascii") as output:
        print(json.dumps(sample), file=output)
