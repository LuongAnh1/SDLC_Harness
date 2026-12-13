"""Cấp lệnh để người viết test chạy lại check được giao trên môi trường baseline riêng.

`repair_tool` ghi launcher và mở kênh cấp dịch vụ giới hạn theo phiên. Agent có
thể chạy chẩn đoán và nộp báo cáo gắn với đúng test và adapter đã kiểm.

    `repair_tool` → `main` xin môi trường → `_diagnose` → lưu biên nhận
        → `validate_claims` đối chiếu báo cáo với biên nhận

Token, các check được giao và dấu vân tay của đầu vào giới hạn phiên. Báo cáo
thiếu bằng chứng hoặc dùng đầu vào đã đổi bị từ chối."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import socket
from socketserver import StreamRequestHandler, TCPServer
import subprocess
import sys
import tempfile
from threading import Event, Thread

from ...core.console import utf8_console
from ...core.errors import HarnessError
from .runtime import API_FILE, _execute, _report_specs, classify_report, complete_report, staged_sources
from .self_check import case_check_ids, output_paths
from .tester_report import evidence_index, observations, validate_claims

SCRIPT = "repair_check.py"
_PORT = "SDLC_ACCEPTANCE_REPAIR_PORT"
_TOKEN = "SDLC_ACCEPTANCE_REPAIR_TOKEN"
REPORT_DIR = "SDLC_ACCEPTANCE_TESTER_REPORT_DIR"


def _copy_runner_packages(source, destination):
    """Mirror just Playwright, pg and their installed dependencies, preserving npm's nested version layout."""
    modules = source.resolve(strict=True)
    pending = [modules / "@playwright/test", modules / "pg"]
    copied = set()
    while pending:
        package = pending.pop()
        if package in copied:
            continue
        if package.resolve() != package or not package.is_relative_to(modules):
            raise ValueError("The repair runner requires installed packages inside node_modules")
        manifest = json.loads((package / "package.json").read_bytes())
        target = destination / package.relative_to(modules)
        shutil.copytree(package, target, ignore=shutil.ignore_patterns("node_modules"))
        copied.add(package)
        required = manifest.get("dependencies", {})
        optional = manifest.get("optionalDependencies", {})
        for name in set(required) | set(optional) | set(manifest.get("peerDependencies", {})):
            # Node searches the package's own node_modules, then its ancestors' node_modules.
            candidates = [directory / "node_modules" / name for directory in (package, *package.parents)
                          if directory.is_relative_to(modules) and directory.name != "node_modules"]
            dependency = next((p for p in [*candidates, modules / name] if (p / "package.json").is_file()), None)
            if dependency:
                pending.append(dependency)
            elif name in required and name not in optional:
                raise ValueError("The pinned repair runner has a missing dependency")


