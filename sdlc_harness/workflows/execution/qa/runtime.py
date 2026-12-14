"""Chuẩn bị fixture, quyền đọc database và lệnh chạy bằng chứng của QA.

Một nhóm có thể dùng phiên riêng qua `qa_session`. Khi nhiều nhóm cùng viết
journey, `qa_group_session` cấp một bản ứng dụng và môi trường riêng cho mỗi vai.

    `staged_qa_files` đặt fixture và lệnh tự kiểm → `control_server` mở kênh điều khiển
    `check_sources` kiểm mã journey → `run_evidence` chạy Playwright và đọc báo cáo

Harness cấp quyền database theo phiên và dọn các file tạm khi rời ngữ cảnh.
Việc kết luận đạt AC thuộc reviewer."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import shutil
import sys
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from ... import ASSETS
from ....agents.execution.qa_packets import QA_CONFIG, QA_LOCAL, QA_SELF_CHECK
from ....core.errors import HarnessError
from ....verification.runner import _run_bounded
from ..engine.e2e import _npx, integration_e2e_session
from .control import control_server, seed_argv

OUTPUT = "test-results/hoc-qa"
_CONFIG = """import base from "../../../playwright.config";

const servers = Array.isArray(base.webServer) ? base.webServer : [base.webServer];
const api = servers.find(server => server?.name === "api");
if (!api?.url) throw new Error("The pinned Playwright config must name the API health server");
// A parallel QA group runs against its own app copy; the Harness passes its addresses (owner 2026-11-29).
process.env.SDLC_QA_API_URL ||= new URL(api.url).origin;
const web = process.env.SDLC_QA_WEB_URL;
const use = (base) => ({ ...base, ...(web ? { baseURL: web } : {}), trace: "on" });
// A journey walks several UI, API and DB steps (SC-15 reseeds twice), longer than the repo's e2e specs it would
// otherwise inherit the timeout of (r4 epoch 4: 30 s cut a journey); a journey may still call test.setTimeout.
const timeout = 120_000;

