"""Isolated HTTP timing scenario, copied beside the pinned conftest by question_timing.py."""

import json
import os
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from itertools import cycle
from pathlib import Path
from threading import Lock
from time import perf_counter

import pytest
from httpx import TransportError
from sqlalchemy import event

from app.api import chat
from app.services import generation, question_review
from app.services.rag import llm, question_gen, retrieval
from conftest import create_bank, upload_markdown

# Capture the application implementation before pytest replaces it in the shared fixture.
CASE = os.environ.get("MATHCRAFT_TIMING_CASE", "standard")
REAL_REVIEW = question_review.review_questions
EXERCISES = (
    ("抛物线 $y=x^2$ 在横坐标为 2 的点处切线斜率是多少？", "4", "斜率等于导数 $2x$ 在 2 处的值。"),
    ("直线位移规律为 $s=7t+1$，质点的瞬时速度是多少？", "7", "位移对时间求导得到常数 7。"),
    ("已知 $f'(1)=3$，复合函数 $g(x)=f(2x+1)$ 在 0 处的导数是多少？", "6", "链式法则给出 $2f'(1)=6$。"),
)


def install_probes(monkeypatch, totals: Counter, sdk) -> None:
    """Time synthetic LLM boundaries and real retrieval, review and delivery transaction."""
    lock = Lock()
    exercises = cycle(EXERCISES[:1] if CASE == "shortfall" else EXERCISES)

    def add(stage, start):
        with lock:
            totals[stage] += perf_counter() - start

    in_model = ContextVar("in_model", default=False)

    @contextmanager
    def span(stage):
        if stage == "model" and in_model.get():
            yield
            return
        token = in_model.set(True) if stage == "model" else None
        start = perf_counter()
        try:
            yield
        finally:
            if token is not None:
                in_model.reset(token)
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
        if messages[0]["content"].startswith(("你是数学审题人", "你负责数学题终稿检查修复")):
            return {"passed": True, "evidence": "已核对合成题目的条件和结论。"}
        prompt = messages[-1]["content"]
        for stem, answer, analysis in EXERCISES:
            if stem in prompt:
                return {"answer": answer, "status": "solved", "evidence": analysis,
                        "analysis": analysis, "conclusion": answer, "confidence": "high"}
        return {"points": ["切线斜率", "速度", "复合函数"]}

    def model_text(messages, **kwargs):
        if kwargs.get("response_format"):
            checks = []
            for message in messages:
                text = message["content"]
                if '"analysisPassages":' in text:
                    payload = json.loads(text[text.rfind('{"type":'):])
                    checks = [
                        {"passage": int(n), "basis": [int(n)], "status": "supported",
                         "reason": "由求导法则得到。"} for n in payload["analysisPassages"]
                    ]
                    break
            return json.dumps({"analysisChecks": checks,
                               "scores": {"knowledge": 4, "steps": 3, "abstraction": 3,
                               "computation": 3, "trap": 3, "unique": 5}, "methods": ["求导"],
                               "passed": True, "verifiable": True, "stemValid": True,
                               "optionsValid": True, "answerValid": True, "scopeValid": True,
                               "analysisValid": True, "evidence": "按求导法则核对计算结果。"})
        return "导数与切线、速度及链式法则。"

    get_response = sdk.get_response

    async def timed_response(*args, **kwargs):
        with span("model"):
            return await get_response(*args, **kwargs)

    monkeypatch.setattr(sdk, "get_response", timed_response)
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
    monkeypatch.setattr(chat, "persist_batch", timed_persist)


def append_record(path: Path, record: dict) -> None:
    """Write a complete JSONL record before the next potentially blocking operation."""
    with path.open("a", encoding="ascii") as output:
        print(json.dumps(record), file=output)


def verify_delivery(client, teacher, state, sample, failed, rendered_ids=None):
    """Count the intersection of approved, visible and durable question IDs."""
    visible = {q["id"] for q in state["questions"]
               if (q.get("difficultyReview") or q.get("difficulty_review") or {}).get("passed") is True}
    if rendered_ids is not None:
        visible.intersection_update(rendered_ids)
    if not state["batch_id"]:
        sample.setdefault("reason", "missing_batch")
        return
    listing = client.get("/api/questions", params={"batch_id": state["batch_id"]}, headers=teacher)
    if listing.status_code != 200:
        sample.setdefault("reason", f"verification_http_{listing.status_code}")
        return
    rows = listing.json()
    stored = {q["id"] for q in rows["items"] if (q["difficulty_review"] or {}).get("passed") is True
              and q["answer"] and q["analysis"]}
    sample["delivered"] = len(visible & stored)
    if not (len(visible) == len(state["questions"]) == rows["total"]
            and visible == stored):
        sample.setdefault("reason", "delivery_mismatch")
        sample["checks"] = {"returned": len(state["questions"]), "reviewed_visible": len(visible),
                            "stored": len(stored), "rendered": len(rendered_ids or [])}
    elif not failed:
        sample["outcome"] = "completed"


def setup_chat(count: int, sdk):
    """Use the pinned SDK fixture for strategy decisions and candidate generation."""
    sdk.on_tool("request_questions", lambda _: {"requirements": {
        "types": [{"type": "blank", "count": count}], "count": count,
        "source_mode": "new", "scope": "导数", "difficulty": "中",
    }})
    return sdk


@pytest.mark.parametrize("repeat", range(int(os.environ.get("MATHCRAFT_TIMING_REPEATS", "1"))))
@pytest.mark.parametrize("count", [1, 3] if CASE == "standard" else [3])
def test_collect(client, teacher, monkeypatch, repeat, count, sdk_model):
    """Prepare an independent bank and attempt before each timed submission."""
    bank = create_bank(client, teacher)
    upload_markdown(client, teacher, bank["id"])
    settings = client.put("/api/users/me/model-settings", headers=teacher,
                          json={"deepseek_api_key": "fake-offline-benchmark",
                                "mineru_token": "fake-offline-ocr"})
    settings.raise_for_status()
    totals = Counter()
    sdk = setup_chat(count, sdk_model)
    install_probes(monkeypatch, totals, sdk)
    sample = {"attempt": f"{count}-{repeat + 1}", "requested": count, "human_waits": []}

    from question_timing_workbench import observe_workbench

    def browser_observer(progress):
        observed, state = observe_workbench(client, count, progress)
        return observed | {"sdk_calls": len(sdk.calls)}, state

    collect_sample(client, teacher, sample, totals, browser_observer)


def collect_sample(client, teacher, sample, totals, browser_observer) -> None:
    """Collect one attempt into the batch journal, including reviewed partial delivery."""
    progress = Path(f"attempt-{sample['attempt']}.jsonl")
    append_record(progress, {"attempt": sample["attempt"], "requested": sample["requested"]})
    try:
        observed, state = browser_observer(progress)
        if "collection_error" in observed:
            append_record(Path("collection-errors.jsonl"), {"attempt": sample["attempt"], **observed})
            return
        rendered = observed.pop("ids")
        sample.update(observed, delivered=0)
        failed = sample["outcome"] != "completed"
        if not failed:
            sample["outcome"] = "failed"  # Only promote after durable verification.
        if state and state.get("batch_id"):
            verify_delivery(client, teacher, state, sample, failed, rendered)
        else:
            sample.setdefault("reason", "missing_batch")
    except TransportError:
        sample.setdefault("visible_s", perf_counter())
        sample.setdefault("reason", "transport_error")
    sample["stages_s"] = dict(totals)
    append_record(Path("samples.jsonl"), sample)
