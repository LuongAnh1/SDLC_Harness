"""Run acceptance API/data checks on the approved, pre-UC commit."""

from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import shutil
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from ..agents.developer import hoc_merge_queue as git
from ..core.console import utf8_console
from ..core.errors import HarnessError
from ..verification.parallel_services import parallel_services_spec
from ..verification.registry import resolve_verification_preparation_specs, resolve_verification_stage_specs
from ..verification.runner import _run_bounded, _run_scoped_env
from ..workspaces.manager import unlink_directory_links
from .acceptance_self_check import check_adapter, output_paths
from .hoc_qa import _ATTACHMENTS, _UX_ATTACHMENTS, _report_specs, _save_attachment, label_image
from .hoc_qa_control import control_server, seed_argv
from .hoc_qa_copies import _database, _resolve, _stop, _wait_up, pick_ports
from .hoc_qa_runtime import EVIDENCE_TIMEOUT, _BROWSER_SLOT, qa_session, readonly_role

API_FILE = "adapter/api.ts"
WEB_FILE = "adapter/web.ts"
BASELINE_ROOT = "SDLC_ACCEPTANCE_BASELINE_ROOT"
API_ORIGIN = "SDLC_ACCEPTANCE_API_URL"
_FIXTURE = Path(__file__).with_name("acceptance_baseline.ts.txt")


def _execute(root, argv, env, *, timeout=300):
    return _run_bounded([*_resolve(tuple(argv[:1])), *argv[1:]], cwd=str(root), timeout=timeout,
                        env={**os.environ, "npm_config_offline": "true", **env})


def _must_run(root, argv, env, *, timeout=300):
    result = _execute(root, argv, env, timeout=timeout)
    if result.returncode:
        raise ValueError(f"{' '.join(argv)}: {(result.stderr or result.stdout)[-1600:]}")


