"""Chuẩn bị môi trường và chạy bộ test nghiệm thu trên baseline hoặc bản tích hợp.

Bước 2 cần phân biệt tính năng chưa có với adapter hoặc test bị lỗi. SA cần đo
lại trên code đã tích hợp. Cả hai dùng nguồn test đã chuẩn bị trong thư mục riêng.

    Bước 2 → `baseline_session` → `Baseline.run` → `classify_report`
    SA → `run_full` → `_run_viewport` → `merge_viewport_evidence`

`staged_sources` quản lý bản test tạm. `cleanup_staged_sources` xử lý thư mục
Harness còn để lại sau gián đoạn. Workflow gọi các hàm này mới quyết định tiếp tục."""

from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager
import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import shutil
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from .. import ASSETS
from ...agents.execution import merge_queue as git
from ...agents.design.trace import route_inventory
from ...core.console import utf8_console
from ...core.errors import HarnessError
from ...profiles import read_profile_snapshot
from ...verification.policy import verification_policy_for_state, verification_stage_policy_from_snapshot
from ...verification.parallel_services import parallel_services_spec
from ...verification.registry import resolve_verification_preparation_specs, resolve_verification_stage_specs
from ...core.process import run_bounded
from ...verification.runner import run_scoped_env
from ...workspaces.manager import unlink_directory_links
from .self_check import case_check_ids, check_adapter, check_tests, output_paths
from ..execution.qa.evidence import _ATTACHMENTS, _UX_ATTACHMENTS, _report_specs, _save_attachment, label_image
from ..execution.qa.control import control_server, seed_argv
from ..execution.qa.copies import _database, _resolve, _stop, _wait_up, pick_ports
from ..execution.qa.runtime import EVIDENCE_TIMEOUT, _BROWSER_SLOT, qa_session, readonly_role

API_FILE = "adapter/api.ts"
WEB_FILE = "adapter/web.ts"
BASELINE_ROOT = "SDLC_ACCEPTANCE_BASELINE_ROOT"
API_ORIGIN = "SDLC_ACCEPTANCE_API_URL"
_FIXTURE = ASSETS / "acceptance_baseline.ts.txt"
_STAGE_NAME = re.compile(r"acceptance-[0-9a-f]{8}")
_STAGE_OWNER = ".sdlc-acceptance-stage.json"


def process_alive(pid: int | None) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied is not evidence of exit.
        try:
            code = ctypes.c_ulong()
            return not kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def _record_stage_owner(path: Path, worker_pid: int | None = None) -> None:
    marker = path / _STAGE_OWNER
    temp = marker.with_suffix(".tmp")
    temp.write_text(json.dumps({"stage": path.name, "owner_pid": os.getpid(), "worker_pid": worker_pid}), encoding="utf-8")
    temp.replace(marker)


def _is_stage_path(path: Path, root: Path) -> bool:
    return path.parent == root and not path.is_symlink() and path.resolve() == path


