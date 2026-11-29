"""A local control endpoint of one QA session: the journey fixture `reseed()` asks the Harness to run the repository's
seed on that session's database (owner 2026-11-30, SC-15). The agent never holds database write credentials; the
Harness runs the profile's own seed command outside the sandbox, one run at a time, behind a per-session token."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import threading

from ..verification.registry import resolve_verification_stage_specs
from ..verification.runner import _run_bounded


def seed_argv(verification_policy, *, run_id: str) -> list[str] | None:
    """The profile's seed command: the first extra command of its `migrate_and_seed` stage (db:migrate, db:seed)."""

    spec = next((item for item in resolve_verification_stage_specs(verification_policy, run_id=run_id)
                 if item.stage_id == "migrate_and_seed"), None)
    if spec is None or not spec.additional_argv:
        return None
    program = shutil.which(spec.additional_argv[0][0])
    return [program, *spec.additional_argv[0][1:]] if program else None


@contextmanager
def control_server(root: Path, admin_url: str, *, env: dict[str, str], argv: list[str] | None, runner=_run_bounded):
    """Yield the env keys of a running control endpoint (`SDLC_QA_CONTROL_URL`, `SDLC_QA_CONTROL_TOKEN`)."""

    if not argv:
        yield {}
        return
    token = secrets.token_hex(16)
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):  # keep the Harness console quiet
            return

        def do_POST(self):  # noqa: N802 (http.server API)
            if self.path != "/reseed" or not secrets.compare_digest(self.headers.get("X-SDLC-Token", ""), token):
                self._send(403, {"ok": False, "tail": "forbidden"})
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

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"SDLC_QA_CONTROL_URL": f"http://127.0.0.1:{server.server_address[1]}", "SDLC_QA_CONTROL_TOKEN": token}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
