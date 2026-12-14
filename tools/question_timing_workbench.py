"""Run bounded timing processes and serve the isolated workbench to the browser."""

import json
import os
import signal
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from mimetypes import guess_type
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryFile
from threading import Thread
from time import perf_counter
from urllib.parse import urlsplit


class ProcessTimeout(subprocess.TimeoutExpired):
    """Keep the observation time before terminating and reaping the timed process."""

    def __init__(self, command: list[str], timeout: float, observed_s: float,
                 cleanup_error: bool = False):
        super().__init__(command, timeout)
        self.observed_s = observed_s
        self.cleanup_error = cleanup_error


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10, check=True)
        return

    children: dict[int, list[int]] = {}
    for line in subprocess.check_output(["ps", "-A", "-o", "pid=", "-o", "ppid="],
                                        timeout=5).splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    pending = [pid]
    for process_id in pending:
        pending.extend(children.get(process_id, ()))
        try:
            os.kill(process_id, signal.SIGKILL)
        except ProcessLookupError:
            continue


def run_process(command: list[str], *, timeout: float, cwd: Path | None = None,
                env: dict[str, str] | None = None, capture: bool = False) -> bytes:
    """Run a timing command with a deadline and terminate its descendants on timeout."""
    with TemporaryFile() as output:
        with subprocess.Popen(command, cwd=cwd, env=env, stdout=output if capture else None) as run:
            try:
                status = run.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                observed_s = perf_counter()
                cleanup_error = False
                try:
                    _kill_process_tree(run.pid)
                except (OSError, subprocess.SubprocessError):
                    cleanup_error = True
                finally:
                    if run.poll() is None:
                        run.kill()
                    run.wait()
                raise ProcessTimeout(command, timeout, observed_s, cleanup_error) from exc
        output.seek(0)
        data = output.read() if capture else b""
    if status != 0:
        raise subprocess.CalledProcessError(status, command, output=data)
    return data


def read_records(path: Path) -> list[dict]:
    """Read committed JSONL records, ignoring an interrupted final write."""
    if not path.exists():
        return []
    complete, _, _ = path.read_bytes().rpartition(b"\n")
    return [json.loads(line) for line in complete.splitlines()]


class _WorkbenchServer(ThreadingHTTPServer):
    # Wait for relayed TestClient calls before the next sample can reset its fixtures.
    daemon_threads = False


def observe_workbench(client, count: int, progress: Path) -> tuple[dict, dict | None]:
    """Relay real API responses and recover observed browser progress after a timeout."""
    nonce = token_hex(24)
    dist = Path("frontend/dist").resolve()
    assets = {
        "/" + file.relative_to(dist).as_posix(): file
        for file in dist.rglob("*")
        if file.is_file() and file.resolve() == file
    }
    api_types = {
        "application/json": "application/json",
        "text/plain": "text/plain; charset=utf-8",
        "text/event-stream": "text/event-stream; charset=utf-8",
    }
    states = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Synthetic auth and request URLs stay out of the report.

        def serve(self):
            path = urlsplit(self.path).path
            if self.headers.get("x-timing-session") != nonce:
                self.send_error(403)
                return
            if path == "/__timing_clock":
                status, mime, data = 200, "application/json", json.dumps(perf_counter()).encode()
            elif path.startswith("/api/"):
                headers = {k: self.headers[k] for k in ("authorization", "x-csrf-token",
                           "content-type") if k in self.headers}
                headers["origin"] = "http://127.0.0.1:5173"
                response = client.request(self.command, self.path, headers=headers,
                    content=self.rfile.read(int(self.headers.get("content-length", "0"))))
                if self.command == "POST" and path.endswith("/messages") and response.is_success:
                    states.append(response.json())
                content_type = response.headers.get("content-type", "").partition(";")[0]
                mime = api_types.get(content_type.strip().lower())
                status, data = response.status_code, response.content
            else:
                asset = assets.get("/index.html" if path == "/" else path)
                if asset is None or asset.resolve() != asset or not asset.is_file():
                    self.send_error(404)
                    return
                status, mime, data = 200, guess_type(asset)[0], asset.read_bytes()
            try:
                self.send_response(status)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except ConnectionError:
                self.close_connection = True

        do_POST = do_GET = serve

    with _WorkbenchServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            command = ["node", "frontend/question_timing_browser.mjs",
                       f"http://127.0.0.1:{server.server_port}", str(count), str(progress.resolve())]
            run_process(command, timeout=320, env=os.environ | {"MATHCRAFT_TIMING_SESSION": nonce})
        except ProcessTimeout as exc:
            records = read_records(progress)
            observed = records[-1] if records and "requested" not in records[-1] else {}
            if "visible_s" in observed or "collection_error" in observed:
                observed["cleanup_error"] = "browser_process_timeout"
            elif "submitted_s" not in observed:
                observed["collection_error"] = "browser_setup_timeout"
            else:
                waits = observed["human_waits"]
                last_observed = waits[-1][1] if waits else observed["submitted_s"]
                observed["visible_s"] = max(last_observed, exc.observed_s)
                if observed.get("reason", "").startswith("chat_http_"):
                    observed["observation_error"] = "browser_process_timeout"
                else:
                    observed.update(outcome="timeout", reason="browser_process_timeout")
            if exc.cleanup_error:
                observed["cleanup_error"] = "browser_process_tree_cleanup_failed"
            with progress.open("a", encoding="ascii") as output:
                print(json.dumps(observed), file=output)
        else:
            observed = read_records(progress)[-1]
        finally:
            server.shutdown()
            thread.join()
    return observed, states[-1] if states else None