def cleanup_staged_sources(baseline: Path) -> None:
    """Recover Harness-owned stages left after an interruption while holding the execution lock."""
    root = baseline.resolve(strict=True)
    for path in root.iterdir():
        if not _STAGE_NAME.fullmatch(path.name) or not path.is_dir() or not _is_stage_path(path, root):
            continue
        marker = path / _STAGE_OWNER
        if marker.is_symlink() or not marker.is_file():
            continue
        try:
            owner = json.loads(marker.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(owner, dict) or owner.get("stage") != path.name:
            continue
        pid, worker = owner.get("owner_pid"), owner.get("worker_pid")
        if type(pid) is not int or pid <= 0 or (worker is not None and (type(worker) is not int or worker <= 0)):
            continue
        if git._git(root, "ls-files", "--", path.name).stdout:
            continue
        if process_alive(pid) or process_alive(worker):
            raise HarnessError("acceptance_staging_active", f"Acceptance staging is still in use: {path}")
        if _is_stage_path(path, root):
            shutil.rmtree(path)


def _execute(root, argv, env, *, timeout=300, stage=None):
    options = {} if stage is None else {"on_start": lambda pid: _record_stage_owner(stage, pid)}
    return run_bounded([*_resolve(tuple(argv[:1])), *argv[1:]], cwd=str(root), timeout=timeout,
                        env={**os.environ, "npm_config_offline": "true", **env}, **options)


def _must_run(root, argv, env, *, timeout=300, stage=None):
    result = _execute(root, argv, env, timeout=timeout, stage=stage)
    if result.returncode:
        raise ValueError(f"{' '.join(argv)}: {(result.stderr or result.stdout)[-1600:]}")


@contextmanager
def _removed(path: Path):
    root = path.parent
    try:
        yield path
    finally:
        if _is_stage_path(path, root):
            shutil.rmtree(path, ignore_errors=True)


@contextmanager
def staged_sources(baseline: Path, lane: Path, checks: list[dict], *, full: bool = False, phone: bool = False,
                   standalone: bool = False):
    """Use the baseline's installed packages, copying only the acceptance sources into an isolated suite."""
    # r5 P40: on Windows tempfile retries every PermissionError as a name clash (about 238,000 tries), so an agent
    # sandbox that may not write in the checkout spun a CPU core for many minutes. One mkdir fails at once instead.
    path = baseline.resolve(strict=True) / f"acceptance-{uuid4().hex[:8]}"
    path.mkdir()
    with _removed(path):
        _record_stage_owner(path)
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
            fixture_file = ASSETS / "acceptance_full.ts.txt"
            (path / "web-transport.ts").write_text('export { browserPage, reseed } from "./harness";\n', encoding="utf-8")
            # Older web adapters may import browserPage from transport; the adapter check limits the available names.
            transport = 'export { requestApi, readData, browserPage, reseed } from "./harness";\n'
        else:
            bridge = 'import { traced } from "./baseline-trace";\nexport const app = traced(checked as AcceptanceApp);\n'
            fixture_file = _FIXTURE
            transport = 'export { requestApi, readData, reseed } from "./harness";\n'
        (path / "adapter.ts").write_text(api + bridge, encoding="utf-8")
        (path / "baseline-trace.ts").write_bytes((ASSETS / "acceptance_trace.ts.txt").read_bytes())
        (path / "transport.ts").write_text(transport, encoding="utf-8")
        (path / "harness.ts").write_bytes(fixture_file.read_bytes())
        if full:
            (path / "api-fixture.ts").write_bytes(_FIXTURE.read_bytes())
        fixture = ASSETS / "hoc_qa_fixture.ts.txt"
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
        origins = (
            # r5 P45: as SQ's QA config, the app origins come from the repository's own Playwright config (the services
            # the Harness started) unless the Harness passes them; the SA evidence run had neither and every URL failed.
            'import base from "../playwright.config";\n'
            'const servers = Array.isArray(base.webServer) ? base.webServer : [base.webServer];\n'
            'const origin = (name: string) => {\n'
            '  const url = servers.find((server) => server?.name === name)?.url;\n'
            '  return url ? new URL(url).origin : "";\n};\n'
            'process.env.SDLC_QA_API_URL ||= origin("api");\n'
            'process.env.SDLC_QA_WEB_URL ||= String(base.use?.baseURL ?? "") || origin("web");\n'
        )
        (path / "playwright.config.ts").write_text(
            ("" if standalone else origins) +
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
        _must_run(baseline, ["node", str(baseline / "node_modules/typescript/bin/tsc"), "-p", str(path / "tsconfig.json")], {},
                  stage=path)


def prepare_blind_compiler(root: Path, modules: Path) -> None:
    """Keep only the compiler and its library types from the pinned install, outside the author's repo."""
    if modules.is_dir():
        return
    modules.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=modules.parent) as tmp:
        staged = Path(tmp) / "node_modules"
        for package in ("typescript", "@playwright/test", "playwright", "playwright-core"):
            src = root / "node_modules" / package
            if package == "typescript":
                shutil.copytree(src, staged / package)
            else:
                for declaration in [src / "package.json", *src.rglob("*.d.ts")]:
                    dest = staged / package / declaration.relative_to(src)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(declaration, dest)
        staged.rename(modules)


def typecheck_blind_tests(lane: Path, checks: list[dict], modules: Path) -> None:
    with tempfile.TemporaryDirectory(prefix=".blind-typecheck-", dir=lane) as tmp:
        root = Path(tmp)
        for path in output_paths(checks) - {"adapter.d.ts"}:
            (root / Path(path).name).write_bytes((lane / path).read_bytes())
        shutil.copyfile(lane / "adapter.d.ts", root / "adapter.d.ts")
        (root / "harness.d.ts").write_text(
            'export { test, expect } from "@playwright/test";\n'
            'export function qaStep<T>(ids: string[], layer: "api" | "web" | "data", title: string, '
            'fn: () => T | Promise<T>): Promise<T | undefined>;\n'
            'export function requireValue<T>(value: T | null | undefined, prerequisite: string): T;\n'
            'export function uniqueName(prefix: string): string;\nexport function reseed(): Promise<void>;\n',
            encoding="utf-8")
        (root / "tsconfig.json").write_text(json.dumps({"compilerOptions": {
            "strict": True, "noEmit": True, "skipLibCheck": True, "target": "ES2022", "module": "ESNext",
            "moduleResolution": "Bundler", "types": [], "paths": {
                "@playwright/test": [(modules / "@playwright/test/index.d.ts").as_posix()]},
        }}), encoding="utf-8")
        _must_run(root, ["node", str(modules / "typescript/bin/tsc"), "-p", "."], {})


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


def adapter_action(lane: Path, argv: list[str]) -> int:
    """Call one declared API/data action with its real transport in the agent's sandbox."""
    utf8_console()
    try:
        if len(argv) != 2:
            raise ValueError("Use python adapter_action.py ACTION JSON_ARRAY (or - for JSON on stdin)")
        name, raw = argv
        checks = json.loads((lane / "checks.json").read_bytes())["checks"]
        if name not in check_tests(lane, checks, check_scope=False):
            raise ValueError("Expected an API/data action used by the accepted tests")
        args = json.loads(sys.stdin.read() if raw == "-" else raw)
        if not isinstance(args, list):
            raise ValueError("Action arguments must be a JSON array")
        origin = os.environ.get(API_ORIGIN, "")
        if urlsplit(origin).hostname != "127.0.0.1":
            raise ValueError("The isolated baseline API is unavailable")
        modules = Path(os.environ[BASELINE_ROOT]) / "node_modules"
        with tempfile.TemporaryDirectory() as tmp, staged_sources(Path(tmp), lane, [], standalone=True) as stage:
            shutil.copyfile((ASSETS / "acceptance_action_transport.ts.txt"), stage / "transport.ts")
            (stage / "action.acc.ts").write_text(
                'import { test } from "@playwright/test";\nimport { writeFileSync } from "node:fs";\n'
                'import { api } from "./adapter/api";\nimport { http, printable } from "./transport";\n'
                'test("inspect action", async () => {\n'
                '  const [action, args] = JSON.parse(process.env.SDLC_ACTION_INPUT!);\n'
                '  const result: Record<string, unknown> = {action, http};\n'
                '  try { result.returned = printable(await api[action](...args)); }\n'
                '  catch (error) { result.error = printable(error instanceof Error ? error.message : String(error)); }\n'
                '  writeFileSync(process.env.SDLC_ACTION_OUTPUT!, JSON.stringify(result));\n});\n', encoding="utf-8")
            out = stage / "action.json"
            result = _execute(stage, ["node", str(modules / "@playwright/test/cli.js"), "test", "--config",
                                      str(stage / "playwright.config.ts"), "--reporter=line"],
                              {"NODE_PATH": str(modules), "SDLC_QA_API_URL": origin,
                               "SDLC_ACTION_INPUT": json.dumps([name, args]), "SDLC_ACTION_OUTPUT": str(out)})
            if result.returncode or not out.is_file():
                raise ValueError("The action could not run. Check that adapter/api.ts loads with adapter_check.py.")
            observed = json.loads(out.read_bytes())
        print(json.dumps(observed, ensure_ascii=False))
        return int("error" in observed)
    except (ValueError, KeyError, OSError, HarnessError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1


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
                    reasons: dict[str, str] | None = None, owners: dict[str, str] | None = None,
                    outside: dict[str, dict] | None = None, case_ids: dict | None = None) -> dict[str, str]:
    expected = {row["id"]: row for row in checks if row["layer"] in {"api", "data"}}
    observations = {check: set() for check in expected}
    interruptions = {}
    reasons = {} if reasons is None else reasons
    owners = {} if owners is None else owners
    outside = {} if outside is None else outside

    def visit(suite):
        for spec in suite.get("specs", []):
            path = Path(spec.get("file", "")).name
            for case in spec["tests"]:
                for result in case["results"]:
                    if result["status"] not in {"passed", "skipped"}:
                        err = result.get("error") or next(iter(result.get("errors", ())), {})
                        location = err.get("location") or result.get("errorLocation") or {}
                        source = str(location.get("file", "")).replace("\\", "/")
                        test_owned = source.split("/")[-1] == path
                        where = f"{source.split('/')[-1]}:{location.get('line', '?')}" if source else path
                        detail = str(err.get("message") or result["status"]).splitlines()[0][:240]
                        scope = (case_ids or {}).get(path, {}).get(spec.get("line"))
                        interruptions.setdefault(path, []).append((test_owned, f"{where}: {detail}", scope))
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
                            detail = str(record.get("detail", ""))
                            if (status == "error" and "actions" in record and record.get("adapterLocation")
                                    and not missing_new_schema(detail, catalog)):
                                reasons[check], owners[check] = f"{record['adapterLocation']}: {detail[:240]}", "adapter"
                            elif (status == "error" and "actions" in record and not record.get("adapterLocation")
                                    and not missing_new_schema(detail, catalog)):
                                if owners.get(check) != "adapter":
                                    reasons[check], owners[check] = detail, "diagnosis"
                            elif status == "error" and "actions" in record and missing_new_schema(detail, catalog):
                                status = "failed"
                                reasons[check] = _SCHEMA_RED
                            elif status == "error" and detail.startswith("Error: Missing acceptance prerequisite: "):
                                reasons[check], owners[check] = detail, "test"
                            elif status == "error" and record.get("testLocation"):
                                reasons[check], owners[check] = f"{record['testLocation']}: {detail[:240]}", "test"
                            elif status == "error" and record.get("adapterLocation") and not missing_new_schema(detail, catalog):
                                reasons[check], owners[check] = f"{record['adapterLocation']}: {detail[:240]}", "adapter"
                            elif status == "error" and (reason := baseline_red_reason(detail, catalog)):
                                status = "failed"
                                reasons[check] = reason
                            observations[check].add(status)
        for child in suite.get("suites", []):
            visit(child)

    if report["errors"]:
        return dict.fromkeys(expected, "error")
    for suite in report["suites"]:
        visit(suite)
    if returncode and not complete_report(report):
        return dict.fromkeys(expected, "error")
    statuses = {}
    for check, results in observations.items():
        if "error" in results:
            statuses[check] = "error"
        elif not results:
            statuses[check] = "error"
            path = expected[check]["ac_id"].lower() + ".acc.ts"
            problems = [(test_owned, msg) for test_owned, msg, scope in interruptions.get(path, ())
                        if scope is None or check in scope]
            reasons[check] = "No check evidence. " + (" | ".join(dict.fromkeys(msg for _, msg in problems))
                                                      or f"No observation recorded in {path}")
            if not problems or any(test_owned for test_owned, _ in problems):
                owners[check] = "test"
        else:
            statuses[check] = "failed" if "failed" in results else "passed"
    for path, problems in interruptions.items():
        applicable = [key for key, row in expected.items() if row["ac_id"].lower() + ".acc.ts" == path]
        unexplained = [(owner, msg) for owner, msg, scope in problems
                       if all(observations[key] for key in applicable if scope is None or key in scope)]
        if unexplained:
            # Keep recorded outcomes intact. A separate test/setup crash still vetoes the control.
            outside[path] = {"reason": " | ".join(dict.fromkeys(msg for _, msg in unexplained)),
                             "repair_owner": "test" if any(test_owned for test_owned, _ in unexplained) else "adapter"}
    return statuses


def build_full_evidence(report, code, checks, *, head, root, output, directory, relative, ux=False, phone=False):
    approved = {row["id"]: row for row in checks}
    expected = {check: row for check, row in approved.items() if not phone or row["layer"] == "web"}
    checks_by_file = {}
    for check, row in approved.items():
        checks_by_file.setdefault(f"{row['ac_id'].lower()}.acc.ts", set()).add(check)
    directory.mkdir(parents=True, exist_ok=True)
    checks_run = {check: [] for check in expected}
    problems, failed_specs = set(), set()
    for spec in _report_specs(report["suites"]):
        file = Path(spec["file"]).name
        applicable = checks_by_file.get(file, set())
        for test in spec["tests"]:
            for result in test["results"]:
                if test.get("expectedStatus", "passed") != "passed":
                    problems.update(applicable & expected.keys())
                elif result["status"] != "passed":
                    failed_specs.add(file)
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
    diagnostics = [str(row.get("message", row))[:1600] if isinstance(row, dict) else str(row)[:1600]
                   for row in report["errors"]]
    if report["errors"] or (code and not (problems or failed_specs) and not complete_report(report)):
        problems.update(expected)
    wanted = {check: {1, 2, 3} if row["timing"] else {1} for check, row in expected.items()}
    complete_passes = {
        check for check, steps in checks_run.items()
        if check not in problems and all(step["status"] == "passed" for step in steps)
        and wanted[check] <= {step["trial"] for step in steps}
    }
    for file in sorted(failed_specs):
        applicable = checks_by_file.get(file, set()) & expected.keys()
        # Missing or non-passing checks already account for the file failure. A failure outside the recorded
        # checks is inconclusive even if all of its steps appeared to pass.
        if applicable <= complete_passes:
            problems.update(applicable or expected)
            diagnostics.append(f"{file}: Playwright failed outside the recorded checks")
    outcomes, scenarios, issues = {}, {}, []
    for check, steps in checks_run.items():
        attempts = []
        for trial in sorted(wanted[check]):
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
    return {"schema": "acceptance_evidence_v1", "head": head, "status": "failed" if issues else "passed",
            "checks": outcomes, "scenarios": scenarios, "issues": issues, "failed_specs": sorted(failed_specs),
            "diagnostics": diagnostics}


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
    if reports := phone.get("playwright_report_refs"):
        desktop.setdefault("playwright_report_refs", {}).update(reports)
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
            directory.mkdir(parents=True, exist_ok=True)
            env = stack.enter_context(qa_session(root, store=store, run_id=run_id, verification_policy=policy))
            stage = stack.enter_context(staged_sources(root, lane, checks, full=True, phone=phone))
        except (OSError, ValueError, HarnessError, subprocess.TimeoutExpired) as exc:
            return build_full_evidence({"suites": [], "errors": [str(exc)]}, 1, checks, head=head, root=root,
                                       output=root, directory=directory, relative=store.relative, ux=ux, phone=phone)
        report = directory.resolve() / f"playwright-report-{stage.name}.json"
        effective = {**env, "SDLC_QA_WEB_URL": env.get("SDLC_QA_WEB_URL") or env.get("SDLC_UX_WEB_URL", ""),
                     "SDLC_QA_API_URL": env.get("SDLC_QA_API_URL") or env.get("SDLC_UX_API_URL", ""),
                     **extra_env, "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report)}
        try:
            result = _execute(root, ["node", "node_modules/@playwright/test/cli.js", "test", "--config",
                                     str(stage / "playwright.config.ts"), "--reporter=json"], effective,
                              timeout=EVIDENCE_TIMEOUT, stage=stage)
            code = result.returncode
            raw = json.loads(report.read_bytes()) if report.is_file() else {"suites": [], "errors": [result.stderr[-4000:]]}
        except (OSError, ValueError, HarnessError, subprocess.TimeoutExpired) as exc:
            code, raw = 1, {"suites": [], "errors": [str(exc)]}
        evidence = build_full_evidence(raw, code, checks, head=head, root=root,
                                       output=stage / "test-results", directory=directory, relative=store.relative,
                                       ux=ux, phone=phone)
        if report.is_file():
            evidence["playwright_report_refs"] = {"phone" if phone else "desktop": store.relative(report)}
        return evidence


_DATABASE_ROWS = (
    "const pg = require('pg');"
    "(async () => { const client = new pg.Client({ connectionString: process.env.SDLC_ACCEPTANCE_CATALOG_URL });"
    " await client.connect();"
    " try { const result = await client.query(process.argv[1]);"
    " process.stdout.write(JSON.stringify(result.rows)); } finally { await client.end(); } })()"
    ".catch(error => { console.error(String(error)); process.exit(1); });"
)
_COLUMNS_SQL = """
SELECT table_name, column_name FROM information_schema.columns
WHERE table_schema = 'public' ORDER BY table_name, ordinal_position
"""
_KEYS_SQL = """
SELECT source.relname AS table_name, con.conname AS name,
       CASE con.contype WHEN 'p' THEN 'primary' ELSE 'foreign' END AS key_type,
       ARRAY(SELECT a.attname::text FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, position)
             JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
             ORDER BY k.position) AS columns,
       target_ns.nspname AS referenced_schema, target.relname AS referenced_table,
       ARRAY(SELECT a.attname::text FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, position)
             JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
             ORDER BY k.position) AS referenced_columns
FROM pg_constraint con
JOIN pg_class source ON source.oid = con.conrelid
JOIN pg_namespace source_ns ON source_ns.oid = source.relnamespace
LEFT JOIN pg_class target ON target.oid = con.confrelid
LEFT JOIN pg_namespace target_ns ON target_ns.oid = target.relnamespace
WHERE source_ns.nspname = 'public' AND con.contype IN ('p', 'f')
ORDER BY source.relname, con.contype, con.conname
"""
# Only project-profile fixture fields are exported, and only from a freshly seeded copy.
_SEED_ACCOUNTS = {"typescript_fullstack_v1": ("User", ("username", "email"))}


class Baseline:
    def __init__(self, root, store, run_id, policy, *, database_running=False):
        self.root, self.store, self.run_id = root, store, run_id
        self.spec = parallel_services_spec(policy.project_profile_id)
        self.stages = {spec.stage_id: spec for spec in resolve_verification_stage_specs(policy, run_id=run_id)}
        self.seed = seed_argv(policy, run_id=run_id)
        if self.spec is None or not {"database_ready", "migrate_and_seed"} <= self.stages.keys():
            raise ValueError("The pinned profile has no acceptance API/database recipe")
        ready = self.stages["database_ready"]
        self.scoped = {**dict(ready.fixed_env), **run_scoped_env(run_id)}
        if not database_running:
            _must_run(root / ready.cwd, ready.argv, self.scoped, timeout=ready.timeout_seconds)

    @contextmanager
    def database(self):
        admin = self.scoped["DATABASE_URL"]
        name = f"{urlsplit(admin).path.lstrip('/')}_acc_{uuid4().hex[:10]}"
        url = urlunsplit(urlsplit(admin)._replace(path=f"/{name}"))
        migration = self.stages["migrate_and_seed"]
        env = {**self.scoped, **dict(migration.fixed_env), "DATABASE_URL": url}
        with ExitStack() as stack:
            _database(self.root, admin, "fresh", "postgres", name)
            stack.callback(_database, self.root, admin, "drop", "postgres", name)
            for argv in (migration.argv, *migration.additional_argv):
                _must_run(self.root / migration.cwd, argv, env, timeout=migration.timeout_seconds)
            yield url, env

    @contextmanager
    def application(self, *, artifact_prefix="acceptance"):
        spec = self.spec
        with self.database() as (url, env), ExitStack() as stack:
            port, = pick_ports(self.run_id + ":acceptance", 1)
            api_url = f"http://127.0.0.1:{port}"
            log = self.store.artifact_path(self.run_id, f"{artifact_prefix}_api_{uuid4().hex}.log")
            handle = stack.enter_context(log.open("wb"))
            proc = subprocess.Popen(_resolve(spec.api_argv), cwd=self.root / spec.api_cwd, stdout=handle,
                                    stderr=subprocess.STDOUT, env={**os.environ, **env, spec.api_host_env: "127.0.0.1",
                                    spec.api_port_env: str(port), spec.api_origin_env: api_url, spec.api_database_env: url})
            stack.callback(_stop, proc)
            _wait_up(api_url + spec.api_health_path, proc, log)
            yield api_url, url, env

    def typecheck(self, lane, checks):
        typecheck(self.root, lane, checks)

    def _database_rows(self, url, query):
        result = _execute(self.root, ["node", "-e", _DATABASE_ROWS, query],
                          {"SDLC_ACCEPTANCE_CATALOG_URL": url}, timeout=120)
        try:  # The rows decide even if Node exits non-zero at shutdown (r5 P15).
            rows = json.loads(result.stdout)
        except ValueError as exc:
            raise ValueError("Could not read acceptance facts from the baseline database") from exc
        if not isinstance(rows, list):
            raise ValueError("Expected a list of rows from the baseline database")
        return rows

    def catalog(self, url):
        """Every table and column name of the baseline database, or None when it cannot be read."""
        try:
            rows = self._database_rows(url, _COLUMNS_SQL)
            return {str(value) for row in rows for value in (row["table_name"], row["column_name"])} or None
        except (ValueError, TypeError, KeyError):
            return None

    @contextmanager
    def control_environment(self):
        with self.application() as (api, admin, env), readonly_role(self.root, admin) as readonly, \
                control_server(self.root, admin, env=env, argv=self.seed) as control:
            yield {**control, "SDLC_QA_API_URL": api, "SDLC_QA_DATABASE_URL": readonly}, self.catalog(admin)

    def run(self, lane, checks):
        ref = f"acceptance_baseline_{uuid4().hex}.json"
        report, code, error, stderr, catalog, reasons, owners, outside = {}, 1, None, "", None, {}, {}, {}
        try:
            with self.control_environment() as (control, catalog), \
                    staged_sources(self.root, lane, checks) as stage:
                path = stage / "report.json"
                result = _execute(self.root, ["node", "node_modules/@playwright/test/cli.js", "test", "--config",
                                              str(stage / "playwright.config.ts"), "--reporter=json"], {
                    **control,
                    "PLAYWRIGHT_JSON_OUTPUT_FILE": str(path),
                }, stage=stage)
                code = result.returncode
                stderr = result.stderr[-4000:]
                report = json.loads(path.read_bytes())
                cases = {file.name: case_check_ids(file.read_text(encoding="utf-8-sig")) for file in stage.glob("*.acc.ts")}
                statuses = classify_report(report, code, checks, catalog=catalog, reasons=reasons, owners=owners,
                                           outside=outside, case_ids=cases)
        except (OSError, ValueError, KeyError, TypeError, HarnessError, subprocess.TimeoutExpired) as exc:
            error = str(exc)
            statuses = {row["id"]: "error" for row in checks if row["layer"] != "web"}
        artifact = self.store.write_json_artifact(self.run_id, ref, {
            "exit_code": code, "error": error, "stderr": stderr, "report": report,
            "catalog_names": sorted(catalog) if catalog else None, "outside_check_errors": outside,
            "schema_red": sorted(key for key, reason in reasons.items() if reason in {_FEATURE_RED, _SCHEMA_RED}),
        })
        outcomes = {check: {"status": status, "evidence_ref": self.store.relative(artifact),
                        **({"repair_owner": owners[check]} if check in owners else {}),
                        **({"reason": reasons[check]} if check in reasons else {})}
                for check, status in statuses.items()}
        for path, issue in outside.items():
            anchor = next((row["id"] for row in checks if row["id"] in outcomes
                           and row["ac_id"].lower() + ".acc.ts" == path), next(iter(outcomes), None))
            if anchor is None:
                raise ValueError(f"Baseline failed outside recorded checks: {path}. See {self.store.relative(artifact)}")
            outcomes[anchor].setdefault("outside_errors", []).append(issue)
        return outcomes


@contextmanager
def _baseline_worktree(canonical, sha, policy, run_id):
    sha = git._commit_sha(canonical, sha)
    with tempfile.TemporaryDirectory(prefix="sdlc-acceptance-") as temp:
        root = Path(temp).resolve() / "baseline"
        git._git(canonical, "worktree", "add", "--detach", str(root), sha)
        try:
            for prep in resolve_verification_preparation_specs(policy, run_id=run_id):
                if (root / prep.trigger_path).is_file():
                    _must_run(root / prep.cwd, prep.argv, dict(prep.fixed_env), timeout=prep.timeout_seconds)
            yield root
        finally:
            # r5 P14: npm workspace junctions made `git worktree remove` fail ("Directory not empty") on Windows.
            unlink_directory_links(root)
            git._git(canonical, "worktree", "remove", "--force", str(root))


@contextmanager
def baseline_session(settings, store, run_id, state):
    policy = verification_policy_for_state(state, run_id=run_id)
    with _baseline_worktree(settings.target_repo_path, state["acceptance_design"]["approval_commit"], policy, run_id) as root:
        yield Baseline(root, store, run_id, policy)


def collect_baseline_facts(settings, store, run_id, state, base_sha):
    snapshot = read_profile_snapshot(state, run_id=run_id)
    if snapshot is None or snapshot.base_sha != base_sha:
        raise ValueError("Acceptance baseline commit does not match the pinned project profile")
    policy = verification_stage_policy_from_snapshot(snapshot, run_id=run_id)
    tables = {}
    seed_accounts = []
    with _baseline_worktree(settings.target_repo_path, base_sha, policy, run_id) as root:
        prepare_blind_compiler(root, store.run_dir(run_id) / "acceptance-tools" / "node_modules")
        routes = route_inventory(root, dict(snapshot.resolved_component_roots or ()))
        baseline = Baseline(root, store, run_id, policy)
        with baseline.database() as (url, _):
            for row in baseline._database_rows(url, _COLUMNS_SQL):
                tables.setdefault(row["table_name"], []).append(row["column_name"])
            keys = baseline._database_rows(url, _KEYS_SQL)
            fixture = _SEED_ACCOUNTS.get(snapshot.project_profile_id)
            if fixture:
                table, fields = fixture
                if set(fields) <= set(tables.get(table, ())):
                    columns = ", ".join(f'"{field}"' for field in fields)
                    seed_accounts = baseline._database_rows(url, f'SELECT {columns} FROM "public"."{table}" ORDER BY {columns}')
    return {"schema": "acceptance_baseline_facts_v1", "base_sha": base_sha, "tables": tables,
            "keys": keys, "seed_accounts": seed_accounts, "routes": routes}