@contextmanager
def _removed(path: Path):
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@contextmanager
def staged_sources(baseline: Path, lane: Path, checks: list[dict], *, full: bool = False, phone: bool = False):
    """Use the baseline's installed packages, copying only the acceptance sources into an isolated suite."""
    # r5 P40: on Windows tempfile retries every PermissionError as a name clash (about 238,000 tries), so an agent
    # sandbox that may not write in the checkout spun a CPU core for many minutes. One mkdir fails at once instead.
    path = baseline / f"acceptance-{uuid4().hex[:8]}"
    path.mkdir()
    with _removed(path):
        for test in sorted(output_paths(checks) - {"adapter.d.ts"}):
            (path / Path(test).name).write_bytes((lane / test).read_bytes())
        (path / "adapter-contract.d.ts").write_bytes((lane / "adapter.d.ts").read_bytes())
        (path / "adapter").mkdir()
        (path / API_FILE).write_bytes((lane / API_FILE).read_bytes())
        api = ('import { api } from "./adapter/api";\nimport type { AcceptanceApp } from "./adapter-contract";\n'
               'const checked: Partial<AcceptanceApp> = api;\n')
        if full:
            (path / WEB_FILE).write_bytes((lane / WEB_FILE).read_bytes())
            bridge = ('import { web } from "./adapter/web";\nimport { inWebStep } from "./harness";\n'
                      'const browser: Partial<AcceptanceApp> = web;\n'
                      'export const app = new Proxy(checked as AcceptanceApp, { get(target, key) {\n'
                      '  const source = inWebStep() && Reflect.has(browser, key) ? browser : target;\n'
                      '  return Reflect.get(source, key);\n}});\n')
            fixture_file = Path(__file__).with_name("acceptance_full.ts.txt")
            transport = 'export { requestApi, readData, browserPage, reseed } from "./harness";\n'
        else:
            bridge = 'export const app = checked as AcceptanceApp;\n'
            fixture_file = _FIXTURE
            transport = 'export { requestApi, readData, reseed } from "./harness";\n'
        (path / "adapter.ts").write_text(api + bridge, encoding="utf-8")
        (path / "transport.ts").write_text(transport, encoding="utf-8")
        (path / "harness.ts").write_bytes(fixture_file.read_bytes())
        if full:
            (path / "api-fixture.ts").write_bytes(_FIXTURE.read_bytes())
        fixture = Path(__file__).with_name("hoc_qa_fixture.ts.txt")
        # SQ's fixture is transpiled by Playwright. Keep its types for imports but check the acceptance sources.
        access = b"" if not full else b"""
export function acceptancePage(): Page { return journeys.get(test.info())!.page; }
export function acceptanceResponse(value: object) { journeys.get(test.info())?.active?.responses.push(value); }
export function acceptanceRows(value: unknown[]) { journeys.get(test.info())?.active?.rows.push(value); }
"""
        (path / "sq-fixture.ts").write_bytes(b"// @ts-nocheck\n" + fixture.read_bytes() + access)
        (path / "tsconfig.json").write_text(json.dumps({
            "compilerOptions": {"strict": True, "noEmit": True, "skipLibCheck": True, "target": "ES2022", "types": ["node"],
                                "module": "ESNext", "moduleResolution": "Bundler", "esModuleInterop": True},
            "include": ["**/*.ts"], "exclude": ["playwright.config.ts"],
        }), encoding="utf-8")
        (path / "browser-slot.ts").write_text(_BROWSER_SLOT, encoding="utf-8")
        selected = [row for row in checks if not phone or row["layer"] == "web"]
        test_match = sorted({f"**/{row['ac_id'].lower()}.acc.ts" for row in selected}) if phone else "**/*.acc.ts"
        timing_files = sorted({f"**/{row['ac_id'].lower()}.acc.ts" for row in selected if full and row["timing"]})
        projects = (f'projects: [{{ name: "acceptance" }}, {{ name: "acceptance-timing", repeatEach: 2, '
                    f'testMatch: {json.dumps(timing_files)}, dependencies: ["acceptance"] }}], ' if timing_files else "")
        width, height = (390, 844) if phone else (1280, 720)
        (path / "playwright.config.ts").write_text(
            # r5 P45: as SQ's QA config, the app origins come from the repository's own Playwright config (the services
            # the Harness started) unless the Harness passes them; the SA evidence run had neither and every URL failed.
            'import base from "../playwright.config";\n'
            'const servers = Array.isArray(base.webServer) ? base.webServer : [base.webServer];\n'
            'const origin = (name: string) => {\n'
            '  const url = servers.find((server) => server?.name === name)?.url;\n'
            '  return url ? new URL(url).origin : "";\n};\n'
            'process.env.SDLC_QA_API_URL ||= origin("api");\n'
            'process.env.SDLC_QA_WEB_URL ||= String(base.use?.baseURL ?? "") || origin("web");\n'
            f'export default {{ testDir: ".", testMatch: {json.dumps(test_match)}, outputDir: "./test-results", '
            'workers: 1, retries: 0, forbidOnly: true, timeout: 120000, '
            f'{projects}globalSetup: "./browser-slot.ts", '
            # r5 P46: a web action that never finds its element fails its own step (qaStep records it) instead of
            # holding the whole test to its 120 s limit and losing every later step of the file.
            f'use: {{ baseURL: process.env.SDLC_QA_WEB_URL, viewport: {{ width: {width}, height: {height} }}, '
            'actionTimeout: 15000, navigationTimeout: 30000 } };\n',
            encoding="utf-8",
        )
        yield path


def typecheck(baseline: Path, lane: Path, checks: list[dict], *, full: bool = False) -> None:
    with staged_sources(baseline, lane, checks, full=full) as path:
        _must_run(baseline, ["node", str(baseline / "node_modules/typescript/bin/tsc"), "-p", str(path / "tsconfig.json")], {})


