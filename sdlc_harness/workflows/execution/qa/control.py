"""Phục vụ yêu cầu nạp lại dữ liệu và cấp lượt browser trong một phiên QA.

Fixture gửi yêu cầu tới máy chủ cục bộ bằng token riêng. Harness giữ quyền chạy
lệnh seed trên database của phiên. Nếu có hàng đợi browser, máy chủ cũng nhận
yêu cầu mượn và trả lượt từ fixture.

    `seed_argv` lấy lệnh từ profile → `control_server` mở phiên
        → kiểm token → chạy lệnh seed hoặc điều phối lượt browser → đóng phiên

Yêu cầu sai token bị từ chối. Kết quả lệnh seed được trả về cho lần kiểm đã gọi nó."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import threading

from ....verification.registry import resolve_verification_stage_specs
from ....verification.runner import _run_bounded


def seed_argv(verification_policy, *, run_id: str) -> list[str] | None:
    """The profile's seed command: the first extra command of its `migrate_and_seed` stage (db:migrate, db:seed)."""

    spec = next((item for item in resolve_verification_stage_specs(verification_policy, run_id=run_id)
                 if item.stage_id == "migrate_and_seed"), None)
    if spec is None or not spec.additional_argv:
        return None
    program = shutil.which(spec.additional_argv[0][0])
    return [program, *spec.additional_argv[0][1:]] if program else None


@contextmanager
def control_server(root: Path, admin_url: str, *, env: dict[str, str], argv: list[str] | None, runner=_run_bounded,
                   browser_gate=None, holder: str = ""):
    """Yield the env keys of a running control endpoint (`SDLC_QA_CONTROL_URL`, `SDLC_QA_CONTROL_TOKEN`, and
    `SDLC_QA_BROWSER_QUEUE` when `browser_gate`, a `hoc_resources.BrowserQueue`, serves this copy's Playwright runs
    as `holder`: `/browser/acquire` answers once the run may start, `/browser/release` ends it)."""

    if not argv and browser_gate is None:
        yield {}
        return
    token = secrets.token_hex(16)
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):  # keep the Harness console quiet
            return

        def do_POST(self):  # noqa: N802 (http.server API)
            routes = {"/reseed": argv, "/browser/acquire": browser_gate, "/browser/release": browser_gate}
            if not routes.get(self.path) or not secrets.compare_digest(self.headers.get("X-SDLC-Token", ""), token):
                self._send(403, {"ok": False, "tail": "forbidden"})
                return
            if self.path == "/browser/acquire":
                self._acquire()
                return
            if self.path == "/browser/release":
                length = int(self.headers.get("Content-Length") or 0)
                lease = json.loads(self.rfile.read(length) or b"{}").get("lease") if length else None
                if isinstance(lease, str):
                    browser_gate.release(lease)
                self._send(200, {"ok": True})
                return
            with lock:
                result = runner(argv, cwd=str(root), timeout=300, env={**os.environ, **env, "DATABASE_URL": admin_url})
            tail = ((result.stdout or "") + (result.stderr or ""))[-800:]
            self._send(200 if result.returncode == 0 else 500, {"ok": result.returncode == 0, "tail": tail})

        def _send(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _acquire(self):
            # The answer starts at once and a space every beat keeps Node's fetch timeouts away while the run waits;
            # a caller that went away (its Playwright was killed) gives its place up when a beat cannot be written.
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()

            def alive():
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    return True
                except OSError:
                    return False

            lease = browser_gate.acquire(holder, alive=alive)
            try:
                self.wfile.write(json.dumps({"lease": lease}).encode())
            except OSError:
                if lease:
                    browser_gate.release(lease)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"SDLC_QA_CONTROL_URL": f"http://127.0.0.1:{server.server_address[1]}", "SDLC_QA_CONTROL_TOKEN": token,
               **({"SDLC_QA_BROWSER_QUEUE": "1"} if browser_gate is not None else {})}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
