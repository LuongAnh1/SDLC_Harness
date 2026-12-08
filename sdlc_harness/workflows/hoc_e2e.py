"""Let the H-OC integration agent run its own browser specs (owner 2026-11-28).

The integration task works alone on H, so nothing races it for the run database or the service ports. The Codex
sandbox still cannot boot the services (its account has no user profile: `tsx` fails in `os.userInfo`) nor read the
Playwright browsers installed under the user's AppData. So for each integration turn the Harness, outside the
sandbox: prepares the run database and the web build with the pinned stages, boots the services through the
repository's own Playwright `webServer` entries (a hold spec keeps them up until the turn ends), and stages a
Playwright config without `webServer` that the agent runs against them. G15 lets the integration role run exactly
`playwright test ... --config <that config>`; the full pipeline after the turn stays the final check.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Literal, Protocol, TypedDict
from uuid import uuid4

from ..agents.developer.hoc_qa_packets import QA_LOCAL
from ..core.errors import HarnessError
from ..profiles import VerificationStagePolicy
from ..storage.runtime import RuntimeStore
from ..verification.registry import resolve_verification_stage_specs
from ..verification.runner import VerificationRunner, _kill_process_tree, _run_bounded, _run_scoped_env

AGENT_CONFIG = "docs/sdlc-local/playwright.harness.config.ts"
_HOLD_CONFIG = "docs/sdlc-local/playwright.hold.config.ts"
_HOLD_SPEC = "docs/sdlc-local/hold.harness.ts"
_DEV_HOLD_CONFIG = f"{QA_LOCAL}/playwright.ux.hold.config.ts"
_DEV_HOLD_SPEC = f"{QA_LOCAL}/hold.ux.harness.ts"
_PREPARATION_STAGES = ("database_ready", "migrate_and_seed", "frontend_build")
_BROWSER_PREFIXES = ("chromium_headless_shell-", "ffmpeg-", "winldd-")
_READY_TIMEOUT = 240

_AGENT_CONFIG_TEXT = """import base from "../../playwright.config";

// Written by the SDLC Harness for one integration turn: the services already run, started by the Harness.
export default { ...base, testDir: "../../tests/e2e", outputDir: "../../test-results", webServer: undefined,
  ...(!process.env.SEED_CASE_API_URL ? { testIgnore: [base.testIgnore ?? [], "**/*.seed.spec.ts"].flat() } : {}) };
"""
_HOLD_CONFIG_TEXT = """import base from "../../playwright.config";

// Written by the SDLC Harness: boots the repository's webServer entries and keeps them up during one turn.
export default {
  ...base, testDir: ".", testMatch: "hold.harness.ts", outputDir: "../../test-results/.harness-hold",
  reporter: "line", retries: 0, workers: 1, timeout: 0,
};
"""
_DEV_HOLD_CONFIG_TEXT = """import { fileURLToPath } from "node:url";
import base from "../../../playwright.config";

const root = fileURLToPath(new URL("../../../", import.meta.url));
const servers = Array.isArray(base.webServer) ? base.webServer : [base.webServer];
function serverUrl(name: string) {
  const url = servers.find((server) => server?.name === name)?.url;
  if (!url) throw new Error(`The pinned Playwright config must name the ${name} server and its URL`);
  return new URL(url);
}
const web = serverUrl("web");
const api = serverUrl("api");
const port = web.port || (web.protocol === "https:" ? "443" : "80");
const webCommand = __WEB_COMMAND__.replace("{port}", port);
process.env.SDLC_E2E_ORIGINS = JSON.stringify({ web_url: web.origin, api_url: api.origin });
export default {
  ...base, testDir: ".", testMatch: "hold.ux.harness.ts", outputDir: "../../../test-results/.harness-ux-hold",
  reporter: "line", retries: 0, workers: 1, timeout: 0,
  webServer: servers.map((server) =>
    server?.name === "web" ? { ...server, cwd: root, command: webCommand } : { ...server, cwd: root }),
};
"""
_HOLD_SPEC_TEXT = """import { test } from "@playwright/test";
import { existsSync, renameSync, writeFileSync } from "node:fs";