def adapter_self_check(root: Path, layer: str = "api", *, full: bool = False) -> int:
    utf8_console()
    try:
        checks = json.loads((root / "checks.json").read_bytes())["checks"]
        check_adapter(root, checks, layer, full=full)
        try:
            typecheck(Path(os.environ[BASELINE_ROOT]), root, checks, full=full)
        except PermissionError:
            print("Static adapter checks passed. The typecheck could not run here: it stages the sources inside the "
                  "app checkout, which your sandbox may not write. The Harness typechecks after your answer and "
                  "returns any type error to you.")
            return 0
    except (OSError, ValueError, KeyError, HarnessError, git._GitError) as exc:
        print(exc)
        return 1
    print("Acceptance adapter self-check passed")
    return 0


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe(argv: list[str]) -> int:
    utf8_console()
    """An adapter writer can probe the live baseline without an arbitrary network command."""
    if not 2 <= len(argv) <= 4 or argv[0].upper() not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}:
        raise ValueError("Use adapter_probe.py METHOD /path [JSON body] [Authorization header]")
    origin = os.environ[API_ORIGIN]
    path = argv[1]
    if (urlsplit(origin).hostname != "127.0.0.1" or not path.startswith("/") or path.startswith("//")
            or "\\" in path or any(ord(char) < 32 for char in path)):
        raise ValueError("Use a path at the isolated baseline API")
    data = json.dumps(json.loads(argv[2])).encode() if len(argv) >= 3 else None
    headers = {"Content-Type": "application/json"}
    if len(argv) == 4:
        headers["Authorization"] = argv[3]
    request = Request(origin + path, data=data, headers=headers, method=argv[0].upper())
    try:
        response = build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        print(json.dumps({"status": response.status, "body": response.read(16000).decode("utf-8", errors="replace")}))
    return 0


_MISSING_SCHEMA = re.compile(
    r'relation "(?:[^".]+\.)?([^"]+)" does not exist'
    r'|column (?:"?[\w]+"?\.)?"?([\w]+)"?(?: of relation "[^"]+")? does not exist'
)
_SCHEMA_RED = "schema_missing_on_baseline"
_FEATURE_RED = "feature_missing_on_baseline"
_ABSENT_VALUE = re.compile(r"TypeError: Cannot read properties of (?:undefined|null)")


def missing_new_schema(text: str, catalog: set[str] | None) -> bool:
    """A database error about a table or column that exists nowhere in the baseline database (owner 2026-12-03, r5):
    on the old code a check that reads the schema this feature adds is red, not an adapter error. A wrong name for an
    existing table or column (`u.id` on a table keyed by username) still names something absent, so it is red here
    only when no baseline table or column has that name; on the new code SA runs the same read and catches a typo."""
    if not catalog or not text:
        return False
    names = {name for pair in _MISSING_SCHEMA.findall(text) for name in pair if name}
    return bool(names) and not names & catalog


def baseline_red_reason(text: str, catalog: set[str] | None) -> str | None:
    """Why an error on the old code is the feature's absence, not a broken adapter (owner 2026-12-03, r5): a read of
    schema the old database lacks, or a step that used a value the adapter honestly reported absent (the old API
    created no draft, so `result.article.identity` throws). Such a check is red there; on the new code the feature
    exists and the same throw is an error SA reports."""
    if missing_new_schema(text, catalog):
        return _SCHEMA_RED
    return _FEATURE_RED if text and _ABSENT_VALUE.search(text) else None


def complete_report(report: dict) -> bool:
    """A JSON report with a result for every test means Playwright finished; a non-zero exit code then comes from
    teardown (r5 P15: Node's libuv assertion at exit on Windows), not from the tests."""
    if report.get("errors") or "stats" not in report:
        return False
    cases = [case for spec in _report_specs(report.get("suites", ())) for case in spec.get("tests", ())]
    return bool(cases) and all(case.get("results") for case in cases)


