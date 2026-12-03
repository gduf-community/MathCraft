"""Regression tests for the accepted timing denominator and observation boundaries."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from httpx import Response

from tools import question_timing as timing
from tools import question_timing_scenario as scenario
from tools import question_timing_workbench as workbench
from tools.question_timing import summarize


def attempt(name, requested, delivered, start, end, *, waits=(), outcome="completed"):
    return {"attempt": name, "requested": requested, "delivered": delivered,
            "submitted_s": start, "visible_s": end, "human_waits": waits, "outcome": outcome,
            "stages_s": {"model": 1, "review": 2}}


def test_failed_work_and_overlapping_attempts_keep_distinct_denominators():
    samples = [
        attempt("one", 1, 1, 0, 80, waits=[(10, 40)]),
        attempt("retry", 1, 0, 100, 110, outcome="failed"),
        attempt("partial", 5, 2, 200, 310, waits=[(210, 230), (250, 260)]),
        attempt("batch", 3, 1, 215, 245, outcome="canceled"),
    ]
    report = summarize({"evidence": "real_client", "samples": samples})
    one, batch = report["single"], report["batch"]
    assert one["active_s"] == 60 and one["human_s"] == 30
    assert one["s_per_delivered"] == 60 and one["mean_request_s"] == 30
    assert one["zero_delivery"] == one["shortfall"] == one["failures"] == 1
    assert one["result"] == "pass" and one["failure_rate"] == 0.5
    assert batch["requested"] == 8 and batch["shortfall"] == 5
    assert batch["s_per_delivered"] == 110 / 3
    assert batch["active_wall_s"] == 95  # concurrent work during another user's prompt
    assert batch["delivered_per_active_min"] == 180 / 95
    assert batch["zero_delivery"] == 0 and batch["failures"] == 1
    assert batch["stages_s"] == {"model": 2, "review": 4, "retrieval": None, "persistence": None}


def test_zero_deliveries_and_missing_group_never_pass():
    report = summarize({"evidence": "isolated_http", "samples": [
        attempt("none", 4, 0, 3, 9), attempt("late", 4, 0, 10, 30, outcome="timeout"),
    ]})
    assert report["single"] is None
    group = report["batch"]
    assert group["result"] == "zero_delivery_fail" and group["s_per_delivered"] is None
    assert group["active_s"] == 26 and group["delivered_per_active_min"] == 0
    assert group["shortfall"] == 8 and group["zero_delivery"] == 2 and group["failures"] == 1


@pytest.mark.parametrize("offline", ["isolated_http", "isolated_browser"])
def test_synthetic_measurements_cannot_claim_sla_and_no_rounding_at_threshold(offline):
    samples = [attempt("slow", 1, 1, 0, 60.0001)]
    assert summarize({"evidence": "real_client", "samples": samples})["single"]["result"] == "fail"
    samples[0]["visible_s"] = 1
    assert summarize({"evidence": offline, "samples": samples})["single"]["result"] == (
        "application_baseline_only"
    )


@pytest.mark.parametrize("change", [
    {"human_waits": [(2, 7), (6, 9)]}, {"human_waits": [(0, 11)]},
    {"visible_s": 0}, {"submitted_s": float("nan")}, {"delivered": 3},
])
def test_reject_inconsistent_clock_or_counts(change):
    sample = attempt("a", 2, 1, 1, 10) | change
    with pytest.raises(ValueError):
        summarize({"evidence": "real_client", "samples": [sample]})


def test_reject_duplicate_attempt_to_prevent_double_counting():
    sample = attempt("same", 1, 1, 0, 1)
    with pytest.raises(ValueError, match="duplicate"):
        summarize({"evidence": "real_client", "samples": [sample, sample]})


@pytest.mark.parametrize("response_at,initial", [(119, False), (120, False), (121, False), (121, True)])
def test_parameter_deadline_precedes_terminal_observation(monkeypatch, response_at, initial):
    start = 1000
    ticks = [start, start + response_at] if initial else [start, start + 1, start + response_at]
    monkeypatch.setattr(scenario, "perf_counter", iter(ticks).__next__)
    verified = Mock()
    monkeypatch.setattr(scenario, "verify_delivery", verified)
    client = Mock()
    client.post.return_value = Response(202, json={"task_id": "synthetic"})
    client.get.return_value = Response(200, json={"done": True, "error": None, "status": "done"})
    sample = {}
    scenario.observe(client, {}, {}, sample)
    assert sample["visible_s"] == start + response_at
    assert client.get.call_count == (0 if initial else 1)
    if response_at < 120:
        verified.assert_called_once()
    else:
        verified.assert_not_called()
        assert (sample["outcome"], sample["delivered"]) == ("timeout", 0)


def test_browser_http_failure_keeps_its_reason_and_observation_time():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for browser timing regressions")
    script = r"""