test("SDLC Harness keeps the services up for one integration turn", async () => {
  test.setTimeout(0);
  const ready = process.env.SDLC_E2E_READY ?? "";
  writeFileSync(ready + ".tmp", process.env.SDLC_E2E_ORIGINS ?? "ready");
  renameSync(ready + ".tmp", ready);
  while (!existsSync(process.env.SDLC_E2E_STOP ?? "")) {
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
});
"""


class SelectedTest(TypedDict):
    path: str
    line: int | None
    level: Literal["api", "ui"]


class SelectedTestResult(TypedDict):
    status: Literal["passed", "failed", "not_found"]
    log_ref: str


class SelectedTestRunner(Protocol):
    def __call__(
        self, root: Path, tests: list[SelectedTest], *, run_id: str, policy: VerificationStagePolicy, store: RuntimeStore,
    ) -> list[SelectedTestResult]: ...


def _npx(failure: Callable[[str], HarnessError]) -> str:
    npx = shutil.which("npx")
    if npx is None:
        raise failure("npx was not found.")
    return npx


def e2e_command(config: str = AGENT_CONFIG) -> str:
    """The one browser-test command the integration agent may run (G15 allows only this config)."""

    npx = "npx.cmd" if os.name == "nt" else "npx"  # the sandbox's PowerShell refuses the npx.ps1 shim
    return f"{npx} playwright test <spec files> --config {config}"


def sandbox_browsers(runtime_root: Path) -> Path | None:
    """A copy of the installed Playwright browsers the Codex sandbox account can read (Windows only).

    shortcut: copies the browsers once from the user's install; upgrade to installing them into a shared path at
    bootstrap when a second machine or a Playwright upgrade needs it.
    """

    if os.name != "nt":
        return None
    source = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright")
    target = runtime_root / "ms-playwright"
    if not source.is_dir():
        raise HarnessError("hoc_e2e_session_failed", "No installed Playwright browsers to share with the agent.")
    for entry in sorted(source.iterdir()):
        if entry.is_dir() and entry.name.startswith(_BROWSER_PREFIXES) and not (target / entry.name).is_dir():
            temporary = target / f".{entry.name}.{uuid4().hex}"
            shutil.copytree(entry, temporary)
            temporary.rename(target / entry.name)
    return target


def fresh_run_database(root: Path, *, run_id: str, verification_policy: VerificationStagePolicy) -> None:
    """Start the run's database and recreate it empty, so the next migrations and seed fill it alone (owner
    2026-11-30 for QA runs; 2026-12-01 for every pipeline: red journeys left published rows that broke an e2e spec)."""

    from .hoc_qa_copies import recreate_database  # imports this module

    ready = VerificationRunner().run_harness_stages(
        target_path=root, run_id=run_id, verification_policy=verification_policy, stage_ids=("database_ready",),
    )
    if ready.status != "passed":
        raise HarnessError("hoc_e2e_session_failed", f"Starting the run database failed: {ready.reason}", run_id=run_id)
    e2e = next((item for item in resolve_verification_stage_specs(verification_policy, run_id=run_id)
                if item.stage_id == "browser_e2e"), None)
    if e2e is None:
        raise HarnessError("hoc_e2e_session_failed", "The pinned verification policy names no browser_e2e stage.",
                           run_id=run_id)
    recreate_database(root, {**dict(e2e.fixed_env), **_run_scoped_env(run_id)}["DATABASE_URL"])


@contextmanager
def integration_e2e_session(
    root: Path, *, store: RuntimeStore, run_id: str, verification_policy: VerificationStagePolicy,
    artifact_prefix: str = "hoc_e2e", fresh_database: bool = False, web_command: str | None = None,
) -> Iterator[dict[str, str]]:
    """Yield the extra environment of one integration turn while the run's services are up. `fresh_database` first
    drops and recreates the run's database, so migrations and the seed fill it alone (SQ, owner 2026-11-30).
    `web_command` swaps in the dev server for SU, filling `{port}` from the web URL and returning both origins."""

    def failure(message: str) -> HarnessError:
        return HarnessError("hoc_e2e_session_failed", message, run_id=run_id)

    stages = tuple(stage for stage in verification_policy.stage_ids if stage in _PREPARATION_STAGES)
    if "browser_e2e" not in verification_policy.stage_ids or set(stages) != set(_PREPARATION_STAGES):
        raise failure("The pinned verification policy cannot prepare browser specs for the agent.")
    if fresh_database:
        fresh_run_database(root, run_id=run_id, verification_policy=verification_policy)
    prepared = VerificationRunner().run_harness_stages(
        target_path=root, run_id=run_id, verification_policy=verification_policy, stage_ids=stages,
    )
    prepared_log = store.write_json_artifact(run_id, f"{artifact_prefix}_prepare_{uuid4().hex}.json", prepared.to_dict())
    if prepared.status != "passed":
        raise failure(f"Preparing the database and web build failed: {prepared.reason} ({store.relative(prepared_log)})")

    spec = next(item for item in resolve_verification_stage_specs(verification_policy, run_id=run_id)
                if item.stage_id == "browser_e2e")
    browsers = sandbox_browsers(store.runtime_root)
    hold_config, hold_spec, config_text = _HOLD_CONFIG, _HOLD_SPEC, _HOLD_CONFIG_TEXT
    if web_command is not None:
        hold_config, hold_spec = _DEV_HOLD_CONFIG, _DEV_HOLD_SPEC
        config_text = _DEV_HOLD_CONFIG_TEXT.replace("__WEB_COMMAND__", json.dumps(web_command, ensure_ascii=False))
    scoped = {**dict(spec.fixed_env), **_run_scoped_env(run_id)}
    npx = _npx(failure)
    log_path = store.artifact_path(run_id, f"{artifact_prefix}_services_{uuid4().hex}.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        for name, text in ((AGENT_CONFIG, _AGENT_CONFIG_TEXT), (hold_config, config_text), (hold_spec, _HOLD_SPEC_TEXT)):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            cleanup.callback(path.unlink, missing_ok=True)
            path.write_text(text, encoding="utf-8")
        signals = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="sdlc-e2e-", ignore_cleanup_errors=True)))
        ready, stop = signals / "ready", signals / "stop"
        log = cleanup.enter_context(log_path.open("wb"))
        process = subprocess.Popen(
            [npx, "playwright", "test", "--config", hold_config], cwd=root, stdout=log, stderr=subprocess.STDOUT,
            env={**os.environ, **scoped, "SDLC_E2E_READY": str(ready), "SDLC_E2E_STOP": str(stop)},
            start_new_session=os.name != "nt",
        )
        try:
            deadline = time.monotonic() + _READY_TIMEOUT
            while not ready.exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise failure(f"The services did not start for the integration turn ({store.relative(log_path)}).")
                time.sleep(0.5)
            env = {**scoped, "SDLC_E2E_CONFIG": AGENT_CONFIG}
            if browsers is not None:
                env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
            if web_command is not None:
                try:
                    origins = json.loads(ready.read_text(encoding="utf-8"))
                    env.update(SDLC_UX_WEB_URL=origins["web_url"], SDLC_UX_API_URL=origins["api_url"])
                except (OSError, KeyError, TypeError, ValueError) as exc:
                    raise failure(f"Could not read the web and API origins from the hold spec ({store.relative(log_path)}).") from exc
            yield env
        finally:
            try:
                stop.touch()
                process.wait(timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                _kill_process_tree(process)


def _selected_status(report, root: Path, test: SelectedTest, returncode: int) -> Literal["passed", "failed", "not_found"]:
    if report["errors"]:
        raise ValueError("Playwright reported errors outside the selected tests")
    statuses = []
    report_root = Path(report["config"]["rootDir"])
    expected = root / test["path"]

    def visit(suite):
        for spec in suite.get("specs", []):
            if report_root / spec["file"] != expected or (test["line"] is not None and spec["line"] != test["line"]):
                raise ValueError("Playwright reported a test outside the selected file or line")
            for case in spec["tests"]:
                attempts = case["results"]
                if (case["expectedStatus"] != "passed" or len(attempts) != 1
                        or attempts[0]["status"] not in {"passed", "failed", "timedOut"}):
                    raise ValueError("The selected test must run once with an expected passing status")
                statuses.append(attempts[0]["status"])
        for child in suite.get("suites", []):
            visit(child)

    for suite in report["suites"]:
        visit(suite)
    if not statuses and returncode == 0:
        return "not_found"
    if statuses and set(statuses) == {"passed"} and returncode == 0:
        return "passed"
    if any(status != "passed" for status in statuses) and returncode == 1:
        return "failed"
    raise ValueError("Playwright exit code disagrees with its selected test report")


def run_selected_tests(
    root: Path, tests: list[SelectedTest], *, run_id: str, policy: VerificationStagePolicy, store: RuntimeStore,
    seed_session=None,
) -> list[SelectedTestResult]:
    """Run browser selectors against Harness-started services and audit Playwright's JSON result."""

    def failure(message: str) -> HarnessError:
        return HarnessError("hoc_selected_tests_failed", message, run_id=run_id)

    logs = []
    name = f"hoc_selected_tests_{uuid4().hex}.json"
    report_path = root / "docs" / "sdlc-local" / name
    try:
        spec = next((item for item in resolve_verification_stage_specs(policy, run_id=run_id)
                     if item.stage_id == "browser_e2e"), None)
        if spec is None:
            raise ValueError("The pinned verification policy has no browser_e2e stage")
        npx = _npx(failure)
        with integration_e2e_session(root, store=store, run_id=run_id, verification_policy=policy) as scoped, \
                (seed_session(root) if seed_session else nullcontext({})) as seed_env:
            for test in tests:
                entry = {"test": test}
                logs.append(entry)
                path, line = Path(test["path"]), test["line"]
                if (test["level"] not in {"api", "ui"} or path.anchor or not path.parts or ".." in path.parts
                        or not (root / path).resolve().is_relative_to(root.resolve()) or (line is not None and line < 1)):
                    raise ValueError("Expected a repo-relative api or ui test and an optional positive line")
                # Playwright interprets file filters as regexes. Match a literal path suffix on either OS.
                parts = ["".join(ch if not ch.isascii() or ch.isalnum() or ch in "_-" else f"\\x{ord(ch):02x}"
                                 for ch in part) for part in path.parts]
                separator = r"[/\\]"
                selector = separator + separator.join(parts) + "$"
                if line is not None:
                    selector += f":{line}"
                argv = [npx, "playwright", "test", selector, "--config", AGENT_CONFIG, "--reporter=json",
                        "--retries=0", "--pass-with-no-tests"]
                try:
                    env = {**os.environ, **scoped, **seed_env}
                    portable = path.name.endswith(".seed.spec.ts")
                    from .hoc_seed_spec import child_env, seed_spec_environment
                    with (seed_spec_environment(seed_env) if portable else nullcontext({})) as case:
                        result = _run_bounded(
                            argv, cwd=str(root), timeout=spec.timeout_seconds,
                            env={**(child_env(env, case) if portable else env),
                                 "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report_path)},
                        )
                    entry.update(argv=argv, returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                    entry["report"] = report
                    entry["status"] = _selected_status(report, root.resolve(), test, result.returncode)
                finally:
                    report_path.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError, HarnessError, subprocess.TimeoutExpired) as exc:
        store.write_json_artifact(run_id, name, {"tests": logs, "error": str(exc)})
        raise failure(f"Could not verify selected tests ({name}): {exc}") from exc
    log_ref = store.relative(store.write_json_artifact(run_id, name, {"tests": logs}))
    return [{"status": entry["status"], "log_ref": log_ref} for entry in logs]
