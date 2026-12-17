"""Chạy luồng viết và khóa bộ test nghiệm thu độc lập với quá trình lập trình.

Workflow ghim Requirement, nhận Design sau khi owner duyệt và giữ repo riêng theo run.
Journal ghi các bước đã xong để có thể tiếp tục hoặc khởi động lại một bước có lý do.

    `pin_lane` → `spawn_lane` → `run_lane` → `_Lane.run`
        → `_draft_checks` viết check → `_draft_tests` viết test khi chưa xem code
        → `_run_adapter` kiểm trên baseline → `_lock_and_commit` → `waiting_sa`

Mỗi bước kiểm phạm vi file, review và commit đã ghi. Lỗi chặn được lưu với bằng
chứng. Lệnh khởi động lại cất phần bị thay thế vào audit trước khi chạy lại."""

from __future__ import annotations

from contextlib import ExitStack
from hashlib import sha256
from itertools import count
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic

from ..execution.engine import merge_queue as git
from ...core.config import Settings
from ...core.errors import HarnessError
from ...events import event_scope, update_current_state
from ...workers.codex import CodexWorker
from ...workers.command_rules import names_path
from ...storage import RuntimeActionLock, RuntimeStore
from ...storage.runtime import utc_now_iso
from .checks import AC_ID, append_only, parse_check_draft
from .repair_check import REPORT_DIR, SCRIPT as REPAIR_CHECK, repair_tool
from .tester_report import observations, validate_claims
from .runtime import (
    API_FILE, API_ORIGIN, BASELINE_ROOT, baseline_session, classify_report, collect_baseline_facts, complete_report, process_alive,
    typecheck_blind_tests,
)
from .self_check import CHECK_INPUT, check_api_adapter, check_tests, output_paths, parse_review_answer, review_command

_FILES = ("requirement.md", "checks.md", "checks.json", "addendum.md")
_WRITABLE = frozenset({"checks.md", "addendum.md"})
_SELF_CHECK = "self_check.py"
_DESIGN = "approved-design.md"
_ADAPTER_CHECK, _PROBE = "adapter_check.py", "adapter_probe.py"
_ACTION_PROBE = "adapter_action.py"
_EVIDENCE = "baseline-evidence.json"
_FACTS = "baseline-facts.json"
_LOCAL = ("journal.jsonl", "status.json", "lane.log", _SELF_CHECK, _DESIGN, _ADAPTER_CHECK, _PROBE, _EVIDENCE,
          _FACTS, CHECK_INPUT, REPAIR_CHECK, _ACTION_PROBE, "review-checks.json", "review-evidence.json", "review_check.py")
_COMMITS = ("Acceptance step 0: approved AC checks", "Acceptance step 1: tests from checks",
            "Acceptance step 2: API adapter")
_TIMING_STEP_RULE = (
    "For a [timing] check, run the concurrent actions inside one qaStep callback, for example with Promise.all. "
    "Await that qaStep before starting the next one. Never run multiple qaStep calls in parallel. "
)
_STEP_INPUT_RULE = (
    "When a successful API response is itself required by the check, assert its documented success status before "
    "inspecting the payload. For setup-only actions guard the required value so the blocked check stays observable. "
    "Put all app calls (including setup), assertions and prerequisite guards inside the literal qaStep callback "
    "for their layer. Mark every browser action with @web in its adapter.d.ts doc comment. "
    "Use independent setup where possible. A failed or skipped qaStep returns undefined, including all baseline web "
    "steps. Never make an API/data check depend on web. When a dependency is unavoidable, inside the dependent "
    "callback use requireValue(previous?.field, 'AC-n.k: required field') from './harness'. It returns the "
    "non-null value or records the missing prerequisite and lets later callbacks run. Never fabricate a fallback, "
    "silently skip the check, or use a non-null assertion to disguise an absent prerequisite. "
)


def lane_root(store: RuntimeStore, run_id: str) -> Path:
    root = store.run_dir(run_id) / "acceptance"
    if root.resolve() != root or root.is_symlink():
        raise ValueError("Acceptance storage must stay inside the run")
    return root


def _lane_file(root: Path, name: str) -> Path:
    path = root / name
    if path.resolve() != path or path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Unsafe acceptance file: {name}")
    return path


def _input_path(store: RuntimeStore, run_id: str, ref: str) -> Path:
    path = (store.repo_root / ref).resolve()
    if not path.is_relative_to(store.run_dir(run_id) / "artifacts") or not path.is_file():
        raise ValueError("An approved acceptance input is missing or outside the run artifacts")
    return path


def pin_lane(settings: Settings, store: RuntimeStore, run_id: str, approved: dict, *, base_sha: str | None = None) -> dict:
    return {
        "target": 3,
        "model": settings.acceptance_codex_model,
        "effort": settings.acceptance_codex_effort,
        "reviewer_model": settings.acceptance_reviewer_model,
        "reviewer_effort": settings.acceptance_reviewer_effort,
        "turn_timeout": settings.acceptance_turn_timeout,
        "independence_paths": [str(settings.target_repo_path), str(settings.target_worktree_root)],
        **({"baseline_facts_commit": base_sha} if base_sha else {}),
        "inputs": {key: {"ref": approved[key], "sha256": sha256(_input_path(store, run_id, approved[key]).read_bytes()).hexdigest()}
                   for key in ("requirement_markdown", "requirement_trace")},
    }


def lane_state(status: str, *, step: int = 0, pid: int | None = None, last_error: dict | None = None) -> dict:
    return {"status": status, "step": step, "pid": pid, "last_error": last_error}


def spawn_lane(store: RuntimeStore, run_id: str) -> int:
    root = lane_root(store, run_id)
    root.mkdir(parents=True, exist_ok=True)
    # A hidden console, not DETACHED_PROCESS: without one every child command opened its own console window and
    # closing one killed the Codex turn with STATUS_CONTROL_C_EXIT (r5 2026-12-03).
    detach = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
              if os.name == "nt" else {"start_new_session": True})
    with _lane_file(root, "lane.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "sdlc_harness.cli", "acceptance-lane", "--run-id", run_id,
             "--runtime-root", str(store.runtime_root)],
            cwd=store.repo_root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **detach,
        )
    return process.pid


def pin_design_input(store: RuntimeStore, state: dict, approval_commit: str) -> None:
    if (state.get("acceptance_lane_config") or {}).get("target", 0) < 2:
        return
    ref = state["approved_artifacts"]["design_markdown"]
    path = _input_path(store, state["run_id"], ref)
    state["acceptance_design"] = {"ref": ref, "sha256": sha256(path.read_bytes()).hexdigest(),
                                  "approval_commit": approval_commit}


def start_design_lane(store: RuntimeStore, state: dict) -> None:
    if not state.get("acceptance_design"):
        return
    progress = lane_visibility(store, state).get("acceptance_lane", {})
    if progress.get("status") in {"completed", "blocked", "waiting_sa"} or process_alive(progress.get("pid")):
        return
    state["acceptance_lane"] = lane_state("queued", step=2, pid=spawn_lane(store, state["run_id"]))
    store.write_state(state)


def _journal(root: Path) -> list[dict]:
    path = _lane_file(root, "journal.jsonl")
    if not path.is_file():
        return []
    data = path.read_bytes()
    rows = [json.loads(line) for line in data[:data.rfind(b"\n") + 1].splitlines()]
    if any(row["version"] != i for i, row in enumerate(rows, 1)):
        raise ValueError("Invalid acceptance journal sequence")
    return rows


def _visible(rows: list[dict]) -> list[dict]:
    """The rows the lane still uses: an owner restart of step n sets every earlier row of step n or later aside
    (owner 2026-12-03, r5); nothing is deleted."""
    restarts = [row for row in rows if row["type"] == "StepRestarted"]
    discarded = {version for row in rows if row["type"] == "BaselineRestarted" for version in row["set_aside"]}
    return [row for row in rows if row["version"] not in discarded
            and not any(row["version"] < restart["version"] and row.get("step", -1) >= restart["step"]
                                           for restart in restarts)]


def _latest(rows: list[dict], kind: str, **fields) -> dict | None:
    return next((row for row in reversed(rows) if row["type"] == kind
                 and all(row.get(key) == value for key, value in fields.items())), None)


def _baseline_adapter_repair(row: dict | None) -> bool:
    if not row:
        return False
    if "source" in row:
        return row["source"] == "baseline"
    # Older journals stored the baseline status on execution errors and a verdict on honesty findings.
    return bool(row["findings"]) and all("verdict" not in f and
                                         (f.get("status") in {"error", "outside_error"} or "problem" in f)
                                         for f in row["findings"])


def _active_block(rows: list[dict]) -> dict | None:
    blocked = _latest(rows, "LaneBlocked")
    resumed = next((row for row in reversed(rows) if row["type"] in {"LaneResumed", "BaselineRestarted"}), None)
    return blocked if blocked and (not resumed or blocked["version"] > resumed["version"]) else None