import assert from 'node:assert/strict'
import { observeChat } from './tools/question_timing_browser.mjs'
const timeout = () => Object.assign(new Error('deadline'), { name: 'TimeoutError' })
for (const phase of ['visible', 'visibility', 'response']) {
  const records = []
  const ticks = [20, phase === 'visible' ? 21 : 35]
  const locator = {
    getByRole: () => locator, filter: () => locator, last: () => locator,
    click: async () => {}, fill: async () => {}, selectOption: async () => {},
    waitFor: async () => { if (phase === 'visibility') throw timeout() },
  }
  const page = {
    goto: async () => {}, getByRole: () => locator, getByLabel: () => locator,
    getByText: text => { assert.equal(text, 'synthetic 404'); return locator },
    waitForResponse: async () => {
      if (phase === 'response') throw timeout()
      return { ok: () => false, status: () => 404,
        headers: () => ({ 'content-type': 'application/json' }),
        json: async () => ({ detail: { message: 'synthetic 404' } }) }
    },
  }
  await observeChat(page, '', 1, () => ticks.shift(), result => records.push(structuredClone(result)))
  const result = records.at(-1)
  assert.equal(result.submitted_s, 20)
  assert.equal(result.visible_s, phase === 'visible' ? 21 : 35)
  assert.equal(result.outcome, phase === 'response' ? 'timeout' : 'failed')
  assert.equal(result.reason, phase === 'response' ? 'browser_response_timeout' : 'chat_http_404')
  assert.equal(result.observation_error, phase === 'visibility' ? 'browser_visibility_timeout' : undefined)
}
"""
    subprocess.run([node, "--input-type=module"], input=script, text=True, check=True, timeout=15)


def test_browser_process_timeout_keeps_samples_on_both_sides(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    start = Mock(side_effect=[10, 20, 400])

    def run_browser(command, **kwargs):
        submitted = start()
        progress = Path(command[-1])
        observed = {"submitted_s": submitted, "outcome": "failed", "human_waits": [], "ids": []}
        scenario.append_record(progress, observed)
        if submitted == 20:
            raise workbench.ProcessTimeout(command, 320, 340)
        scenario.append_record(progress, observed | {
            "visible_s": submitted + 1, "outcome": "completed", "ids": ["approved"],
        })

    question = {"id": "approved", "difficulty_review": {"passed": True},
                "answer": "1", "analysis": "synthetic verification"}
    client = Mock()
    client.get.return_value = Response(200, json={"items": [question], "total": 1})
    state = {"batch_id": "approved-batch", "questions": [question],
             "review": {"groups": [{"delivered": 1}]}}

    def browser_observer(path):
        observed, _ = workbench.observe_workbench(client, 1, path)
        return observed, state if observed["ids"] else None

    monkeypatch.setattr(workbench, "run_process", run_browser)
    for index in range(3):
        sample = {"attempt": f"one-{index}", "requested": 1, "human_waits": []}
        scenario.collect_sample(client, {}, {}, sample, {}, browser_observer)
    samples = workbench.read_records(tmp_path / "samples.jsonl")
    assert [(row["attempt"], row["visible_s"]) for row in samples] == [
        ("one-0", 11), ("one-1", 340), ("one-2", 401),
    ]
    assert (samples[1]["outcome"], samples[1]["reason"]) == ("timeout", "browser_process_timeout")
    report = summarize({"evidence": "isolated_browser", "samples": samples})["single"]
    assert report["requests"] == 3 and report["active_s"] == 322
    assert report["failures"] == report["shortfall"] == 1 and report["delivered"] == 2


def test_outer_process_timeout_recovers_samples_and_cli_report(tmp_path, monkeypatch, capsys):
    sample = attempt("1-1", 1, 1, 10, 11)

    def stop_pytest(command, **kwargs):
        scenario.append_record(tmp_path / "samples.jsonl", sample)
        with (tmp_path / "samples.jsonl").open("a", encoding="ascii") as output:
            output.write('{"attempt":')
        checkpoint = tmp_path / "attempt-3-1.jsonl"
        scenario.append_record(checkpoint, {"attempt": "3-1", "requested": 3})
        scenario.append_record(checkpoint, {"submitted_s": 20})
        raise workbench.ProcessTimeout(command, 800, 850)

    monkeypatch.setattr(timing, "run_process", stop_pytest)
    samples, collection = timing.collect_batch("revision", tmp_path, {}, "parameter", 1, 2)
    assert samples[0] == sample | {"human_waits": []}
    recovered = samples[1]
    assert (recovered["attempt"], recovered["outcome"], recovered["delivered"]) == ("3-1", "timeout", 0)
    assert (recovered["submitted_s"], recovered["visible_s"]) == (20, 850)
    assert collection == {"complete": False, "error": "pytest_timeout", "planned": 2,
                          "submitted": 2, "collected": 1, "recovered": 1}
    output = tmp_path / "report.json"
    monkeypatch.setattr(timing, "measure", lambda *args: {
        "evidence": "isolated_http", "samples": samples, "collection": collection,
    })
    monkeypatch.setattr(sys, "argv", ["bench", "bench", "--ref", "HEAD", "--output", str(output)])
    with pytest.raises(SystemExit) as exited:
        timing.main()
    assert exited.value.code == 1
    assert json.loads(output.read_text(encoding="utf-8"))["samples"] == samples
    assert json.loads(capsys.readouterr().out)["collection"] == collection


@pytest.mark.parametrize("phase", ["setup", "http_error", "finished"])
def test_browser_process_deadline_preserves_known_observation(tmp_path, monkeypatch, phase):
    journal = tmp_path / "attempt-1-1.jsonl"
    scenario.append_record(journal, {"attempt": "1-1", "requested": 1})
    observed = {"submitted_s": 10, "outcome": "failed", "human_waits": [], "ids": []}
    if phase == "http_error":
        scenario.append_record(journal, observed | {"reason": "chat_http_404"})
    elif phase == "finished":
        scenario.append_record(journal, observed | {"outcome": "completed", "visible_s": 18})

    def stop_browser(command, **kwargs):
        raise workbench.ProcessTimeout(command, 320, 330)

    monkeypatch.setattr(workbench, "run_process", stop_browser)
    result, _ = workbench.observe_workbench(Mock(), 1, journal)
    if phase == "setup":
        assert result == {"collection_error": "browser_setup_timeout"}
    elif phase == "http_error":
        assert (result["outcome"], result["reason"], result["visible_s"]) == (
            "failed", "chat_http_404", 330,
        )
        assert result["observation_error"] == "browser_process_timeout"
    else:
        assert (result["outcome"], result["visible_s"]) == ("completed", 18)
        assert result["cleanup_error"] == "browser_process_timeout"


def test_hung_http_relay_does_not_cancel_next_sample_or_unrelated_service(tmp_path, monkeypatch):
    tests = tmp_path / "backend" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_scenario.py").write_text('''
import json
import os
import sys
from pathlib import Path
from threading import Event
from time import perf_counter

import pytest
from tools import question_timing_workbench as workbench


@pytest.mark.parametrize("repeat", [0])
@pytest.mark.parametrize("count", [1, 3])
def test_collect(count, repeat):
    journal = Path(f"attempt-{count}-1.jsonl")
    journal.write_text(json.dumps({"attempt": f"{count}-1", "requested": count}) + "\\n")
    if count == 1:
        class Client:
            def request(self, *args, **kwargs):
                Path("forwarding").touch()
                Event().wait()

        run = workbench.run_process
        def start_browser(command, *, timeout, env):
            _, _, origin, _, progress = command
            browser = r"""\
