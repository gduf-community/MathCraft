"""Measure a committed MathCraft application with synthetic data, or report timing samples."""

import argparse
import hashlib
import io
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = Path(__file__).with_name("question_timing_scenario.py")
# This fixture was checked for FakeRedis, network denial and disabled secret sources.
FIXTURE_REF = "2058d2ad93cf9fec2dfa2769277bf0fea8599910"
SDK_FIXTURE_REF = "0551621"
STAGES = ("model", "retrieval", "review", "persistence")


def seconds(value: float) -> float:
    """Accept finite nonnegative clock readings and durations only."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid seconds")
    return value


def summarize(dataset: dict) -> dict:
    """Group attempts by requested size and retain failures in the workload."""
    evidence = dataset["evidence"]
    if evidence not in {"isolated_http", "isolated_browser", "real_client"}:
        raise ValueError("unknown timing evidence")
    groups = {}
    seen = set()
    intervals = {"single": [], "batch": []}
    for sample in dataset["samples"]:
        attempt = sample["attempt"]
        if not isinstance(attempt, str) or not attempt or attempt in seen:
            raise ValueError("missing or duplicate attempt")
        seen.add(attempt)
        requested, delivered = sample["requested"], sample["delivered"]
        if (type(requested) is not int or requested < 1 or type(delivered) is not int
                or not 0 <= delivered <= requested):
            raise ValueError("invalid question counts")
        if sample["outcome"] not in {"completed", "failed", "canceled", "timeout"}:
            raise ValueError("missing terminal outcome")
        start, end = seconds(sample["submitted_s"]), seconds(sample["visible_s"])
        if end < start:
            raise ValueError("visible before submit")
        group = "single" if requested == 1 else "batch"
        previous, wait = start, 0.0
        for left, right in sorted(sample["human_waits"]):
            if not previous <= seconds(left) <= seconds(right) <= end:
                raise ValueError("human wait outside request or overlapping")
            intervals[group].append((previous, left))
            wait += right - left
            previous = right
        intervals[group].append((previous, end))
        row = groups.setdefault(group, dict(requests=0, requested=0, delivered=0, failures=0,
                                           zero_delivery=0, human_s=0.0, active_s=0.0,
                                           stages_s=dict.fromkeys(STAGES, 0.0)))
        row["requests"] += 1
        row["requested"] += requested
        row["delivered"] += delivered
        row["zero_delivery"] += delivered == 0
        row["failures"] += sample["outcome"] != "completed"
        row["human_s"] += wait
        row["active_s"] += end - start - wait
        for key in STAGES:
            duration = sample["stages_s"].get(key)
            if duration is None:
                row["stages_s"][key] = None
            else:
                duration = seconds(duration)
                if row["stages_s"][key] is not None:
                    row["stages_s"][key] += duration

    for kind, row in groups.items():
        count, elapsed = row["delivered"], row["active_s"]
        row["shortfall"] = row["requested"] - count
        row["failure_rate"] = row["failures"] / row["requests"]
        row["mean_request_s"] = elapsed / row["requests"]
        row["s_per_delivered"] = elapsed / count if count else None
        # Overlapping requests contribute once to elapsed wall time for throughput.
        wall_s, last_end = 0.0, 0.0
        for left, right in sorted(intervals[kind]):
            wall_s += max(0.0, right - max(last_end, left))
            last_end = max(last_end, right)
        row["active_wall_s"] = wall_s
        row["delivered_per_active_min"] = count * 60 / wall_s if wall_s else None
        if not count:
            row["result"] = "zero_delivery_fail"
        elif evidence != "real_client":
            row["result"] = "application_baseline_only"
        else:
            row["result"] = "pass" if elapsed / count <= 60 else "fail"
    return {kind: groups.get(kind) for kind in ("single", "batch")}


def git(*args: str) -> bytes:
    """Read a committed snapshot without switching the shared worktree."""
    return subprocess.check_output(["git", *args], cwd=ROOT)


def prepare_browser(revision: str, sandbox: Path, env: dict[str, str]) -> None:
    """Build the pinned frontend from local dependencies without reading workspace settings."""
    archive = git("archive", "--format=zip", revision, "frontend/src", "frontend/index.html",
                  "frontend/package.json", "frontend/vite.config.ts", "frontend/tsconfig.json")
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        source.extractall(sandbox)
    frontend = sandbox / "frontend"
    modules = ROOT / "frontend/node_modules"
    if os.name == "nt":
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "New-Item -ItemType Junction -Path node_modules -Target $env:TIMING_MODULES | Out-Null"],
                       cwd=frontend, env=env | {"TIMING_MODULES": str(modules)}, check=True)
    else:
        (frontend / "node_modules").symlink_to(modules, target_is_directory=True)
    subprocess.run(["node", str(modules / "vite/bin/vite.js"), "build", "--logLevel", "error", "--target", "esnext", "--minify", "false"],
                   cwd=frontend, env=env, check=True)
    shutil.copyfile(SCENARIO.with_name("question_timing_browser.mjs"), frontend / "question_timing_browser.mjs")
    shutil.copyfile(SCENARIO.with_name("question_timing_workbench.py"),
                    sandbox / "backend/tests/question_timing_workbench.py")
    chrome = os.environ.get("MATHCRAFT_TIMING_CHROME", "C:/Program Files/Google/Chrome/Application/chrome.exe")
    if not Path(chrome).is_file():
        raise ValueError("Set MATHCRAFT_TIMING_CHROME to an installed Chromium executable")
    env["MATHCRAFT_TIMING_CHROME"] = chrome


def measure(ref: str, repeats: int, entry: str = "parameter", case: str = "standard") -> dict:
    """Run the same isolated HTTP scenario against one trusted project revision."""
    if repeats < 1:
        raise ValueError("repeats must be positive")
    revision = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    with tempfile.TemporaryDirectory(prefix="mathcraft-timing-") as dirname:
        sandbox = Path(dirname)
        archive = git("archive", "--format=zip", revision, "backend/app",
                      ":(exclude,glob)**/local_secrets.py", ":(exclude,glob)**/.env*")
        with zipfile.ZipFile(io.BytesIO(archive)) as source:
            source.extractall(sandbox)
        tests = sandbox / "backend/tests"
        tests.mkdir()
        (tests / "conftest.py").write_bytes(git("show", f"{FIXTURE_REF}:backend/tests/conftest.py"))
        if entry == "chat":
            (tests / "sdk_model_support.py").write_bytes(
                git("show", f"{SDK_FIXTURE_REF}:backend/tests/sdk_model_support.py")
            )
        scenario_file = tests / "test_scenario.py"
        shutil.copyfile(SCENARIO, scenario_file)
        scenario_hash = hashlib.sha256(scenario_file.read_text(encoding="utf-8").encode()).hexdigest()
        # Inherit OS runtime paths only. Temp data, provider settings and plugins are isolated.
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC",
               "PATHEXT", "SYSTEMDRIVE", "LD_LIBRARY_PATH") if k in os.environ}
        env.update(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
                                  "TMPDIR"), dirname))
        env.update(PYTHONUTF8="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", ANONYMIZED_TELEMETRY="False",
                   HF_HUB_OFFLINE="1", MATHCRAFT_TIMING_REPEATS=str(repeats),
                   MATHCRAFT_TIMING_ENTRY=entry, MATHCRAFT_TIMING_CASE=case)
        if entry == "chat":
            prepare_browser(revision, sandbox, env)
        subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=short", str(tests)],
                       cwd=sandbox, env=env, check=True, timeout=680 * repeats + 120)
        samples = [json.loads(line) for line in (sandbox / "samples.jsonl").read_text().splitlines()]
    if len(samples) != repeats * (2 if case == "standard" else 1):
        raise ValueError("incomplete collection")
    return {"evidence": "isolated_browser" if entry == "chat" else "isolated_http",
            "frontend_tree": git("rev-parse", f"{revision}:frontend").decode().strip() if entry == "chat" else None, "revision": revision, "fixture_revision": FIXTURE_REF,
            "scenario_sha256": scenario_hash, "entry": entry, "case": case,
            "sdk_fixture_revision": SDK_FIXTURE_REF if entry == "chat" else None,
            "app_tree": git("rev-parse", f"{revision}:backend/app").decode().strip(),
            "python": platform.python_version(), "platform": platform.platform(),
            "packages": {name: version(name) for name in ("sqlalchemy", "fastapi", "chromadb",
                                                          "fakeredis", "sympy", "pytest")},
            "model": "synthetic-calculus-v1", "concurrency": 1, "worker_limit": 6, "samples": samples}


def main() -> None:
    """Collect anonymized samples and print a JSON summary, or rerun a saved report."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    bench = commands.add_parser("bench")
    bench.add_argument("--ref", required=True)
    bench.add_argument("--repeats", type=int, default=5)
    bench.add_argument("--entry", choices=("parameter", "chat"), default="parameter")
    bench.add_argument("--case", choices=("standard", "shortfall"), default="standard")
    bench.add_argument("--output", type=Path, required=True)
    report = commands.add_parser("report")
    report.add_argument("input", type=Path)
    args = parser.parse_args()
    if args.command == "bench":
        dataset = measure(args.ref, args.repeats, args.entry, args.case)
        summary = summarize(dataset)
        args.output.write_text(json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        dataset = json.loads(args.input.read_text(encoding="utf-8-sig"))
        summary = summarize(dataset)
    print(json.dumps({"evidence": dataset["evidence"], "groups": summary}, indent=2))


if __name__ == "__main__":
    main()