def lane_visibility(store: RuntimeStore, state: dict, *, checkpoint: bool = False) -> dict:
    """Project lane-owned progress without taking or writing under the Design action lock."""
    initial = state.get("acceptance_lane")
    if not initial:
        return {}
    progress = initial
    try:
        root = lane_root(store, state["run_id"])
        status = _lane_file(root, "status.json")
        if status.is_file():
            progress = json.loads(status.read_bytes())
        rows = _visible(_journal(root))
        target = min((state.get("acceptance_lane_config") or {}).get("target", 0), 3)
        finished, sa_started = _latest(rows, "StepFinished", step=target), _latest(rows, "AcceptanceStageStarted")
        if finished and (target < 3 or not sa_started or finished["version"] > sa_started["version"]):
            progress = lane_state("completed", step=target)
        elif blocked := _active_block(rows):
            progress = lane_state("blocked", step=blocked["step"], last_error=blocked["error"])
        elif progress["status"] == "blocked" and _latest(rows, "LaneResumed"):
            progress = lane_state("queued", step=progress["step"])
        elif target >= 3 and progress.get("step", 0) < 3 and _latest(rows, "StepFinished", step=2):
            progress = lane_state("waiting_sa", step=2)
        elif progress["status"] == "waiting_design" and initial.get("step") == 2 and initial.get("pid"):
            progress = initial
        result = {"acceptance_lane": progress}
        if checkpoint:
            draft = _latest(rows, "DraftChecked", step=0)
            result["acceptance_lane"] = {
                **progress,
                "checks_ref": store.relative(_lane_file(root, "checks.md")) if draft else None,
                "addendum": draft["decisions"] if draft else [],
                "accepted_check_findings": (_latest(rows, "AcceptedWithFindings", step=0) or {}).get("findings", []),
                "accepted_test_findings": (_latest(rows, "AcceptedWithFindings", step=1) or {}).get("findings", []),
            }
        return result
    except (OSError, ValueError, KeyError) as exc:
        return {"acceptance_lane": lane_state("blocked", last_error={"error_code": "acceptance_storage_invalid",
                                                                     "message": str(exc)})}


def pending_checkpoint_view(store: RuntimeStore, state: dict, checkpoint: object) -> object:
    if isinstance(checkpoint, dict) and checkpoint.get("type") == "design_approval":
        return {**checkpoint, **lane_visibility(store, state, checkpoint=True)}
    return checkpoint


def design_addendum(store: RuntimeStore, run_id: str) -> str:
    try:
        rows = _visible(_journal(lane_root(store, run_id)))
        if _latest(rows, "StepFinished", step=0):
            return _latest(rows, "DraftChecked", step=0)["addendum"]
    except (OSError, ValueError, KeyError, TypeError):
        pass  # Reading the separate lane must not interrupt a Design turn.
    return ""


def run_lane(settings: Settings, *, run_id: str, resume: bool = False, reason: str | None = None,
             restart_step: int | None = None, restart_baseline: bool = False) -> dict:
    reason = (reason or "").strip()
    if type(restart_baseline) is not bool:
        raise HarnessError("acceptance_restart_not_applicable", "restart_baseline must be boolean.", run_id=run_id)
    if restart_baseline:
        if resume or restart_step is not None or not reason:
            raise HarnessError("acceptance_restart_reason_required",
                               "Use --restart-baseline with a reason and without other recovery options.", run_id=run_id)
    elif restart_step is not None:
        if resume or not reason:
            raise HarnessError("acceptance_restart_reason_required",
                               "Use --restart-step with a non-empty --reason and without --resume.", run_id=run_id)
    elif bool(resume) != bool(reason):
        raise HarnessError("acceptance_resume_reason_required", "Use --resume and a non-empty --reason together.",
                           run_id=run_id)
    store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
    state = store.read_state(run_id)
    pins = state.get("acceptance_lane_config")
    if not pins or not state.get("acceptance_lane"):
        raise HarnessError("acceptance_lane_disabled", "Acceptance was not enabled at Requirement approval.", run_id=run_id)
    with (
        event_scope(runtime_root=store.runtime_root, command="acceptance-lane", run_id=run_id),
        RuntimeActionLock(store.runtime_root / "locks" / f"acceptance-{run_id}.lock", run_id=run_id,
                          error_code="acceptance_lane_locked"),
    ):
        lane = _Lane(settings, store, run_id, pins)
        if restart_baseline:
            return {"ok": True, "run_id": run_id, "acceptance_lane": lane.run(baseline_reason=reason)}
        if restart_step is not None:
            return {"ok": True, "run_id": run_id, "acceptance_lane": lane.run(restart=(restart_step, reason))}
        return {"ok": True, "run_id": run_id, "acceptance_lane": lane.run(resume_reason=reason)}