import json, os, sys
from time import perf_counter
from urllib.request import Request, urlopen

origin, journal = sys.argv[1:]
with open(journal, "a") as output:
    output.write(json.dumps({"submitted_s": perf_counter(), "human_waits": [],
                             "ids": [], "outcome": "failed"}) + "\\n")
headers = {"x-timing-session": os.environ["MATHCRAFT_TIMING_SESSION"]}
urlopen(Request(origin + "/api/test", headers=headers), timeout=30)
"""
            Path("relay-url").write_text(origin)
            return run([sys._base_executable, "-c", browser, origin, progress], timeout=2, env=env)

        workbench.run_process = start_browser
        workbench.observe_workbench(Client(), count, journal)
        pytest.fail("the blocked relay unexpectedly returned")
    else:
        start = perf_counter()
        sample = {"attempt": "3-1", "requested": 3, "delivered": 3, "outcome": "completed",
                  "human_waits": [], "submitted_s": start, "visible_s": start, "stages_s": {}}
        with Path("samples.jsonl").open("a") as output:
            output.write(json.dumps(sample) + "\\n")
''', encoding="utf-8")
    env = os.environ | {
        "PYTHONPATH": str(timing.ROOT), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONDONTWRITEBYTECODE": "1", "MATHCRAFT_TIMING_CASE": "standard",
    }
    run = timing.run_process
    monkeypatch.setattr(timing, "prepare_browser", lambda *args: None)
    monkeypatch.setattr(timing, "run_process", lambda cmd, **opts: run(
        cmd, **(opts | {"timeout": 5}),
    ))
    service = """
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()
with HTTPServer(('127.0.0.1', 0), Handler) as server:
    print(server.server_port, flush=True)
    server.serve_forever()