@contextmanager
def repair_tool(script, baseline, allowed, adapter_hash, contract_hash, *, assigned=()):
    token = secrets.token_hex(32)
    closing = Event()

    class Lease(StreamRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            try:
                request = json.loads(self.rfile.readline(512))
                if (not isinstance(request, list) or len(request) != 2 or not all(isinstance(s, str) for s in request)
                        or not secrets.compare_digest(request[0], token)
                        or (request[1] != "--all" and request[1] not in allowed)):
                    self.wfile.write(b'{"error":"Expected an approved baseline API/data check or --all"}\n')
                    return
                # Only services start here. The CLI runs the editable test under the author's permissions.
                if not modules.is_dir():
                    with tempfile.TemporaryDirectory(dir=runner) as preparing:
                        ready = Path(preparing) / "node_modules"
                        _copy_runner_packages(baseline.root / "node_modules", ready)
                        ready.rename(modules)
                with baseline.control_environment() as (env, catalog):
                    self.wfile.write(json.dumps({"env": env, "catalog": sorted(catalog or ()),
                                                 "modules": str(modules), "assigned": sorted(assigned),
                                                 "adapter": adapter_hash, "contract": contract_hash}).encode() + b"\n")
                    while not closing.is_set() and not select.select([self.request], [], [], .2)[0]:
                        pass  # EOF from the client releases this database before another check starts.
            except (ValueError, OSError, HarnessError, subprocess.TimeoutExpired):
                return

    with tempfile.TemporaryDirectory(prefix="acceptance-runner-") as runner, TCPServer(("127.0.0.1", 0), Lease) as server:
        modules = Path(runner) / "node_modules"
        source = str(Path(__file__).resolve().parents[3])
        script.write_text(f"import sys\nfrom pathlib import Path\nsys.path.insert(0, {source!r})\n"
                          "from sdlc_harness.workflows.acceptance.repair_check import main\n"
                          "raise SystemExit(main(Path(__file__).resolve().parent, sys.argv[1:]))\n", encoding="utf-8")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
        thread.start()
        try:
            yield {_PORT: str(server.server_address[1]), _TOKEN: token, REPORT_DIR: runner}
        finally:
            closing.set()
            server.shutdown()
            thread.join()
            script.unlink(missing_ok=True)


def _diagnose(lane, check, resources):
    checks = json.loads((lane / "checks.json").read_bytes())["checks"]
    selected = checks if check == "--all" else [row for row in checks if row["ac_id"] == check.split(".")[0]]
    if check != "--all" and not any(row["id"] == check and row["layer"] in {"api", "data"} for row in selected):
        raise ValueError("Expected an approved API/data check")
    for name, digest in ((API_FILE, resources["adapter"]), ("adapter.d.ts", resources["contract"])):
        if sha256((lane / name).read_bytes()).hexdigest() != digest:
            raise ValueError("The checked adapter or its contract changed")

    modules = Path(resources["modules"])
    # Include the other steps of this AC: the check may use a fixture established earlier in the case.
    with tempfile.TemporaryDirectory() as tmp, staged_sources(Path(tmp), lane, selected, standalone=True) as stage:
        report_file = stage / "report.json"
        result = _execute(stage, ["node", str(modules / "@playwright/test/cli.js"), "test", "--config",
                                  str(stage / "playwright.config.ts"), "--reporter=json"],
                          {**resources["env"], "NODE_PATH": str(modules), "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report_file)})
        if not report_file.is_file():
            raise ValueError("Playwright produced no report for the selected tests")
        report = json.loads(report_file.read_bytes())
        cases = {file.name: case_check_ids(file.read_text(encoding="utf-8-sig")) for file in stage.glob("*.acc.ts")}
        if check == "--all" and resources.get("assigned"):
            files = {name: sha256((stage / ("adapter-contract.d.ts" if name == "adapter.d.ts" else Path(name).name))
                                  .read_bytes()).hexdigest() for name in output_paths(selected)}
    if not complete_report(report):
        raise ValueError("Playwright did not complete the selected tests")
    reasons, owners, outside = {}, {}, {}
    statuses = classify_report(report, result.returncode, selected, catalog=set(resources["catalog"]),
                               reasons=reasons, owners=owners, outside=outside, case_ids=cases)
    steps = []
    error_steps = {}
    for spec in _report_specs(report["suites"]):
        for case in spec["tests"]:
            for execution in case["results"]:
                for item in execution.get("attachments", []):
                    if item.get("name") != "acceptance-check":
                        continue
                    row = json.loads(base64.b64decode(item["body"], validate=True))
                    if check == "--all" and row["status"] != "error":
                        continue
                    if check != "--all" and check not in row["ids"]:
                        continue
                    step = {"title": row["title"], "status": row["status"]}
                    if loc := row.get("testLocation"):
                        step["test_line"] = loc
                    detail = re.sub(r"\x1b\[[0-9;]*m", "", str(row.get("detail", "")))
                    if detail.startswith("Error: Missing acceptance prerequisite: "):
                        step["prerequisite"] = row["detail"].splitlines()[0][:220]
                    if matcher := re.search(r"expect\(received\)\.(\w+)", detail):
                        step["assertion"] = matcher[1]
                        for key, value in re.findall(
                            r"^(Expected|Received)(?: has value)?:\s*(true|false|undefined|null|-?\d+(?:\.\d+)?)$",
                            detail, re.MULTILINE,
                        ):
                            step[key.lower()] = value
                    if check == "--all":
                        for key in row["ids"]:
                            error_steps.setdefault(key, []).append(step)
                    else:
                        steps.append(step)
    if check == "--all":
        extra = {}
        if resources.get("assigned"):
            packet = observations(report)
            # Store only the assigned errors; the writer may still probe every approved API/data check.
            packet["errors"] = {k: v for k, v in packet["errors"].items() if k in resources["assigned"]}
            receipt = {"packet": packet, "files": files, "assigned": resources["assigned"], "adapter": resources["adapter"],
                       "checks": statuses, "error_steps": error_steps,
                       "outside": {name: issue.get("repair_owner") for name, issue in outside.items()}}
            directory = Path(os.environ[REPORT_DIR])
            (directory / "last-suite.json").write_text(json.dumps(receipt), encoding="utf-8")
            extra["setup_evidence"] = evidence_index(packet)
        return {"checks": statuses, "error_steps": error_steps, **extra,
                "skipped_web": [row["id"] for row in checks if row["layer"] == "web"],
                "outside_check_error": bool(outside)}
    return {"check": check, "status": statuses[check], "steps": steps, "repair_owner": owners.get(check),
            "test_lines": sorted(set(re.findall(r"\bac-\d+\.acc\.ts:\d+\b", reasons.get(check, "")))),
            "outside_check_error": bool(outside)}


def main(lane, argv):
    utf8_console()
    if argv in (["--evidence"], ["--report", "-"]) and os.environ.get(REPORT_DIR):
        try:
            directory = Path(os.environ[REPORT_DIR])
            receipt = json.loads((directory / "last-suite.json").read_bytes())
            if argv == ["--evidence"]:
                print(json.dumps(evidence_index(receipt["packet"]), ensure_ascii=False))
                return 0
            claims = validate_claims(json.load(sys.stdin), receipt["packet"], set(receipt["assigned"]))
            if any(sha256((lane / name).read_bytes()).hexdigest() != digest for name, digest in receipt["files"].items()):
                raise ValueError("Tests changed since the suite ran. Run --all again before submitting the report.")
            summary = {k: receipt[k] for k in ("files", "adapter")}
            unresolved = [key for key, status in receipt["checks"].items() if status == "error" and key not in claims]
            outside = receipt["outside"]
            # Keep valid findings for independent replay even if the tester must correct another check.
            (directory / "tester-report.json").write_text(json.dumps({**summary, "claims": claims}), encoding="utf-8")
            print(f"Recorded {len(claims)} checks pending verification on the new product.")
            if unresolved or outside:
                print(f"Report incomplete. Unresolved checks: {len(unresolved)}. Errors outside checks: {len(outside)}.")
                for key in unresolved:
                    details = receipt["error_steps"].get(key)
                    print(f"{key}: " + (json.dumps(details, ensure_ascii=False) if details else "No step evidence recorded."))
                for name, owner in outside.items():
                    print(f"{name}: execution error outside a check (owner: {owner or 'undetermined'}).")
                print("Inspect the remaining errors now. After test edits rerun --all and resubmit --report. "
                      "If a cause cannot be resolved, report it explicitly instead of answering DONE.")
                return 1
            print("No unresolved execution errors in the latest --all run.")
            return 0
        except FileNotFoundError:
            print("Run python repair_check.py --all on the final tests first.")
        except (ValueError, KeyError, OSError) as exc:
            print(str(exc))
        return 1
    if len(argv) != 1 or (argv[0] != "--all" and not re.fullmatch(r"AC-\d+\.\d+", argv[0])):
        print("Usage: python repair_check.py AC-n.k | --all")
        return 2
    if not os.environ.get(_PORT) or not os.environ.get(_TOKEN):
        print("Only available during a returned test repair")
        return 1
    try:
        if argv == ["--all"] and os.environ.get(REPORT_DIR):
            directory = Path(os.environ[REPORT_DIR])
            (directory / "last-suite.json").unlink(missing_ok=True)
            (directory / "tester-report.json").unlink(missing_ok=True)
        with socket.create_connection(("127.0.0.1", int(os.environ[_PORT])), timeout=300) as conn:
            conn.sendall(json.dumps([os.environ[_TOKEN], argv[0]]).encode() + b"\n")
            with conn.makefile("rb") as response:
                data = response.readline()
            if not data:
                raise ValueError("Could not prepare the disposable baseline services")
            resources = json.loads(data)
            if "error" in resources:
                raise ValueError(resources["error"])
            print(json.dumps(_diagnose(lane, argv[0], resources), ensure_ascii=False))
    except (ValueError, KeyError, OSError, HarnessError, subprocess.TimeoutExpired) as exc:
        print(str(exc) if isinstance(exc, ValueError) else "The repair check could not complete")
        return 1
    return 0