def classify_report(report: dict, returncode: int, checks: list[dict], *, catalog: set[str] | None = None,
                    reasons: dict[str, str] | None = None) -> dict[str, str]:
    expected = {row["id"]: row for row in checks if row["layer"] in {"api", "data"}}
    observations = {check: set() for check in expected}
    broken, red = set(), {}
    reasons = {} if reasons is None else reasons

    def visit(suite):
        for spec in suite.get("specs", []):
            path = Path(spec.get("file", "")).name
            for case in spec["tests"]:
                for result in case["results"]:
                    if result["status"] not in {"passed", "skipped"}:
                        in_file = {check for check, row in expected.items() if path == row["ac_id"].lower() + ".acc.ts"}
                        message = " ".join(str(error.get("message", "")) for error in
                                           [result.get("error") or {}, *result.get("errors", ())] if isinstance(error, dict))
                        if reason := baseline_red_reason(message, catalog):
                            red.update(dict.fromkeys(in_file, reason))
                        else:
                            broken.update(in_file)
                    for attachment in result.get("attachments", ()):
                        if attachment["name"] != "acceptance-check":
                            continue
                        record = json.loads(base64.b64decode(attachment["body"], validate=True))
                        for check in record["ids"]:
                            row = expected[check]
                            if (row["layer"] != record["layer"] or record["status"] not in {"passed", "failed", "error"}
                                    or path != row["ac_id"].lower() + ".acc.ts"):
                                raise ValueError("An acceptance observation did not match its check")
                            status = record["status"]
                            if status == "error" and (reason := baseline_red_reason(str(record.get("detail", "")),
                                                                                       catalog)):
                                status = "failed"
                                reasons[check] = reason
                            observations[check].add(status)
        for child in suite.get("suites", []):
            visit(child)

    if report["errors"]:
        return dict.fromkeys(expected, "error")
    for suite in report["suites"]:
        visit(suite)
    if returncode and not broken and not complete_report(report):
        broken.update(expected)
    statuses = {}
    for check, results in observations.items():
        if check in broken or "error" in results:
            statuses[check] = "error"
        elif not results:
            statuses[check] = "failed" if check in red else "error"
            if check in red:
                reasons[check] = red[check]
        else:
            statuses[check] = "failed" if "failed" in results else "passed"
    return statuses


def build_full_evidence(report, code, checks, *, head, root, output, directory, relative, ux=False, phone=False):
    approved = {row["id"]: row for row in checks}
    expected = {check: row for check, row in approved.items() if not phone or row["layer"] == "web"}
    directory.mkdir(parents=True, exist_ok=True)
    checks_run = {check: [] for check in expected}
    problems = set()
    for spec in _report_specs(report["suites"]):
        file = Path(spec["file"]).name
        applicable = {check for check, row in approved.items() if file == f"{row['ac_id'].lower()}.acc.ts"}
        for test in spec["tests"]:
            for result in test["results"]:
                if result["status"] != "passed" or test.get("expectedStatus", "passed") != "passed":
                    problems.update(applicable & expected.keys())
                attachments = {row["name"]: row for row in result.get("attachments", ())}
                for item in result.get("attachments", ()):
                    if item["name"] != "acceptance-check":
                        continue
                    observed = json.loads(base64.b64decode(item["body"], validate=True))
                    layer, trial, ordinal = (observed[key] for key in ("layer", "trial", "ordinal"))
                    if (type(ordinal) is not int or ordinal < 1 or type(trial) is not int or not 1 <= trial <= 3
                            or observed["status"] not in {"passed", "failed", "error"}
                            or not observed["ids"] or len(set(observed["ids"])) != len(observed["ids"])):
                        raise ValueError("Invalid acceptance step evidence")
                    for check in observed["ids"]:
                        if check not in applicable or layer != approved[check]["layer"]:
                            raise ValueError("Acceptance step evidence names a different file or layer")
                        if check not in expected or trial > 1 and not expected[check]["timing"]:
                            continue
                        collected = checks_run[check]
                        step_id = f"{check}-S{len(collected) + 1}"
                        step = {"id": step_id, "refs": [check], "layer": layer, "title": observed["title"],
                                "trial": trial, "status": observed["status"], "attachments": {}}
                        if observed.get("detail"):
                            step["error"] = {"message": observed["detail"]}
                        formats = _ATTACHMENTS[layer] | ({"axe": _UX_ATTACHMENTS["axe"]} if ux and layer == "web" else {})
                        for kind in formats:
                            stem = f"{step_id}-{kind}"
                            raw = attachments.get(f"qa-{ordinal}-{kind}")
                            if raw is None:
                                if layer == "web" and step["status"] == "passed":
                                    step["status"] = "error"
                                continue
                            try:
                                step["attachments"][kind] = _save_attachment(
                                    raw, kind=kind, formats=formats, root=root, output=output,
                                    directory=directory, stem=stem, relative=relative,
                                )
                            except ValueError as exc:
                                # r5 P44: an empty or invalid file makes this step an error for triage, not the run.
                                step["status"] = "error"
                                step["error"] = {"message": "; ".join(
                                    filter(None, [(step.get("error") or {}).get("message"), str(exc)]))}
                                continue
                            asset = directory / (stem + formats[kind][1])
                            if not ux and kind == "screenshot":
                                label_image(asset, f"{step_id} · trial {trial}")
                            if kind == "url":
                                step["url"] = asset.read_text(encoding="utf-8")
                            if kind == "axe":
                                violations = json.loads(asset.read_bytes())["violations"]
                                if not isinstance(violations, list):
                                    raise ValueError("Acceptance axe evidence must contain a violations list")
                                step.setdefault("axe", {})["phone" if phone else "desktop"] = violations
                        collected.append(step)
    if report["errors"] or (code and not problems and not complete_report(report)):
        problems.update(expected)
    outcomes, scenarios, issues = {}, {}, []
    for check, steps in checks_run.items():
        wanted = {1, 2, 3} if expected[check]["timing"] else {1}
        attempts = []
        for trial in sorted(wanted):
            rows = [step for step in steps if step["trial"] == trial]
            states = {step["status"] for step in rows}
            status = ("error" if check in problems or not rows or "error" in states
                      else "failed" if "failed" in states else "passed")
            attempts.append({"trial": trial, "status": status, "steps": [step["id"] for step in rows],
                             "evidence": [ref for step in rows for ref in step["attachments"].values()]})
        statuses = {attempt["status"] for attempt in attempts}
        status = "error" if "error" in statuses else "failed" if "failed" in statuses else "passed"
        outcomes[check] = {"status": status, "attempts": attempts}
        scenarios[check] = {"tests": [{"id": check, "status": status, "steps": steps}]}
        if status != "passed":
            issues.append({"sc": check, "code": "SA", "detail": f"{check}: {status}"})
    diagnostics = [str(row.get("message", row))[:1600] if isinstance(row, dict) else str(row)[:1600]
                   for row in report["errors"]]
    return {"schema": "acceptance_evidence_v1", "head": head, "status": "failed" if issues else "passed",
            "checks": outcomes, "scenarios": scenarios, "issues": issues, "failed_specs": [], "diagnostics": diagnostics}


