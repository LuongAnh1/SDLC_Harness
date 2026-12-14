"""Cấp API và database dùng riêng cho test của finding ở S5.

`seed_test_session` ghim commit trước lúc agent viết test. Harness dùng bản code
đó để mở dịch vụ và đặt launcher `run_finding.py` trong worktree của agent.

    `seed_test_session` → `_case_server` → mở môi trường khi test yêu cầu
        → chạy case → đóng tài nguyên theo ID khi test kết thúc

Máy chủ kiểm token của phiên trước khi cấp môi trường. Khi phiên kết thúc,
Harness thu hồi cả những case còn mở do lượt chạy bị ngắt."""
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
from threading import Thread
from uuid import uuid4

from ... import ASSETS
from ....agents.execution import merge_queue as git
from ....verification import seed_spec
from ..qa.control import control_server
from ..qa.runtime import database_role


@contextmanager
def seed_test_session(root, *, store, run_id, verification_policy):
    # Capture H before the writer starts. Privileged seed/API commands must never run from its editable checkout.
    head = git._head_without_merge(root)
    from ...acceptance.runtime import Baseline, _baseline_worktree

    with ExitStack() as scope:
        baseline = None

        @contextmanager
        def open_case(portable=False):
            nonlocal baseline
            if baseline is None:
                source = scope.enter_context(_baseline_worktree(root, head, verification_policy, run_id))
                baseline = Baseline(source, store, run_id, verification_policy, database_running=True)
            with baseline.application(artifact_prefix="hoc_seed") as (api, database, env):
                if portable:
                    with database_role(baseline.root, database, seed=True) as url:
                        yield {"apiUrl": api, "databaseUrl": url}
                else:
                    with control_server(baseline.root / baseline.stages["migrate_and_seed"].cwd,
                                        database, env=env, argv=baseline.seed) as control:
                        yield {"apiUrl": api, "controlUrl": control["SDLC_QA_CONTROL_URL"],
                               "token": control["SDLC_QA_CONTROL_TOKEN"]}

        launcher = root / "docs/sdlc-local/run_finding.py"
        if launcher.resolve() != launcher:
            raise ValueError("Unexpected seed spec launcher path")
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_bytes(Path(seed_spec.__file__).read_bytes())
        with _case_server(open_case, lambda: open_case(portable=True)) as env:
            yield env


@contextmanager
def _case_server(open_case, open_spec=None):
    token = secrets.token_hex(24)
    cases = {}

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *_):
            pass

        def do_POST(self):
            if not secrets.compare_digest(self.headers.get("X-SDLC-Token", ""), token):
                self.send_error(403)
                return
            try:
                if self.path == "/open" or (self.path == "/spec" and open_spec is not None):
                    with ExitStack() as opening:
                        details = opening.enter_context(open_spec() if self.path == "/spec" else open_case())
                        key = uuid4().hex
                        cases[key] = opening.pop_all()
                    body = {"id": key, **details}
                elif self.path.startswith("/close/") and (case := cases.pop(self.path[7:], None)):
                    case.close()
                    body = {}
                else:
                    self.send_error(404)
                    return
            except Exception as exc:
                self.reply(500, {"error": str(exc)})
                return
            self.reply(200, body)

        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    # Serialize allocation and release. An interrupted test leaves its case to the enclosing session.
    with HTTPServer(("127.0.0.1", 0), Handler) as server, ExitStack() as cleanup:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        try:
            yield {"SDLC_SEED_TOOL": (ASSETS / "hoc_seed_tool.cjs").as_uri(),
                   "SDLC_SEED_URL": f"http://127.0.0.1:{server.server_port}", "SDLC_SEED_TOKEN": token}
        finally:
            server.shutdown()
            thread.join()
            for case in cases.values():
                cleanup.callback(case.close)
