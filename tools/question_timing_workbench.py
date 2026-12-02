"""Serve only the pinned frontend and its synthetic TestClient to the timing browser."""

import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from mimetypes import guess_type
from pathlib import Path
from secrets import token_hex
from threading import Thread
from urllib.parse import urlsplit


def observe_workbench(client, count):
    """Keep test auth in the fixture, relay real API responses, and observe rendered cards."""
    nonce = token_hex(24)
    dist = Path('frontend/dist').resolve()
    states = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Synthetic auth and request URLs stay out of the report.

        def serve(self):
            path = urlsplit(self.path).path
            if self.headers.get('x-timing-session') != nonce:
                self.send_error(403)
                return
            if path.startswith('/api/'):
                headers = {k: self.headers[k] for k in ('authorization', 'x-csrf-token',
                           'content-type') if k in self.headers}
                headers['origin'] = 'http://127.0.0.1:5173'  # Approved test origin for cookie refresh.
                response = client.request(self.command, self.path, headers=headers,
                    content=self.rfile.read(int(self.headers.get('content-length', '0'))))
                if self.command == 'POST' and path.endswith('/messages') and response.is_success:
                    states.append(response.json())
                status, mime, data = response.status_code, response.headers.get('content-type'), response.content
            else:
                asset = (dist / (path.lstrip('/') or 'index.html')).resolve()
                if not asset.is_relative_to(dist) or not asset.is_file():
                    self.send_error(404)
                    return
                status, mime, data = 200, guess_type(asset)[0], asset.read_bytes()
            self.send_response(status)
            self.send_header('Content-Type', mime or 'application/octet-stream')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET = serve

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run = subprocess.run(['node', 'frontend/question_timing_browser.mjs',
                f'http://127.0.0.1:{server.server_port}', str(count)],
                stdout=subprocess.PIPE, check=True, timeout=320,
                env=os.environ | {'MATHCRAFT_TIMING_SESSION': nonce})
        finally:
            server.shutdown()
            thread.join()
    return json.loads(run.stdout), states[-1] if states else None