def merge_viewport_evidence(desktop, phone):
    for check, result in phone["checks"].items():
        desktop_result = desktop["checks"][check]
        desktop_result["phone_attempts"] = result["attempts"]
        desk = desktop["scenarios"][check]["tests"][0]
        mobile = phone["scenarios"][check]["tests"][0]
        identity = lambda step: (step["id"], step["title"], step["trial"])
        mobile_steps = {identity(step): step for step in mobile["steps"]}
        for step in desk["steps"]:
            if shot := mobile_steps.pop(identity(step), None):
                step["attachments"].update({f"{name}-phone": ref for name, ref in shot["attachments"].items()})
                step.setdefault("axe", {}).update(shot.get("axe", {}))
        # A phone journey may take an extra step. Keep its evidence as a separate visit.
        desk["steps"].extend({**step, "id": step["id"] + "-phone",
                              "attachments": {f"{name}-phone": ref for name, ref in step["attachments"].items()}}
                             for step in mobile_steps.values())
        status = result["status"]
        if status != "passed":
            desktop["issues"].append({"sc": check, "code": "SA", "detail": f"{check} on phone: {status}"})
        outcomes = {desktop_result["status"], status}
        desk["status"] = desktop_result["status"] = ("error" if "error" in outcomes else
                                                       "failed" if "failed" in outcomes else "passed")
    desktop["status"] = "failed" if desktop["issues"] else "passed"
    desktop["phone_scenarios"] = phone["scenarios"]
    desktop["phone_diagnostics"] = phone["diagnostics"]
    return desktop


def run_full(root, lane, checks, *, head, directory, store, run_id, verification_policy, extra_env=None):
    """Run on fresh SQ services for each viewport, staging the acceptance sources only while Playwright runs."""
    env = dict(extra_env or {})
    ux = env.get("SDLC_QA_UX") == "1"
    if ux:
        env["SDLC_QA_UX"] = "acceptance"
    desktop = _run_viewport(root, lane, checks, head=head, directory=directory / "desktop" if ux else directory,
                            store=store, run_id=run_id, policy=verification_policy, extra_env=env, ux=ux)
    if not ux or not any(row["layer"] == "web" for row in checks):
        return desktop
    phone = _run_viewport(root, lane, checks, head=head, directory=directory / "phone",
                          store=store, run_id=run_id, policy=verification_policy, extra_env=env, ux=True, phone=True)
    return merge_viewport_evidence(desktop, phone)


