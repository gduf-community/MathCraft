"""Exercise stage readback, streaming outcomes, and queue isolation."""
import json
from threading import Event

import httpx
import pytest

from app.services import run_events as trace


class _Stream(httpx.SyncByteStream):
    def __init__(self, fail: bool) -> None:
        self.fail = fail

    def __iter__(self):
        yield b"private model output"
        if self.fail:
            raise httpx.ReadError("private upstream message")


@pytest.mark.parametrize(("mode", "status", "code"), [
    ("consume", "ok", None),
    ("close", "closed", None),
    ("error", "error", "STREAM_INTERRUPTED"),
])
def test_model_stream_records_one_sanitized_outcome(mode, status, code):
    lines = []
    trace.configure(sink=lines.append)

    @trace.trace_run("conversation")
    def run():
        trace.bind_run_id("run_fixture")
        with trace.question_round(2), trace.question_stage("generation"):
            with trace.TracingThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(request).result()

    def request():
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, stream=_Stream(fail=mode == "error")),
        )
        with trace.MetadataClient("fixture-model", transport=transport) as client:
            with client.stream(
                "POST", "https://example.test/chat/completions", content=b"private input",
            ) as response:
                if mode == "error":
                    with pytest.raises(httpx.ReadError):
                        response.read()
                elif mode == "consume":
                    response.read()

    try:
        run()
    finally:
        trace.shutdown()
    assert all("private" not in line for line in lines)
    model, generation, root = [json.loads(line) for line in lines]
    assert model["stage"] == "model_call" and generation["stage"] == "generation"
    assert model["status"] == status and model.get("error_code") == code
    assert model["parent_stage_id"] == generation["stage_id"]
    assert generation["parent_stage_id"] == root["stage_id"]
    assert model["run_id"] == root["run_id"] == "run_fixture"
    assert model["refill_round"] == 2


def test_blocked_writer_drops_events_without_blocking_business():
    entered, release = Event(), Event()
    lines = []

    def sink(line: str) -> None:
        if not entered.is_set():
            entered.set()
            release.wait(timeout=5)
        lines.append(line)

    @trace.trace_run("conversation")
    def run():
        trace.bind_run_id("run_fixture")
        trace.question_decision("planning", "passed")
        assert entered.wait(timeout=2)
        trace.question_decision("planning", "passed")
        trace.question_decision("planning", "passed")
        return "business result"

    trace.configure(capacity=1, sink=sink)
    try:
        assert run() == "business result"
    finally:
        release.set()
        trace.shutdown()
    assert json.loads(lines[-1]) == {"event": "mathcraft.run_events_dropped", "count": 2}