export default {
  ...base, testDir: "../../../tests/qa", testMatch: "**/*.qa.ts", timeout,
  // In a parallel QA batch a run first waits for a browser slot from the Harness (owner 2026-11-30).
  globalSetup: "./browser-slot.ts",
  projects: base.projects?.map(project => ({
    ...project, testDir: "../../../tests/qa", testMatch: "**/*.qa.ts",
    retries: 0, timeout, use: use(project.use),
  })),
  outputDir: "../../../test-results/hoc-qa", webServer: undefined,
  reporter: "line", retries: 0, workers: 1, forbidOnly: true,
  use: use(base.use),
};
"""
EVIDENCE_TIMEOUT = 1800  # seconds for every committed journey in one run (15 journeys up to 120 s each in r4)
_BROWSER_SLOT = """// Written by the SDLC Harness: in a parallel QA batch every Playwright run of a group (its own runs, the self-check)
// first takes a browser slot from the Harness, so runs wait in line for RAM instead of piling up (owner 2026-11-30).
export default async function browserSlot() {
  const url = process.env.SDLC_QA_CONTROL_URL;
  const token = process.env.SDLC_QA_CONTROL_TOKEN;
  if (process.env.SDLC_QA_BROWSER_QUEUE !== "1" || !url || !token) return;
  const post = (path: string, body: unknown) => fetch(`${url}${path}`, {
    method: "POST", headers: { "X-SDLC-Token": token, "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const answer = await post("/browser/acquire", {});
  const { lease } = JSON.parse(await answer.text());
  if (!lease) throw new Error("The Harness gave no browser slot (the QA batch is over)");
  return async () => { await post("/browser/release", { lease }).catch(() => undefined); };
}
"""
QA_BROWSER_SLOT = f"{QA_LOCAL}/browser-slot.ts"
_ROLE_SQL = """
const { Client } = require("pg");
const [action, role, password, access] = process.argv.slice(1);
if (!/^sdlc_qa_[a-f0-9]+$/.test(role) || !/^[a-f0-9]+$/.test(password)) throw Error("Invalid role identity");
const client = new Client({ connectionString: process.env.DATABASE_URL, connectionTimeoutMillis: 5000 });
(async () => {
  await client.connect();
  try {
    await client.query("BEGIN");
    if (action === "create") {
      const db = (await client.query("SELECT current_database() AS name")).rows[0].name;
      const quoted = '"' + db.replaceAll('"', '""') + '"';
      await client.query("CREATE ROLE " + role + " LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '" + password + "'");
      await client.query("GRANT CONNECT ON DATABASE " + quoted + " TO " + role);
      await client.query("GRANT USAGE ON SCHEMA public TO " + role);
      if (access === "seed") {
        await client.query("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + role);
        await client.query("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO " + role);
      } else {
        await client.query("GRANT SELECT ON ALL TABLES IN SCHEMA public TO " + role);
        await client.query("ALTER ROLE " + role + " SET default_transaction_read_only = on");
      }
    } else {
      await client.query("DROP OWNED BY " + role);
      await client.query("DROP ROLE " + role);
    }
    await client.query("COMMIT");
  } finally {
    await client.end();
  }
})().catch(error => { console.error(error.code || "QA database role failed"); process.exitCode = 1; });
"""


def _failure(message):
    return HarnessError("hoc_qa_runner_failed", message)


def _node():
    executable = shutil.which("node")
    if executable is None:
        raise _failure("Node.js is required for H-OC QA")
    return executable


def check_sources(root: Path, files: list[str]) -> dict[str, list[dict[str, str]]]:
    if not files:
        return {}
    script = ASSETS / "hoc_qa_source.cjs"
    result = _run_bounded([_node(), str(script), *files], cwd=str(root), env=dict(os.environ), timeout=30)
    if result.returncode:
        raise _failure("The QA syntax checker failed: " + result.stderr[-1000:])
    issues = json.loads(result.stdout)
    if not isinstance(issues, dict) or set(issues) != set(files):
        raise _failure("The QA syntax checker did not return the requested files")
    return issues


_ADMIN_KEYS = ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB", "SDLC_POSTGRES_PORT", "COMPOSE_PROJECT_NAME",
               "PGUSER", "PGPASSWORD", "PGHOST", "PGPORT", "PGDATABASE")


@contextmanager
def database_role(root, admin, *, seed=False):
    """Issue temporary table privileges in this database only, then revoke and drop the login."""

    role, password = "sdlc_qa_" + uuid4().hex, uuid4().hex
    parsed = urlsplit(admin)
    readonly = urlunsplit(parsed._replace(netloc=f"{role}:{password}@{parsed.hostname}:{parsed.port}"))

    def manage(action):
        result = _run_bounded([_node(), "-e", _ROLE_SQL, action, role, password, "seed" if seed else "read"], cwd=str(root),
                              env={**os.environ, "DATABASE_URL": admin}, timeout=30)
        if result.returncode:
            raise _failure(f"Could not {action} the QA read-only database role")

    manage("create")
    try:
        yield readonly
    finally:
        manage("drop")


readonly_role = database_role


@contextmanager
def staged_qa_files(root, *, tool_only=False):
    """The Harness's QA fixture, config and self-check tool inside H for the session (never committed); `tool_only`
    stages just the self-check, for a QA review batch (owner 2026-11-30)."""

    local = root / QA_LOCAL
    fixture = (ASSETS / "hoc_qa_fixture.ts.txt").read_text(encoding="utf-8")
    from .self_check import launcher  # imports this module

    tool = launcher(Path(__file__).resolve().parents[4], sys.executable)
    staged = {root / QA_SELF_CHECK: tool} if tool_only else {
        local / "harness.ts": fixture, root / QA_CONFIG: _CONFIG, root / QA_SELF_CHECK: tool,
        root / QA_BROWSER_SLOT: _BROWSER_SLOT}
    written = []
    try:
        if local.resolve() != local:
            raise _failure("QA staging directory must stay inside the worktree")
        local.mkdir(parents=True, exist_ok=True)
        for file, content in staged.items():
            # A killed run leaves the Harness's own staged files behind (r4 SQ 2026-11-29); reuse them only when
            # they hold exactly the Harness text, anything else may be a planted fixture or config.
            if file.is_symlink() or (file.exists() and file.read_text(encoding="utf-8").replace("\r\n", "\n")
                                     != content.replace("\r\n", "\n")):
                raise _failure("Unexpected existing QA fixture or config")
            file.write_text(content, encoding="utf-8")
            written.append(file)
        yield
        if any(not file.is_file() or file.read_text(encoding="utf-8") != content.replace("\r\n", "\n")
               for file, content in staged.items()):
            raise _failure("The staged QA fixture or config was modified")
    finally:
        for file in written:
            file.unlink(missing_ok=True)


def isolated_env(env):
    """`env` without the database admin credentials (the QA role connects with its read-only URL only)."""

    return {**env, **dict.fromkeys(_ADMIN_KEYS, "")}


@contextmanager
def qa_session(root, *, store, run_id, verification_policy):
    argv = seed_argv(verification_policy, run_id=run_id) if verification_policy is not None else None
    # fresh_database: QA sessions and evidence runs see migrations, the seed and their own journeys only (2026-11-30)
    with integration_e2e_session(root, store=store, run_id=run_id, verification_policy=verification_policy,
                                 artifact_prefix="hoc_qa", fresh_database=True) as env, \
            readonly_role(root, env["DATABASE_URL"]) as readonly, \
            staged_qa_files(root), control_server(root, env["DATABASE_URL"], env=env, argv=argv) as control:
        yield {**isolated_env(env), "SDLC_E2E_CONFIG": QA_CONFIG, "DATABASE_URL": readonly,
               "SDLC_QA_DATABASE_URL": readonly, **control}


@contextmanager
def qa_group_session(root, roles, *, store, run_id, verification_policy, browser_gate=None):
    """One app copy per parallel QA slot (owner 2026-11-29): its own database copy, API and web build, so a group's
    writes and the counts it checks never meet another group's. Yields Copies {name: env}; `add(name)` starts one
    more copy with its read-only role and control server (2026-11-30). With `browser_gate` (a BrowserQueue) every
    copy's Playwright runs take a slot from it, the copy's name as holder."""

    from .copies import Copies, app_copies  # imports this module

    argv = seed_argv(verification_policy, run_id=run_id) if verification_policy is not None else None
    with app_copies(root, roles, store=store, run_id=run_id, verification_policy=verification_policy) as copies, \
            staged_qa_files(root), ExitStack() as roles_stack:
        def env_for(name):
            copy = copies[name] if name in copies else copies.add(name)
            readonly = roles_stack.enter_context(readonly_role(root, copy["admin_url"]))
            control = roles_stack.enter_context(control_server(root, copy["admin_url"], env=copy["env"], argv=argv,
                                                               browser_gate=browser_gate, holder=name))
            return {**isolated_env(copy["env"]), "SDLC_E2E_CONFIG": QA_CONFIG, "DATABASE_URL": readonly,
                    "SDLC_QA_DATABASE_URL": readonly, "SDLC_QA_API_URL": copy["api_url"],
                    "SDLC_QA_WEB_URL": copy["web_url"], **control}

        envs = Copies(env_for)
        for name in list(copies):
            envs.add(name)
        yield envs


def run_evidence(root, *, store, run_id, verification_policy, extra_env=None):
    """Run committed QA journeys with the pinned production-preview services."""
    with qa_session(root, store=store, run_id=run_id, verification_policy=verification_policy) as env:
        report = root / QA_LOCAL / f"report-{uuid4().hex}.json"
        argv = [_npx(_failure), "playwright", "test", "--config", QA_CONFIG, "--reporter=json",
                "--retries=0", "--pass-with-no-tests"]
        try:
            result = _run_bounded(argv, cwd=str(root), timeout=EVIDENCE_TIMEOUT,
                                  env={**os.environ, **env, **(extra_env or {}),
                                       "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report)})
            return json.loads(report.read_text(encoding="utf-8")), result.returncode
        except (OSError, ValueError) as exc:
            raise _failure(f"Could not read the Playwright QA report: {exc}") from exc
        finally:
            report.unlink(missing_ok=True)


_CALIBRATE_CONFIG = """import qa from "./playwright.qa.config";

// Written by the SDLC Harness: one short browser visit of a QA app copy, to measure the RAM a browser run takes.
const only = { testDir: ".", testMatch: "calibrate.harness.ts" };
// It runs before the agents start, outside the browser queue.
export default { ...qa, ...only, globalSetup: undefined, projects: qa.projects?.map(project => ({ ...project, ...only })) };
"""
_CALIBRATE_SPEC = """import { test } from "@playwright/test";

// Written by the SDLC Harness: load the app and the first pages it links to, as a journey's browser would.
test("SDLC Harness RAM calibration", async ({ page }) => {
  await page.goto("/");
  await page.waitForLoadState("networkidle");
  const links = await page.locator("a[href]").evaluateAll(anchors => [...new Set(anchors
    .map(anchor => anchor.getAttribute("href") ?? "").filter(href => /^[#/]/.test(href)))].slice(0, 6));
  for (const href of links) {
    await page.goto(href).catch(() => undefined);
    await page.waitForLoadState("networkidle").catch(() => undefined);
  }
});
"""


def calibrate_browser(root, env, *, probe=None, interval=0.5, timeout=180):
    """The free-RAM drop (MB) while Playwright runs one short visit of the app copy in `env` with the QA config, the
    browser part of a QA group's RAM (owner 2026-11-30: measure it on the machine, never guess). Needs the staged QA
    files (`staged_qa_files`)."""

    from threading import Event, Thread

    from .resources import free_ram_mb

    probe = probe or free_ram_mb
    local = root / QA_LOCAL
    config, spec = local / "playwright.calibrate.config.ts", local / "calibrate.harness.ts"
    output = root / "test-results" / "hoc-qa-calibrate"
    config.write_text(_CALIBRATE_CONFIG, encoding="utf-8")
    spec.write_text(_CALIBRATE_SPEC, encoding="utf-8")
    before, samples, stop = probe(), [], Event()

    def sample():
        while not stop.wait(interval):
            value = probe()
            if value is not None:
                samples.append(value)

    sampler = Thread(target=sample, daemon=True)
    sampler.start()
    try:
        result = _run_bounded([_npx(_failure), "playwright", "test", "--config", config.relative_to(root).as_posix(),
                               "--reporter=line", f"--output={output.relative_to(root).as_posix()}"],
                              cwd=str(root), timeout=timeout, env={**os.environ, **env})
    finally:
        stop.set()
        sampler.join(timeout=interval + 5)
        config.unlink(missing_ok=True)
        spec.unlink(missing_ok=True)
        shutil.rmtree(output, ignore_errors=True)
    lowest = min([value for value in [before, *samples] if value is not None], default=None)
    return {"browser_mb": max(0, before - lowest) if before is not None and lowest is not None else None,
            "free_before_mb": before, "samples": len(samples), "exit_code": result.returncode}