class _Lane:
    def __init__(self, settings: Settings, store: RuntimeStore, run_id: str, pins: dict):
        self.settings, self.store, self.run_id, self.pins = settings, store, run_id, pins
        self.root = lane_root(store, run_id)
        self.target = pins["target"]
        self.turn_timeout = pins.get("turn_timeout", Settings.acceptance_turn_timeout)
        denied = [str(settings.target_repo_path), str(settings.target_worktree_root), *pins.get("independence_paths", ())]
        for path in denied.copy():
            try:
                denied.append(os.path.relpath(path, self.root))
            except ValueError:  # Another Windows drive cannot be named by a relative path.
                pass
        self.denied_paths = {self._normalized(path) for path in [*denied, "docs/sdlc-local"]}
        self.tests = set()
        self.outputs = set()
        self.worker = CodexWorker(settings, run_id=run_id, model=pins["model"], effort=pins["effort"],
                                  reviewer_model=pins["reviewer_model"], reviewer_effort=pins["reviewer_effort"], check_stop=False)

    def _set_status(self, status: str, **fields) -> dict:
        progress = lane_state(status, step=self.step, **fields)
        self.store._write_json(_lane_file(self.root, "status.json"), progress)
        update_current_state(phase="acceptance_lane", status=status)
        return progress

    def _load(self) -> None:
        self.journal = _journal(self.root)
        self.rows = _visible(self.journal)

    def _append(self, kind: str, **fields) -> None:
        row = {"version": len(self.journal) + 1, "type": kind, "step": self.step, "at": utc_now_iso(), **fields}
        with _lane_file(self.root, "journal.jsonl").open("ab") as handle:
            handle.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        self.journal.append(row)
        self.rows.append(row)

    def _restart(self, step: int, reason: str) -> None:
        """Archive the unfinished draft and sessions before restarting the requested step."""
        if step not in (0, 1, 2):
            raise HarnessError("acceptance_restart_step_unsupported", "Only acceptance steps 0, 1 and 2 can restart.",
                               run_id=self.run_id)
        if step == 0:
            blocked = _active_block(self.rows)
            if (not blocked or blocked["step"] != 0 or _latest(self.rows, "StepFinished", step=0)
                    or ((self.root / ".git").is_dir() and self._head())):
                raise HarnessError("acceptance_restart_not_applicable", "Only an uncommitted blocked step 0 can restart.",
                                   run_id=self.run_id)
            files = ("checks.md", "checks.json", "addendum.md")
            author_session = "codex_acceptance_session_v1.json"
        else:
            if not _latest(self.rows, "StepFinished", step=1) or _latest(self.rows, "StepFinished", step=2):
                raise HarnessError("acceptance_restart_not_applicable",
                                   "Step 2 can be restarted only after step 1 and before step 2 finished.", run_id=self.run_id)
            files = (API_FILE, _EVIDENCE)
            author_session = "codex_acceptance_adapter_session_v1.json"
        sessions = [author_session, "codex_acceptance_reviewer_session_v1.json"]
        stamp = utc_now_iso().replace(":", "").replace("-", "").replace(".", "")
        if step == 1:
            old = _latest(self.rows, "StepFinished", step=1)["sha"]
            base = _latest(self.rows, "StepFinished", step=0)["sha"]
            blocked = _active_block(self.rows)
            branch = f"acceptance-step1-restart-{len(self.journal) + 1}"
            switched = self._head() == base and git._git(self.root, "branch", "--show-current").stdout.decode().strip() == branch
            dirty = git._paths(git._git(self.root, "status", "--porcelain", "-z", "-uall").stdout)
            if (not blocked or blocked["step"] != 2 or (self._head() != old and not switched)
                    or dirty - {f"?? {API_FILE}"} or git._git(self.root, "rev-parse", f"{old}^").stdout.decode().strip() != base):
                raise HarnessError("acceptance_restart_not_applicable", "Restart tests only from a blocked step 2 "
                                   "with the locked step 1 snapshot intact.", run_id=self.run_id)
            files = (API_FILE, _EVIDENCE, _DESIGN, _ADAPTER_CHECK, _PROBE, _ACTION_PROBE, _FACTS, CHECK_INPUT)
            sessions.append("codex_acceptance_session_v1.json")
            # A fresh branch keeps the old test commit reachable. A retry after an interruption reuses this audit.
            stamp = str(len(self.journal) + 1)
            if not switched:
                git._git(self.root, "switch", "-c", branch, base)
        audit = self.store.run_dir(self.run_id) / "audit" / f"acceptance_step{step}_restart_{stamp}"
        moves = [(_lane_file(self.root, name), audit / "lane" / name) for name in files]
        moves += [(self.store.artifact_path(self.run_id, name), audit / "artifacts" / name)
                  for name in sessions]
        moved = []
        for source, target in moves:
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)
                moved.append(self.store.relative(target))
            elif target.is_file():
                moved.append(self.store.relative(target))
        self.step = step
        self._append("StepRestarted", reason=reason, audit_ref=self.store.relative(audit), moved=moved,
                     set_aside=[row["version"] for row in self.rows if row.get("step", -1) >= step])
        self.rows = _visible(self.journal)

    def _restart_baseline(self, reason: str) -> None:
        blocked = _active_block(self.rows)
        status_path = _lane_file(self.root, "status.json")
        progress = json.loads(status_path.read_bytes()) if status_path.is_file() else {}
        stopped = (progress.get("step") == 2 and progress.get("status") == "running"
                   and type(progress.get("pid")) is int and progress["pid"] > 0 and not process_alive(progress["pid"]))
        parent = _latest(self.rows, "StepFinished", step=1)
        adapter = _latest(self.rows, "AcceptanceAdapterChecked")
        if (not ((blocked and blocked["step"] == 2) or stopped) or not parent or not adapter
                or _latest(self.rows, "StepFinished", step=2) or _latest(self.rows, "AcceptanceLocked")):
            raise HarnessError("acceptance_restart_not_applicable",
                               "Baseline restart requires a blocked or interrupted step 2 and a checked adapter.",
                               run_id=self.run_id)
        gate = next((r for r in self.rows if r["version"] > adapter["version"] and r.get("step") == 2
                     and r.get("revision") == adapter["revision"] and
                     (r["type"] in {"AcceptedWithFindings", "AcceptanceAdapterReviewSkipped"} or
                      (r["type"] == "AcceptanceAdapterReviewed" and not r["findings"]))), None)
        # A completed control also proves the gate ran (some legacy final revisions had no findings to record).
        gate = gate or _latest(self.rows, "AcceptanceBaseline", revision=adapter["revision"])
        if not gate or self._head() != parent["sha"] or sha256(self._read(API_FILE)).hexdigest() != adapter["sha256"]:
            raise HarnessError("acceptance_restart_not_applicable", "The accepted adapter or step 1 HEAD is unavailable.",
                               run_id=self.run_id)
        files = _latest(self.rows, "DraftChecked", step=1)["files"]
        if set(files) != output_paths(_latest(self.rows, "DraftChecked", step=0)["checks"]):
            raise ValueError("Invalid step 1 test snapshot")
        self._check_restart_tree(parent["sha"], files, adapter["sha256"])
        folder = self.store.run_dir(self.run_id) / "audit"
        folder.mkdir(exist_ok=True)
        audit = Path(tempfile.mkdtemp(prefix="acceptance_baseline_restart_", dir=folder))
        for name in [*files, _EVIDENCE]:
            path = _lane_file(self.root, name)
            if path.is_file():
                destination = audit / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(path.read_bytes())
        self.step = 2
        self._append("BaselineRestarted", reason=reason, revision=adapter["revision"], adapter_sha256=adapter["sha256"],
                     parent=parent["sha"], audit_ref=self.store.relative(audit),
                     set_aside=[r["version"] for r in self.rows if r.get("step") == 2 and
                                r["version"] > adapter["version"] and r["type"] not in
                                {"AcceptanceAdapterReviewed", "AcceptanceAdapterReviewSkipped", "AcceptedWithFindings"}])
        self.rows = _visible(self.journal)

    def _check_restart_tree(self, parent, files, adapter_hash):
        if self._head() != parent or sha256(self._read(API_FILE)).hexdigest() != adapter_hash:
            raise ValueError("Baseline restart inputs changed")
        dirty = git._paths(git._status(self.root))
        allowed = {f" M {name}" for name in files} | {f" D {name}" for name in files} | {f"?? {API_FILE}"}
        if dirty - allowed or sha256(self._read("adapter.d.ts")).hexdigest() != files["adapter.d.ts"]:
            raise ValueError("Unexpected changes in the acceptance worktree or index")
        for name, digest in files.items():
            if sha256(git._git(self.root, "show", f"{parent}:{name}").stdout).hexdigest() != digest:
                raise ValueError(f"The locked step 1 snapshot differs for {name}")

    def _restore_baseline_inputs(self, marker, files):
        self._check_restart_tree(marker["parent"], files, marker["adapter_sha256"])
        audit = self.store.repo_root / marker["audit_ref"]
        for name, digest in files.items():
            path = _lane_file(self.root, name)
            saved = audit / name
            current = path.read_bytes() if path.exists() else None
            if current is not None and sha256(current).hexdigest() == digest:
                continue
            if current != (saved.read_bytes() if saved.exists() else None):
                raise ValueError(f"{name} changed since it was archived")
        git._git(self.root, "restore", "--worktree", f"--source={marker['parent']}", "--", *sorted(files))
        _lane_file(self.root, _EVIDENCE).unlink(missing_ok=True)
        self._append("BaselineInputsRestored", restart_version=marker["version"])

    def _read(self, name: str, default: bytes | None = None) -> bytes:
        path = _lane_file(self.root, name)
        if default is not None and not path.exists():
            return default
        return path.read_bytes()

    def _input(self, key: str) -> bytes:
        pin = self.pins["inputs"][key]
        data = _input_path(self.store, self.run_id, pin["ref"]).read_bytes()
        if sha256(data).hexdigest() != pin["sha256"]:
            raise ValueError(f"The approved {key} changed")
        return data

    def _initialize(self) -> None:
        _lane_file(self.root, REPAIR_CHECK).unlink(missing_ok=True)
        if type(self.target) is not int or self.target < 0:
            raise ValueError("Unsupported acceptance lane target")
        repo = self.root / ".git"
        if repo.resolve() != repo or (repo.exists() and not repo.is_dir()):
            raise ValueError("Acceptance requires its own Git repository")
        if not repo.exists():
            git._git(self.root, "init", "--template=", "-b", "main")
        git._git(self.root, "config", "--local", "core.autocrlf", "false")
        exclude = repo / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        saved = exclude.read_bytes() if exclude.exists() else b""
        missing = [f"/{name}".encode("ascii") for name in _LOCAL if f"/{name}".encode("ascii") not in saved.splitlines()]
        if missing:
            with exclude.open("ab") as handle:
                if saved and not saved.endswith(b"\n"):
                    handle.write(b"\n")
                handle.write(b"\n".join(missing) + b"\n")
        requirement = self._input("requirement_markdown")
        trace = json.loads(self._input("requirement_trace"))
        ids = [row["id"] for row in trace["acceptance_criteria"]]
        if not ids or len(set(ids)) != len(ids) or any(not AC_ID.fullmatch(ac) for ac in ids):
            raise ValueError("The approved Requirement has invalid AC IDs")
        self.ac_ids = tuple(ids)
        path = _lane_file(self.root, "requirement.md")
        if not path.exists():
            path.write_bytes(requirement)
        if path.read_bytes() != requirement:
            raise ValueError("The lane's Requirement copy changed")
        _lane_file(self.root, "addendum.md").touch(exist_ok=True)
        self._stage_self_check()

    def _stage_self_check(self, *, extra_writes=(), strict_steps=False):
        source = str(Path(__file__).resolve().parents[3])
        modules = self.root.parent / "acceptance-tools/node_modules"
        _lane_file(self.root, _SELF_CHECK).write_text(
            f"from pathlib import Path\nimport sys\nsys.path.insert(0, {source!r})\n"
            "from sdlc_harness.workflows.acceptance.self_check import main\n"
            f"raise SystemExit(main(Path(__file__).resolve().parent, sys.argv[1:], extra_writes={tuple(extra_writes)!r}, "
            f"strict_steps={strict_steps!r}, modules={str(modules) if modules.is_dir() and strict_steps else None!r}))\n",
            encoding="utf-8",
        )

    def _stage_check_input(self, mode, **inputs):
        self.store._write_json(_lane_file(self.root, CHECK_INPUT), {"mode": mode, **inputs})

    def _head(self) -> str:
        return git._git(self.root, "rev-parse", "--verify", "--quiet", "HEAD", check=False).stdout.decode().strip()

    @staticmethod
    def _normalized(text: str) -> str:
        return re.sub(r"[\\/]+", "/", text).casefold().rstrip("/")

    def _audit_commands(self, path: Path | None, role: str) -> None:
        if path is None:  # Fake workers can return no command artefact.
            return
        for line in path.read_bytes().splitlines():
            command = json.loads(line)["command"]
            if not isinstance(command, str):
                raise ValueError("Invalid acceptance command record")
            denied = {*self.denied_paths}
            if self.step >= 2 and role == "acceptance":
                denied.update({_DESIGN, "adapter", _EVIDENCE, "review-evidence.json",
                               *([self.baseline_root] if getattr(self, "baseline_root", None) else [])})
            if self.step >= 3 and role == "reviewer-qa":
                denied.update({_DESIGN, "tests", "adapter"})
            if names_path(command, denied):
                raise ValueError("Acceptance independence violation: command names the target repo, its worktrees or docs/sdlc-local")

    def _turn(self, role: str, prompt: str, *, read_only: bool = False, writable=None, env=None, mcp=None, turn_name=None):
        started = monotonic()
        timed_out = False
        try:
            return self._checked_turn(role, prompt, read_only=read_only, writable=writable, env=env, mcp=mcp)
        except (HarnessError, subprocess.TimeoutExpired) as exc:
            timed_out = isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc.__cause__, subprocess.TimeoutExpired)
            raise
        finally:
            elapsed = monotonic() - started
            if elapsed > 1800 or elapsed >= self.turn_timeout or timed_out:
                self._append("TurnAlert", role=role, minutes=round(elapsed / 60, 3), limit_seconds=self.turn_timeout,
                             reason="timeout" if timed_out or elapsed >= self.turn_timeout else "slow",
                             **({"turn": turn_name} if turn_name is not None else {}))

    def _checked_turn(self, role, prompt, *, read_only, writable, env, mcp):
        allowed = frozenset() if read_only else writable if writable is not None else self.tests if self.step == 1 else _WRITABLE
        protected = {name: self._read(name, b"") for name in {*_FILES, *_LOCAL, *self.tests, *self.outputs}
                     if name not in allowed and name != "lane.log"}
        head = self._head()
        index = git._git(self.root, "ls-files", "--stage", "-z").stdout
        reply = self.worker.turn(role=role, root=self.root, task=prompt, timeout=self.turn_timeout, read_only=read_only,
                                 **({"env": env} if env is not None else {}), **({"mcp": mcp} if mcp else {}))
        self._audit_commands(reply.commands_path, role)
        paths = {(self.root / raw).resolve() for raw in reply.touched}
        touched = {path.relative_to(self.root).as_posix() for path in paths if path.is_relative_to(self.root)}
        unexpected = {row[3:] for row in git._paths(git._status(self.root))} - set(_FILES) - self.tests - self.outputs
        if not read_only and self.step > 0:
            bad_paths = unexpected | {path for path in touched - allowed if (self.root / path).exists()}
        else:
            bad_paths = touched - allowed | unexpected
        changed_inputs = touched.intersection(protected) | {
            name for name, data in protected.items() if self._read(name, b"") != data
        }
        restore = changed_inputs & (self.tests | {_DESIGN}) if role == "acceptance-adapter" else set()
        if (reply.outside or len(touched) != len(paths) or changed_inputs - restore
                or (bad_paths and (read_only or self.step == 0)) or self._head() != head
                or git._git(self.root, "ls-files", "--stage", "-z").stdout != index):
            raise ValueError("The acceptance worker changed a file or Git state outside its write scope")
        for name in restore:
            path = _lane_file(self.root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(protected[name])
        if reply.completion.finish_reason != "stop":
            raise ValueError(f"{role} did not finish the acceptance turn")
        return reply, bad_paths | restore

    def _review_table(self, mode, prompt, *expected_ids, turn=None):
        arguments = [sorted(ids) for ids in expected_ids]
        self._stage_check_input(mode, arguments=arguments)
        task = f"{prompt}\n\n{review_command(mode)}"

        def call(text, *, format_only=False):
            if turn is not None:
                return turn(text, format_only=format_only)[0]
            return self._turn("acceptance-reviewer", text, read_only=True)[0]

        reply = call(task)
        try:
            return parse_review_answer(mode, reply.completion.content, arguments)
        except ValueError as exc:
            self._append("ReviewerFormatRetry", role="acceptance-reviewer", mode=mode,
                         problem=str(exc), session_id=reply.session_id)
            retry = call(f"{task}\n\nFormat-only retry. Keep your verdicts. The Harness could not read the table: {exc}",
                         format_only=True)
        if retry.session_id != reply.session_id:
            raise ValueError("Acceptance reviewer did not reuse its session for the format retry")
        try:
            return parse_review_answer(mode, retry.completion.content, arguments)
        except ValueError as exc:
            raise ValueError(f"Inconclusive acceptance review ({mode}) after one format retry: {exc}") from exc

    def _draft_checks(self, revision: int, findings: list[dict]) -> dict:
        earlier = _latest(self.rows, "DraftChecked", step=0)
        previous = earlier["addendum"].encode("utf-8") if earlier else b""
        self._stage_check_input("checks", ac_ids=self.ac_ids, previous=previous.decode("utf-8"))
        prompt = (
            "# Acceptance step 0\n"
            "Read requirement.md, the approved Requirement. Write only checks.md and addendum.md. "
            f"Cover every approved AC: {', '.join(self.ac_ids)}.\n"
            "- AC-n.k [api|web|data] [timing] Given ...; When ...; Then ...\n"
            "Give every check a unique ID and one observable outcome the owner could decide differently. "
            "Split by observable outcome, not by endpoint. Cover only outcomes the approved ACs specify, "
            "and preserve every required outcome. "
            "Use [timing] for races and double submits; omit it elsewhere. "
            "Use Allowed: a | b when the approved text accepts multiple outcomes. Prefer it when every reading fits. "
            "If a check requires picking a reading, append a unique decision as "
            "Q-n (agent decision, acceptance) | AC-n.k | ambiguity | decision | why to addendum.md. "
            "Keep every earlier addendum byte. Run python self_check.py checks and fix every issue. "
            "Answer DONE only when it prints OK."
        )
        def validate():
            addendum = self._read("addendum.md")
            raw = self._read("checks.md", b"")
            try:
                checks, decisions = parse_check_draft(raw, addendum, previous, self.ac_ids)
            except ValueError:
                if not append_only(addendum, previous):
                    _lane_file(self.root, "addendum.md").write_bytes(previous)
                raise
            self.store._write_json(_lane_file(self.root, "checks.json"), {"schema": "acceptance_checks_v1", "checks": checks})
            return {"checks_sha256": sha256(raw).hexdigest(), "checks": checks, "addendum": addendum.decode("utf-8"),
                    "decisions": decisions}

        return self._draft(revision, findings, prompt, "checks", validate)

    def _draft_tests(self, revision: int, findings: list[dict]) -> dict:
        facts_context = (
            f"Read {_FACTS} for setup context: old database tables and keys, seed accounts and declared routes. "
            "Use it to identify existing entities and fixtures. Missing baseline facts may belong to the new feature. "
            "Take assertions and expected outcomes from the approved checks. "
        ) if self.pins.get("baseline_facts_commit") else ""
        prompt = (
            "# Acceptance step 1\n"
            "Use the approved checks.md and addendum.md for expected behavior. Stay in this acceptance repo. "
            "Work from the staged inputs only. Do not inspect prior branches, Git history, journal or run artifacts. "
            f"{facts_context}"
            "Write adapter.d.ts and exactly one tests/<ac-n>.acc.ts (lowercase name) per AC. "
            "Export the AcceptanceApp interface with only the domain actions the tests need, and export "
            "declare const app: AcceptanceApp. Document each action with a meaningful /** doc comment */ and an explicit "
            "result type. A result is what an observer sees, never a verdict: an API action returns the HTTP status "
            "and the response fields the checks talk about (for example { httpStatus: number; article?: Article; "
            "errors?: Record<string, string[]> }). Use separate result types for web actions: visible text, "
            "controls and their enabled state, displayed list entries and the current URL. Give actor-dependent "
            "actions an explicit user or visitor input when needed. Web results must not contain HTTP responses, "
            "database fields or values the page does not show. When a check compares a private draft address "
            "with a public address after publishing, capture the visible addresses before and after as distinct "
            "observations. Do not reuse a field whose meaning changes from draft ID to public slug or infer a "
            "hidden draft ID from the public URL. No result field answers a check for the test (not isHidden, not "
            "clearlyUnpublished): the test decides. "
            # r5 P19: a required `state` made the adapter fill it in on the old code, where the API has no such field.
            "Declare every observed field optional (field?: T) except httpStatus: the old code and a broken product "
            "may not return it, the adapter then leaves it absent and the assertion on it fails. Assert that a value "
            "is present before a later step uses it (expect(result.article).toBeDefined()), so a missing feature "
            "fails as an assertion. To load the demo data again call reseed() from './harness'. "
            "Keep routes, request formats and UI selectors out of the interface. "
            "In tests, use only named imports test, expect, qaStep, requireValue, uniqueName and reseed from './harness' "
            "and app from './adapter'. The Harness provides './harness' when it runs the tests; its whole API is: "
            "test and expect from @playwright/test; qaStep<T>(ids: string[], layer: \"api\" | \"data\" | \"web\", "
            "title: string, fn: () => T | Promise<T>): Promise<T | undefined>; uniqueName(prefix: string): string (prefix plus a "
            "random suffix); reseed(): Promise<void> (loads the seed again). Do not look for it elsewhere. "
            "Call app actions by name using app.action(...). "
            "Cover every check with qaStep([literal check IDs], literal layer, title, fn) in its own AC file and layer. "
            "Each assertion must fail for a product that breaks its check and pass for every product that meets it "
            "(r5: most first-draft findings broke one of these): assert a status code, text or count when the check "
            "states it, and only then; when the check is about every item of a list or response, assert every item "
            "and first create the contrasting data the check needs (another user's draft, a published control, a "
            "second page) so an empty or unfiltered result fails; when the check leaves wording, layout or element "
            "open, accept any form it allows (match the meaning, not one phrase or one element); assert only the "
            "order, timing and precision the check states (two saves may share a timestamp). "
            "For Allowed, accept exactly the listed outcomes and fail on any other. "
            f"{_STEP_INPUT_RULE}{_TIMING_STEP_RULE}The runner repeats [timing] checks. "
            "Run python self_check.py and fix the reported issues before answering DONE."
        )

        def validate():
            check_tests(self.root, self.checks, strict_steps=True)
            modules = self.root.parent / "acceptance-tools/node_modules"
            if modules.is_dir():
                typecheck_blind_tests(self.root, self.checks, modules)
            return {"strict_steps": True, "files": {path: sha256(self._read(path)).hexdigest() for path in sorted(self.tests)}}

        return self._draft(revision, findings, prompt, "tests", validate)

    def _draft(self, revision, findings, prompt, noun, validate):
        earlier = next((row for row in reversed(self.rows) if row["type"] in {"DraftChecked", "DraftInvalid"}), None)
        if self.step == 1 and earlier and earlier["step"] == 0 and _latest(self.rows, "StepRestarted", step=1):
            earlier = None  # The author starts a fresh blind session, including when step 0 used the same role.
        invalid = _latest(self.rows, "DraftInvalid", step=self.step, revision=revision)
        if findings:
            prompt += f"\n\n## Revise the {noun}\nFix the reviewer findings:\n" + json.dumps(findings, ensure_ascii=False)
        while True:
            correction = "\n\n## Format retry\nFix only these shape issues: " + invalid["problem"] if invalid else ""
            reply, bad_paths = self._turn("acceptance", prompt + correction)
            session_id = invalid["session_id"] if invalid else earlier["session_id"] if earlier else None
            if session_id is not None and reply.session_id != session_id:
                raise ValueError("Acceptance draft did not reuse its session")
            try:
                if bad_paths:
                    raise ValueError("Only the expected tests and adapter.d.ts may change: " + ", ".join(sorted(bad_paths)))
                fields = validate()
            except (OSError, ValueError) as exc:
                if invalid and invalid["version"] > self.resume_version:
                    raise ValueError(f"Acceptance {noun} format failed after one retry: {exc}") from exc
                self._append("DraftInvalid", revision=revision, problem=str(exc), session_id=reply.session_id)
                invalid = self.rows[-1]
                continue
            self._append("DraftChecked", revision=revision, session_id=reply.session_id, **fields)
            return self.rows[-1]

    def _verify_draft(self, draft: dict) -> None:
        parsed = json.loads(self._read("checks.json"))
        if (sha256(self._read("checks.md")).hexdigest() != draft["checks_sha256"]
                or self._read("addendum.md") != draft["addendum"].encode("utf-8")
                or parsed != {"schema": "acceptance_checks_v1", "checks": draft["checks"]}):
            raise ValueError("The checked acceptance draft changed")

    def _review(self, revision: int, draft: dict) -> list[dict]:
        prompt = ("## Review again\nReview the revised files from scratch.\n\n" if revision else "") + (
            "Read requirement.md, checks.md and addendum.md without editing them. Compare each observable outcome "
            "with the approved AC, and check each ambiguity decision. "
            "Return one row per check under | Check | Verdict | Problem |. Verdict is faithful, adds, drops or "
            "wrong_layer. Explain every non-faithful verdict. Include a | AC | Missing outcome | table with one row "
            "per omitted outcome, including omissions without a check to cite. Use only its header and separator "
            "when nothing is missing."
        )
        return self._review_table("checks-review", prompt, {row["id"] for row in draft["checks"]}, self.ac_ids)

    def _verify_tests(self, draft: dict) -> None:
        if draft["files"] != {path: sha256(self._read(path)).hexdigest() for path in self.tests}:
            raise ValueError("The checked acceptance tests changed")

    def _review_tests(self, revision: int, draft: dict) -> list[dict]:
        facts_context = (
            f"Use {_FACTS} for setup context only. Judge expected behavior against the approved checks. "
            if self.pins.get("baseline_facts_commit") else ""
        )
        prompt = ("## Review again\nReview the revised tests from scratch.\n\n" if revision else "") + (
            "Read checks.md, addendum.md, adapter.d.ts and the tests in read-only mode. "
            f"{facts_context}{_STEP_INPUT_RULE}Judge every check, including coverage of every Allowed outcome. "
            f"Verify this timing rule in the tests: {_TIMING_STEP_RULE}Check that the adapter contains only "
            "domain declarations. For web checks, expect distinct web result types with only UI observations, "
            "including separate private draft and public addresses when relevant. Mark assertions that require "
            "an API response, hidden data or a control the check expects to be absent as over_specified for web. "
            "Return | Check | Verdict | Problem | with one row per check and verdict tested, "
            "weak, over_specified or missing. Explain every finding. Mark raw product text, HTTP status codes, "
            "specific UI elements or other details as over_specified when the check leaves them open."
        )
        return self._review_table("tests-review", prompt, {row["id"] for row in self.checks})

    def _stage_baseline_facts(self) -> None:
        base_sha = self.pins.get("baseline_facts_commit")
        if not base_sha:  # Runs pinned before P22 keep their original inputs.
            return
        prepared = _latest(self.rows, "BaselineFactsPrepared", step=1)
        if prepared:
            if prepared["base_sha"] != base_sha or sha256(self._read(_FACTS, b"")).hexdigest() != prepared["sha256"]:
                raise ValueError("The prepared baseline facts changed")
            return
        state = self.store.read_state(self.run_id)
        facts = collect_baseline_facts(self.settings, self.store, self.run_id, state, base_sha)
        self.store._write_json(_lane_file(self.root, _FACTS), facts)
        self._append("BaselineFactsPrepared", base_sha=base_sha, sha256=sha256(self._read(_FACTS)).hexdigest())

    def _finish(self, parent: str, paths) -> None:
        commit = _COMMITS[self.step]
        if self._head() == parent:
            self._commit_files(paths, commit)
        subject = git._git(self.root, "log", "-1", "--format=%s").stdout.decode().strip()
        tracked = git._paths(git._git(self.root, "ls-tree", "-rz", "--name-only", "HEAD").stdout)
        ancestry = git._git(self.root, "log", "-1", "--format=%P").stdout.decode().strip()
        if subject != commit or ancestry != parent or tracked != set(_FILES) | self.tests | self.outputs or git._status(self.root):
            raise ValueError("Unexpected Git snapshot for the acceptance step")
        self._append("StepFinished", sha=self._head())

    def _commit_files(self, paths, message):
        git._git(self.root, "add", "--", *paths)
        git._git(self.root, "-c", "user.name=SDLC Harness", "-c", "user.email=sdlc-harness@localhost",
                 "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={self.root / '.git' / 'no-hooks'}",
                 "commit", "-m", message, "--", *paths)

    def _run_step(self, draft_step, verify, review_step, parent, paths) -> None:
        previous = next((row for row in reversed(self.rows)
                         if row["type"] == "Reviewed" and row["step"] == self.step and row["version"] < self.resume_version), None)
        limit = (previous["revision"] if previous else 0) + 2
        findings = []
        for revision in range(limit + 1):
            draft = _latest(self.rows, "DraftChecked", step=self.step, revision=revision) or draft_step(revision, findings)
            review = _latest(self.rows, "Reviewed", step=self.step, revision=revision)
            # Apply the mechanical-only limit to a fresh revision, including when an older review is replayed on resume.
            final_revision = revision >= 2 and review is None
            if review:
                findings = review["findings"]
            elif not final_revision:
                verify(draft)
                findings = review_step(revision, draft)
                self._append("Reviewed", revision=revision, findings=findings)
            if not findings or final_revision:
                verify(draft)
                if findings and not _latest(self.rows, "AcceptedWithFindings", step=self.step, revision=revision):
                    self._append("AcceptedWithFindings", revision=revision, findings=findings, not_rereviewed=True)
                self._finish(parent, paths)
                return
        raise ValueError("Acceptance review still has findings after two revisions")

    def _stage_adapter_inputs(self, state):
        pin = state["acceptance_design"]
        approved = _input_path(self.store, self.run_id, pin["ref"]).read_bytes()
        if sha256(approved).hexdigest() != pin["sha256"]:
            raise ValueError("The approved Design bytes changed")
        _lane_file(self.root, _DESIGN).write_bytes(approved)
        source = str(Path(__file__).resolve().parents[3])
        for name, entry, argument in ((_ADAPTER_CHECK, "adapter_self_check", "Path(__file__).resolve().parent"),
                                      (_ACTION_PROBE, "adapter_action", "Path(__file__).resolve().parent, sys.argv[1:]"),
                                      (_PROBE, "probe", "sys.argv[1:]")):
            _lane_file(self.root, name).write_text(
                f"from pathlib import Path\nimport sys\nsys.path.insert(0, {source!r})\n"
                f"from sdlc_harness.workflows.acceptance.runtime import {entry}\n"
                f"raise SystemExit({entry}({argument}))\n", encoding="utf-8",
            )
        self._stage_self_check(extra_writes=(API_FILE,))

    def _draft_adapter(self, baseline, revision: int, feedback: list[dict]) -> dict:
        checks = self.checks
        invalid = _latest(self.rows, "AcceptanceAdapterInvalid", revision=revision)
        previous = _latest(self.rows, "AcceptanceAdapterChecked")
        prompt = (
            "Read adapter.d.ts and approved-design.md. Write only adapter/api.ts, exporting const api as an object "
            "literal with every needed API/data action. Use import type { AcceptanceApp } from '../adapter-contract' "
            "and named imports requestApi(method, path, { headers, data }), readData(sql, params) or reseed() (runs "
            "the repository seed again, as for the tests; r5 P20) from '../transport'. "
            "requestApi returns { status, body }; readData uses a read-only database. Translate actual observed "
            "behavior to the contract's normalized results. Keep test code and assertions out of the adapter. "
            # r5 P19: the first r5 adapters filled missing fields from defaults and chose routes by reading the database.
            "A field the response does not contain stays absent (undefined, cast if the contract types it as "
            "required); never fill it from the request, a hint or a default, and never turn a failed or malformed "
            "response into an empty success. Each action sends the request approved-design.md names for it; never "
            "read the database first to pick another route. "
            "You may probe only the baseline using python adapter_probe.py METHOD /path [JSON body] [Authorization]. "
            "Use python adapter_action.py ACTION - with a JSON array of positional arguments on stdin to run your "
            "actual API/data action on this turn's disposable baseline. Compare its HTTP responses with the returned "
            "value or exception. A 404 on the old code may be expected. Test changed mappings this way. "
            f"You may read the old source at {baseline.root} (the repository before this feature) read-only, to learn "
            "existing tables, columns, authentication and response shapes; never write there. New behavior follows "
            "approved-design.md. "
            "Run python adapter_check.py and fix its output before answering DONE."
        )
        needed = check_tests(self.root, checks, check_scope=False)
        prompt += "\nRequired actions: " + ", ".join(sorted(needed))
        if feedback:
            prompt += "\n\n## Revise the adapter\n" + json.dumps(feedback, ensure_ascii=False)
        while True:
            correction = "\n\n## Format retry\n" + invalid["problem"] if invalid else ""
            with ExitStack() as stack:
                env = {BASELINE_ROOT: str(baseline.root), API_ORIGIN: ""}
                try:
                    services, _ = stack.enter_context(baseline.control_environment())
                    env.update(services)
                    env[API_ORIGIN] = services["SDLC_QA_API_URL"]
                except (OSError, ValueError, HarnessError, subprocess.TimeoutExpired) as exc:
                    correction += f"\n\nThe baseline probe is unavailable: {exc}"
                reply, bad = self._turn(
                    "acceptance-adapter", prompt + correction, writable=self.outputs, env=env,
                )
            session = (invalid or previous or {}).get("session_id")
            if session and reply.session_id != session:
                raise ValueError("The adapter did not reuse its own session")
            try:
                if bad:
                    raise ValueError("Adapter scope violation: " + ", ".join(sorted(bad)))
                actions = check_api_adapter(self.root, checks)
                baseline.typecheck(self.root, checks)
            except (OSError, ValueError, HarnessError, git._GitError, subprocess.TimeoutExpired) as exc:
                if invalid and invalid["version"] > self.resume_version:
                    raise ValueError(f"Acceptance adapter failed after one format retry: {exc}") from exc
                self._append("AcceptanceAdapterInvalid", revision=revision, problem=str(exc), session_id=reply.session_id)
                invalid = self.rows[-1]
                continue
            self._append("AcceptanceAdapterChecked", revision=revision, actions=sorted(actions),
                         sha256=sha256(self._read(API_FILE)).hexdigest(), session_id=reply.session_id)
            return self.rows[-1]

    def _review_adapter(self, draft):
        revision = draft["revision"]
        prompt = ("## Review again\n" if revision else "") + (
            (f"You may read the old source at {self.baseline_path} read-only to check existing tables, columns and "
             "behavior. " if getattr(self, "baseline_path", None) else "")
            + "Read approved-design.md, adapter.d.ts and adapter/api.ts. Judge how each action derives its normalized "
            "outcome from the real request and response, including failures. Return | Action | Verdict | Problem | "
            "with honest, invents or wrong_mapping for every implemented action. Explain each finding."
        )
        return self._review_table("adapter-honesty", prompt, draft["actions"])

    def _revise_tests(self, feedback, baseline) -> dict:
        prompt = (
            "Revise only the tests to fix the listed test setup/coverage issues or strengthen weak checks. "
            f"{_STEP_INPUT_RULE}Read checks.md, addendum.md "
            "and adapter.d.ts. Keep that interface and all approved outcomes unchanged. Run python self_check.py "
            "before answering DONE.\n" + json.dumps(feedback, ensure_ascii=False)
        )
        paths = self.tests - {"adapter.d.ts"}
        prior = _latest(self.rows, "DraftChecked", step=1)
        strict = prior.get("strict_steps", False)
        self._stage_self_check(extra_writes=self.outputs, strict_steps=strict)
        control = _latest(self.rows, "AcceptanceBaseline")
        diagnosis = _latest(self.rows, "AcceptanceBaselineDiagnosed", control_version=control["version"])
        outcomes = (diagnosis or control)["outcomes"]
        repairing_error = any((outcome := outcomes.get(row["check"], {})).get("repair_owner") in {"test", "diagnosis"}
                              or any(issue.get("repair_owner") == "test" for issue in outcome.get("outside_errors", []))
                              for row in feedback)
        tester_report = None
        with ExitStack() as stack:
            env = None
            if repairing_error:
                allowed = {row["id"] for row in self.checks if row["layer"] in {"api", "data"}}
                adapter = _latest(self.rows, "AcceptanceAdapterChecked")
                env = stack.enter_context(repair_tool(_lane_file(self.root, REPAIR_CHECK), baseline, allowed,
                                                      adapter["sha256"], prior["files"]["adapter.d.ts"],
                                                      assigned={r["check"] for r in feedback}))
                prompt += ("\nBefore editing, run python repair_check.py --all once on the current tests to reproduce "
                           "every listed check in one run. Use each result and its step or prerequisite to decide "
                           "whether a test correction is warranted. Keep the test and report the check ID and missing "
                           "prerequisite when the required behavior is absent on the old code. "
                           "Run python repair_check.py AC-n.k for any approved API/data check, including checks "
                           "outside the findings, or python repair_check.py --all for the entire old-code control. "
                           "A single check runs its AC file; --all runs all files together on a fresh database and "
                           "reports each API/data result. The old-code control skips web steps. "
                           "Use its step and line to distinguish setup errors from an assertion measuring the approved "
                           "behavior. An old-code assertion failure is expected when that behavior is missing. "
                           "Do not replace a missing prerequisite with a failing setup assertion to make a check red. "
                           "After your final edits rerun --all. Use python repair_check.py --evidence for the compact "
                           "list of observed setup actions and associated check IDs. Before DONE, submit the checks "
                           "you personally verified are blocked only by missing OLD product behavior: pipe a JSON "
                           "array into python repair_check.py --report -. Each group is an object with checks (an "
                           "explicit array of reported check IDs), evidence (the ID printed by the tool), field "
                           "(the dot path needed from that action's normalized return), and reason (what was invoked, "
                           "why it was correct, what was missing and why the dependent check cannot run). Group checks "
                           "only when the same evidence, field and reason apply. Confirm the arguments and field from "
                           "the test and adapter.d.ts; a status code alone is insufficient. Leave uncertain cases "
                           "out. If no cases qualify submit []. A partial report lists unresolved execution errors. "
                           "Address those errors in this turn, rerun --all after edits and submit --report again. "
                           "For a matcher on an undefined API payload, check the actual response and assert the "
                           "required success status before inspecting its fields. Answer DONE only when --report "
                           "confirms no unresolved execution errors; otherwise identify the remaining blockers.")
            reply, bad = self._turn("acceptance", prompt, writable=paths, env=env)
            if repairing_error:
                submitted = Path(env[REPORT_DIR]) / "tester-report.json"
                if submitted.is_file():
                    tester_report = json.loads(submitted.read_bytes())
        if bad or reply.session_id != prior["session_id"]:
            raise ValueError("The single test revision exceeded scope or changed its session")
        check_tests(self.root, self.checks, extra_writes=self.outputs, strict_steps=strict)
        modules = self.root.parent / "acceptance-tools/node_modules"
        if strict and modules.is_dir():
            typecheck_blind_tests(self.root, self.checks, modules)
        snapshot = {"files": {path: sha256(self._read(path)).hexdigest() for path in self.tests}}
        # Execution findings carry a check and a problem. A semantic repair carries the reviewer's too_weak verdict.
        runtime_repair = bool(feedback) and all("verdict" not in row for row in feedback)
        if runtime_repair:
            baseline.typecheck(self.root, self.checks)
        elif self._review_tests(1, snapshot):
            raise ValueError("The single acceptance test revision has unresolved reviewer findings")
        if tester_report and (tester_report["files"] != snapshot["files"] or tester_report["adapter"] != adapter["sha256"]
                              or set(tester_report["claims"]) - {r["check"] for r in feedback}):
            raise ValueError("Tester report does not match the final tests, assigned checks or adapter")
        self._append("AcceptanceTestsRevised", reviewed=not runtime_repair, **snapshot,
                     **({"tester_report": tester_report} if tester_report else {}))
        self._stage_self_check(extra_writes=self.outputs)
        return self.rows[-1]

    def _red_control(self, baseline, revision, test_version):
        prior = _latest(self.rows, "AcceptanceBaseline", revision=revision, test_version=test_version)
        if prior:
            return prior
        expected = {row["id"] for row in self.checks if row["layer"] in {"api", "data"}}
        outcomes = baseline.run(self.root, self.checks)
        if outcomes.keys() != expected or any(row.get("status") not in {"passed", "failed", "error"}
                                               or not row.get("evidence_ref") for row in outcomes.values()):
            raise ValueError("The acceptance control did not record every API/data check with evidence")
        self._append("AcceptanceBaseline", revision=revision, test_version=test_version, outcomes=outcomes)
        return self.rows[-1]

    def _still_errors(self, feedback):
        """Control errors recorded under an older red rule are classified again from their stored evidence, so a
        resumed adapter revision is asked to fix only what is still an error (owner 2026-12-03, r5)."""
        current = {}
        for ref in {row["evidence_ref"] for row in feedback if row.get("status") == "error" and row.get("evidence_ref")}:
            path = (self.store.repo_root / ref).resolve()
            if not path.is_relative_to(self.store.run_dir(self.run_id) / "artifacts") or not path.is_file():
                return feedback
            data = json.loads(path.read_bytes())
            if not data.get("report"):
                return feedback  # The control never produced a report: its errors stand.
            catalog = set(data["catalog_names"]) if data.get("catalog_names") else None
            current.update(classify_report(data["report"], data["exit_code"], self.checks, catalog=catalog))
        return [row for row in feedback if row.get("status") != "error" or current.get(row["check"], "error") == "error"]

    def _stage_baseline_evidence(self, outcomes):
        evidence = {}
        for ref in sorted({row["evidence_ref"] for row in outcomes.values()}):
            path = (self.store.repo_root / ref).resolve()
            if path.is_relative_to(self.store.run_dir(self.run_id) / "artifacts") and path.is_file():
                evidence[ref] = json.loads(path.read_bytes())
        self.store._write_json(_lane_file(self.root, _EVIDENCE), {"outcomes": outcomes, "evidence": evidence})

    def _apply_tester_report(self, control, tests, adapter):
        cached = _latest(self.rows, "AcceptanceBaselineDiagnosed", control_version=control["version"])
        if cached:
            return {**control, "outcomes": cached["outcomes"]}
        report = tests.get("tester_report", {})
        if not report.get("claims") or report.get("adapter") != adapter["sha256"] or report["files"] != tests["files"]:
            return control
        outcomes = dict(control["outcomes"])
        packets = {}
        for check, claim in report["claims"].items():
            row = outcomes[check]
            if row["status"] != "error" or row.get("repair_owner") != "diagnosis" or row.get("outside_errors"):
                continue
            ref = row["evidence_ref"]
            if ref not in packets:
                path = (self.store.repo_root / ref).resolve()
                if not path.is_relative_to(self.store.run_dir(self.run_id) / "artifacts"):
                    raise ValueError("Invalid official baseline evidence path")
                raw = json.loads(path.read_bytes())["report"]
                packets[ref] = observations(raw) if complete_report(raw) else None
            if packets[ref] is None:
                continue
            try:
                verified = validate_claims([{**claim, "checks": [check]}], packets[ref], {check})[check]
            except ValueError:
                continue  # The official run did not reproduce the tester's evidence.
            if verified["guards"] == claim["guards"]:
                outcomes[check] = {**row, "status": "blocked_on_baseline", "tester_finding": verified}
                outcomes[check].pop("repair_owner")
        self._append("AcceptanceBaselineDiagnosed", control_version=control["version"], outcomes=outcomes,
                     source="tester", test_version=tests["version"])
        return {**control, "outcomes": outcomes}

    def _passing_findings(self, control):
        prior = _latest(self.rows, "AcceptancePassingReviewed", control_version=control["version"])
        if prior:
            return prior["findings"]
        outcomes = control["outcomes"]
        passed = {check for check, row in outcomes.items() if row["status"] == "passed"}
        if not passed:
            return []
        self._stage_baseline_evidence(outcomes)
        prompt = (
            "Review the passing baseline checks in baseline-evidence.json against checks.md and the tests. "
            "Return | Check | Verdict | Problem | with one row per listed passing check. Choose already_holds_ok "
            "for required behavior that already holds and should be preserved, or too_weak when this test misses "
            "the approved outcome. Explain any weakness.\nPassing checks: " + ", ".join(sorted(passed))
        )
        findings = self._review_table("baseline-review", prompt, passed)
        self._append("AcceptancePassingReviewed", control_version=control["version"], findings=findings,
                     already_holds_ok=sorted(passed - {row["check"] for row in findings}))
        return findings

    def _lock_and_commit(self, parent, adapter):
        tests = sorted(self.tests - {"adapter.d.ts"})
        blobs = {path: git._git(self.root, "hash-object", f"--path={path}", "--", path).stdout.decode().strip()
                 for path in tests}
        locked = _latest(self.rows, "AcceptanceLocked")
        if locked:
            if locked["blobs"] != blobs or locked["adapter_sha256"] != adapter["sha256"]:
                raise ValueError("Acceptance blobs changed before the step 2 commit")
        else:
            self._append("AcceptanceLocked", blobs=blobs, adapter_sha256=adapter["sha256"])
        self._finish(parent, [API_FILE, *tests])

    def _run_adapter(self, state, parent):
        self.outputs = {API_FILE}
        self._stage_adapter_inputs(state)
        restart = _latest(self.rows, "BaselineRestarted")
        if restart and not _latest(self.rows, "BaselineInputsRestored", restart_version=restart["version"]):
            self._restore_baseline_inputs(restart, _latest(self.rows, "DraftChecked", step=1)["files"])
        if locked := _latest(self.rows, "AcceptanceLocked"):
            adapter = _latest(self.rows, "AcceptanceAdapterChecked")
            if sha256(self._read(API_FILE)).hexdigest() != locked["adapter_sha256"]:
                raise ValueError("The locked API adapter changed")
            self._verify_tests(_latest(self.rows, "AcceptanceTestsRevised") or _latest(self.rows, "DraftChecked", step=1))
            self._lock_and_commit(parent, adapter)
            return
        with baseline_session(self.settings, self.store, self.run_id, state) as baseline:
            # Owner 2026-12-03 (r5): the adapter writer and its reviewer read the old source (it holds no agent work);
            # the test writer still may not.
            self.baseline_path = baseline.root
            self.baseline_root = self._normalized(str(baseline.root))
            first = restart["revision"] if restart else 0
            feedback = []
            baseline_repairs = 0
            for revision in count(first):
                checked = _latest(self.rows, "AcceptanceAdapterChecked", revision=revision)
                from_baseline = revision > first and _baseline_adapter_repair(
                    _latest(self.rows, "AcceptanceAdapterRepair", revision=revision - 1))
                if from_baseline:
                    baseline_repairs += 1
                    # Replay checked revisions from legacy journals. A normal resume cannot grant a new repair.
                    if baseline_repairs > 2 and not checked:
                        raise ValueError("Acceptance adapter still has control errors after two baseline repairs")
                if repair := _latest(self.rows, "AcceptanceAdapterRepair", revision=revision):
                    feedback = self._still_errors(repair["findings"])
                    continue
                revised = _latest(self.rows, "AcceptanceTestsRevised")
                tests = revised or _latest(self.rows, "DraftChecked", step=1)
                if not revised and (started := _latest(self.rows, "AcceptanceTestRevisionStarted")):
                    tests = revised = self._revise_tests(started["findings"], baseline)
                self._verify_tests(tests)
                adapter = checked or self._draft_adapter(baseline, revision, feedback)
                # A newer checked draft owns the mutable file; earlier decisions still replay from the journal.
                latest = _latest(self.rows, "AcceptanceAdapterChecked")
                if latest["revision"] == revision and sha256(self._read(API_FILE)).hexdigest() != adapter["sha256"]:
                    raise ValueError("The checked API adapter changed")
                review = _latest(self.rows, "AcceptanceAdapterReviewed", revision=revision)
                # Owner 2026-12-03 (r5), as Design: the second adapter revision gets the mechanical checks and the red
                # control only; the earlier honesty findings are recorded for the owner, not blocking.
                final = revision >= 2
                if restart and revision == first:
                    feedback = []  # This adapter passed the gate before the owner restarted its baseline.
                elif review:
                    feedback = review["findings"]
                elif from_baseline:
                    if not _latest(self.rows, "AcceptanceAdapterReviewSkipped", revision=revision):
                        self._append("AcceptanceAdapterReviewSkipped", revision=revision, reason="baseline_repair")
                    feedback = []
                elif not final:
                    feedback = self._review_adapter(adapter)
                    self._append("AcceptanceAdapterReviewed", revision=revision, findings=feedback)
                else:  # This draft answered the earlier feedback; only its honesty findings stay open.
                    if honesty := [row for row in feedback if "verdict" in row]:
                        self._append("AcceptedWithFindings", revision=revision, findings=honesty, not_rereviewed=True)
                    feedback = []
                # A run reviewed by older code: accept honesty verdicts; a red-control execution error still blocks.
                if feedback and final and all("verdict" in row for row in feedback):
                    self._append("AcceptedWithFindings", revision=revision, findings=feedback, not_rereviewed=False)
                    feedback = []
                if feedback:
                    self._append("AcceptanceAdapterRepair", revision=revision, findings=feedback, source="review")
                    continue
                while True:
                    test_version = tests["version"]
                    # Replay the red report for older adapter revisions before using the current working files.
                    older = revision < latest["revision"]
                    if older:
                        control = _latest(self.rows, "AcceptanceBaseline", revision=revision)
                        feedback = [{"check": check, **row} for check, row in control["outcomes"].items()
                                    if row["status"] == "error"]
                        if not feedback:
                            raise ValueError("Cannot replay an older adapter revision without its error evidence")
                        break
                    control = self._red_control(baseline, revision, test_version)
                    control = self._apply_tester_report(control, tests, adapter)
                    feedback = [{"check": check, **row} for check, row in control["outcomes"].items()
                                if row["status"] == "error"]
                    feedback.extend({"check": check, "status": "outside_error", **issue, "evidence_ref": row["evidence_ref"]}
                                    for check, row in control["outcomes"].items() for issue in row.get("outside_errors", []))
                    if feedback:
                        self._stage_baseline_evidence(control["outcomes"])
                        adapter_errors = [row for row in feedback if row.get("repair_owner") == "adapter"]
                        if adapter_errors:
                            feedback = adapter_errors
                            for row in feedback:
                                row["problem"] = "Fix the adapter error using its raw response in baseline-evidence.json."
                            break
                        test_errors = [row for row in feedback if row.get("repair_owner") in {"test", "diagnosis"}]
                        if test_errors:
                            if revised:
                                raise ValueError("Baseline test/setup errors remain after the single test revision. "
                                                 "See baseline-evidence.json.")
                            # Give the blind author only their check IDs, source locations and prerequisite names.
                            findings = []
                            for row in test_errors:
                                why = row.get("reason", "")
                                locations = row.get("test_locations") or sorted(set(re.findall(r"\bac-\d+\.acc\.ts:\d+\b", why)))
                                problem = ("Check was blocked: " + why[:200] if why.startswith("Error: Missing acceptance prerequisite:")
                                           else "Check its setup and missing evidence at " + (", ".join(locations) or "its qaStep"))
                                findings.append({"check": row["check"], "problem": problem})
                            self._append("AcceptanceTestRevisionStarted", findings=findings)
                            tests = revised = self._revise_tests(findings, baseline)
                            continue
                        uncertain = [r["check"] for r in feedback if r.get("repair_owner") == "inconclusive"]
                        if uncertain:
                            raise ValueError("Inconclusive baseline prerequisites: " + ", ".join(uncertain)
                                             + ". See baseline-evidence.json.")
                        for row in feedback:
                            row["problem"] = "Baseline execution error. Read baseline-evidence.json."
                        break
                    weak = self._passing_findings(control)
                    if not weak:
                        self._verify_tests(tests)
                        self._lock_and_commit(parent, adapter)
                        return
                    if revised:
                        raise ValueError("Baseline check remains too_weak after the single test revision")
                    self._append("AcceptanceTestRevisionStarted", findings=weak)
                    tests = revised = self._revise_tests(weak, baseline)
                    try:
                        check_api_adapter(self.root, self.checks)
                        baseline.typecheck(self.root, self.checks)
                    except (OSError, ValueError, HarnessError, git._GitError) as exc:
                        feedback = [{"problem": str(exc)}]
                        break
                self._append("AcceptanceAdapterRepair", revision=revision, findings=feedback, source="baseline")

    def run(self, *, resume_reason: str = "", restart: tuple[int, str] | None = None, baseline_reason: str = "") -> dict:
        self.root.mkdir(parents=True, exist_ok=True)
        self._load()
        if restart is not None:
            self._restart(*restart)
        if baseline_reason:
            self._restart_baseline(baseline_reason)
        step_zero = _latest(self.rows, "StepFinished", step=0)
        step_one = _latest(self.rows, "StepFinished", step=1)
        preparatory_target = min(self.target, 2)
        self.step = min(int(bool(step_zero)) + int(bool(step_one)), preparatory_target)
        if _latest(self.rows, "StepFinished", step=preparatory_target):
            if self.target >= 3:
                return lane_visibility(self.store, self.store.read_state(self.run_id))["acceptance_lane"]
            self.step = min(self.target, 3)
            return self._set_status("completed")
        blocked = _active_block(self.rows)
        if blocked and not resume_reason:
            self.step = blocked["step"]
            return self._set_status("blocked", last_error=blocked["error"])
        if resume_reason and not blocked:
            raise HarnessError("acceptance_lane_not_blocked", "Only a blocked acceptance lane needs --resume.", run_id=self.run_id)
        journal = _lane_file(self.root, "journal.jsonl")
        if journal.exists():
            with journal.open("r+b") as handle:
                data = handle.read()
                handle.truncate(data.rfind(b"\n") + 1)  # A killed append can leave a partial final line.
        if blocked:
            self._append("LaneResumed", reason=resume_reason, blocked_version=blocked["version"])
        resumed = _latest(self.rows, "LaneResumed", step=self.step)
        self.resume_version = resumed["version"] if resumed else 0
        self._set_status("running", pid=os.getpid())
        try:
            self._initialize()
            if not step_zero:
                self._run_step(self._draft_checks, self._verify_draft, self._review, "", _FILES)
                step_zero = _latest(self.rows, "StepFinished", step=0)
            if self.target >= 1:
                draft = _latest(self.rows, "DraftChecked", step=0)
                self._verify_draft(draft)
                self.checks = draft["checks"]
                self.tests = output_paths(self.checks)
            if self.target >= 1 and not step_one:
                self.step = 1
                resumed = _latest(self.rows, "LaneResumed", step=1)
                self.resume_version = resumed["version"] if resumed else 0
                self._set_status("running", pid=os.getpid())
                self._stage_baseline_facts()
                self._stage_self_check(strict_steps=True)
                self._run_step(self._draft_tests, self._verify_tests, self._review_tests, step_zero["sha"], sorted(self.tests))
                step_one = _latest(self.rows, "StepFinished", step=1)
            if self.target >= 2:
                self.step = 2
                state = self.store.read_state(self.run_id)
                if not state.get("acceptance_design"):
                    waiting = self._set_status("waiting_design")
                    state = self.store.read_state(self.run_id)
                    if not state.get("acceptance_design"):
                        return waiting
                resumed = _latest(self.rows, "LaneResumed", step=2)
                self.resume_version = resumed["version"] if resumed else 0
                self._set_status("running", pid=os.getpid())
                self._run_adapter(state, step_one["sha"])
            return self._set_status("waiting_sa" if self.target >= 3 else "completed")
        except (OSError, ValueError, KeyError, TypeError, HarnessError, git._GitError, subprocess.TimeoutExpired) as exc:
            error = {"error_code": "acceptance_step_blocked", "message": str(exc)}
            self._append("LaneBlocked", error=error)
            return self._set_status("blocked", last_error=error)
