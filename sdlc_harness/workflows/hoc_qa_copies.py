"""One copy of the target app per parallel QA group (owner 2026-11-29, SQ plan sections 12 and 14).

Everything a QA agent writes is kept apart per group: a database copy (`CREATE DATABASE ... TEMPLATE` of the run's
database, inside the run's own Postgres), an API on that copy and a web build pointing at that API, each on its own
port. How to start them comes from the project profile (`verification/parallel_services.py`); the Harness only fills
in ports, addresses and the database. After the batch the copies are stopped and dropped: the evidence run still uses
the main database with the repository's own services, one journey after another.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import urlopen
from uuid import uuid4

from ..core.errors import HarnessError
from ..verification.parallel_services import ParallelServicesSpec, parallel_services_spec
from ..verification.registry import resolve_verification_stage_specs
from ..verification.runner import VerificationRunner, _kill_process_tree, _run_bounded, _run_scoped_env
from .hoc_e2e import sandbox_browsers

_PREPARATION = ("database_ready", "migrate_and_seed")
_READY_TIMEOUT = 180
_COPY_SQL = r"""
const { Client } = require("pg");
const [action, template, copy] = process.argv.slice(1);
if (!/^[a-z0-9_]+$/.test(template) || !/^[a-z0-9_]+$/.test(copy) || template === copy) throw Error("Invalid database");
const client = new Client({ connectionString: process.env.DATABASE_URL, connectionTimeoutMillis: 5000 });
(async () => {
  await client.connect();
  try {
    await client.query("DROP DATABASE IF EXISTS " + copy + " WITH (FORCE)");
    if (action === "copy") {
      await client.query("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()", [template]);
      await client.query("CREATE DATABASE " + copy + " TEMPLATE " + template);
    }
    if (action === "fresh") await client.query("CREATE DATABASE " + copy);
  } finally {
    await client.end();
  }
})().catch(error => { console.error(error.code || "", error.message); process.exitCode = 1; });
"""


def _failure(message: str) -> HarnessError:
    return HarnessError("hoc_qa_copy_failed", message)


def _resolve(argv: tuple[str, ...]) -> list[str]:
    program = shutil.which(argv[0])
    if program is None:
        raise _failure(f"{argv[0]} was not found")
    return [program, *argv[1:]]


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:  # in use, or inside a range Windows reserves (WSAEACCES)
            return False
    return True


def pick_ports(run_id: str, count: int, *, free=_port_free) -> list[int]:
    """`count` free ports from a run-derived block (like the run's Postgres port), skipping used or reserved ones."""

    base = 41000 + int(sha256(run_id.encode()).hexdigest(), 16) % 4000 * 4
    ports, port = [], base
    while len(ports) < count:
        if port > 65000:
            raise _failure("No free ports for the QA app copies")
        if free(port):
            ports.append(port)
        port += 1
    return ports


def _wait_up(url: str, process: subprocess.Popen, log: Path, *, timeout: float = _READY_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise _failure(f"{url} exited before it answered (see {log.name})")
        try:
            with urlopen(url, timeout=2) as response:
                if response.status < 500:
                    return
        except (URLError, OSError):
            pass
        time.sleep(0.5)
    raise _failure(f"{url} did not answer within {timeout:.0f} s (see {log.name})")


def _database(root: Path, admin: str, action: str, template: str, copy: str) -> None:
    maintenance = urlunsplit(urlsplit(admin)._replace(path="/postgres"))
    result = _run_bounded([shutil.which("node") or "node", "-e", _COPY_SQL, action, template, copy], cwd=str(root),
                          env={**os.environ, "DATABASE_URL": maintenance}, timeout=120)
    if result.returncode:
        raise _failure(f"Could not {action} database {copy}: {(result.stderr or '')[-400:]}")


def recreate_database(root: Path, admin: str) -> None:
    """Drop the database `admin` names and create it again, empty, for migrations and the seed to fill (owner
    2026-11-30: every QA batch and evidence run starts from them alone; in r4 epoch 4 reviewer g1 read earlier epochs'
    published `qa-draft-only-tag-*` rows as draft-only tags)."""

    _database(root, admin, "fresh", "postgres", urlsplit(admin).path.lstrip("/"))


class Copies(dict):
    """{name: copy} of one session; `add(name)` starts one more inside it, which the session also stops and drops
    (owner 2026-11-30: copies grow while groups wait and RAM frees up). One caller adds at a time."""

    def __init__(self, build):
        super().__init__()
        self._build = build

    def add(self, name):
        self[name] = self._build(name)
        return self[name]


@contextmanager
def app_copies(root: Path, roles: list[str], *, store, run_id: str, verification_policy):
    """Yield Copies {role: {"env", "admin_url", "api_url", "web_url"}} while one app copy per role runs; `add` starts
    another. A copy is made from the run's database, which must have no other connection then (the copy SQL ends
    them), so no service may run on the main database during the session."""

    spec: ParallelServicesSpec | None = parallel_services_spec(verification_policy.project_profile_id)
    if spec is None:
        raise _failure(f"Profile {verification_policy.project_profile_id} has no parallel services recipe")
    e2e = next(item for item in resolve_verification_stage_specs(verification_policy, run_id=run_id)
               if item.stage_id == "browser_e2e")
    scoped = {**dict(e2e.fixed_env), **_run_scoped_env(run_id)}
    admin = scoped["DATABASE_URL"]
    runner = VerificationRunner()
    for stages in (_PREPARATION[:1], _PREPARATION[1:]):  # the database server up, then migrations and seed
        prepared = runner.run_harness_stages(
            target_path=root, run_id=run_id, verification_policy=verification_policy, stage_ids=stages,
        )
        if prepared.status != "passed":
            raise _failure(f"Preparing the run database failed: {prepared.reason}")
        if stages == _PREPARATION[:1]:
            recreate_database(root, admin)  # the copies start from migrations and seed alone (owner 2026-11-30)
    browsers = sandbox_browsers(store.runtime_root)
    if browsers is not None:
        scoped["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
    template = urlsplit(admin).path.lstrip("/")
    used: set[int] = set()
    with ExitStack() as stack:
        def build(role):
            name = f"{template}_{role.replace('-', '_')}"
            _database(root, admin, "copy", template, name)
            stack.callback(_database, root, admin, "drop", template, name)
            copy_admin = urlunsplit(urlsplit(admin)._replace(path=f"/{name}"))
            api_port, web_port = pick_ports(run_id, 2, free=lambda port: port not in used and _port_free(port))
            used.update((api_port, web_port))
            api_url, web_url = f"http://127.0.0.1:{api_port}", f"http://127.0.0.1:{web_port}"
            out_dir = root / "test-results" / f"hoc-qa-web-{role}"
            stack.callback(shutil.rmtree, out_dir, True)
            built = _run_bounded(
                [*_resolve(spec.web_build_argv[:1]), *(arg.format(out_dir=out_dir) for arg in spec.web_build_argv[1:])],
                cwd=str(root / spec.web_cwd), timeout=300, env={**os.environ, **scoped, spec.web_api_env: api_url},
            )
            if built.returncode:
                raise _failure(f"The web build for {role} failed: {(built.stderr or built.stdout or '')[-600:]}")
            for kind, argv, cwd, extra, url in (
                ("api", spec.api_argv, spec.api_cwd, {spec.api_host_env: "127.0.0.1", spec.api_port_env: str(api_port),
                                                      spec.api_origin_env: web_url, spec.api_database_env: copy_admin},
                 api_url + spec.api_health_path),
                ("web", spec.web_preview_argv, spec.web_cwd, {}, web_url),
            ):
                log = store.artifact_path(run_id, f"hoc_qa_copy_{role}_{kind}_{uuid4().hex}.log")
                log.parent.mkdir(parents=True, exist_ok=True)
                handle = stack.enter_context(log.open("wb"))
                command = [*_resolve(argv[:1]), *(arg.format(port=web_port, out_dir=out_dir) for arg in argv[1:])]
                process = subprocess.Popen(command, cwd=root / cwd, stdout=handle, stderr=subprocess.STDOUT,
                                           env={**os.environ, **scoped, **extra})
                stack.callback(_stop, process)
                _wait_up(url, process, log)
            return {"env": {**scoped, "SDLC_QA_COPY": name}, "admin_url": copy_admin, "api_url": api_url,
                    "web_url": web_url}

        copies = Copies(build)
        for role in roles:
            copies.add(role)
        yield copies


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        _kill_process_tree(process)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