"""
    probe = """
import sys
from urllib.error import URLError
from urllib.request import urlopen
with urlopen(sys.argv[1], timeout=2) as response:
    assert response.status == 204
if len(sys.argv) > 2:
    try:
        urlopen(sys.argv[2], timeout=5)
    except URLError as error:
        assert isinstance(error.reason, ConnectionRefusedError), error
    else:
        raise AssertionError('timed-out relay still accepts connections')
"""
    with subprocess.Popen([sys.executable, "-c", service], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as sibling:
        try:
            port = int(sibling.stdout.readline())
            origin = f"http://127.0.0.1:{port}"
            run([sys.executable, "-c", probe, origin], timeout=5)
            samples, collection = timing.collect_batch("rev", tmp_path, env, "chat", 1, 2)
            assert (tmp_path / "forwarding").exists(), "the HTTP request never reached the relay"
            assert {sample["attempt"]: sample["outcome"] for sample in samples} == {
                "1-1": "timeout", "3-1": "completed",
            }
            relay = (tmp_path / "relay-url").read_text(encoding="utf-8")
            run([sys.executable, "-c", probe, origin, relay], timeout=8)
            assert sibling.poll() is None
        finally:
            sibling.terminate()
            sibling.wait(timeout=5)

    timed_out = next(sample for sample in samples if sample["attempt"] == "1-1")
    assert timed_out["reason"] == "browser_process_timeout"
    assert timed_out["collection_error"] == "sample_process_timeout"
    assert timed_out["visible_s"] - timed_out["submitted_s"] < 3
    assert collection == {"complete": True, "planned": 2, "submitted": 2,
                          "collected": 1, "recovered": 1}