def _run_viewport(root, lane, checks, *, head, directory, store, run_id, policy, extra_env, ux, phone=False):
    with ExitStack() as stack:
        try:
            env = stack.enter_context(qa_session(root, store=store, run_id=run_id, verification_policy=policy))
            stage = stack.enter_context(staged_sources(root, lane, checks, full=True, phone=phone))
        except (OSError, ValueError, HarnessError, subprocess.TimeoutExpired) as exc:
            return build_full_evidence({"suites": [], "errors": [str(exc)]}, 1, checks, head=head, root=root,
                                       output=root, directory=directory, relative=store.relative, ux=ux, phone=phone)
        report = stage / "report.json"
        effective = {**env, "SDLC_QA_WEB_URL": env.get("SDLC_QA_WEB_URL") or env.get("SDLC_UX_WEB_URL", ""),
                     "SDLC_QA_API_URL": env.get("SDLC_QA_API_URL") or env.get("SDLC_UX_API_URL", ""),
                     **extra_env, "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report)}
        try:
            result = _execute(root, ["node", "node_modules/@playwright/test/cli.js", "test", "--config",
                                     str(stage / "playwright.config.ts"), "--reporter=json"], effective,
                              timeout=EVIDENCE_TIMEOUT)
            code = result.returncode
            raw = json.loads(report.read_bytes()) if report.is_file() else {"suites": [], "errors": [result.stderr[-4000:]]}
        except (OSError, ValueError, HarnessError, subprocess.TimeoutExpired) as exc:
            code, raw = 1, {"suites": [], "errors": [str(exc)]}
        return build_full_evidence(raw, code, checks, head=head, root=root,
                                   output=stage / "test-results", directory=directory, relative=store.relative,
                                   ux=ux, phone=phone)


_CATALOG = (
    "const pg = require('pg');"
    "(async () => { const client = new pg.Client({ connectionString: process.env.SDLC_ACCEPTANCE_CATALOG_URL });"
    " await client.connect();"
    " const result = await client.query(\"SELECT table_name, column_name FROM information_schema.columns"
    " WHERE table_schema = 'public'\");"
    " await client.end(); process.stdout.write(JSON.stringify(result.rows)); })()"
    ".catch(error => { console.error(String(error)); process.exit(1); });"
)


class Baseline:
    def __init__(self, root, store, run_id, policy):
        self.root, self.store, self.run_id = root, store, run_id
        self.spec = parallel_services_spec(policy.project_profile_id)
        self.stages = {spec.stage_id: spec for spec in resolve_verification_stage_specs(policy, run_id=run_id)}
        self.seed = seed_argv(policy, run_id=run_id)
        if self.spec is None or not {"database_ready", "migrate_and_seed"} <= self.stages.keys():
            raise ValueError("The pinned profile has no acceptance API/database recipe")
        ready = self.stages["database_ready"]
        self.scoped = {**dict(ready.fixed_env), **_run_scoped_env(run_id)}
        _must_run(root / ready.cwd, ready.argv, self.scoped, timeout=ready.timeout_seconds)

    @contextmanager
    def application(self):
        spec = self.spec
        admin = self.scoped["DATABASE_URL"]
        name = f"{urlsplit(admin).path.lstrip('/')}_acc_{uuid4().hex[:10]}"
        url = urlunsplit(urlsplit(admin)._replace(path=f"/{name}"))
        port, = pick_ports(self.run_id + ":acceptance", 1)
        api_url = f"http://127.0.0.1:{port}"
        migration = self.stages["migrate_and_seed"]
        env = {**self.scoped, **dict(migration.fixed_env), "DATABASE_URL": url}
        with ExitStack() as stack:
            _database(self.root, admin, "fresh", "postgres", name)
            stack.callback(_database, self.root, admin, "drop", "postgres", name)
            for argv in (migration.argv, *migration.additional_argv):
                _must_run(self.root / migration.cwd, argv, env, timeout=migration.timeout_seconds)
            log = self.store.artifact_path(self.run_id, f"acceptance_api_{uuid4().hex}.log")
            handle = stack.enter_context(log.open("wb"))
            proc = subprocess.Popen(_resolve(spec.api_argv), cwd=self.root / spec.api_cwd, stdout=handle,
                                    stderr=subprocess.STDOUT, env={**os.environ, **env, spec.api_host_env: "127.0.0.1",
                                    spec.api_port_env: str(port), spec.api_origin_env: api_url, spec.api_database_env: url})
            stack.callback(_stop, proc)
            _wait_up(api_url + spec.api_health_path, proc, log)
            yield api_url, url, env

    def typecheck(self, lane, checks):
        typecheck(self.root, lane, checks)

    def catalog(self, url):
        """Every table and column name of the baseline database, or None when it cannot be read."""
        result = _execute(self.root, ["node", "-e", _CATALOG], {"SDLC_ACCEPTANCE_CATALOG_URL": url}, timeout=120)
        try:  # Node may still exit non-zero after printing (r5 P15), so the printed rows decide.
            rows = json.loads(result.stdout)
            return {str(value) for row in rows for value in (row["table_name"], row["column_name"])} or None
        except (ValueError, TypeError, KeyError):
            return None

    def run(self, lane, checks):
        ref = f"acceptance_baseline_{uuid4().hex}.json"
        report, code, error, stderr, catalog, reasons = {}, 1, None, "", None, {}
        try:
            with self.application() as (api, admin, env), readonly_role(self.root, admin) as readonly, \
                    control_server(self.root, admin, env=env, argv=self.seed) as control, \
                    staged_sources(self.root, lane, checks) as stage:
                catalog = self.catalog(admin)
                path = stage / "report.json"
                result = _execute(self.root, ["node", "node_modules/@playwright/test/cli.js", "test", "--config",
                                              str(stage / "playwright.config.ts"), "--reporter=json"], {
                    **control, "SDLC_QA_API_URL": api, "SDLC_QA_DATABASE_URL": readonly,
                    "PLAYWRIGHT_JSON_OUTPUT_FILE": str(path),
                })
                code = result.returncode
                stderr = result.stderr[-4000:]
                report = json.loads(path.read_bytes())
                statuses = classify_report(report, code, checks, catalog=catalog, reasons=reasons)
        except (OSError, ValueError, KeyError, TypeError, HarnessError, subprocess.TimeoutExpired) as exc:
            error = str(exc)
            statuses = {row["id"]: "error" for row in checks if row["layer"] != "web"}
        artifact = self.store.write_json_artifact(self.run_id, ref, {
            "exit_code": code, "error": error, "stderr": stderr, "report": report,
            "catalog_names": sorted(catalog) if catalog else None, "schema_red": sorted(reasons),
        })
        return {check: {"status": status, "evidence_ref": self.store.relative(artifact),
                        **({"reason": reasons[check]} if check in reasons else {})}
                for check, status in statuses.items()}


@contextmanager
def baseline_session(settings, store, run_id, state):
    from .phase4 import _verification_policy_for_state

    policy = _verification_policy_for_state(state, run_id=run_id)
    canonical = settings.target_repo_path
    sha = git._commit_sha(canonical, state["acceptance_design"]["approval_commit"])
    with tempfile.TemporaryDirectory(prefix="sdlc-acceptance-") as temp:
        root = Path(temp).resolve() / "baseline"
        git._git(canonical, "worktree", "add", "--detach", str(root), sha)
        try:
            for prep in resolve_verification_preparation_specs(policy, run_id=run_id):
                if (root / prep.trigger_path).is_file():
                    _must_run(root / prep.cwd, prep.argv, dict(prep.fixed_env), timeout=prep.timeout_seconds)
            yield Baseline(root, store, run_id, policy)
        finally:
            # r5 P14: npm workspace junctions made `git worktree remove` fail ("Directory not empty") on Windows.
            unlink_directory_links(root)
            git._git(canonical, "worktree", "remove", "--force", str(root))
