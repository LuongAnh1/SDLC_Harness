"""Chạy Plan đã duyệt qua các công đoạn thực thi và ghi journal để có thể tiếp tục.

`run_hoc_execution` lấy khóa thực thi theo run. `_Execution.run` đọc các mốc đã xong
để tiếp tục đúng công đoạn. Các agent làm việc trên worktree theo phạm vi trong Plan.

    S0 `_prepare`, `_create_agents` → S1/S2 `_base` viết và review base
        → nếu dừng ở checkpoint base: chờ owner
    S3 `_wave` → kiểm commit của agent → ghép vào worktree tích hợp
    S4 `_integration` → chạy pipeline → sửa theo ngân sách
    S5 `_final_review` → kiểm các finding và bằng chứng test
        → SA `run_acceptance` khi bật nghiệm thu, hoặc SQ `_qa` khi bật QA
        → SU `_ux` nếu bật ở mode B → S6 `_checkpoint`

Mỗi kết quả gate hoặc lượt sửa được ghi để các lần tiếp tục dùng lại. Lỗi chặn và
ngân sách cạn giữ run tại bước đang làm. Workflow bên ngoài xử lý việc duyệt cuối."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
from queue import Empty, Queue
from shlex import join as shell_join
from threading import Condition, Event, Lock, Thread, get_ident
from time import sleep
from typing import Protocol
from uuid import uuid4

from ...agents.execution import agent_state as states
from ...agents.execution import merge_queue as git
from ...agents.execution import packets
from ...agents.execution import qa_packets
from ...agents.execution import ux_packets
from ...core.config import Settings
from ...core.errors import HarnessError
from ...events import emit_current
from ...llm.codex import CodexMcp, CodexTurn
from ...profiles import VerificationStagePolicy, get_project_profile
from ...repo_context.plan_facts import package_of, stage_entry_files
from ...repo_context.providers import relative_import_closure
from ...repo_context.runtime_config import _workspaces
from ...storage.runtime import RuntimeStore
from ...verification.registry import resolve_verification_preparation_specs, resolve_verification_stage_specs
from ...verification.runner import HARNESS_LANE_STAGES, MAX_OUTPUT_CHARS, VerificationRunner, missing_new_module
from ...workspaces.agent_worktrees import AgentWorktrees
from ..acceptance.lane import lane_root, lane_visibility, process_alive, spawn_lane
from ..acceptance.runtime import cleanup_staged_sources
from ..acceptance import stage as acceptance
from .e2e import AGENT_CONFIG, SelectedTestRunner, e2e_command, fresh_run_database, run_selected_tests
from .report import execution_metrics, is_finding_repair_round, test_first_report
from .ux.report import evidence_html
from . import finding_edits as hoc_finding_edits, resources as hoc_resources, turn_selfcheck as hoc_turn_selfcheck
from .qa import evidence as hoc_qa
from .ux import dossier as hoc_ux
from .qa.runtime import OUTPUT as QA_OUTPUT, check_sources as check_qa_sources, run_evidence as run_qa_evidence
from .qa.runtime import staged_qa_files

_FIX_BUDGET = 2
_S5_SCOPE_REVIEW_LIMIT = 4
_G15_RETURNS = 2  # G15 blocks one turn may get back before it stops the run (owner 2026-11-29)
_MEMORY_RETURNS = 6  # memory pauses and held-back browser runs one QA turn may wait out
_MEMORY_WAIT_SAMPLES = 360  # a paused QA turn waits at most this many guard samples (30 min at 5 s), then the run stops
_GROW_SAMPLES = 6  # free RAM must hold one more group above the reserve this long (30 s) before a copy is added
# The one RAM part not measured per run: a Codex CLI agent and one of its shells (2026-11-30: two codex processes
# took ~90 MB). Copies are measured as they start and the browser part by a calibration visit.
_AGENT_MB = 150
_MIN_COPY_MB = 100  # floor for a measured copy cost (free RAM is noisy; a delta near 0 would mean unlimited copies)
_DEFAULT_SHARE = 0.08  # share of time a QA agent runs Playwright before a run measured its own (r4 epoch 4: 4-9 %)
_QUEUE_RISK = 0.05  # chance that a browser run waits in the queue that the start sizing accepts
_DB_STAGES = ("database_ready", "migrate_and_seed")
_CHECK_STAGES = {"typecheck", "unit", "api_database_integration", "service_health", "browser_e2e", "repository_e2e"}
_INTERRUPT = "Your previous turn was interrupted; the worktree may already hold part of the work."
_FAILURES = {"own_gate_failed", "merge_conflict", "integration_gate_failed"}
_FLOW_EVENTS = {
    "TurnMeasured", "TurnStopped", "MergeStarted", "MergeAborted", "StageStarted", "StageFinished",
    "PipelineFinished", "PipelineRepairStarted", "FinalReview", "FindingDisposition", "BudgetExtended",
    "ExecutionResumed",
    "AcceptanceWait", "AcceptanceRespawn",
    "AccAction", "AccFormatRetry", "AccEvidenceRun", "AccReview", "AccTriage", "AccRepairStarted", "AccCompleted",
    "AccCalibration", "AccSlots", "AccResources", "AccBrowserQueue", "AccAdapterReview", "AccSuTriageCompleted",
    "AccAdapterAcceptedWithFindings",  # r5: SA web adapter, second revision checked mechanically only
    "TestFirstSkipped", "TestFirstCorrection", "TestDispute", "TestDisputeRejected",
    "FindingTest", "FindingRecheck", "FindingRepairStarted", "FlakyRerun",
    "QaTurnStarted", "QaTurnChecked", "QaEvidenceRun", "QaRepairStarted", "QaReview", "QaFlakyRerun",
    "QaResources", "QaMemoryWait", "QaPaused", "QaSlots", "QaCalibration", "QaBrowserQueue", "TurnAlert",
    "QaReviewRerun",
    "UxEvidenceRun", "UxDossier", "UxReview", "UxRoundStarted", "UxRepairStarted", "UxFixAnswer",
    "UxTurnChecked", "UxCommit", "UxRecheck", "UxCompleted", "UxFlakyRerun",
}
_INTEGRATION_ROUNDS = 2
_BUDGET_EXHAUSTED = "Integration repair budget exhausted"
_QA_BUDGET_EXHAUSTED = "QA repair budget exhausted"
_UX_BUDGET_EXHAUSTED = "UX repair budget exhausted"
_INTEGRATION_BUDGET = "integration_repairs"
_QA_BUDGET = "qa_repairs"
_UX_BUDGET = "ux_repairs"
_BUDGET_PREFIXES = {_INTEGRATION_BUDGET: _BUDGET_EXHAUSTED, _QA_BUDGET: _QA_BUDGET_EXHAUSTED,
                    _UX_BUDGET: _UX_BUDGET_EXHAUSTED}
_BUDGET_EPOCHS = {_QA_BUDGET: "qa_epoch", _UX_BUDGET: "ux_epoch"}
# SU spends rounds on UI fixes and on the tests ux adapts to them (owner 2026-12-01); the others keep two
_DEFAULT_LIMITS = {_UX_BUDGET: 3}
_UX_TURN_TIMEOUT = 3600  # ux fixes the UI, adapts journeys and browser specs and runs them in one turn (owner 2026-12-01)
_FAILURE_TEXT = 12_000  # characters of failing-test detail a repair packet carries


class _Worker(Protocol):
    def turn(self, *, role: str, root: Path, task: str, timeout: int, read_only: bool = False,
             env: dict[str, str] | None = None, mcp: CodexMcp | None = None) -> CodexTurn: ...


@dataclass(frozen=True)
class HocExecutionContext:
    settings: Settings
    store: RuntimeStore
    run_id: str
    plan: Mapping[str, object]
    mode: str
    requirement_markdown: str
    design_markdown: str
    known_ids: Collection[str]
    barrels: Collection[str]
    verification_policy: VerificationStagePolicy
    worker: _Worker
    worktrees: AgentWorktrees
    gate_factory: Callable[..., Callable[[Path], git.GateResult]]
    timeout: int = 1800
    pause_after_base: bool = False
    new_design_files: Collection[str] = ()
    integration_facts: str = ""
    plan_report: str = ""
    pipeline_runner: VerificationRunner | None = None
    # Recreates the run database before each full pipeline (owner 2026-12-01); None uses e2e.fresh_run_database
    # with the real pipeline and nothing with a stand-in `pipeline_runner`.
    database_reset: Callable[[Path], None] | None = None
    selected_test_runner: SelectedTestRunner = run_selected_tests
    approval_commit: str | None = None
    # Opens the run's services for one integration turn and yields the turn's extra environment (e2e.py).
    e2e_session: Callable[[Path], AbstractContextManager[dict[str, str]]] | None = None
    seed_test_session: Callable[[Path], AbstractContextManager[dict[str, str]]] | None = None
    qa_enabled: bool = False
    requirement_trace: Mapping[str, object] = field(default_factory=dict)
    design_trace: Mapping[str, object] = field(default_factory=dict)
    qa_session: Callable[[Path], AbstractContextManager[dict[str, str]]] | None = None
    # One app copy per parallel QA slot, {name: env} (qa.runtime.qa_group_session); None shares one service.
    qa_group_session: Callable[[Path, list[str]], AbstractContextManager[dict[str, dict[str, str]]]] | None = None
    qa_parallel: int = 1
    # Real-time RAM guard of parallel QA batches (owner 2026-11-29): reserve and hard floor as % of the machine's RAM;
    # 0 turns it off. The probes are injectable for tests.
    ram_reserve_percent: int = 0
    ram_floor_percent: int = 0
    memory_total: Callable[[], int | None] | None = hoc_resources.total_ram_mb
    memory_probe: Callable[[], int | None] | None = None
    memory_interval: float | None = None
    # Measures the RAM one browser run takes on an app copy, (root, env, probe=...) -> {"browser_mb", "exit_code", ...}
    # (qa.runtime.calibrate_browser). With the reserve and the copy cost measured as copies start it sets how many
    # QA groups run at once (owner 2026-11-30: measured, never a fixed guess). None keeps the configured width.
    qa_calibrate: Callable[..., dict] | None = None
    # The line free RAM must stay above when groups start and browser runs get a slot: "safe" = the reserve,
    # "risky" = the floor plus one browser run (owner 2026-11-30, SDLC_HOC_QA_RAM_MODE).
    qa_ram_mode: str = "safe"
    qa_source_checker: Callable[[Path, list[str]], dict[str, list[dict[str, str]]]] = check_qa_sources
    qa_runner: Callable[..., tuple[dict, int]] = run_qa_evidence
    ux_enabled: bool = False
    ux_session: Callable[[Path], AbstractContextManager[dict]] | None = None
    ux_web_package: str | None = None
    test_first: bool = False
    acceptance_target: int | None = None
    acceptance_runner: Callable[..., dict] | None = None
    acceptance_typecheck: Callable[..., None] | None = None
    acceptance_browser: Callable[..., AbstractContextManager[CodexMcp | None]] | None = None


@dataclass(frozen=True)
class HocExecutionResult:
    status: str
    reason: str
    artifacts: dict[str, str]
    agent: str | None = None


@dataclass(frozen=True)
class _Actor:
    id: str
    number: int | None
    branch: str
    turns: tuple[tuple[str, ...], ...]
    units: dict[str, list[str]]


@dataclass(frozen=True)
class _Checked:
    result: git.QueueResult
    answer: str
    session_id: str
    causes: tuple[dict[str, str], ...] = ()
    details: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class _TestFirstChecked:
    files: list[dict[str, str]]
    session_id: str


class _Stopped(RuntimeError):
    pass


class _Interrupted(RuntimeError):
    pass




def run_hoc_execution(context: HocExecutionContext) -> HocExecutionResult:
    """Advance the approved run by one stage boundary."""

    with context.worktrees.manager.hoc_execution_lock(context.run_id):
        return _Execution(context).run()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def extend_integration_budget(
    store: RuntimeStore, run_id: str, *, limit: int, reason: str, budget: str = _INTEGRATION_BUDGET,
) -> dict[str, object]:
    """Owner action: raise the integration repair budget of a run stopped only by it, so continue-run resumes there.

    H, its commits and the journal stay as they are; the extension is one more journal event. The caller holds the
    run's H-OC execution lock.
    """

    directory = store.run_dir(run_id) / "hoc_execution"
    record_path, events_path = directory / "flow_v1.json", directory / "agent_events.jsonl"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    prefix = _BUDGET_PREFIXES[budget]
    if not str((record.get("stopped") or {}).get("reason", "")).startswith(prefix):
        label = prefix.split()[0].lower() if budget == _INTEGRATION_BUDGET else prefix.split()[0]
        raise HarnessError("budget_not_exhausted", f"The H-OC run did not stop on its {label} repair budget.",
                           run_id=run_id)
    events = [json.loads(line) for line in events_path.read_bytes().splitlines() if line.strip()]
    epoch_key = _BUDGET_EPOCHS.get(budget)
    epoch = record.get(epoch_key, 0)
    current = next((int(event["limit"]) for event in reversed(events)
                    if event["type"] == "BudgetExtended" and event.get("budget") == budget
                    and (epoch_key is None or event.get(epoch_key, 0) == epoch)),
                   _DEFAULT_LIMITS.get(budget, _INTEGRATION_ROUNDS))
    if limit <= current:
        raise HarnessError("budget_limit_invalid", f"The new limit must exceed the current {current} rounds.",
                           run_id=run_id)
    event = {"type": "BudgetExtended", "agent_id": "integration", "version": len(events) + 1,
             "budget": budget, "limit": limit, "previous": current, "reason": reason, "at": _now()}
    if epoch_key is not None:
        event[epoch_key] = epoch
    with events_path.open("ab") as log:
        log.write((json.dumps(event, ensure_ascii=True) + "\n").encode())
        log.flush()
        os.fsync(log.fileno())
    record.pop("stopped")
    store._write_json(record_path, record)
    return event


def resume_after_stop(store: RuntimeStore, run_id: str, *, reason: str) -> dict[str, object]:
    """Owner action: resume a run stopped by something other than a spent budget (a Harness defect fixed meanwhile,
    a killed process). H, its commits and the journal stay; one ExecutionResumed event lets the next call continue.
    The caller holds the run's H-OC execution lock.
    """

    directory = store.run_dir(run_id) / "hoc_execution"
    record_path, events_path = directory / "flow_v1.json", directory / "agent_events.jsonl"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    stopped = record.get("stopped") or _journal_stop(events_path)
    if not stopped:
        raise HarnessError("execution_not_stopped", "The H-OC run is not stopped.", run_id=run_id)
    if str(stopped.get("reason", "")).startswith(tuple(_BUDGET_PREFIXES.values())):
        raise HarnessError("execution_resume_budget", "A spent repair budget is resumed with adjust-budget.",
                           run_id=run_id)
    event = append_resumed(events_path, reason=reason, stopped_reason=stopped.get("reason"))
    record.pop("stopped", None)
    store._write_json(record_path, record)
    return event


def _journal_stop(events_path: Path) -> dict[str, object] | None:
    """The journal's last AgentStopped that no owner resume follows (r5 P43: the stop can fail before the flow record
    saves it, and the next replay would only copy it from the journal)."""

    if not events_path.is_file():
        return None
    for line in reversed(events_path.read_bytes().splitlines()):
        row = json.loads(line) if line.strip() else {}
        if row.get("type") in {"BudgetExtended", "ExecutionResumed"}:
            return None
        if row.get("type") == "AgentStopped":
            return {"agent": row["agent_id"], "reason": row["reason"]}
    return None


def _set_aside(events) -> list[tuple[int, int]]:
    """Journal version ranges an owner `rerun-qa-review` set aside: [first review of the rerun step, the rerun row)."""

    return [(int(row["from_version"]), int(row["version"])) for row in events if row["type"] == "QaReviewRerun"]


def _counts(row, cuts) -> bool:
    return not any(start <= row["version"] < end for start, end in cuts)


def rerun_last_review(store: RuntimeStore, run_id: str, *, reason: str, head: str) -> dict[str, object]:
    """Owner action `rerun-qa-review` (2026-11-30): review the current QA evidence again, without a repair round.

    r4 epoch 5: after a repair round two reviewers answered from their earlier review instead of the new evidence; the
    journal kept their verdicts and the next step was a repair round on outdated problems. One QaReviewRerun row sets
    every QA row of the epoch from the first review of the last reviewed step up to it aside (`_qa_events`); nothing is
    deleted, a stop is lifted like resume-execution. `head` must be that step's evidence head, H's HEAD by now. The
    caller holds the run's H-OC execution lock.
    """

    directory = store.run_dir(run_id) / "hoc_execution"
    record_path, events_path = directory / "flow_v1.json", directory / "agent_events.jsonl"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    events = [json.loads(line) for line in events_path.read_bytes().splitlines() if line.strip()]
    step, first, evidence_head = last_review(events, record.get("qa_epoch", 0), run_id=run_id)
    if head != evidence_head:
        raise HarnessError("qa_review_rerun_unavailable", "H is not at the head of the reviewed QA evidence.",
                           run_id=run_id)
    stopped = record.pop("stopped", None)
    if stopped:
        append_resumed(events_path, reason=f"rerun-qa-review: {reason}", stopped_reason=stopped.get("reason"))
        events = [json.loads(line) for line in events_path.read_bytes().splitlines() if line.strip()]
    event = {"type": "QaReviewRerun", "agent_id": "integration", "version": len(events) + 1,
             "qa_epoch": record.get("qa_epoch", 0), "step": step, "from_version": first, "head": evidence_head,
             "reason": reason, "at": _now()}
    with events_path.open("ab") as log:
        log.write((json.dumps(event, ensure_ascii=True) + "\n").encode())
        log.flush()
        os.fsync(log.fileno())
    store._write_json(record_path, record)
    return event


def last_review(events, epoch, *, run_id) -> tuple[str, int, str]:
    """(step, first journal version of its reviews, evidence head) of the last QA review of `epoch` still counting."""

    cuts = _set_aside(events)
    live = [row for row in events if row.get("qa_epoch", 0) == epoch and _counts(row, cuts)]
    reviews = [row for row in live if row["type"] == "QaReview"]
    if not reviews:
        raise HarnessError("qa_review_rerun_unavailable", "The current QA epoch has no review to run again.",
                           run_id=run_id)
    step = reviews[-1]["step"]
    evidence = [row for row in live if row["type"] == "QaEvidenceRun" and row["step"] in {step, step + "-flaky"}]
    if not evidence:
        raise HarnessError("qa_review_rerun_unavailable", f"No evidence run for {step}.", run_id=run_id)
    return step, min(row["version"] for row in reviews if row["step"] == step), str(evidence[-1]["head"])


def append_resumed(events_path: Path, *, reason: str, stopped_reason: object,
                   ux_epoch: int | None = None) -> dict[str, object]:
    """One ExecutionResumed journal row: an AgentStopped before it no longer stops a replay, and own-gate fix chains
    count again from here (owner resumes follow a fixed Harness defect or a new QA epoch)."""

    with events_path.open("r+b") as log:
        data = log.read()
        end = data.rfind(b"\n") + 1
        if end != len(data):
            log.truncate(end)
    events = [json.loads(line) for line in data[:end].splitlines() if line.strip()]
    if ux_epoch is not None:
        for row in reversed(events):
            if row["type"] == "ExecutionResumed" and row.get("ux_epoch") == ux_epoch and row["reason"] == reason:
                return row
    event = {"type": "ExecutionResumed", "agent_id": "integration", "version": len(events) + 1,
             "reason": reason, "stopped_reason": stopped_reason, "at": _now()}
    if ux_epoch is not None:
        event["ux_epoch"] = ux_epoch
    with events_path.open("ab") as log:
        log.write((json.dumps(event, ensure_ascii=True) + "\n").encode())
        log.flush()
        os.fsync(log.fileno())
    return event


_QA_WRITER = re.compile(r"qa(-g[1-9][0-9]*)?")
_QA_ROLE = re.compile(r"(reviewer-)?qa(-g[1-9][0-9]*)?")


def _qa_writer(role: str) -> bool:
    return _QA_WRITER.fullmatch(role) is not None


def _qa_role(role: str) -> bool:
    return _QA_ROLE.fullmatch(role) is not None


class _Execution:
    def __init__(self, ctx: HocExecutionContext):
        self.ctx = ctx
        self.dir = ctx.store.run_dir(ctx.run_id) / "hoc_execution"
        self.record_path = self.dir / "flow_v1.json"
        self.events_path = self.dir / "agent_events.jsonl"
        self.report_path = self.dir / "base_report_v1.json"
        self.execution_report = self.dir / "hoc_execution_report_v1.json"
        self.execution_notes = self.dir / "hoc_execution_report_v1.md"
        self.metrics_path = self.dir / "hoc_execution_metrics_v1.json"
        self.main = get_ident()
        self.requests = Queue()
        self.stop = Event()
        self._in_su = False
        self._in_sa = False
        self.stop_lock = Lock()
        self.stopped_by = None
        self.transport_error: HarnessError | None = None
        self._qa_env: dict[str, str] | None = None  # one services session shared by parallel QA turns
        self._qa_envs: dict[str, dict[str, str]] | None = None  # or the app copy each running QA role holds
        self._qa_pool: list[dict[str, str]] = []  # app copies no running QA role holds
        self._qa_queue: list[str] = []  # QA roles waiting for a copy, first come first served
        self._memory: hoc_resources.MemoryGuard | None = None  # set while a QA batch runs
        self._qa_live: dict[str, tuple[int, Event]] = {}  # running QA turns: start order and pause switch
        self._qa_live_lock = Lock()
        self._qa_copies = Condition(self._qa_live_lock)  # a copy came free or was added
        self._qa_paused = 0  # paused QA turns waiting for memory
        self._qa_group_mb: int | None = None  # measured RAM of one more group: its copy and agent, plus one browser run
        self._qa_turn_mb: int | None = None  # measured RAM a paused turn needs back: its agent and one browser run
        self._browsers: hoc_resources.BrowserQueue | None = None  # Playwright runs of a parallel QA batch
        self._qa_starts = 0
        self.h = ctx.worktrees.root(None)
        workspace = ctx.worktrees.manager.read(ctx.run_id)
        if ctx.mode not in {"a", "b"}:
            raise ValueError(f"Unknown H-OC execution mode {ctx.mode!r}")
        self.actors = {"base": _Actor("base", None, workspace.branch, (("base",),), {"base": ctx.plan["base"]["units"]})}
        self.actors["integration"] = _Actor(
            "integration", None, workspace.branch, (), {"integration": ctx.plan["integration"]["units"]},
        )
        for row in ctx.plan["schedule"][f"mode_{ctx.mode}"]["agents"]:
            name = row["agent_id"]
            number = int(name.removeprefix("agent-"))
            if name != f"agent-{number}" or number < 1 or name in self.actors:
                raise ValueError(f"Invalid H-OC agent identity {name!r}")
            turns = tuple(tuple(turn) for turn in row["turns"])
            units = {task: packets._tasks(ctx.plan, [task])[0]["units"] for turn in turns for task in turn}
            self.actors[name] = _Actor(name, number, f"{workspace.branch}-{name}", turns, units)
        self.unit_owners = {}
        for actor in self.actors.values():
            for task, units in actor.units.items():
                for unit in units:
                    if unit in self.unit_owners and self.unit_owners[unit] != (actor.id, task):
                        raise ValueError(f"Ambiguous H-OC ownership for unit {unit!r}")
                    self.unit_owners[unit] = (actor.id, task)
        self.barrels = packets._barrel_paths(ctx.plan, ctx.barrels)
        self.attributes = self.dir / "attributes"
        self.events = self._read_events()
        self.record = self._read_record()
        self.queue = git.MergeQueue()
        self.seq = 0
        specs = resolve_verification_stage_specs(ctx.verification_policy, run_id=ctx.run_id)
        self.commands = {spec.stage_id: spec.argv for spec in specs}
        self.test_rules = ctx.plan.get("test_rules", {})
        self.protected_paths = get_project_profile(ctx.verification_policy.project_profile_id).protected_paths
        self.unit_dirs = {
            PurePosixPath(item["path"]).parent.as_posix()
            for item in ctx.plan.get("tests", ()) if item.get("units") and packets.is_unit_test(item["path"], self.test_rules)
        } if any(spec.stage_id == "unit" and spec.result_report for spec in specs) else set()

    def _read_events(self) -> list[dict[str, object]]:
        if not self.events_path.exists():
            return []
        with self.events_path.open("r+b") as log:
            data = log.read()
            end = data.rfind(b"\n") + 1
            if end != len(data):
                log.truncate(end)
            events = [json.loads(line) for line in data[:end].splitlines()]
        if any(event.get("version") != index for index, event in enumerate(events, 1)):
            raise ValueError("Invalid H-OC event sequence")
        return events

    def _read_record(self) -> dict[str, object]:
        plan_sha = sha256(json.dumps(self.ctx.plan, sort_keys=True).encode()).hexdigest()
        identity = {"schema": "hoc_execution_flow_v1", "mode": self.ctx.mode, "plan_sha256": plan_sha}
        if self.ctx.approval_commit is not None:
            identity["approval_commit"] = self.ctx.approval_commit
        if self.record_path.is_file():
            record = json.loads(self.record_path.read_text(encoding="utf-8"))
            if any(record.get(key) != value for key, value in identity.items()):
                raise ValueError("The approved H-OC plan or mode changed")
            return record
        if self.events:
            raise ValueError("H-OC events exist without their flow record")
        head = self._head(self.h)
        if self.ctx.approval_commit is not None and head != self.ctx.approval_commit:
            raise ValueError("H moved before the approved execution started")
        return {**identity, "approval_commit": head}

    def _save(self, **fields: object) -> None:
        self.record.update(fields)
        self.ctx.store._write_json(self.record_path, self.record)

    def _head(self, root: Path) -> str:
        return git._git(root, "rev-parse", "--verify", "HEAD").stdout.decode("ascii").strip()

    def _merge_head(self, root: Path) -> str | None:
        result = git._git(root, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", check=False)
        if result.returncode not in (0, 1):
            raise git._GitError("Could not verify MERGE_HEAD")
        return result.stdout.decode("ascii").strip() if result.returncode == 0 else None

    def _last(self, event_type: str) -> dict[str, object] | None:
        return next((event for event in reversed(self.events) if event["type"] == event_type), None)

    @property
    def _uses_sa(self):
        return (self.ctx.acceptance_target or 0) >= 3

    def _last_resume(self) -> dict[str, object] | None:
        """The latest owner resume: a budget extension or a resume after a non-budget stop."""

        return next((event for event in reversed(self.events)
                     if event["type"] in {"BudgetExtended", "ExecutionResumed"}), None)

    def _runs_specs(self, role: str, kind: str) -> bool:
        """The integration task's working turns run its own browser specs against Harness-started services."""

        return self.ctx.e2e_session is not None and role == "integration" and kind in {"integration", "fix", "finding_tests"}

    def _integration_rounds(self) -> int:
        return self._budget_limit(_INTEGRATION_BUDGET)

    def _budget_limit(self, budget):
        epoch_key = _BUDGET_EPOCHS.get(budget)
        return next((int(row["limit"]) for row in reversed(self.events)
                     if row["type"] == "BudgetExtended" and row.get("budget") == budget
                     and (epoch_key is None or row.get(epoch_key, 0) == self.record.get(epoch_key, 0))),
                    _DEFAULT_LIMITS.get(budget, _INTEGRATION_ROUNDS))

    def _repair_round(self, stage: str) -> int:
        rounds = [row["round"] for row in self.events
                  if row["type"] == "PipelineRepairStarted" or (is_finding_repair_round(row) and not row.get("final_revision"))]
        if len(rounds) >= self._integration_rounds():
            raise _Stopped(f"{_BUDGET_EXHAUSTED} at {stage}")
        # Resume older journals without reusing a repair step number after a red retry.
        return max(rounds, default=0) + 1

    def _red_findings(self) -> dict[str, dict[str, object]]:
        active = {}
        for row in self.events:
            if row["type"] == "FindingTest" and row["phase"] == "red" and row["status"] == "failed":
                active[row["finding_id"]] = row
            if row["type"] == "TurnChecked" and row["result"] in {"queued", "no_changes"}:
                for key in row.get("superseded_tests", ()):
                    active.pop(key, None)
                if moves := row.get("finding_case_moves"):
                    active = {key: hoc_finding_edits.relocate(red, moves) for key, red in active.items()}
        return active

    def _repo_blobs(self, head: str) -> dict[str, tuple[str, str]]:
        """Read mode and blob ID by repository path from the committed tree."""
        blobs = {}
        tree = git._git(self.h, "ls-tree", "-rz", "--full-tree", head).stdout
        for item in tree.split(b"\0"):
            if not item:
                continue
            entry, path = item.split(b"\t", 1)
            mode, kind, oid = entry.split()
            if kind == b"blob":
                blobs[path.decode("utf-8", errors="surrogateescape")] = (mode.decode("ascii"), oid.decode("ascii"))
        return blobs

    def _finding_locks(self, path: str, blobs: Mapping[str, tuple[str, str]]) -> dict[str, str]:
        if path not in blobs:
            raise _Stopped(f"Finding test {path} is missing from its committed tree")

        def read_text(file):
            mode, oid = blobs[file]
            if mode == "120000":
                raise _Stopped(f"Finding test {path} depends on a symlink: {file}")
            return git._git(self.h, "cat-file", "blob", oid).stdout.decode("utf-8-sig")

        paths = relative_import_closure(self.h, path, read_text=read_text, is_file=blobs.__contains__)
        paths.update(file for file in blobs if packets.is_protected_path(file, self.protected_paths))
        for file in sorted(paths):
            if blobs[file][0] == "120000":
                raise _Stopped(f"Finding test {path} depends on a symlink: {file}")
        return {file: blobs[file][1] for file in sorted(paths)}

    def _selection_locks(self, selection, blobs):
        return {file: oid for path in packets.finding_paths(selection) for file, oid in self._finding_locks(path, blobs).items()}

    def _recorded_locks(self, red: Mapping[str, object]) -> dict[str, str]:
        paths = set(packets.finding_paths(red))
        if "locked_files" in red:
            locked = dict(red["locked_files"])
        else:
            locked = self._selection_locks(red, self._repo_blobs(red["head"]))
        for row in self.events:
            revised = paths.intersection(row.get("revised_case_files", ()))
            if revised and row["version"] > red["version"] and row.get("result") == "queued":
                blobs = self._repo_blobs(row["sha"])
                for path in revised:
                    if path in blobs:
                        locked[path] = blobs[path][1]
        return locked

    def _locked_tests(self) -> set[str]:
        return ({file for red in self._red_findings().values() for file in self._recorded_locks(red)}
                | {path for row in self._coverage_additions().values()
                   for path in row.get("coverage_paths", [row["coverage_path"]])})

    def _coverage_additions(self):
        return {row["finding_id"]: row for row in self.events
                if row["type"] == "FindingDisposition" and row["result"] in {
                    "coverage_added", "coverage_unreviewed", "corrected_test_passed", "cleanup_passed"}}

    def _audit_coverage_additions(self, head):
        for row in self._coverage_additions().values():
            for path in row.get("coverage_paths", [row["coverage_path"]]):
                reference = next((r["sha"] for r in reversed(self.events) if r["version"] > row["version"]
                                  and r.get("result") == "queued" and path in r.get("revised_case_files", ())), row["sha"])
                if git._git(self.h, "diff", "--quiet", reference, head, "--", f":(literal){path}", check=False).returncode:
                    raise _Stopped(f"Reviewed coverage test {path} changed after {row['finding_id']} was resolved")

    def _audit_finding_locks(self, head: str, reds: Collection[Mapping[str, object]]) -> None:
        if not reds:
            return
        blobs = self._repo_blobs(head)
        for red in reds:
            locked = self._recorded_locks(red)
            changed = {file for file, oid in locked.items() if file not in blobs or blobs[file][1] != oid}
            if not changed:
                # A newly added file can shadow an extensionless import without modifying its old target.
                current = self._selection_locks(red, blobs)
                changed = locked.keys() ^ current.keys()
            if changed:
                raise _Stopped(f"finding test {red['test']} changed after its red result: {', '.join(sorted(changed))}")

    def _allowed_red_unit_files(self) -> frozenset[str]:
        allowed = {}
        for row in self.events:
            if row["type"] == "TurnChecked" and row["result"] in {"queued", "no_changes"}:
                for key in row.get("superseded_tests", ()):
                    allowed.pop(key, None)
            if row["type"] != "FindingTest" or row["level"] != "unit":
                continue
            if row["phase"] == "red" and row["status"] == "failed":
                allowed[row["finding_id"]] = row["path"]
            elif row["phase"] == "green" and row["status"] == "passed":
                allowed.pop(row["finding_id"], None)
        return frozenset(allowed.values())

    def _projectable(self) -> list[dict[str, object]]:
        # An owner resume clears earlier agent stops (r4 2026-12-03: a resumed base kept "stopped" and the flow
        # reported a spent fix budget it never used).
        # Fix turns before it no longer count against the agent's fix budget, as for QA and UX chains (r4 2026-12-03:
        # agent-3 spent both fixes on a reviewer-scope defect and a resume would have stopped it at once).
        resumed = max((event["version"] for event in self.events if event["type"] == "ExecutionResumed"), default=0)
        return [{**event, "fix": False} if event["type"] == "TurnStarted" and event["version"] < resumed else event
                for event in self.events if event["type"] not in _FLOW_EVENTS
                and not (event["type"] == "AgentStopped" and event["version"] < resumed)]

    def _state(self, actor: _Actor) -> dict[str, object]:
        return states.project_agent(actor.id, actor.branch, actor.units, self._projectable(), fix_budget=_FIX_BUDGET)

    def _claims(self) -> dict[str, str]:
        claims = states.scope_claims(self._state(actor) for actor in self.actors.values())
        if self.record.get("wave_prepared"):  # the base ran before any agent branched: its claims lock nothing
            claims = {path: owner for path, owner in claims.items() if owner != "base"}
        return claims

    def _append(self, actor: _Actor, event_type: str, **fields: object) -> dict[str, object]:
        if self._in_su:
            fields.setdefault("ux_epoch", self._stage_epoch("SU"))
        event = {"type": event_type, "agent_id": actor.id, "version": len(self.events) + 1, **fields}
        with self.events_path.open("ab") as log:
            log.write((json.dumps(event, ensure_ascii=True) + "\n").encode())
            log.flush()
            os.fsync(log.fileno())
        self.events.append(event)
        if event_type not in _FLOW_EVENTS:
            self._snapshot(actor)
        public = {"TurnChecked": "hoc_turn_checked", "MergeFinished": "hoc_merge_finished",
                  "AgentStopped": "hoc_execution_stopped"}.get(event_type)
        if public:
            emit_current(category="workflow", event_type=public, message="", data={
                "agent_id": actor.id, "result": fields.get("result"), "sha": fields.get("sha"),
            })
        return event

    def _snapshot(self, actor: _Actor, *, local: bool = False) -> dict[str, object]:
        state = self._state(actor)
        self.ctx.store._write_json(self.dir / f"{actor.id}.json", state)
        if local:
            self.ctx.worktrees.stage_local_file(actor.number, name="agent-state.json", text=json.dumps(state, indent=2))
        return state

    def _on_main(self, fn: Callable, *args):
        if get_ident() == self.main:
            return fn(*args)
        result = Future()
        self.requests.put((fn, args, result))
        return result.result()

    def _serve(self, request) -> None:
        if request is not None:
            fn, args, result = request
            try:
                result.set_result(fn(*args))
            except Exception as exc:
                result.set_exception(exc)

    def _fail(self, actor: _Actor, reason: str) -> None:
        with self.stop_lock:
            if self.stopped_by is None:
                self.stopped_by = (actor, reason)
                self.stop.set()

    def _guard(self, actor: _Actor, fn: Callable, *args):
        try:
            return fn(*args)
        except _Interrupted:
            return None
        except Exception as exc:
            self._fail(actor, str(exc))
            return None

    def _result(self, status: str) -> HocExecutionResult:
        artifacts = {"flow": self.ctx.store.relative(self.record_path),
                     "agent_events": self.ctx.store.relative(self.events_path)}
        if self.report_path.is_file():
            artifacts["base_report"] = self.ctx.store.relative(self.report_path)
        for key, path in (
            ("execution_report", self.execution_report), ("execution_report_markdown", self.execution_notes),
            ("execution_metrics", self.metrics_path),
            ("qa_evidence", self.dir / "qa_evidence_v1.json"),
            ("qa_evidence_markdown", self.dir / "qa_evidence_v1.md"),
            ("acceptance_evidence", self.dir / acceptance.EVIDENCE_JSON),
            ("acceptance_evidence_markdown", self.dir / acceptance.EVIDENCE_MD),
            ("ux_evidence", self.dir / "ux_evidence_v1.json"),
            ("ux_evidence_markdown", self.dir / "ux_evidence_v1.md"),
            ("ux_evidence_html", self.dir / "ux_evidence_v1.html"),
        ):
            if path.is_file():
                artifacts[key] = self.ctx.store.relative(path)
        if self.stopped_by:
            actor, reason = self.stopped_by
            self._append(actor, "AgentStopped", reason=reason)
            self._save(stopped={"agent": actor.id, "reason": reason})
            return HocExecutionResult("stopped", reason, artifacts, actor.id)
        if self.record.get("stopped"):
            stop = self.record["stopped"]
            return HocExecutionResult("stopped", stop["reason"], artifacts, stop["agent"])
        if self.transport_error is not None:
            raise self.transport_error
        return HocExecutionResult(status, "", artifacts)

    def _stage_inputs(self, actor: _Actor) -> None:
        self.ctx.worktrees.stage_local_file(actor.number, name="design.md", text=self.ctx.design_markdown)
        self.ctx.worktrees.stage_local_file(actor.number, name="requirement.md", text=self.ctx.requirement_markdown)

    def _prepare(self, actor: _Actor, ids: tuple[str, ...] | None = None) -> None:
        results = self.ctx.worktrees.prepare(actor.number, verification_policy=self.ctx.verification_policy,
                                            preparation_ids=ids)
        failed = next((result for result in results if result.status != "passed"), None)
        if failed is not None:
            raise _Stopped(f"{failed.stage_id} failed: {failed.reason}")

    def _create_agents(self) -> str:
        for actor in self.actors.values():
            if actor.number is not None and not self.stop.is_set():
                self.ctx.worktrees.create(actor.number, base_sha=self.record["approval_commit"])
                self._prepare(actor, ("dependency_setup",))
        return _now()

    def _sync_agents(self) -> None:
        for actor in self.actors.values():
            if actor.number is None:
                continue
            if self.ctx.worktrees.merge(actor.number, sha=self.record["base_commit"], attributes_file=self.attributes):
                raise _Stopped(f"Base merge conflicted for {actor.id}")
            self._prepare(actor)
            self._stage_inputs(actor)
            self._snapshot(actor, local=True)

    def run(self) -> HocExecutionResult:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path.touch(exist_ok=True)
        self._save()
        if self.record.get("stopped"):
            return self._result("stopped")
        stopped = next((event for event in reversed(self.events) if event["type"] == "AgentStopped"), None)
        extended = self._last_resume()
        if stopped and not (extended and extended["version"] > stopped["version"]):  # an owner extension resumes
            self._save(stopped={"agent": stopped["agent_id"], "reason": stopped["reason"]})
            return self._result("stopped")
        self.attributes.write_text(git.attributes_content(self.barrels), encoding="utf-8")
        if "db_package" not in self.record:
            package_dirs, db_package = self._db_package()
            self._save(package_dirs=package_dirs, db_package=db_package)
        base = self.actors["base"]
        if "base_commit" not in self.record:
            self._stage_start("S0")
            if self.ctx.acceptance_target is not None:
                self._guard(base, self._wait_for_acceptance, base)
                if self.stop.is_set():
                    return self._result("stopped")
            self._guard(base, self._stage_inputs, base)
            if not self.stop.is_set():
                self._guard(base, self._prepare, base)
            if not self.stop.is_set():
                with ThreadPoolExecutor(max_workers=1) as pool:
                    setup = pool.submit(self._guard, base, self._create_agents)
                    self._guard(base, self._base, base)
                    self._stage_finish("S0", end=setup.result())
            return self._result("base_review_pending" if self.ctx.pause_after_base else "base_done")
        if self.ctx.pause_after_base and not self.record.get("wave_prepared"):
            return self._result("base_review_pending")
        if not self.record.get("wave_done"):
            self._stage_start("S3")
            if not self.record.get("wave_prepared"):
                self._guard(base, self._sync_agents)
                if not self.stop.is_set():
                    self._save(wave_prepared=True)
            if not self.stop.is_set():
                self._guard(base, self._wave)
            self._stage_finish("S3")
            if not self.stop.is_set():
                self._save(wave_done=True)
            return self._result("wave_done")
        integration = self.actors["integration"]
        if not self.record.get("integration_done"):
            self._stage_start("S4")
            self._guard(integration, self._integration)
            self._stage_finish("S4")
            if not self.stop.is_set():
                self._save(integration_done=True)
            return self._result("integration_done")
        if not self.record.get("execution_ready"):
            if not self.record.get("final_review_done"):
                self._stage_start("S5")
                self._guard(integration, self._final_review)
                self._stage_finish("S5")
                if not self.stop.is_set():
                    self._save(final_review_done=True)
                if self.ctx.qa_enabled or self._uses_sa:
                    return self._result("final_review_done")
            if self._uses_sa and not self.stop.is_set() and not self.record.get("acceptance_head"):
                self._in_sa = True
                try:
                    self._stage_start("SA")
                    self._guard(integration, acceptance.run_acceptance, self)
                    self._stage_finish("SA")
                finally:
                    self._in_sa = False
            if not self._uses_sa and self.ctx.qa_enabled and not self.stop.is_set() and not self.record.get("qa_done"):
                self._stage_start("SQ")
                self._guard(integration, self._qa)
                self._stage_finish("SQ")
                if not self.stop.is_set():
                    self._save(qa_done=True)
            if self.ctx.ux_enabled and self.ctx.mode == "b" and not self.stop.is_set() and not self.record.get("ux_done"):
                self._in_su = True
                self._save(ux_epoch=self._stage_epoch("SU"))
                self._stage_start("SU")
                self._guard(integration, self._ux)
                self._stage_finish("SU")
                if self.stop.is_set():
                    return self._result("stopped")
                self._save(ux_done=True)
                self._in_su = False
            if not self.stop.is_set():
                self._stage_start("S6")
                self._guard(integration, self._checkpoint)
                if not self.stop.is_set():
                    self._save(execution_ready=True)
        return self._result("execution_review_pending")

    def _wait_for_acceptance(self, actor: _Actor) -> None:
        started, outcome, waited = _now(), "interrupted", False
        target = min(self.ctx.acceptance_target, 2)
        log_ref = self.ctx.store.relative(lane_root(self.ctx.store, self.ctx.run_id) / "lane.log")
        respawn = self._last("AcceptanceRespawn")
        try:
            while True:
                state = self.ctx.store.read_state(self.ctx.run_id)
                progress = lane_visibility(self.ctx.store, state).get("acceptance_lane", {})
                status = progress.get("status")
                step = progress.get("step", -1)
                if (status in {"completed", "waiting_sa"} and step >= target) or (self._uses_sa and step >= 3):
                    outcome = "completed"
                    return
                if status not in {"queued", "running", "waiting_design"}:
                    outcome = "blocked"
                    error = (progress.get("last_error") or {}).get("message") or f"Acceptance step {target} is unavailable"
                    raise _Stopped(f"Acceptance lane: {error}")
                pid = progress.get("pid")
                if not process_alive(pid) and not (respawn and pid != respawn.get("pid") and process_alive(respawn.get("pid"))):
                    if respawn:
                        outcome = "blocked"
                        raise _Stopped(f"Acceptance process exited before step {target}. See {log_ref}")
                    try:
                        pid = spawn_lane(self.ctx.store, self.ctx.run_id)
                    except (OSError, ValueError) as exc:
                        outcome = "blocked"
                        raise _Stopped(f"Acceptance could not restart: {exc}. See {log_ref}") from exc
                    respawn = self._append(actor, "AcceptanceRespawn", stage="S0", pid=pid, log_ref=log_ref)
                waited = True
                sleep(20)
        finally:
            if waited or outcome == "blocked":
                self._append(actor, "AcceptanceWait", stage="S0", started_at=started, ended_at=_now(), status=outcome)

    def _stage_epoch(self, stage):
        if stage == "SU":
            return self.record.get("ux_epoch", 0)
        return self.record.get("qa_epoch", 0) if stage in {"SQ", "SA", "S6"} else 0

    def _stage_epochs(self, stage: str) -> dict[str, int]:
        if stage == "SU":
            return {"ux_epoch": self._stage_epoch(stage)}
        epochs = {"qa_epoch": self._stage_epoch(stage)}
        if stage == "S6" and self._stage_epoch("SU"):
            epochs["ux_epoch"] = self._stage_epoch("SU")
        return epochs

    def _stage_start(self, stage: str) -> None:
        epochs = self._stage_epochs(stage)
        if not any(row["type"] == "StageStarted" and row["stage"] == stage
                   and all(row.get(key, 0) == epoch for key, epoch in epochs.items()) for row in self.events):
            self._append(self.actors["base"], "StageStarted", stage=stage, started_at=_now(), **epochs,
                         agents=[actor.id for actor in self.actors.values() if actor.number is not None] if stage == "S3" else [])

    def _stage_finish(self, stage: str, *, end: str | None = None) -> None:
        if self.transport_error is not None and self.stopped_by is None:
            return
        extended = self._last_resume()
        since = extended["version"] if extended else 0  # a stage stopped before an owner extension finishes again
        epochs = self._stage_epochs(stage)
        if not any(row["type"] == "StageFinished" and row["stage"] == stage and row["version"] > since
                   and all(row.get(key, 0) == epoch for key, epoch in epochs.items()) for row in self.events):
            self._append(self.actors["base"], "StageFinished", stage=stage, ended_at=end or _now(), **epochs,
                         status="stopped" if self.stop.is_set() else "done")

    def _db_package(self) -> tuple[list[str], str | None]:
        specs = resolve_verification_preparation_specs(self.ctx.verification_policy, run_id=self.ctx.run_id)
        trigger = next((spec.trigger_path for spec in specs if spec.preparation_id == "generated_source_setup"), None)
        if trigger is None:
            return [], None
        dirs = [PurePosixPath(row["manifest"]).parent.as_posix() for row in _workspaces(self.h)]
        package = package_of(trigger, dirs)
        return dirs, package if package or "." in dirs else None

    def _gate(
        self, root: Path, previous: str | None = None, *, finding_unit_files: frozenset[str] = frozenset(),
        required_green_unit_files: frozenset[str] = frozenset(),
    ) -> git.GateResult:
        extras = ()
        db_package = self.record.get("db_package")
        if previous and db_package is not None:
            changed = git._changed(root, previous, "HEAD")
            if any(package_of(path, self.record["package_dirs"]) == db_package for path in changed):
                extras = _DB_STAGES
        options = {}
        allowed = self._on_main(self._allowed_red_unit_files)
        if allowed:
            options["allowed_red_unit_files"] = allowed
        if finding_unit_files:
            options["finding_unit_files"] = finding_unit_files
        if required_green_unit_files:
            options["required_green_unit_files"] = required_green_unit_files
        return self.ctx.gate_factory(extra_stage_ids=extras, **options)(root)

    def _base_barrel_gate(self, root: Path) -> git.GateResult | None:
        if not self.barrels:
            return None
        # A repair may leave a failed base commit in HEAD's ancestry. Check the complete base delta.
        changed = git._changed(root, self.record["approval_commit"], "HEAD")
        return git.barrel_gate(root, changed & self.barrels)

    def _actor_events(self, actor: _Actor, kind: str) -> list[dict[str, object]]:
        return [event for event in self.events if event["type"] == kind and event["agent_id"] == actor.id]

    def _unfinished(self, actor: _Actor) -> dict[str, object] | None:
        starts = self._actor_events(actor, "TurnStarted")
        completed = (*self._actor_events(actor, "TurnChecked"), *self._actor_events(actor, "TestFirstChecked"))
        if starts and starts[-1]["version"] > max((row["version"] for row in completed), default=0):
            return starts[-1]
        return None

    def _call(
        self, actor: _Actor, role: str, root: Path, kind: str, task: str, *,
        read_only: bool = False, format_only: bool = False, blocked: int = 0, continuation: str | None = None,
        held: int = 0, mcp: CodexMcp | None = None, env: dict[str, str] | None = None,
    ) -> CodexTurn:
        """One worker turn. `continuation` is what a resumed Codex thread gets instead of `task` (the thread already
        holds the task; owner 2026-11-29: "continue" is enough), `task` stays complete for a fresh session. `env` is
        the environment of a session the caller already opened (SU's ux turn runs tests on its services).

        During a parallel QA batch the memory guard may pause the turn or hold back one of its browser runs; the
        turn then waits for memory and continues in its session (`held` counts those, `_MEMORY_RETURNS` at most)."""

        if self.stop.is_set():
            raise _Interrupted("Execution is stopping")
        start = _now()
        reply = None
        failure = None
        transport_failed = False
        returned = None
        memory = None
        guard = self._memory if _qa_writer(role) else None
        cancel = Event() if guard else None
        machine = {"cancel": cancel} if guard else {}
        if mcp is not None:
            machine["mcp"] = mcp
        try:
            if guard:
                with self._qa_live_lock:
                    self._qa_starts += 1
                    self._qa_live[role] = (self._qa_starts, cancel)
            measured = next((row for row in reversed(self.events)
                             if row["type"] == "TurnMeasured" and row["role"] == role
                             and (not self._in_su or row.get("ux_epoch") == self._stage_epoch("SU"))), None)
            if measured and measured.get("transport_failed"):
                continuation = continuation or (
                    f"Continue where you stopped: your previous turn was cut off ({measured.get('error')}). Your "
                    "work so far is in the worktree. Finish the same task and end your answer exactly as it asks.")
                if not task.startswith(_INTERRUPT):
                    task = _INTERRUPT + "\n\n" + task
            timeout = max(self.ctx.timeout, _UX_TURN_TIMEOUT) if role == "ux" else self.ctx.timeout
            if env is not None:
                session = lambda _root: nullcontext(env)  # noqa: E731 - the caller's open session
            elif _qa_writer(role):
                shared = (self._qa_envs or {}).get(role) or self._qa_env
                session = (lambda _root: nullcontext(shared)) if shared is not None else self.ctx.qa_session
            else:
                session = self.ctx.e2e_session if self._runs_specs(role, kind) else None
            if session:
                finding_writer = role == "integration" and (
                    kind == "finding_tests" or (kind == "fix" and (self._unfinished(actor) or {}).get("finding_tests")))
                seed_session = self.ctx.seed_test_session if finding_writer and not format_only else None
                with session(root) as turn_env, (seed_session(root) if seed_session else nullcontext({})) as seed_env:
                    reply = self.ctx.worker.turn(role=role, root=root, task=task, timeout=timeout,
                                                 read_only=read_only, env={**turn_env, **seed_env}, continuation=continuation, **machine)
            else:
                reply = self.ctx.worker.turn(role=role, root=root, task=task, timeout=timeout,
                                             read_only=read_only, continuation=continuation, **machine)
            if reply.outside:
                raise _Stopped("G13 outside worktree: " + ", ".join(reply.outside))
            if (read_only or format_only) and reply.touched:
                raise _Stopped(f"{kind} turn edited files")
            return reply
        except Exception as exc:
            failure = str(exc)
            if isinstance(exc, HarnessError) and exc.error_code == "llm_transport_failed":
                transport_failed = True
                with self.stop_lock:
                    if self.transport_error is None:
                        self.transport_error = exc
                    self.stop.set()
                raise _Interrupted(failure) from exc
            if isinstance(exc, HarnessError) and exc.error_code == "hoc_forbidden_command" and blocked < _G15_RETURNS:
                # G15 returns the turn to its agent in the same session (owner 2026-11-29): the worker killed the
                # command as it started, and all three G15 stops of r4 were harmless commands that stopped a run.
                returned = failure
            elif (isinstance(exc, HarnessError) and exc.error_code == "hoc_turn_paused"
                  and guard is not None and held < _MEMORY_RETURNS):
                memory = exc.error_code
            else:
                self._fail(actor, failure)
                raise
        finally:
            if guard:
                with self._qa_live_lock:
                    self._qa_live.pop(role, None)
                if self._browsers is not None:  # a killed Playwright never gives its browser slot back
                    self._browsers.release_holder(((self._qa_envs or {}).get(role) or {}).get("SDLC_QA_COPY", ""))
            self._on_main(self._measure, actor, kind, role, start, _now(), reply, failure, format_only, transport_failed)
        if memory == "hoc_turn_paused":
            waited, level = self._wait_after_pause(guard)
            self._qa_event("QaPaused", role=role, free_mb=guard.free_mb, reserve_mb=guard.reserve_mb, resume_mb=level,
                           waited_seconds=waited, detail=failure[:300])
            if waited is None:
                raise _Stopped(f"{role} was paused for memory and free RAM did not stay at {level} MB within "
                               f"{_MEMORY_WAIT_SAMPLES * guard.interval / 60:.0f} min; free RAM, then resume-execution")
            note = ("The Harness paused your previous turn because the machine ran short of memory; there is memory "
                    "again now. Continue where you stopped (your work so far is in the worktree) and end your answer "
                    "exactly as the task asks.")
            return self._call(actor, role, root, kind, note + "\n\n" + task, read_only=read_only,
                              format_only=format_only, blocked=blocked, continuation=note, held=held + 1, mcp=mcp,
                              env=env)
        action = "MCP tools" if returned.startswith("G15 forbidden MCP tool ") else "commands"
        note = (f"G15: the Harness stopped one of your {action} as it started.\n{returned}\nDo not run it again. "
                "Continue the same task without it and end your answer exactly as the task asks.")
        return self._call(actor, role, root, kind, note + "\n\n" + task, read_only=read_only,
                          format_only=format_only, blocked=blocked + 1, continuation=note, held=held, mcp=mcp, env=env)

    def _pause_youngest(self) -> None:
        """Hard memory limit: pause the QA turn that started last, also when it is the only one (owner 2026-11-30:
        the last turn waits for stable RAM too)."""

        with self._qa_live_lock:
            if self._qa_live:
                _, cancel = max(self._qa_live.values(), key=lambda item: item[0])
                cancel.set()

    def _wait_after_pause(self, guard):
        """Wait until free RAM stays at the resume level for `hold` samples; one paused turn resumes per window.
        Level: the reserve while other QA turns run; alone, room above the floor for its agent and one browser run
        (its copy keeps its services while the turn is paused, so the reserve may stay out of reach). (seconds or None,
        level)."""

        def level():
            if self._qa_live or not self._qa_turn_mb:
                return guard.reserve_mb
            return min(guard.reserve_mb, guard.floor_mb + self._qa_turn_mb)

        with self._qa_live_lock:
            self._qa_paused += 1
        try:
            return guard.wait_steady(level, limit=_MEMORY_WAIT_SAMPLES * guard.interval), level()
        finally:
            with self._qa_live_lock:
                self._qa_paused -= 1

    @contextmanager
    def _qa_guard(self, step: str):
        """Watch free RAM in real time over one QA batch, sequential ones too (owner 2026-11-29: reserve 15 %, floor
        4 %; 2026-11-30: the only running group needs it most)."""

        total = self.ctx.memory_total() if self.ctx.memory_total else None
        if not self.ctx.ram_reserve_percent or not total or self._memory is not None:
            yield
            return
        guard = hoc_resources.MemoryGuard(
            reserve_mb=total * self.ctx.ram_reserve_percent // 100, floor_mb=total * self.ctx.ram_floor_percent // 100,
            on_hard=self._pause_youngest, **({"probe": self.ctx.memory_probe} if self.ctx.memory_probe else {}),
            **({"interval": self.ctx.memory_interval} if self.ctx.memory_interval else {}),
        )
        self._memory = guard
        try:
            with guard:
                yield
        finally:
            self._memory = None
            if not any(row["step"] == step for row in self._qa_events("QaResources")):
                self._qa_event("QaResources", step=step, total_mb=total, reserve_mb=guard.reserve_mb,
                               floor_mb=guard.floor_mb, min_free_mb=guard.min_free_mb, samples=guard.samples,
                               soft_samples=guard.soft_samples, pauses=guard.hard_calls)

    def _measure(self, actor, kind, role, start, end, reply, failure, format_only, transport_failed) -> None:
        self._append(actor, "TurnMeasured", turn_kind=kind, role=role, started_at=start, ended_at=end,
                     usage=reply.completion.usage if reply else {}, session_id=reply.session_id if reply else None,
                     error=failure, format_only=format_only, transport_failed=transport_failed,
                     **({"stage": "SA", "qa_epoch": self._stage_epoch("SA")} if self._in_sa else
                        {"qa_epoch": self.record.get("qa_epoch", 0)} if _qa_role(role) else {}))
        if _qa_writer(role):
            self._turn_alert(actor, role, start, end, failure)

    def _turn_alert(self, actor, role, start, end, failure) -> None:
        """Log (never block) a QA writer turn that ran far longer than its peers or hit the time limit (owner
        2026-11-29: an outlier turn usually means the Harness gave it a wrong context or tool)."""

        def minutes(row_start, row_end):
            return (datetime.fromisoformat(row_end) - datetime.fromisoformat(row_start)).total_seconds() / 60

        epoch = self.record.get("qa_epoch", 0)
        totals: dict[str, float] = {}  # a group's time is the sum of its turns (r4 epoch 3: g1 = 30 + 18 min)
        for row in self.events:
            if row["type"] == "TurnMeasured" and _qa_writer(str(row["role"])) and row.get("qa_epoch", 0) == epoch:
                totals[row["role"]] = totals.get(row["role"], 0.0) + minutes(row["started_at"], row["ended_at"])
        took = totals.get(role, minutes(start, end))
        if failure and "TimeoutExpired" in failure:
            reason = "the turn hit the turn time limit"
        else:
            peers = sorted(value for name, value in totals.items() if name != role)
            already = any(row["type"] == "TurnAlert" and row["role"] == role and row.get("qa_epoch", 0) == epoch
                          and "median" in row["reason"] for row in self.events)
            if already or len(peers) < 2 or took < 10 or took <= 1.5 * peers[len(peers) // 2]:
                return  # 10 min: short turns (and fake ones) jitter too much to compare
            reason = f"the group ran {took:.1f} min against a peer median of {peers[len(peers) // 2]:.1f} min"
        self._append(actor, "TurnAlert", role=role, minutes=round(took, 1), reason=reason, qa_epoch=epoch)

    def _formatted(self, actor, role, root, kind, task, parse, *, read_only=False, mcp=None, env=None):
        options = {"mcp": mcp} if mcp is not None else {}
        if env is not None:
            options["env"] = env
        reply = self._call(actor, role, root, kind, task, read_only=read_only, **options)
        try:
            return reply, parse(reply.completion.content)
        except ValueError as exc:
            # The retry names what was unreadable (r4 epoch 4: two QA reviewers, told nothing, repeated the same
            # verdict and stopped the run), like the QA writers' own retry in `_qa_turn`.
            reply = self._call(
                actor, role, root, kind,
                f"Format-only retry. Do not change any file.\nThe Harness could not read your answer: {exc}\n\n" + task,
                read_only=read_only, format_only=True, **options,
            )
        return reply, parse(reply.completion.content)

    def _scope(self, actor: _Actor, tasks: Collection[str]) -> tuple[frozenset[str], set[str]]:
        claims = self._claims()
        extensions = {path for path, owner in claims.items() if owner == actor.id
                      and not packets.is_protected_path(path, self.protected_paths)}
        foreign = claims.keys() - extensions
        scope = packets.write_scope(self.ctx.plan, list(tasks), barrels=self.barrels)
        allowed = (scope | extensions) - foreign - self._locked_tests()
        return frozenset(path for path in allowed if not packets.is_protected_path(path, self.protected_paths)
                         and not self._qa_reserved(path)), extensions

    def _qa_reserved(self, path):
        return self.ctx.qa_enabled and os.path.normcase(path).replace("\\", "/").startswith("tests/qa/")

    def _accept(self, actor: _Actor, tasks: list[str], files: tuple[str, ...], evidence: dict) -> tuple[dict, ...]:
        claims = self._claims()
        conflicts = tuple(self._parallel(path, (), (claims[path],)) for path in files
                          if path in claims and claims[path] != actor.id)
        if not conflicts:
            self._append(actor, "ScopeExtended", groups=tasks, files=files, evidence=evidence)
        return conflicts

    def _parallel(self, path: str, tasks, agents) -> dict[str, str]:
        return {"file": path, "cause": "parallel",
                "detail": f"Tasks {', '.join(tasks) or 'none'} · agents {', '.join(agents)}"}

    def _check_blocked(self, status: packets.TurnEnd, scope: Collection[str]) -> None:
        if status.status == "blocked":
            if status.path in scope:
                raise _Stopped(f"G14 BLOCKED cited a path inside the turn scope: {status.path}")
            raise _Stopped(f"BLOCKED: {status.path} {status.reason}")

    def _review_scope(self, actor, tasks, root, files, answer, scope, parent, repair_requests, *,
                      region_files=(), finding_writer=False):
        outside = packets.classify_outside_files(
            self.ctx.plan, files, mode=self.ctx.mode, agent_id=actor.id, barrels=self.barrels,
            claims=self._on_main(self._claims),
            concurrent=None if self.record.get("wave_prepared") else (),  # before the wave only the base works
        )
        if set(outside) != set(files):
            raise _Stopped("A shared barrel was unexpectedly rejected by the scope check")
        strict = tuple(self._parallel(path, item.tasks, item.agents) for path, item in outside.items()
                       if item.kind == "parallel")
        if strict and not repair_requests:
            return strict, {}

        def reasons(text):
            entries = packets.parse_out_of_scope(text)
            if entries.keys() - outside.keys() <= set(region_files) and outside.keys() <= entries.keys():
                return {path: entries[path] for path in outside}
            raise ValueError("Missing or unexpected Out of scope rows")

        try:
            why = reasons(answer)
        except ValueError:
            self_check = hoc_turn_selfcheck.stage(self.ctx.worktrees, actor.number, scope=sorted(scope),
                                                 outside_files=sorted(files))
            report = self._call(actor, actor.id, root, "reasons", packets.reasons_only_packet(files) + self_check,
                                format_only=True)
            self._check_blocked(packets.parse_turn_end(report.completion.content), scope)
            why = reasons(report.completion.content)
        diff = git.worktree_diff(root, files, against=parent or "HEAD")
        task = packets.reviewer_scope_packet(self.ctx.plan, tasks, outside=outside, reasons=why, diff=diff,
                                             repair_requests=repair_requests)
        if finding_writer:
            task += ("\nJudge the need for each outside test file and the impact of its diff on other tests or "
                     "consumers. For an adverse impact, cite the changed code, when it runs, and what it affects. "
                     "The final finding review assesses overall coverage.")
        _, verdicts = self._formatted(
            actor, f"reviewer-scope-{actor.id}", root, "reviewer-scope", task,
            lambda text: packets.parse_scope_review(text, files), read_only=True,
        )
        rejected = tuple({"file": path, "cause": "review_rejected", "detail": item.reason}
                         for path, item in verdicts.items() if item.verdict == "reject")
        evidence = {path: {"class": outside[path].kind, "why": why[path], "reason": item.reason}
                    for path, item in verdicts.items()}
        if repair_requests:
            for path, item in verdicts.items():
                evidence[path].update(verdict=item.verdict, agents=outside[path].agents, tasks=outside[path].tasks)
            if not rejected and git.worktree_diff(root, files, against=parent or "HEAD") != diff:
                raise _Stopped("The product repair diff changed during scope review")
            return rejected, evidence
        if rejected:
            return rejected, {}
        return self._on_main(self._accept, actor, tasks, files, evidence), {}

    def _start(self, actor, tasks, kind, *, fix=None, fixes=None, sync_head=None, step=None,
               route_id=None, integration_pass=None, count_fix=True, finding_tests=None, test_first=None):
        root = self.ctx.worktrees.root(actor.number)
        state = self._state(actor)
        inbox = states.undelivered(state, self._projectable())
        self._append(actor, "Delivered", delivered_version=state["state_version"])
        started = self._append(
            actor, "TurnStarted", groups=tasks, turn_kind=kind, fix=kind == "fix" and count_fix, fix_packet=fix,
            fixes=fixes, sync_head=sync_head, start_head=self._head(root), started_at=_now(),
            step=step, route_id=route_id, integration_pass=integration_pass, finding_tests=finding_tests,
            **({"test_first_version": test_first["version"]} if test_first else {}),
        )
        self._snapshot(actor, local=True)
        return started, inbox

    def _resume_inbox(self, actor, started) -> list[dict[str, object]]:
        earlier = [event for event in self._projectable() if event["version"] < started["version"]]
        deliveries = [event for event in earlier if event["type"] == "Delivered" and event["agent_id"] == actor.id]
        after = deliveries[-2]["delivered_version"] if len(deliveries) > 1 else 0
        self._snapshot(actor, local=True)
        return states.undelivered({"agent_id": actor.id, "delivered_version": after}, earlier)

    def _unit_intents(self, tasks):
        return [row for row in packets.turn_test_intents(self.ctx.plan, tasks) if row["level"] == "unit"]

    def _start_code(self, actor, tasks, kind):
        if not self.ctx.test_first:
            return self._start(actor, tasks, kind)
        checked = self._pending_test_first(actor)
        if checked:
            root = self.ctx.worktrees.root(actor.number)
            self._check_test_first_blobs(root, checked)
            return self._start(actor, tasks, kind, test_first=checked)
        step = "test-first-" + "+".join(tasks)
        if self._unit_intents(tasks):
            return self._start(actor, tasks, "test_first", step=step)
        if not any(row["step"] == step for row in self._actor_events(actor, "TestFirstSkipped")):
            self._append(actor, "TestFirstSkipped", groups=tasks, step=step, reason="no_unit_intents")
        return self._start(actor, tasks, kind)

    def _pending_test_first(self, actor):
        checks = self._actor_events(actor, "TestFirstChecked")
        starts = self._actor_events(actor, "TurnStarted")
        return checks[-1] if checks and checks[-1]["version"] > starts[-1]["version"] else None

    def _test_first_locks(self):
        if not self.ctx.test_first:
            return {}
        locks = {}
        for event in self.events:
            if event["type"] == "TestFirstChecked":
                for file in event["files"]:
                    locks.setdefault(file["path"], {**file, "groups": event["groups"], "step": event["step"],
                                                     "turn_version": event["turn_version"]})
            elif event["type"] == "TestDispute" and self._active_test_first_event(event):
                locks[event["file"]]["blob"] = event["new_blob"]
        return locks

    def _active_test_first_event(self, event):
        epoch = self._stage_epoch("SU")
        if event.get("ux_epoch", epoch) == epoch:
            return True
        start = self.record.get("ux_start_head")
        # A rerun may keep a prefix of SU, including disputes already committed in that prefix.
        return bool(start and event["type"] == "TestDispute" and git._git(
            self.h, "merge-base", "--is-ancestor", event["sha"], start, check=False,
        ).returncode == 0)

    def _audit_test_first_head(self):
        locks = self._test_first_locks()
        if not locks:
            return
        blobs = self._repo_blobs(self._head(self.h))
        changed = self._mismatched_test_blobs(blobs, {path: lock["blob"] for path, lock in locks.items()})
        if changed:
            raise _Stopped("H does not contain the locked test-first blobs: " + ", ".join(sorted(changed)))

    def _check_test_first_blobs(self, root, checked):
        changed = [row["path"] for row in checked["files"] if git.worktree_blob(root, row["path"]) != row["blob"]]
        if changed:
            raise _Stopped("Test-first files changed before step C: " + ", ".join(changed))

    def _test_first_job(self, actor, root, started, inbox, interrupted):
        tasks, version = started["groups"], started["version"]
        scope, extensions = self._on_main(self._scope, actor, tasks)
        intents = self._unit_intents(tasks)
        test_scope = {path for path in scope if packets.is_unit_test(path, self.test_rules)}
        intent_files = {row["path"] for row in intents}
        attached = {path for task in packets._tasks(self.ctx.plan, tasks) for path in task["tests"]}
        existing = sorted(test_scope & (attached | extensions))
        corrections = self._on_main(self._actor_events, actor, "TestFirstCorrection")
        prior = next((row for row in corrections if row["turn_version"] == version), None)
        correction = prior["problems"] if prior else []
        session_id = prior["session_id"] if prior else None
        self_check = hoc_turn_selfcheck.stage(self.ctx.worktrees, actor.number, scope=sorted(test_scope),
                                             intent_files=sorted(intent_files))
        while True:
            if self._head(root) != started["start_head"] or self._merge_head(root):
                raise _Stopped("Test-first turn changed the Harness-owned Git state")
            packet = packets.turn_packet(
                self.ctx.plan, tasks, mode=self.ctx.mode, role=actor.id, barrels=self.barrels,
                new_design_files=self.ctx.new_design_files, typecheck=self.commands["typecheck"],
                unit=self.commands["unit"], events=inbox, extensions=extensions, protected_paths=self.protected_paths,
                test_first_step={"intents": intents, "existing_tests": existing, "correction": correction},
            ) + self_check
            if interrupted:
                packet = _INTERRUPT + "\n\n" + packet
            reply = self._call(actor, actor.id, root, "test_first", packet, continuation=packet if interrupted else None)
            interrupted = False
            if session_id is not None and reply.session_id != session_id:
                raise _Stopped("Test-first correction did not reuse its session")
            session_id = reply.session_id
            rows, problems = self._check_test_first_answer(root, started, reply.completion.content, test_scope, intent_files)
            if not problems:
                return _TestFirstChecked(rows, session_id)
            if correction:
                raise _Stopped("Test-first correction failed: " + "; ".join(f"{row['file']}: {row['problem']}" for row in problems))
            self._on_main(self._record_test_first_correction, actor, started, session_id, problems)
            correction = problems

    def _record_test_first_correction(self, actor, started, session_id, problems):
        self._append(actor, "TestFirstCorrection", groups=started["groups"], step=started["step"],
                     turn_version=started["version"], session_id=session_id, problems=problems)

    def _check_test_first_answer(self, root, started, answer, scope, intent_files):
        if self._head(root) != started["start_head"] or self._merge_head(root):
            raise _Stopped("Test-first turn changed the Harness-owned Git state")
        changed = {row[3:] for row in git._paths(git._status(root))}
        problems = [{"file": path, "problem": "only in-scope unit test files may change"} for path in sorted(changed - scope)]
        problems += [{"file": path, "problem": "intent file missing"} for path in sorted(intent_files)
                     if not (root / path).is_file()]
        if problems:
            return [], problems
        try:
            self._check_blocked(packets.parse_turn_end(answer), scope)
            tests = packets.parse_test_first(answer, intent_files=intent_files, changed_tests=changed)
        except ValueError as exc:
            return [], [{"file": "Test-first table", "problem": str(exc)}]
        locks = self._on_main(self._test_first_locks)
        rows = []
        for path, row in tests.items():
            blob = git.worktree_blob(root, path, write=True) if path in scope else None
            if not blob:
                problems.append({"file": path, "problem": "missing, unsafe or outside the unit test scope"})
                continue
            if path in locks and blob != locks[path]["blob"]:
                problems.append({"file": path, "problem": "locked test changed; restore the locked version"})
                continue
            gate = self.ctx.gate_factory(unit_file=path)(root)
            status = (gate.unit_statuses or {}).get(path)
            missing_new = status == "load_error" and missing_new_module(gate.summary, path, self.ctx.new_design_files)
            matches = ((row["expect"] == "red" and not gate.ok and (status == "failed" or missing_new))
                       or (row["expect"] == "already_holds" and gate.ok and status == "passed"))
            if matches and gate.log_ref:
                rows.append({**row, "path": path, "status": status, "log_ref": gate.log_ref, "blob": blob})
            else:
                problem = {
                    "load_error": f"cannot load: {gate.summary}",
                    "passed": "declared red but passes",
                    "failed": "declared already_holds but fails",
                }.get(status, f"unit gate produced no verified result: {gate.summary}")
                problems.append({"file": path, "problem": problem if gate.log_ref else "unit gate did not retain a log"})
        if self._head(root) != started["start_head"] or self._merge_head(root) or (
            changed != {row[3:] for row in git._paths(git._status(root))}
        ) or any(git.worktree_blob(root, row["path"]) != row["blob"] for row in rows):
            raise _Stopped("The unit gate changed the test-first snapshot")
        return rows, problems

    def _record_test_first(self, actor, started, checked):
        locks = self._test_first_locks()
        for row in checked.files:
            if row["path"] in locks and locks[row["path"]]["blob"] != row["blob"]:
                raise _Stopped(f"Test-first lock moved while checking {row['path']}")
        self._append(actor, "TestFirstChecked", groups=started["groups"], step=started["step"], files=checked.files,
                     turn_version=started["version"], session_id=checked.session_id, received_at=_now())
        self._snapshot(actor, local=True)

    def _test_first_edits(self, root, parent=None, files=None, required=()):
        locks = self._test_first_locks()
        if not locks:
            return {}
        if files is None:
            if parent:
                with git._preview_index(root) as env:
                    files = git._paths(git._git(root, "diff", "--cached", "--name-only", "--no-renames", "-z",
                                                parent, "--", env=env).stdout)
            else:
                files = {row[3:] for row in git._paths(git._status(root))}
        return git.locked_test_edits(root, locks, set(files).union(required), write=True)

    def _test_first_rejection(self, path, reason):
        return {"file": path, "cause": "test_first_locked", "detail": reason}

    def _review_test_disputes(self, actor, tasks, root, answer, edits):
        if not edits:
            return {}, ()
        try:
            why = packets.parse_test_disputes(answer)
        except ValueError as exc:
            return {}, tuple(self._test_first_rejection(path, str(exc)) for path in edits)
        rejected = []
        disputed = {}
        for path, (lock, new) in edits.items():
            if not new or path not in why:
                reason = "Keep the locked test as a regular file" if not new else "No Test disputes row for the locked test"
                rejected.append(self._test_first_rejection(path, reason))
            else:
                disputed[path] = (lock, new)
        if not disputed:
            return {}, tuple(rejected)
        outside = {path: packets.OutsideFile("test_first_locked", tuple(lock["groups"]))
                   for path, (lock, _) in disputed.items()}
        evidence = {path: {key: lock[key] for key in ("expect", "log_ref", "why")}
                    for path, (lock, _) in disputed.items()}
        diff = "\n\n".join(
            f"{path}\n" + git._git(root, "diff", "--no-ext-diff", lock["blob"], new, "--").stdout.decode("utf-8", "replace")
            for path, (lock, new) in disputed.items()
        )
        packet = packets.reviewer_scope_packet(self.ctx.plan, tasks, outside=outside,
                                               reasons={path: why[path] for path in disputed}, diff=diff,
                                               test_first_evidence=evidence)
        _, verdicts = self._formatted(actor, f"reviewer-scope-{actor.id}", root, "reviewer-scope", packet,
                                      lambda text: packets.parse_scope_review(text, disputed), read_only=True)
        accepted = {}
        for path, verdict in verdicts.items():
            lock, new = disputed[path]
            row = {"file": path, "old_blob": lock["blob"], "new_blob": new, "why": why[path], "reason": verdict.reason,
                   "groups": tasks, "test_first_turn": lock["turn_version"]}
            if verdict.verdict == "accept":
                accepted[path] = row
            else:
                self._on_main(self._append_test_dispute, actor, "TestDisputeRejected", row)
                rejected.append(self._test_first_rejection(path, verdict.reason))
        return accepted, tuple(rejected)

    def _append_test_dispute(self, actor, kind, fields):
        self._append(actor, kind, **fields)

    def _existing_integration_checks(self, root, changed):
        if not changed:
            return set()
        baseline = self.record["approval_commit"]
        existing = git._paths(git._git(
            root, "ls-tree", "-r", "-z", "--name-only", baseline, "--", *(f":(literal){path}" for path in changed),
        ).stdout)
        if not existing:
            return set()

        def read_manifest(path):
            return git._git(root, "show", f"{baseline}:{path}", check=False).stdout

        names = {}
        for directory in self.record["package_dirs"]:
            path = (PurePosixPath(directory) / "package.json").as_posix()
            try:
                manifest = json.loads(read_manifest(path))
            except ValueError:
                continue
            if isinstance(manifest, dict) and isinstance(manifest.get("name"), str):
                names[manifest["name"]] = directory
        commands = [(argv, stage.cwd)
                    for stage in resolve_verification_stage_specs(self.ctx.verification_policy, run_id=self.ctx.run_id)
                    if stage.stage_id in _CHECK_STAGES
                    for argv in (stage.argv, *stage.additional_argv)]
        entries = stage_entry_files(commands, names, read_manifest=read_manifest)
        planned = {row["path"] for row in self.ctx.plan.get("tests", ())}
        suffixes = tuple(self.test_rules.get("test_suffixes", ()))
        roots = self.test_rules.get("e2e_roots", ())
        return {path for path in existing if path in entries or path in planned or path.endswith(suffixes)
                or packets.is_e2e_spec(path, roots)}

    def _review_existing_integration_checks(self, actor, root, answer, *, excluded):
        changed = {row[3:] for row in git._paths(git._status(root))}
        files = self._existing_integration_checks(root, changed - excluded)
        if not files:
            return {}
        reasons = packets.parse_test_disputes(answer)
        diff = git.worktree_diff(root, sorted(files))
        task = packets.reviewer_existing_checks_packet(files, reasons=reasons, diff=diff)
        _, verdicts = self._formatted(
            actor, "reviewer-scope-integration", root, "reviewer-scope", task,
            lambda text: packets.parse_existing_check_review(text, files, reasons=reasons, known_ids=self.ctx.known_ids),
            read_only=True,
        )
        return verdicts

    def _check_test_first_commit(self, actor, root, parent, editable_head, reviewed, check, allowed, message, required):
        edits = self._test_first_edits(root, parent, required=required)
        causes = tuple(self._test_first_rejection(path, "The locked test or its reviewed edit changed")
                       for path, (lock, new) in edits.items()
                       if path not in reviewed or (lock["blob"], new) != (reviewed[path]["old_blob"], reviewed[path]["new_blob"]))
        if causes:
            return git.QueueResult("scope_rejected", files=tuple(row["file"] for row in causes)), causes
        if self._head(root) != editable_head or self._merge_head(root) != parent:
            raise _Stopped("A worker changed the Harness-owned Git state")
        # Serialize the check, commit and lock journal update. Run the real gate back on the worker.
        result = check(root, scope=allowed, barrels=(), gate=lambda _: git.GateResult(True, "scope", "", ""), message=message)
        if result.sha:
            if required or edits:
                locks = self._test_first_locks()
                expected = {path: locks[path]["blob"] for path in required}
                expected.update({path: new for path, (_, new) in edits.items()})
                changed = self._mismatched_test_blobs(self._repo_blobs(result.sha), expected)
                if changed:
                    raise _Stopped("Submitted commit differs from the checked tests: " + ", ".join(sorted(changed)))
            for path in edits:
                self._append(actor, "TestDispute", sha=result.sha, **reviewed[path])
        return result, ()

    def _turn_job(self, actor, started, inbox, interrupted=False) -> _Checked | _TestFirstChecked:
        if self.stop.is_set():
            raise _Interrupted("Execution is stopping")
        root = self.ctx.worktrees.root(actor.number)
        if started["turn_kind"] == "test_first":
            return self._test_first_job(actor, root, started, inbox, interrupted)
        tasks = started["groups"]
        kind, sync = started["turn_kind"], started.get("sync_head")
        fix = dict(started["fix_packet"]) if started.get("fix_packet") else None
        parent = self._merge_head(root)
        pending = ()
        current_head = self._head(root)
        if interrupted and current_head != started["start_head"]:
            parents = git._git(root, "show", "-s", "--format=%P", "HEAD").stdout.decode("ascii").split()
            if not sync or parents != [started["start_head"], sync]:
                raise _Stopped("Interrupted turn left an unrecorded commit")
        if sync and parent is None and current_head == started["start_head"]:
            if not interrupted or not git._status(root):
                pending = self.ctx.worktrees.merge(actor.number, sha=sync, attributes_file=self.attributes,
                                                   keep_conflict=True)
                parent = self._merge_head(root)
                if parent is None:
                    self._prepare(actor)
            elif git._git(root, "merge-base", "--is-ancestor", sync, "HEAD", check=False).returncode != 0:
                raise _Stopped("Interrupted repair has uncommitted edits before H was synced")
        if parent:
            pending = pending or tuple(sorted(git._paths(git._git(root, "diff", "--name-only", "-z",
                                                                  "--diff-filter=U", "--").stdout)))
        scope_tasks = list(actor.units) if parent else tasks
        scope, extensions = self._on_main(self._scope, actor, scope_tasks)
        route_id = started.get("route_id")
        route = self._on_main(self._routed_request, actor, route_id) if route_id else None
        repair_requests = (route["requests"] if route and route["kind"] == "integration"
                           and self.record.get("wave_done") and not self.record.get("integration_done") else ())
        if route and route["kind"] == "reviewer" and self.record.get("integration_done") and not self.record.get("final_review_done"):
            repair_requests = route["findings"]
        outside_conflicts = set(pending) - scope
        if repair_requests and outside_conflicts:
            locked_findings = self._on_main(self._locked_tests)
            outside_conflicts = {path for path in outside_conflicts if path in locked_findings or self._qa_reserved(path)
                                 or packets.is_protected_path(path, self.protected_paths)
                                 or path.casefold().startswith("docs/sdlc-local/")}
        if outside_conflicts:
            raise _Stopped("Merge conflicts outside total agent scope: " + ", ".join(sorted(outside_conflicts)))
        if fix is not None:
            fix.update(merged_latest=bool(sync and not parent), pending_conflicts=pending)
        finding_tests = started.get("finding_tests")
        locked = self._on_main(self._locked_tests)
        authorized = {}
        if finding_tests and finding_tests.get("final_revision"):
            for item in finding_tests["findings"]:
                for path, lines in hoc_finding_edits.targets([item]).items():
                    if path in locked or item.get("dispute_decision"):
                        authorized.setdefault(path, set()).update(lines)
        scope = set(scope) | authorized.keys()
        test_first_locks = self._on_main(self._test_first_locks)
        test_first = next((row for row in reversed(self.events) if row["type"] == "TestFirstChecked"
                           and row["agent_id"] == actor.id and row["groups"] == tasks), None) if self.ctx.test_first else None
        required_tests = frozenset(row["path"] for row in test_first["files"]) if test_first else frozenset()
        packet = packets.turn_packet(
            self.ctx.plan, tasks, mode=self.ctx.mode, role=actor.id, barrels=self.barrels,
            new_design_files=self.ctx.new_design_files, typecheck=self.commands["typecheck"], unit=self.commands["unit"],
            events=inbox, fix=fix, extensions=extensions, integration_pass=started.get("integration_pass"),
            integration_facts=self.ctx.integration_facts,
            e2e_command=e2e_command() if self._runs_specs(actor.id, kind) else None,
            expect_red=finding_tests is not None, protected_paths=self.protected_paths,
            test_first_locked=test_first_locks.keys(),
            repair_requests=repair_requests,
        )
        if locked and not finding_tests:
            packet += "\nFinding tests locked for the rest of the run: " + ", ".join(sorted(locked)) + "\n"
        if finding_tests:
            packet += packets.finding_tests_packet(
                finding_tests["findings"], correction=finding_tests["correction"], locked=locked - authorized.keys(),
                unit_dirs=self.unit_dirs, final_revision=finding_tests.get("final_revision", False),
            )
            if self.ctx.seed_test_session and self._runs_specs(actor.id, kind):
                packet += packets.SEED_TEST_INSTRUCTIONS
        declared = packets.write_scope(self.ctx.plan, tasks, barrels=self.barrels) | extensions
        if parent:
            packet += ("\nA Git merge is pending. Explain any necessary resolution outside these files for review.\n"
                       if repair_requests else "\nA Git merge is pending. Resolve it within your total agent scope.\n")
            packet += "\n".join(f"- {path}" for path in sorted(scope))
        if declared - scope and not parent:
            packet += "\nThese files are outside your current write scope: " + ", ".join(sorted(declared - scope))
        ids = {item["finding_id"] for item in route["findings"]} if route and route["kind"] == "reviewer" else None
        answer_findings = ids if ids is not None else {item["finding_id"] for item in (fix or {}).get("findings", ())}
        origin = None
        if finding_tests:
            starts = self._on_main(self._actor_events, actor, "TurnStarted")
            origin = next(row["start_head"] for row in starts if row.get("step") == started["step"])
        packet += hoc_turn_selfcheck.stage(
            self.ctx.worktrees, actor.number, scope=sorted(scope), units=sorted(self.unit_owners), findings=sorted(answer_findings),
            # The merge gate compares a staged preview against MERGE_HEAD. Check table shape here without staging it.
            check_worktree=parent is None and not finding_tests,
            locked_tests={path: {"blob": lock["blob"]} for path, lock in test_first_locks.items()},
            required_locked_tests=sorted(required_tests),
            **({"region_base": origin, "region_targets": {p: list(lines) for p, lines in authorized.items()}}
               if authorized else {}),
        )
        if interrupted:
            packet = _INTERRUPT + "\n\n" + packet
        message = f"H-OC {actor.id} {kind}: {', '.join(tasks)}"
        editable_head = self._head(root)
        roots = self.test_rules.get("e2e_roots", ())

        def is_test(path):
            return packets.is_e2e_spec(path, roots) or packets.is_unit_test(path, self.test_rules)

        previous_selections = []
        if finding_tests and finding_tests["correction"]:
            previous_selections = [selection for row in self._on_main(self._actor_events, actor, "TurnChecked")
                                   if row["result"] in {"queued", "no_changes"}
                                   for selection in row.get("finding_tests", ())]

        case_moves = {}
        regions, region_feedback = {}, {}

        def parse(text):
            nonlocal regions, region_feedback
            case_moves.clear()
            status = packets.parse_turn_end(text)
            if not finding_tests or status.status == "blocked":
                return status, None
            changed = {record[3:] for record in git._paths(git._status(root))}
            if any(not is_test(path) for path in changed):
                return status, None  # The test-only scope rejection takes precedence over the table.
            turn_files = (changed | git._changed(root, origin, editable_head)) - (locked - authorized.keys())
            new_unit_paths = set()
            previous_units = {}
            if finding_tests.get("final_revision"):
                previous_units = {row["path"]: row["finding_id"] for row in finding_tests["findings"]
                                  if row.get("level") == "unit"}
            if self.unit_dirs:
                for path in turn_files:
                    file = root / path
                    if (packets.is_unit_test(path, self.test_rules) and PurePosixPath(path).parent.as_posix() in self.unit_dirs
                            and file.is_file() and file.resolve() == file
                            and (path in previous_units or not git._git(root, "ls-tree", "-z", origin, "--",
                                                                       f":(literal){path}").stdout)):
                        new_unit_paths.add(path)
            result, regions, region_feedback = hoc_finding_edits.assess(root, origin, authorized, text)
            if region_feedback:
                return status, None
            modified, removed, moves = result
            case_moves.update(moves)
            selection = packets.parse_finding_tests(
                text, [item["finding_id"] for item in finding_tests["findings"]], scope | (changed - locked) | (locked & declared),
                roots, new_unit_paths=new_unit_paths, changed_paths=turn_files, correction=finding_tests["correction"],
                allow_untestable={item["finding_id"] for item in finding_tests["findings"]
                                  if finding_tests.get("final_revision") and (item.get("untestable_reason")
                                      or item.get("dispute_decision") == "invalid_finding")},
                previous_unit_owners=previous_units,
                previous_selections=[hoc_finding_edits.relocate(row, moves) for row in previous_selections],
            )
            if authorized or any(item.get("dispute_decision") for item in finding_tests["findings"]):
                by_id = {row["finding_id"]: row for row in selection}
                for item in finding_tests["findings"]:
                    if not item.get("dispute_decision"):
                        continue
                    choice = by_id[item["finding_id"]]
                    retained = set()
                    for case in packets.finding_selectors(item):
                        if packets.finding_case_name(case) not in removed:
                            retained.add(packets.finding_case_name(hoc_finding_edits.relocate(case, moves)))
                    new = {packets.finding_case_name(c) for c in packets.finding_selectors(choice)}
                    targets = set(item["review_tests"])
                    if targets - {"new"} - modified or retained - new or (removed - retained).intersection(new):
                        raise ValueError(f"{item['finding_id']}: revise the specified cases and declare every retained case")
                    additions = [c for c in packets.finding_selectors(choice) if packets.finding_case_name(c) not in retained]
                    if item["dispute_decision"] == "repair_test" and (not new or
                            ("new" in targets and not any(c["path"] in turn_files for c in additions))):
                        raise ValueError(f"{item['finding_id']}: declare a corrected runnable test")
            return status, selection

        replay = self.record.get("scope_review_replay", {})
        last_check = next((row for row in reversed(self._actor_events(actor, "TurnChecked"))
                           if row.get("route_id") == route_id), None) if replay and route_id else None
        replaying = last_check is not None and last_check["version"] == replay["check_version"]
        if replaying:
            patch = git._git(root, "diff", "--no-ext-diff", "--binary", "HEAD").stdout
            if (parent or editable_head != replay["head"] or sha256(patch).hexdigest() != replay["patch_sha256"]
                    or git._git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout
                    or not states.repair_scope_rejected(last_check)):
                raise _Stopped("The worktree no longer matches the submitted scope review")
            answer, session_id = replay["answer"], last_check["session_id"]
            status, selection = parse(answer)
        else:
            reply, (status, selection) = self._formatted(actor, actor.id, root, kind, packet, parse)
            answer, session_id = reply.completion.content, reply.session_id
        self._check_blocked(status, scope)
        if started.get("test_first_version") and session_id != test_first["session_id"]:
            raise _Stopped("Test-first step C did not reuse the step T session")
        details = {"finding_tests": selection} if selection is not None else {}
        if regions and not region_feedback:
            reasons = packets.parse_out_of_scope(answer)
            task = ("# reviewer-scope shared finding tests\nRead-only. Review the following shared-source changes "
                    "and their stated reasons. The diff omits the authorized test statements. Accept only changes "
                    "needed for these findings that preserve all other tests and their effective coverage. "
                    "Return one | File | Verdict | Reason | row per file, with accept or reject.\n" +
                    "\n".join(packets._finding_line(item) for item in finding_tests["findings"]) + "\n" +
                    "\n".join(f"File: {p}\nWriter's reason: {reasons[p]}\n{edit['diff']}" for p, edit in regions.items()))
            _, verdicts = self._formatted(actor, "reviewer-scope-integration", root, "reviewer-scope", task,
                                          lambda text: packets.parse_scope_review(text, regions), read_only=True)
            details["finding_region_review"] = {
                p: {**regions[p], "why": reasons[p], "verdict": v.verdict, "reason": v.reason}
                for p, v in verdicts.items()}
            for path, verdict in verdicts.items():
                if verdict.verdict == "reject":
                    region_feedback[path] = verdict.reason + "\n" + regions[path]["diff"]
        if region_feedback:
            causes = tuple({"file": p, "cause": "finding_region", "detail": why} for p, why in region_feedback.items())
            details["finding_region_repair"] = True
            return _Checked(git.QueueResult("scope_rejected", files=tuple(region_feedback)), answer, session_id,
                            causes, details)
        if case_moves:
            details["finding_case_moves"] = case_moves
        if selection is not None and finding_tests.get("final_revision"):
            details["superseded_tests"] = [item["finding_id"] for item in finding_tests["findings"]
                                           if item.get("dispute_decision") in {"repair_test", "invalid_finding"}]
            details["revised_case_files"] = sorted(authorized)
        if replaying:
            details["replays_scope_check"] = last_check["version"]
        if test_first:
            details["test_first_turn"] = test_first["turn_version"]
        if ids is not None:
            details["rejections"] = packets.parse_rejected_findings(answer, ids)
        if actor.id == "integration" and route_id is None and (
            started.get("integration_pass") is not None or (started.get("step") or "").startswith("pipeline-repair-")
        ):
            details["product_fixes"] = packets.parse_product_fixes(answer, self.unit_owners.keys())
        before = editable_head if actor.number is None and not finding_tests else None
        check = git.check_merge_resolution if parent else git.check_turn
        unit_files = frozenset(row["path"] for row in (selection or ()) if row["level"] == "unit")
        typecheck_only = (actor.id == "integration" and not finding_tests and not route_id
                          and not self._on_main(self._allowed_red_unit_files))

        def gate(path):
            if typecheck_only:
                return self.ctx.gate_factory(typecheck_only=True)(path)
            if actor.id == "base" and "base_commit" not in self.record:
                if failed := self._base_barrel_gate(path):
                    return failed
            return self._gate(path, before, finding_unit_files=unit_files, required_green_unit_files=required_tests)

        lock_keys = {os.path.normcase(path) for path in locked}
        edits = self._on_main(self._test_first_edits, root, parent, None, required_tests) if self.ctx.test_first else {}
        reviewable = {path: edit for path, edit in edits.items()
                      if os.path.normcase(path) not in lock_keys and not packets.is_protected_path(path, self.protected_paths)
                      and not self._qa_reserved(path) and (not finding_tests or is_test(path))}
        reviewed, dispute_causes = self._review_test_disputes(actor, tasks, root, answer, reviewable)
        dispute_causes += tuple(self._test_first_rejection(path, "Another scope rule protects the locked test")
                                for path in edits.keys() - reviewable.keys())
        if dispute_causes:
            return _Checked(git.QueueResult("scope_rejected", files=tuple(row["file"] for row in dispute_causes)),
                            answer, session_id, dispute_causes, details)
        if actor.id == "integration":
            whole_file_edits = {path for path, lines in authorized.items() if None in lines}
            verdicts = self._review_existing_integration_checks(actor, root, answer, excluded=locked - whole_file_edits)
            if verdicts:
                details["existing_check_review"] = verdicts
            rejected = tuple({"file": path, "cause": "review_rejected", "detail": (
                f"{row['evidence']} Restore the existing checks. During integration or a pipeline repair, report a product "
                "defect in Product fixes if the restored check fails.")}
                for path, row in verdicts.items() if row["verdict"] == "weakened")
            if rejected:
                return _Checked(git.QueueResult("scope_rejected", files=tuple(row["file"] for row in rejected)),
                                answer, session_id, rejected, details)

        def checked(repair_files=()):
            for path, edit in regions.items():
                file = root / path
                if file.resolve() != file or not file.is_file() or sha256(file.read_bytes()).hexdigest() != edit["sha256"]:
                    raise _Stopped(f"Shared test changed after scope review: {path}")
            if self._head(root) != editable_head or self._merge_head(root) != parent:
                raise _Stopped("A worker changed the Harness-owned Git state")
            allowed, _ = self._on_main(self._scope, actor, scope_tasks)
            allowed = {path for path in allowed.union(unit_files, reviewed, repair_files, authorized)
                       if (os.path.normcase(path) not in lock_keys or path in authorized)
                       and not packets.is_protected_path(path, self.protected_paths) and not self._qa_reserved(path)
                       and (not finding_tests or is_test(path))}
            if not self.ctx.test_first:
                return check(root, scope=allowed, barrels=(), gate=gate, message=message), ()
            result, causes = self._on_main(self._check_test_first_commit, actor, root, parent, editable_head,
                                           reviewed, check, allowed, message, required_tests)
            if result.sha:
                outcome = gate(root)
                result = git.QueueResult("queued" if outcome.ok else "own_gate_failed", gate=outcome, sha=result.sha)
            return result, causes

        result, causes = checked()
        if result.result == "scope_rejected":
            causes += tuple({"file": path, "cause": "finding_test_locked", "detail": "Reproduced a final-review finding"}
                           for path in result.files if os.path.normcase(path) in lock_keys)
            causes += tuple({"file": path, "cause": "protected_path", "detail": "Protected by the run's project profile"}
                            for path in result.files if packets.is_protected_path(path, self.protected_paths))
            causes += tuple({"file": path, "cause": "qa_journey_scope", "detail": "Reserved for the SQ QA role"}
                            for path in result.files if self._qa_reserved(path))
            if finding_tests:
                causes += tuple({"file": path, "cause": "finding_test_only_tests", "detail": "Finding turns may change only tests"}
                                for path in result.files if not is_test(path))
        if result.result == "scope_rejected" and not result.conflict_markers and not causes:
            if any(path.casefold().split("/")[:2] == ["docs", "sdlc-local"] for path in result.files):
                raise _Stopped("A read-only local snapshot would enter Git")
            options = {"region_files": regions.keys(), "finding_writer": True} if finding_tests else {}
            causes, repair_review = self._review_scope(actor, tasks, root, result.files, answer, scope, parent,
                                                       repair_requests, **options)
            if repair_review:
                details["repair_scope_review"] = repair_review
            if not causes:
                result, causes = checked(repair_review)
        if result.result == "git_error":
            raise _Stopped(result.error)
        if result.result == "no_changes" and actor.number is None:
            result = git.QueueResult("no_changes", gate=gate(root))
        if result.result == "no_changes" and ids is not None:
            previous = self._on_main(self._route_rejections, actor, route_id)
            if ids != set(previous) | details["rejections"].keys():
                raise _Stopped("A finding must have a repair commit or a rejection with evidence")
            details["fulfilled"] = True
        return _Checked(result, answer, session_id, causes, details)

    def _record_check(self, actor, started, checked, *, queued: str | None = None, seq: int | None = None):
        result = checked.result
        fields = {"groups": started["groups"], "turn_kind": started["turn_kind"], "result": queued or result.result,
                  "checked_result": result.result, "files": result.files, "session_id": checked.session_id,
                  "causes": checked.causes, "conflict_markers": result.conflict_markers,
                  "fixes": started.get("fixes"), "received_at": _now(), "step": started.get("step"),
                  "route_id": started.get("route_id"), "turn_version": started["version"], **checked.details}
        if result.gate:
            fields["gate"] = asdict(result.gate)
        if result.sha:
            fields.update(sha=result.sha, seq=seq)
        if started.get("step") == "base-review" or (started.get("fix_packet") or {}).get("kind") == "reviewer":
            fields["review_answer"] = checked.answer
        self._append(actor, "TurnChecked", **fields)
        self._snapshot(actor, local=True)

    def _direct_turn(self, actor, tasks, *, kind, fix=None, step=None, route_id=None,
                     integration_pass=None, count_fix=True, finding_tests=None):
        started = self._unfinished(actor)
        interrupted = started is not None
        if started:
            if (started.get("step") != step and not (kind == "base" and started["turn_kind"] == "test_first")
                    or started.get("route_id") != route_id):
                raise _Stopped("Interrupted turn does not match the requested H task")
            inbox = self._resume_inbox(actor, started)
        elif kind == "base":
            started, inbox = self._start_code(actor, tasks, kind)
        else:
            started, inbox = self._start(actor, tasks, kind, fix=fix, step=step, route_id=route_id,
                                        integration_pass=integration_pass, count_fix=count_fix, finding_tests=finding_tests)
        checked = self._turn_job(actor, started, inbox, interrupted)
        if isinstance(checked, _TestFirstChecked):
            self._record_test_first(actor, started, checked)
            return checked
        seq = len(self._actor_events(actor, "TurnChecked")) + 1
        self._record_check(actor, started, checked, seq=seq)
        result = checked.result
        if result.result == "queued":
            self._finish_direct_commit(actor, result.sha, asdict(result.gate))
        return checked

    def _finish_direct_commit(self, actor, sha, gate):
        failures = [commit["sha"] for commit in self._state(actor)["commits"] if commit["result"] == "own_gate_failed"]
        self._append(actor, "MergeFinished", sha=sha, result="merged", integration_head=sha,
                     carried=failures, gate=gate, merged_at=_now())
        self._snapshot(actor, local=True)

    def _base(self, actor: _Actor) -> None:
        previous = self.record["approval_commit"]
        self._stage_start("S1")
        if not self.record.get("base_ready"):
            checks = self._actor_events(actor, "TurnChecked")
            checked = checks[-1] if checks else None
            while not self.stop.is_set():
                if checked and checked["result"] == "queued" and not self._unfinished(actor):
                    if checked["sha"] not in {event["sha"] for event in self._actor_events(actor, "MergeFinished")}:
                        self._finish_direct_commit(actor, checked["sha"], checked["gate"])
                    break
                if checked and checked["result"] == "no_changes" and not self._unfinished(actor):
                    if not checked["gate"]["ok"]:
                        raise _Stopped("Base gate failed without an editable commit")
                    break
                fix = self._fix_packet(checked) if checked else None
                if self._state(actor)["status"] == "stopped":
                    raise _Stopped("Base fix budget exhausted")
                result = self._direct_turn(actor, ["base"], kind="fix" if fix else "base", fix=fix)
                if isinstance(result, _TestFirstChecked):
                    continue
                checked = self._actor_events(actor, "TurnChecked")[-1]
            self._save(base_ready=True)
        self._stage_finish("S1")
        if self.stop.is_set():
            return

        self._stage_start("S2")
        findings = self.record.get("base_findings")
        if findings is None:
            diff = git._git(self.h, "diff", "--no-ext-diff", previous, "HEAD", "--").stdout.decode("utf-8", errors="replace")
            ref = self.ctx.worktrees.stage_local_file(None, name="base.diff", text=diff)
            units = actor.units["base"]
            _, findings = self._formatted(
                actor, "reviewer-base", self.h, "reviewer-base",
                packets.reviewer_base_packet(units, ref, test_first_ref=self._stage_test_first(base=True)),
                lambda text: packets.parse_base_review(text, units, self.ctx.known_ids), read_only=True,
            )
            self._save(base_findings=findings)
        disposition = self.record.get("base_disposition")
        if findings and disposition is None:
            latest = self._drive_direct(actor, ["base"], "base-review", kind="fix",
                                        fix={"kind": "reviewer", "findings": findings}, repair_scope=False)
            review_checks = [row for row in self._actor_events(actor, "TurnChecked") if row.get("step") == "base-review"]
            disposition = {"result": latest["result"], "sha": latest.get("sha"), "answer": review_checks[0]["review_answer"],
                           "finding_ids": [item["finding_id"] for item in findings]}
            self._save(base_disposition=disposition)
        # A replay can reach this boundary with a base gate result written before G11 checked the base.
        if failed := self._base_barrel_gate(self.h):
            raise _Stopped(f"{failed.stage}: {failed.summary}")
        tip = self._head(self.h)
        recheck = self._recheck_base_repair(actor, findings, tip) if disposition is not None else None
        diff_stat = git._git(self.h, "diff", "--stat", previous, tip, "--").stdout.decode("utf-8", errors="replace")
        self.ctx.store._write_json(self.report_path, {
            "schema": "hoc_base_report_v1", "approval_commit": previous, "base_commit": tip, "diff_stat": diff_stat,
            "gate_results": [event["gate"] for event in self._actor_events(actor, "TurnChecked") if "gate" in event],
            "findings": findings, "disposition": disposition, "recheck": recheck,
        })
        self._save(base_commit=tip)
        self._stage_finish("S2")

    def _recheck_base_repair(self, actor, findings, head: str) -> dict[str, object] | None:
        repaired = next((row["sha"] for row in reversed(self._actor_events(actor, "TurnChecked"))
                         if row.get("step") == "base-review" and row.get("sha")), None)
        if repaired is None:
            return None
        before = next((row["start_head"] for row in self._actor_events(actor, "TurnStarted")
                       if row.get("step") == "base-review"), None)
        if before is None or repaired != head or git._clean_head(self.h) != head:
            raise _Stopped("H does not match the recorded base repair")

        ids = [item["finding_id"] for item in findings]
        if saved := self.record.get("base_recheck"):
            if (saved["before"] != before or saved["head"] != head
                    or {row["finding_id"] for row in saved["verdicts"]} != set(ids)):
                raise _Stopped("Saved base recheck does not match the repair and findings")
            return saved

        diff = git._git(self.h, "diff", "--no-ext-diff", before, head, "--").stdout.decode("utf-8", errors="replace")
        ref = self.ctx.worktrees.stage_local_file(None, name="base-repair.diff", text=diff)
        self_check = hoc_turn_selfcheck.stage(self.ctx.worktrees, actor.number, recheck_findings=ids)
        _, verdicts = self._formatted(
            actor, "reviewer-base", self.h, "base_recheck",
            packets.reviewer_base_recheck_packet(findings, before=before, head=head, diff_ref=ref) + self_check,
            lambda text: packets.parse_finding_recheck(text, ids), read_only=True,
        )
        if git._clean_head(self.h) != head:
            raise _Stopped("The read-only base recheck changed H")
        review = {"before": before, "head": head, "verdicts": [
            {"finding_id": finding_id, "verdict": verdicts[finding_id][0], "evidence": verdicts[finding_id][1]}
            for finding_id in ids
        ]}
        self._save(base_recheck=review)
        return review

    def _fix_packet(self, event: Mapping[str, object]) -> dict[str, object]:
        result = event["result"]
        packet = {"kind": result, "files": event.get("files", ()), "suspects": event.get("suspects", ())}
        if result == "scope_rejected":
            packet["causes"] = event.get("causes", ())
            packet["conflict_markers"] = event.get("conflict_markers", ())
            if states.repair_scope_rejected(event):
                actor = self.actors[event["agent_id"]]
                request = self._routed_request(actor, event["route_id"])
                finding_repair = request["kind"] == "reviewer"
                limit = _S5_SCOPE_REVIEW_LIMIT if finding_repair else 2
                since = request["version"] if finding_repair else (self._last_resume() or {}).get("version", 0)
                superseded = self.record.get("scope_review_replay", {}).get("check_version")
                refusals = [row for row in self._actor_events(actor, "TurnChecked")
                            if since < row["version"] <= event["version"] and row.get("route_id") == event["route_id"]
                            and row["version"] != superseded and states.repair_scope_rejected(row)]
                if len(refusals) >= limit:
                    reasons = ", ".join(f"{path}: {item['reason']}" for path, item in event["repair_scope_review"].items()
                                        if item["verdict"] == "reject")
                    raise _Stopped(f"Scope reviewer rejected the repair {limit} times for {event['route_id']}: {reasons}")
                packet["repair_scope_rejected"] = True
                if finding_repair:
                    packet["scope_reviews_remaining"] = limit - len(refusals)
        if result in {"own_gate_failed", "integration_gate_failed"}:
            gate = event.get("gate") or {}
            packet["log_ref"] = gate.get("log_ref", "")
            packet["summary"] = gate.get("summary", "")
        if proof := event.get("preexisting_gate"):
            packet["preexisting_gate"] = proof
        return packet

    def _next(self, actor: _Actor) -> tuple[dict, list, bool] | None:
        started = self._unfinished(actor)
        if started:
            return started, self._resume_inbox(actor, started), True
        pending = self._pending_test_first(actor) if self.ctx.test_first else None
        if pending:
            return (*self._start_code(actor, pending["groups"], "group"), False)
        state = self._state(actor)
        if state["status"] == "stopped":
            raise _Stopped("Agent fix budget exhausted")
        if states.needs_fix(state):
            checked = self._actor_events(actor, "TurnChecked")
            last = checked[-1]
            if last["result"] == "scope_rejected":
                return (*self._start(actor, last["groups"], "fix", fix=self._fix_packet(last), fixes=last.get("fixes"),
                                     route_id=last.get("route_id"), count_fix=not states.repair_scope_rejected(last)),
                        False)
            groups = {group["group_id"] for group in state["groups"] if group["status"] == "fix_requested"}
            failures = [item for item in state["commits"] if item["result"] in _FAILURES]
            selected = next((item for item in failures if groups.intersection(item["groups"])), None)
            if selected is None:
                pending = next((row for row in reversed(self._actor_events(actor, "FixRequested"))
                                if row.get("route_id") and groups.intersection(row["groups"])), None)
                if pending is None:
                    raise _Stopped("No failed commit or routed request is recorded for the fix")
                return (*self._start(actor, pending["groups"], "fix", fix=self._route_packet(pending), sync_head=self.green,
                                     route_id=pending["route_id"], count_fix=False), False)
            related = [item for item in failures if set(item["groups"]) == set(selected["groups"])]
            latest = related[-1]
            outcome = next(event for event in reversed(self.events) if event["version"] == latest["result_version"])
            checked_for_fix = next(row for row in checked if row.get("sha") == latest["sha"])
            sync = self.green if latest["result"] in {"merge_conflict", "integration_gate_failed"} else None
            fix = self._fix_packet(outcome)
            proof = fix.get("preexisting_gate")
            if proof and any(
                row.get("fixes") == selected["sha"] and (row.get("fix_packet") or {}).get("preexisting_gate") == proof
                for row in self._actor_events(actor, "TurnStarted")
            ):
                raise _Stopped(f"Pre-existing G11 still blocks the merge on H {proof['head']}: {', '.join(proof['files'])}")
            return (*self._start(actor, selected["groups"], "fix", fix=fix, fixes=selected["sha"], sync_head=sync,
                                 route_id=checked_for_fix.get("route_id"), count_fix=proof is None), False)
        opened = {tuple(event["groups"]) for event in self._actor_events(actor, "TurnStarted")
                  if event["turn_kind"] == "group"}
        next_turn = next((turn for turn in actor.turns if turn not in opened), None)
        if next_turn:
            return (*self._start_code(actor, list(next_turn), "group"), False)
        return None

    def _receive_turn(self, actor, started, result: _Checked | _TestFirstChecked | None) -> None:
        if result is None:
            if self.stopped_by is not None:
                self._append(actor, "TurnStopped", turn_kind=started["turn_kind"], ended_at=_now())
            self._snapshot(actor, local=True)
            return
        if isinstance(result, _TestFirstChecked):
            self._record_test_first(actor, started, result)
            return
        checked = result.result
        if checked.sha:
            self.seq += 1
            commit = git.Commit(self.seq, actor.id, checked.sha, started.get("fixes"))
            effective = self.queue.submit(commit, checked)
            self._record_check(actor, started, result, queued=effective, seq=self.seq)
        else:
            self._record_check(actor, started, result)
            if checked.result == "no_changes" and not result.details.get("fulfilled"):
                self._fail(actor, "The group turn produced no changes")

    def _replay_queue(self) -> None:
        self.green = self.record["base_commit"]
        self.queue = git.MergeQueue()
        self.seq = 0
        cuts = _set_aside(self.events)  # journey commits of a set-aside review round are no longer in H
        for event in self.events:
            role, kind = event["agent_id"], event["type"]
            if kind == "QaTurnChecked" and event.get("sha") and _counts(event, cuts):
                self.green = event["sha"]
            if self.actors[role].number is None:
                if kind == "MergeFinished" and event["result"] == "merged":
                    self.green = event["integration_head"]
                continue
            if kind == "TurnChecked" and event.get("sha"):
                self.seq = event["seq"]
                item = git.Commit(self.seq, role, event["sha"], event.get("fixes"))
                status = self.queue.submit(item, git.QueueResult(event["checked_result"]))
                if status != event["result"]:
                    raise _Stopped("The recorded turn does not match the replayed merge queue")
            elif kind == "MergeFinished":
                ticket = self.queue.take()
                if ticket is None or ticket[0].sha != event["sha"]:
                    raise _Stopped("The recorded merge does not match the replayed merge queue")
                changes = self.queue.finish(ticket[0], git.QueueResult(event["result"]))
                if any(tuple(event[key]) != getattr(changes, key) for key in ("held", "released", "carried")):
                    raise _Stopped("The recorded merge transitions do not match the replayed queue")
                if event["result"] == "merged":
                    self.green = event["integration_head"]

    def _recover_h(self) -> None:
        if self._merge_head(self.h):
            git._git(self.h, "merge", "--abort")
        if self._head(self.h) != self.green:
            git._git(self.h, "reset", "--hard", git._commit_sha(self.h, self.green))

    @staticmethod
    def _mismatched_test_blobs(blobs, expected):
        return {path for path, oid in expected.items() if path not in blobs
                or not blobs[path][0].startswith("100") or blobs[path][1] != oid}

    def _merge_test_first_expectations(self, incoming):
        # Only enforce tests delivered to H or included in this queue item.
        # A parallel worker can already have locked a test in its own worktree.
        delivered = set(incoming)
        for row in self.events:
            if row["type"] == "MergeFinished" and row["result"] == "merged":
                delivered.update((row["sha"], *row.get("carried", ())))
        turns = {row["test_first_turn"] for row in self.events if row["type"] == "TurnChecked"
                 and row.get("sha") in delivered and row.get("test_first_turn") is not None}
        expected = {}
        for row in self.events:
            if row["type"] == "TestFirstChecked" and row["turn_version"] in turns:
                for file in row["files"]:
                    expected.setdefault(file["path"], file["blob"])
            elif row["type"] == "TestDispute" and row["sha"] in delivered and self._active_test_first_event(row):
                expected[row["file"]] = row["new_blob"]
        return expected

    def _integrate(self, commit, carried, previous):
        if self.stop.is_set():
            return None
        locks = self._on_main(self._test_first_locks)
        incoming = {}
        expected = {}
        if locks:
            expected = self._on_main(self._merge_test_first_expectations, (commit.sha, *carried))
            fork = git._git(self.h, "merge-base", previous, commit.sha).stdout.decode("ascii").strip()
            paths = git._changed(self.h, fork, commit.sha) & locks.keys()
            if paths:
                blobs = self._repo_blobs(commit.sha)
                incoming = {path: blobs.get(path) for path in paths}

        def gate(root):
            checked = self._gate(root, previous)
            if incoming or expected:
                blobs = self._repo_blobs(self._head(root))
                changed = {path for path, blob in incoming.items() if blobs.get(path) != blob}
                changed.update(self._mismatched_test_blobs(blobs, expected))
                if changed:
                    return git.GateResult(False, "unit", "Merge changed locked test blobs: " + ", ".join(sorted(changed)),
                                          checked.log_ref)
            return checked

        result = git.merge_commit(
            self.h, commit.sha, attributes_file=self.attributes, barrels=self.barrels,
            gate=gate, carried=carried,
        )
        if result.result == "git_error":
            raise _Stopped(result.error)
        return result

    def _receive_merge(self, item: git.Commit, result: git.QueueResult | None) -> None:
        actor = self.actors[item.agent_id]
        if result is None:
            self._append(actor, "MergeAborted", sha=item.sha, ended_at=_now())
            return
        changes = self.queue.finish(item, result)
        finished_at = _now()
        proof = result.preexisting_gate
        attribution = {"preexisting_gate": {"head": proof.head, "files": list(proof.files)}} if proof else {}
        self._append(actor, "MergeFinished", sha=item.sha, result=result.result,
                     integration_head=result.integration_head, gate=asdict(result.gate) if result.gate else None,
                     files=result.files, suspects=result.suspects, finished_at=finished_at,
                     merged_at=finished_at if result.result == "merged" else None, **asdict(changes), **attribution)
        if result.result == "merged":
            self.green = result.integration_head

    def _submit(self, pool, actor, job, *args):
        future = pool.submit(copy_context().run, self._guard, actor, job, *args)
        future.add_done_callback(lambda _: self.requests.put(None))
        return future

    def _wave(self) -> None:
        self._replay_queue()
        self._recover_h()
        agents = [actor for actor in self.actors.values() if actor.number is not None]
        for actor in agents:
            self._snapshot(actor, local=True)
        jobs = {}
        merge = None
        with ThreadPoolExecutor(max_workers=max(1, len(agents))) as workers, ThreadPoolExecutor(max_workers=1) as merger:
            while True:
                while True:
                    try:
                        self._serve(self.requests.get_nowait())
                    except Empty:
                        break
                if merge is not None and merge[1].done():
                    item, future = merge
                    self._guard(self.actors[item.agent_id], self._receive_merge, item, future.result())
                    if item.agent_id not in jobs:
                        self._guard(self.actors[item.agent_id],
                                    lambda actor: self._snapshot(actor, local=True), self.actors[item.agent_id])
                    merge = None
                for agent_id in sorted(jobs):
                    started, future = jobs[agent_id]
                    if future.done():
                        self._guard(self.actors[agent_id], self._receive_turn, self.actors[agent_id], started, future.result())
                        del jobs[agent_id]
                for actor in agents:
                    if self.stop.is_set():
                        break
                    if actor.id not in jobs:
                        work = self._guard(actor, self._next, actor)
                        if work:
                            jobs[actor.id] = (work[0], self._submit(workers, actor, self._turn_job, actor, *work))
                if merge is None and not self.stop.is_set():
                    ticket = self.queue.take()
                    if ticket:
                        item, carried = ticket
                        actor = self.actors[item.agent_id]
                        self._append(actor, "MergeStarted", sha=item.sha, integration_head=self.green, started_at=_now())
                        merge = (item, self._submit(merger, actor, self._integrate, item, carried, self.green))
                if not jobs and merge is None:
                    break
                self._serve(self.requests.get())
        if not self.stop.is_set():
            if any(self._state(actor)["status"] != "done" for actor in agents):
                raise _Stopped("The wave is idle with unmerged work")
            self._audit_test_first_head()

    def _routed_request(self, actor, route_id):
        return next(row for row in self._actor_events(actor, "FixRequested") if row.get("route_id") == route_id)

    def _route_rejections(self, actor, route_id):
        return {
            finding: evidence for row in self._actor_events(actor, "TurnChecked") if row.get("route_id") == route_id
            for finding, evidence in row.get("rejections", {}).items()
        }

    def _route_packet(self, request):
        if request["kind"] == "reviewer":
            return {"kind": "reviewer", "findings": request["findings"], "final": True}
        return {"kind": "integration", "requests": request["requests"]}

    def _drive_direct(self, actor, tasks, step, *, kind, fix=None, route_id=None, integration_pass=None,
                      repair_scope=True, finding_tests=None):
        """Run one H task and its scope or own-gate repairs, reusing journaled checks."""

        while True:
            checks = [row for row in self._actor_events(actor, "TurnChecked") if row.get("step") == step]
            latest = checks[-1] if checks else None
            unfinished = self._unfinished(actor)
            if latest and (not unfinished or unfinished.get("step") != step):
                if latest["result"] in {"queued", "no_changes"} and latest["gate"]["ok"]:
                    if latest["result"] == "queued" and latest["sha"] not in {
                        row["sha"] for row in self._actor_events(actor, "MergeFinished")
                    }:
                        self._finish_direct_commit(actor, latest["sha"], latest["gate"])
                    return latest
                if latest["result"] == "no_changes" or (latest["result"] == "scope_rejected" and not repair_scope):
                    raise _Stopped(f"{actor.id} failed its gate or scope check")
                if self._state(actor)["status"] == "stopped":
                    raise _Stopped(f"{actor.id} fix budget exhausted")
            region_repair = bool(latest and latest.get("finding_region_repair"))
            if region_repair:
                reviewed = bool(latest.get("finding_region_review"))
                failures = sum(1 for row in checks if row.get("finding_region_repair")
                               and bool(row.get("finding_region_review")) == reviewed)
                # A missing explanation does not spend a reviewer refusal. Allow the usual two writer repairs.
                if (reviewed and failures >= _S5_SCOPE_REVIEW_LIMIT) or (not reviewed and failures > _FIX_BUDGET):
                    raise _Stopped("Shared test edits still unresolved: " + "; ".join(
                        cause["detail"].splitlines()[0] for cause in latest["causes"]))
            file_repair = bool(latest and states.finding_file_scope_rejected(latest))
            if file_repair and sum(states.finding_file_scope_rejected(row) for row in checks) >= _S5_SCOPE_REVIEW_LIMIT:
                raise _Stopped(f"Scope reviewer rejected finding-test files {_S5_SCOPE_REVIEW_LIMIT} times: "
                               + "; ".join(f"{c['file']}: {c['detail']}" for c in latest["causes"]))
            count_fix = bool(latest) and not (region_repair or file_repair or states.repair_scope_rejected(latest))
            self._direct_turn(actor, tasks, kind="fix" if latest else kind,
                              fix=self._fix_packet(latest) if latest else fix, step=step, route_id=route_id,
                              integration_pass=integration_pass, count_fix=count_fix,
                              finding_tests=finding_tests)

    def _pipeline(self, step: str) -> dict[str, object]:
        actor = self.actors["integration"]
        first = self._pipeline_attempt(step, 1)
        if not first.get("browser_only_failure"):
            return first
        rerun = next((row for row in self._actor_events(actor, "FlakyRerun") if row["step"] == step), None)
        if rerun:
            return next(row for row in self._actor_events(actor, "PipelineFinished")
                        if row["version"] == rerun["rerun_version"])
        tests = self._baseline_failures(first)
        if not tests:
            return first
        second = self._pipeline_attempt(step, 2)
        if second["head"] != first["head"]:
            raise _Stopped("The flaky rerun used a different H head")
        self._append(actor, "FlakyRerun", step=step, head=first["head"], failing_tests=tests,
                     first_log_ref=first["log_ref"], rerun_log_ref=second["log_ref"], rerun_status=second["status"],
                     rerun_version=second["version"])
        return second

    def _baseline_failures(self, failure):
        _, _, blocks, truncated = self._pipeline_failure_output(failure)
        roots = self.ctx.plan.get("test_rules", {}).get("e2e_roots", ())
        tests = []
        if truncated:
            return tests
        for block in blocks:
            match = re.fullmatch(r" +\d+\) \[([^\]]+)\] › (.+):(\d+):(\d+) › (.+)", block.splitlines()[0])
            if not match:
                return []
            project, path, line, column, title = match.groups()
            path = path.replace("\\", "/")
            if not packets._is_repo_path(path) or not packets.is_e2e_spec(path, roots):
                return []
            approval, head = self.record["approval_commit"], failure["head"]
            if git._git(self.h, "cat-file", "-t", f"{head}:{path}", check=False).stdout.strip() != b"blob":
                return []
            if git._git(self.h, "diff", "--quiet", "--no-ext-diff", approval, head,
                        "--", f":(literal){path}", check=False).returncode != 0:
                return []
            tests.append({"project": project, "path": path, "line": int(line), "column": int(column),
                          "title": re.sub(r" +─+$", "", title).strip()})
        return tests

    def _pipeline_attempt(self, step: str, attempt: int) -> dict[str, object]:
        actor = self.actors["integration"]
        existing = next((row for row in self._actor_events(actor, "PipelineFinished")
                         if row["step"] == step and row.get("attempt", 1) == attempt), None)
        if existing:
            return existing
        head = git._clean_head(self.h)
        if self.record.get("integration_done"):
            finding_head = self.record["ux_base_head"] if self._in_su else head
            self._audit_finding_locks(finding_head, self._red_findings().values())
            self._audit_coverage_additions(finding_head)
        if attempt == 2:
            first = next(row for row in self._actor_events(actor, "PipelineFinished") if row["step"] == step)
            if head != first["head"]:
                raise _Stopped("H changed before the flaky pipeline rerun")
        policy = self.ctx.verification_policy
        stage_ids = tuple(stage for stage in policy.stage_ids if stage not in HARNESS_LANE_STAGES)
        start = _now()
        # Every pipeline sees migrations and the seed only (owner 2026-12-01: r4 SU epoch 5, red journeys stopped
        # before their clean-up and their published rows pushed a seeded article off an e2e spec's first page).
        if self.ctx.database_reset is not None:
            self.ctx.database_reset(self.h)
        elif self.ctx.pipeline_runner is None:
            fresh_run_database(self.h, run_id=self.ctx.run_id, verification_policy=policy)
        runner = self.ctx.pipeline_runner or VerificationRunner()
        seed_session = self.ctx.seed_test_session
        with (seed_session(self.h) if seed_session and "browser_e2e" in stage_ids else nullcontext({})) as seed_env:
            result = runner.run_harness_stages(target_path=self.h, run_id=self.ctx.run_id,
                                               verification_policy=policy, stage_ids=stage_ids,
                                               **({"seed_test_env": seed_env} if seed_env else {}))
        log_path = self.ctx.store.write_json_artifact(
            self.ctx.run_id, f"hoc_pipeline_{len(self._actor_events(actor, 'PipelineFinished')) + 1}.json", result.to_dict(),
        )
        by_id = {item.stage_id: item for item in result.stage_results}
        stages = [{"stage_id": stage, "status": by_id[stage].status if stage in by_id else "not_run"}
                  for stage in stage_ids]
        failed = [item for item in (*result.preparation_results, *result.stage_results) if item.status != "passed"]
        passed = result.status == "passed" and not failed and all(item["status"] == "passed" for item in stages)
        if git._clean_head(self.h) != head:
            raise _Stopped("H changed during pipeline verification")
        return self._append(actor, "PipelineFinished", step=step, attempt=attempt, status="passed" if passed else "failed",
                            stage=failed[0].stage_id if failed else (None if passed else "preflight"), stages=stages,
                            browser_only_failure=(len(failed) == 1 and failed[0].stage_id == "browser_e2e"
                                                  and failed[0].status == "failed"),
                            started_at=start, ended_at=_now(), head=head, summary=result.reason,
                            log_ref=self.ctx.store.relative(log_path))

    def _repair_pipeline(self, failure: dict[str, object]) -> None:
        actor = self.actors["integration"]
        while failure["status"] != "passed":
            repairs = self._actor_events(actor, "PipelineRepairStarted")
            repair = next((row for row in repairs if row["pipeline_version"] == failure["version"]), None)
            if repair is None:
                repair = self._append(actor, "PipelineRepairStarted", round=self._repair_round(failure["stage"]),
                                      pipeline_version=failure["version"])
            step = f"pipeline-repair-{repair['round']}"
            fix = self._pipeline_fix(failure)
            checked = self._drive_direct(actor, ["integration"], step, kind="fix", fix=fix)
            self._route_fixes(step, "integration", checked.get("product_fixes", []))
            if self.stop.is_set():
                return
            failure = self._pipeline(f"{step}-rerun")

    def _pipeline_fix(self, failure: Mapping[str, object]) -> dict[str, object]:
        """A failed pipeline's repair packet: the log staged in H and every failing test, extracted mechanically.

        Playwright stops each test at its first failure, so the packet lists all failing tests at once and points
        at the page snapshot Playwright writes for each (`error-context.md`).
        """

        text, output, blocks, _ = self._pipeline_failure_output(failure)
        local = self.ctx.worktrees.stage_local_file(None, name="pipeline.json", text=text)
        details = "\n\n".join(blocks) if blocks else output.strip()[-4000:]
        contexts = sorted({path.replace("\\", "/") for path in re.findall(r"Error Context: (\S+error-context\.md)", output)})
        return {"kind": "integration", "stage": failure["stage"], "log_ref": local,
                "failures": details[:_FAILURE_TEXT], "error_contexts": contexts}

    def _pipeline_failure_output(self, failure):
        text = (self.ctx.store.repo_root / str(failure["log_ref"])).read_text(encoding="utf-8")
        result = json.loads(text)
        step = next((item for item in (*(result.get("preparation_results") or []), *(result.get("stage_results") or []))
                     if item.get("stage_id") == failure["stage"]), {})
        truncated = any(len(step.get(key) or "") >= MAX_OUTPUT_CHARS for key in ("stdout", "stderr"))
        output = f"{step.get('stdout') or ''}\n{step.get('stderr') or ''}".replace("\r\n", "\n")
        output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
        blocks = re.findall(r"^ +\d+\) \[[^\]\n]+\] › .*?(?=^ +\d+\) \[|^ +\d+ (?:failed|flaky|passed)\b|\Z)",
                            output, re.M | re.S)
        blocks = [re.split(r"\n +attachment #", block, maxsplit=1)[0].rstrip() for block in blocks]
        return text, output, blocks, truncated

    def _integration(self) -> None:
        actor = self.actors["integration"]
        for pass_number in (1, 2):
            step = f"integration-{pass_number}"
            checked = self._drive_direct(actor, ["integration"], step, kind="integration", integration_pass=pass_number)
            self._route_fixes(step, "integration", checked.get("product_fixes", []))
            if self.stop.is_set():
                return
            self._repair_pipeline(self._pipeline(step))
            if self.stop.is_set():
                return

    def _route_fixes(self, batch: str, kind: str, items) -> list[dict[str, object]]:
        by_owner: dict[str, list[dict[str, object]]] = {}
        groups: dict[str, set[str]] = {}
        for item in items:
            owned_units: dict[str, list[str]] = {}
            for unit in item["units"] if kind == "reviewer" else [item["unit"]]:
                owner, task = self.unit_owners[unit]
                owned_units.setdefault(owner, []).append(unit)
                groups.setdefault(owner, set()).add(task)
            for owner, units in owned_units.items():
                by_owner.setdefault(owner, []).append({**item, "units": units} if kind == "reviewer" else item)
        routed = []

        def request_for(owner):
            actor = self.actors[owner]
            route_id = f"{batch}:{owner}"
            request = next((row for row in self._actor_events(actor, "FixRequested")
                            if row.get("route_id") == route_id), None)
            if request is None:
                content = {"findings" if kind == "reviewer" else "requests": by_owner[owner]}
                request = self._append(actor, "FixRequested", groups=sorted(groups[owner]), kind=kind,
                                       route_id=route_id, **content)
            routed.append(request)
            return request

        def drive_direct(owner):
            request = request_for(owner)
            checked = self._drive_direct(self.actors[owner], request["groups"], request["route_id"], kind="fix",
                                         fix=self._route_packet(request), route_id=request["route_id"])
            if kind == "integration" and checked["result"] == "no_changes":
                raise _Stopped(f"{owner} did not commit its routed product fix")

        if "base" in by_owner:
            drive_direct("base")
        # Older journals can already have an integration turn on H. Finish that turn before a wave can change H.
        integration_started = "integration" in by_owner and any(
            row.get("route_id") == f"{batch}:integration"
            for row in self._actor_events(self.actors["integration"], "TurnStarted")
        )
        if integration_started:
            drive_direct("integration")
        parallel = sorted(owner for owner in by_owner if self.actors[owner].number is not None)
        for owner in parallel:
            request_for(owner)
        if parallel:
            self._wave()
        if "integration" in by_owner and not integration_started and not self.stop.is_set():
            drive_direct("integration")
        return routed

    def _test_first_report(self):
        return test_first_report([row for row in self.events if self._active_test_first_event(row)])

    def _stage_test_first(self, *, base=False):
        if not self.ctx.test_first:
            return None
        self._audit_test_first_head()
        turns = [row for row in self._test_first_report()["turns"] if row["files"] and (not base or row["agent_id"] == "base")]
        if not turns:
            return None
        lines = ["# Test-first", "", "| Turn | File | Proves | Expect | Status | T log ref | Green gate log ref | Why |",
                 "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        disputes = []

        def log(ref, name):
            path = self.ctx.store.repo_root / ref if ref else None
            if path and path.is_file():
                return self.ctx.worktrees.stage_local_file(None, name=name, text=path.read_text(encoding="utf-8"))
            return ref or ""

        def table_row(cells):
            return "| " + " | ".join(cell.replace("|", r"\|").replace("\n", "<br>") for cell in cells) + " |"

        for index, row in enumerate(turns, 1):
            turn = f"{row['agent_id']} · {', '.join(row['groups'])}"
            green = log(row["green_log_ref"], f"test-first-{index}-green.json")
            for ordinal, file in enumerate(row["files"], 1):
                red = log(file["log_ref"], f"test-first-{index}-{ordinal}-test.json")
                lines.append(table_row((turn, file["path"], file["proves"], file["expect"], file["status"],
                                        red, green, file["why"])))
            disputes.extend(row["disputes"])
        if disputes:
            lines += ["", "## Accepted disputes", "", "| File | Commit | Why | Reviewer reason |", "| --- | --- | --- | --- |"]
            lines.extend(table_row((row["file"], row["sha"], row["why"], row["reason"])) for row in disputes)
        return self.ctx.worktrees.stage_local_file(None, name="test_first.md", text="\n".join([*lines, ""]))

    def _final_review(self) -> None:
        actor = self.actors["integration"]
        reviews = self._actor_events(actor, "FinalReview")
        if reviews:
            findings = reviews[-1]["findings"]
        else:
            if not self.ctx.plan_report.strip():
                raise _Stopped("The approved Plan report is missing")
            diff = git._git(self.h, "diff", "--no-ext-diff", self.record["approval_commit"], "HEAD", "--").stdout
            pipeline = self._actor_events(actor, "PipelineFinished")[-1]
            stage = self.ctx.worktrees.stage_local_file
            plan_ref = stage(None, name="plan_graph_v1.md", text=self.ctx.plan_report)
            diff_ref = stage(None, name="execution.diff", text=diff.decode("utf-8", errors="replace"))
            log = Path(pipeline["log_ref"])
            pipeline_ref = stage(None, name="pipeline.json", text=(self.ctx.store.repo_root / log).read_text(encoding="utf-8"))
            _, findings = self._formatted(
                actor, "reviewer-final", self.h, "reviewer-final",
                packets.reviewer_final_packet(plan_ref, diff_ref, pipeline_ref, test_first_ref=self._stage_test_first()),
                lambda text: packets.parse_base_review(text, self.unit_owners.keys(), self.ctx.known_ids), read_only=True,
            )
            self._append(actor, "FinalReview", findings=findings)
        if findings and not self.record.get("findings_resolved"):
            self._resolve_findings(findings)
            if self.stop.is_set():
                return
            self._save(findings_resolved=True)
        if self._allowed_red_unit_files():
            raise _Stopped("The final pipeline requires all reproduced unit finding tests to pass")
        pipeline = self._pipeline("final-review")
        if pipeline["status"] != "passed" and any(
            r.get("final_revision") for r in self._actor_events(actor, "FindingRepairStarted")
        ):
            raise _Stopped(f"Final S5 pipeline failed at {pipeline['stage']}: {pipeline['log_ref']}")
        self._repair_pipeline(pipeline)

    def _run_finding_tests(self, step, phase, selections, *, red_gate=None):
        actor = self.actors["integration"]
        phases = {"red", "coverage"} if phase == "red" else {phase}
        results = {row["finding_id"]: row for row in self._actor_events(actor, "FindingTest")
                   if row["step"] == step and row["phase"] in phases}
        pending = [row for row in selections if row["finding_id"] not in results]
        if not pending:
            return results
        head = git._clean_head(self.h)
        if phase == "green":
            reds = self._red_findings()
            proofs = []
            for item in pending:
                red = reds.get(item["finding_id"])
                if (red is None or red["test"] != item["test"] or red["log_ref"] != item["red_ref"]
                        or packets.finding_selectors(red) != packets.finding_selectors(item)):
                    raise _Stopped(f"Finding test evidence is missing for {item['finding_id']}")
                proofs.append(red)
            self._audit_finding_locks(head, proofs)
        if any(row["head"] != head for row in results.values()):
            raise _Stopped("The finding test step resumed on a different H head")
        groups = [packets.finding_selectors(row) for row in pending]
        tests = [case for group in groups for case in group]
        for test in tests:
            file = self.h / test["path"]
            if file.exists() and (file.resolve() != file or git._git(
                self.h, "ls-files", "--error-unmatch", "--", f":(literal){test['path']}", check=False,
            ).returncode != 0):
                raise _Stopped(f"Finding test is not committed on H: {test['path']}")
        browser_tests = [test for test in tests if test["level"] != "unit"]
        browser_results = self.ctx.selected_test_runner(
            self.h, browser_tests, run_id=self.ctx.run_id, policy=self.ctx.verification_policy, store=self.ctx.store,
        ) if browser_tests else []
        if len(browser_results) != len(browser_tests):
            raise _Stopped("Invalid browser finding test results")
        browser = iter(browser_results)
        observed = []
        for test in tests:
            if test["level"] != "unit":
                observed.append(next(browser))
                continue
            path = test["path"]
            gate = red_gate if phase == "red" else asdict(self.ctx.gate_factory(unit_file=path)(self.h))
            status = ((gate or {}).get("unit_statuses") or {}).get(path)
            if status is None or status == "load_error":
                raise _Stopped(f"Unit finding test has no verified results in {path}. {(gate or {}).get('summary', '')}")
            observed.append({"status": status, "log_ref": gate["log_ref"]})
        if (any(
            row["status"] not in {"passed", "failed", "not_found"} or not row["log_ref"] for row in observed
        ) or git._clean_head(self.h) != head):
            raise _Stopped("Invalid finding test results or H changed during the run")
        blobs = self._repo_blobs(head) if phase == "red" and any(row["status"] == "failed" for row in observed) else {}
        observations = iter(observed)
        for selection, cases in zip(pending, groups, strict=True):
            outcomes = [{**case, **next(observations)} for case in cases]
            # A missing selector leaves the finding unverified even if a sibling case fails.
            result = min(outcomes, key=lambda row: ("not_found", "failed", "passed").index(row["status"]))
            finding_id = selection["finding_id"]
            details = {"selectors": cases, "cases": outcomes} if len(cases) > 1 else {}
            if phase == "red" and result["status"] == "failed":
                details["locked_files"] = self._selection_locks(selection, blobs)
            observed_phase = ("coverage" if phase == "red" and result["status"] == "passed"
                              and selection.get("coverage_evidence") else phase)
            results[finding_id] = self._append(
                actor, "FindingTest", step=step, phase=observed_phase, head=head, finding_id=finding_id, test=selection["test"],
                **cases[0], status=result["status"], log_ref=result["log_ref"], **details,
            )
        return results

    def _review_finding_coverage(self, step, findings, selections, observations):
        coverage = {key: {**row, "coverage_evidence": selections[key]["coverage_evidence"]}
                    for key, row in observations.items() if row["phase"] == "coverage"}
        if not coverage:
            return {}
        actor = self.actors["integration"]
        before = next(row["start_head"] for row in self._actor_events(actor, "TurnStarted")
                      if row.get("step") == "finding-tests")
        changes = {key: self._coverage_changes(row, before)
                   for key, row in coverage.items()}
        items = [item for item in findings if item["finding_id"] in coverage]
        reviews = self._finding_rechecks(f"{step}-coverage", items, changes, coverage=coverage)
        done = self._coverage_additions()
        for item in items:
            key = item["finding_id"]
            if reviews[key]["verdict"] == "ok" and key not in done:
                check = coverage[key]
                self._append(actor, "FindingDisposition", finding_id=key, units=item["units"], result="coverage_added",
                             sha=check["head"], **self._coverage_paths(check), green_ref=check["log_ref"],
                             recheck_ref=reviews[key]["version"])
        return reviews

    def _select_finding_tests(self, findings, *, correction=False, final_revision=False):
        step = "finding-tests-retry" if correction else "finding-tests"
        checked = self._drive_direct(
            self.actors["integration"], ["integration"], step, kind="finding_tests",
            finding_tests={"findings": findings, "correction": correction, "final_revision": final_revision},
        )
        choices = {row["finding_id"]: row for row in checked["finding_tests"]}
        observations = self._run_finding_tests(step, "red", [row for row in choices.values() if row["test"]],
                                               red_gate=checked["gate"])
        return choices, observations

    def _finding_red(self, findings):
        actor = self.actors["integration"]
        existing = {row["step"] for row in self._actor_events(actor, "TurnChecked") if row.get("finding_tests")}
        if "finding-tests" not in existing and any(
            row["type"] == "FixRequested" and str(row.get("route_id", "")).startswith("final-review:")
            for row in self.events
        ):
            raise _Stopped("Final-review fixes started before finding tests. Restart execution to collect pre-fix evidence.")

        selections, first = self._select_finding_tests(findings)
        coverage = self._review_finding_coverage("finding-tests", findings, selections, first)
        corrections = []
        for item in findings:
            key = item["finding_id"]
            if key in first and first[key]["status"] != "failed" and coverage.get(key, {}).get("verdict") != "ok":
                corrections.append({**item, **first[key], "coverage_feedback": coverage.get(key, {}).get("evidence")})
        if corrections:
            step = "finding-tests-retry"
            if not any(row.get("step") == step for row in self._actor_events(actor, "FindingRepairStarted")):
                self._append(actor, "FindingRepairStarted", step=step,
                             reasons=["red_retry"], finding_ids=[row["finding_id"] for row in corrections])
            revised, second = self._select_finding_tests(corrections, correction=True)
            if any(row["status"] == "not_found" for row in second.values()):
                raise _Stopped("A finding test selector still matched no test after correction")
            for key, review in self._review_finding_coverage(step, findings, revised, second).items():
                if review["verdict"] != "ok":
                    raise _Stopped(f"Coverage addition for {key} still fails review: {review['evidence']}")
            first.update(second)
            selections.update(revised)

        for finding_id, result in first.items():
            if result["status"] == "failed":
                selections[finding_id]["red_ref"] = result["log_ref"]
            elif result["phase"] != "coverage":
                selections[finding_id]["not_reproduced"] = True
        return selections

    def _resolve_findings(self, findings):
        if "bounded_finding_repairs" not in self.record:
            # A run paused immediately after FinalReview can adopt the new policy. Keep in-flight repairs on theirs.
            started = any((row["type"] == "TurnStarted" and row.get("step") == "finding-tests")
                          or (row["type"] == "FixRequested" and str(row.get("route_id", "")).startswith("final-review:"))
                          for row in self.events)
            self._save(bounded_finding_repairs=not started)
        if self.record["bounded_finding_repairs"]:
            self._bounded_finding_repairs(findings)
            return
        actor = self.actors["integration"]
        selections = self._finding_red(findings)
        covered = self._coverage_additions()
        rounds = [row for row in self._actor_events(actor, "FindingRepairStarted") if "findings" in row]
        batch, assigned = ((rounds[-1]["step"], rounds[-1]["findings"]) if rounds else
                           ("final-review", [{**item, **selections[item["finding_id"]]} for item in findings
                                             if item["finding_id"] not in covered]))
        while not self.stop.is_set():
            routed = self._route_fixes(batch, "reviewer", assigned)
            if self.stop.is_set():
                return
            retry, reasons = self._record_dispositions(batch, assigned, routed)
            if not retry:
                return
            round_number = self._repair_round("final-review")
            batch, assigned = f"final-review-repair-{round_number}", retry
            self._append(actor, "FindingRepairStarted", round=round_number, step=batch, reasons=sorted(reasons),
                         finding_ids=[item["finding_id"] for item in retry], findings=retry)

    def _bounded_finding_repairs(self, findings):
        actor = self.actors["integration"]
        last = next((r for r in self._actor_events(actor, "FindingRepairStarted") if r.get("final_revision")), None)
        for final in (False, True):
            if last and not final:
                continue
            batch = "final-review-repair-1" if final else "final-review"
            items = [{**row, "final_revision": True} for row in last["findings"]] if final else findings
            write_tests = [item for item in items if not item.get("red_ref") and item.get("dispute_decision") != "repair_product"]
            assigned = [item for item in items if item.get("red_ref") or item.get("dispute_decision") == "repair_product"]
            coverage, coverage_items, retry_tests = {}, [], []
            if write_tests:
                choices, observations = self._select_finding_tests(write_tests, correction=final, final_revision=final)
                if final and assigned:
                    revision = next(r for r in reversed(self._actor_events(actor, "TurnChecked"))
                                    if r.get("step") == "finding-tests-retry" and r["result"] in {"queued", "no_changes"})
                    assigned = [hoc_finding_edits.relocate(item, revision.get("finding_case_moves", {})) for item in assigned]
                for item in write_tests:
                    key = item["finding_id"]
                    selected = {**item, **choices[key]}
                    if "selectors" not in choices[key]:
                        selected.pop("selectors", None)
                    observed = observations.get(key, {})
                    status = observed.get("status")
                    decision = item.get("dispute_decision")
                    if decision == "invalid_finding" or (decision == "repair_test" and status == "passed"):
                        if status not in {None, "passed"} or (decision == "repair_test" and not status):
                            raise _Stopped(f"Reviewed test cleanup failed for {key}: {observed.get('log_ref')}")
                        result = ("corrected_test_passed" if decision == "repair_test" else
                                  "cleanup_passed" if status else "test_removed")
                        if not any(r["result"] == result and r["finding_id"] == key
                                   for r in self._actor_events(actor, "FindingDisposition")):
                            self._append(actor, "FindingDisposition", finding_id=key, units=item["units"], result=result,
                                         recheck_ref=item["recheck_ref"], reviewed=False,
                                         **({"sha": observed["head"], "green_ref": observed["log_ref"],
                                             **self._coverage_paths(observed)} if status else {}))
                    elif observed.get("phase") == "coverage":
                        coverage[key] = {**observed, "coverage_evidence": selected["coverage_evidence"]}
                        coverage_items.append(selected)
                    elif status == "failed":
                        assigned.append({**selected, "red_ref": observed["log_ref"]})
                    elif status and not final:
                        retry_tests.append({**selected, "status": status})
                    elif status == "not_found":
                        raise _Stopped(f"Final finding test selector matched no test for {key}: {observed['log_ref']}")
                    else:
                        assigned.append({**selected, "not_reproduced": status == "passed"})
            routed = self._route_fixes(batch, "reviewer", assigned)
            if self.stop.is_set():
                return
            retry, reasons = self._record_dispositions(batch, assigned + coverage_items, routed, coverage, final)
            if retry_tests:
                reasons.add("red_retry")
            retry += retry_tests
            if not retry:
                return
            if final:
                failures = ", ".join(f"{item['finding_id']} ({item['retry_evidence']})" for item in retry)
                raise _Stopped(f"Final S5 repair failed its checks: {failures}")
            last = self._append(actor, "FindingRepairStarted", round=1, step="final-review-repair-1",
                                final_revision=True, reasons=sorted(reasons), findings=retry,
                                finding_ids=[item["finding_id"] for item in retry])

    def _finding_rechecks(self, batch, findings, fixes, *, rejections=None, coverage=None):
        actor = self.actors["integration"]
        results = {row["finding_id"]: row for row in self._actor_events(actor, "FindingRecheck") if row["step"] == batch}
        pending = [item for item in findings if item["finding_id"] not in results]
        if not pending:
            return results
        rejections = rejections or {}
        coverage = coverage or {}
        head = git._clean_head(self.h)
        diffs = {}
        coverage_evidence = {}
        for item in pending:
            finding_id = item["finding_id"]
            if finding_id in coverage:
                row = coverage[finding_id]
                source = self.ctx.store.repo_root / row["log_ref"]
                local = self.ctx.worktrees.stage_local_file(
                    None, name=f"coverage-{finding_id}.json", text=source.read_text(encoding="utf-8"),
                ) if source.is_file() else None
                coverage_evidence[finding_id] = {**row, "local_log_ref": local}
            diffs[finding_id] = []
            for index, fix in enumerate(fixes[finding_id]):
                sha = fix["sha"]
                if "before" in fix:
                    args = ("diff", "--no-ext-diff", fix["before"], sha, "--", f":(literal){fix['path']}")
                    label = f"{finding_id}-{sha}" + (f"-{index}" if index else "")
                else:
                    args = ("show", "--no-ext-diff", sha, "--")
                    label = sha
                diff = git._git(self.h, *args).stdout
                ref = self.ctx.worktrees.stage_local_file(
                    None, name=f"finding-{label}.diff", text=diff.decode("utf-8", errors="replace"),
                )
                diffs[finding_id].append({**fix, "diff_ref": ref})
        receipt = self.record.get("finding_revision_review") if self.record.get("bounded_finding_repairs") else None
        if receipt:
            if receipt["step"] != batch or receipt["head"] != head or set(receipt["verdicts"]) != set(results) | set(diffs):
                raise _Stopped("Saved S5 review does not match the repair batch or commit")
            verdicts = {key: receipt["verdicts"][key] for key in diffs}
        else:
            context = {}
            if self.record.get("bounded_finding_repairs") and any(rejections.get(key) for key in diffs):
                latest = {r["finding_id"]: r for r in self._actor_events(actor, "FindingTest")}
                for item in pending:
                    key = item["finding_id"]
                    obs = latest.get(key, {})
                    context[key] = {"disputed": bool(rejections.get(key)), "units": item["units"],
                                    "tests": [packets.finding_case_name(c) for c in packets.finding_selectors(item)],
                                    "status": obs.get("status", "untested"), "log_ref": obs.get("log_ref"),
                                    "has_fix": bool(fixes[key])}
                    if obs.get("log_ref") and (source := self.ctx.store.repo_root / obs["log_ref"]).is_file():
                        context[key]["log_ref"] = self.ctx.worktrees.stage_local_file(
                            None, name=f"finding-result-{key}.json", text=source.read_text(encoding="utf-8"))
            task = packets.finding_recheck_packet(pending, diffs, rejections=rejections, coverage=coverage_evidence,
                                                  dispute_context=context)
            if context:
                task += hoc_turn_selfcheck.stage(self.ctx.worktrees, None, dispute_context=context)
            _, verdicts = self._formatted(
                actor, "reviewer-final", self.h, "finding_recheck",
                task, lambda text: (packets.parse_dispute_review(text, context) if context else
                                    packets.parse_finding_recheck(text, diffs)), read_only=True,
            )
            if git._clean_head(self.h) != head:
                raise _Stopped("The read-only finding recheck changed H")
            if self.record.get("bounded_finding_repairs"):
                self._save(finding_revision_review={"step": batch, "head": head, "verdicts": verdicts})
        for finding_id, decision in verdicts.items():
            fields = decision if isinstance(decision, dict) else {"verdict": decision[0], "evidence": decision[1]}
            results[finding_id] = self._append(actor, "FindingRecheck", step=batch, finding_id=finding_id,
                                               **fields, fixes=fixes[finding_id],
                                               **({"rejections": rejections[finding_id]}
                                                  if rejections.get(finding_id) else {}))
        return results

    @staticmethod
    def _coverage_paths(check):
        paths = packets.finding_paths(check)
        return {"coverage_path": paths[0], **({"coverage_paths": paths} if len(paths) > 1 else {})}

    @staticmethod
    def _coverage_changes(check, before):
        return [{"agent_id": "integration", "before": before, "sha": check["head"], "path": path}
                for path in packets.finding_paths(check)]

    def _record_dispositions(self, batch, findings, routed, coverage=None, final=False):
        owners = self.actors
        done = {(row.get("route_id"), row["finding_id"]) for row in self.events if row["type"] == "FindingDisposition"}
        fixes = {item["finding_id"]: [] for item in findings}
        rejected = {item["finding_id"]: [] for item in findings}
        for request in routed:
            actor = owners[request["agent_id"]]
            route_id = request["route_id"]
            responses = [row for row in self._actor_events(actor, "TurnChecked") if row.get("route_id") == route_id]
            sha = next((row["sha"] for row in reversed(responses) if row.get("sha")), None)
            merged = next((row for row in reversed(self._actor_events(actor, "MergeFinished"))
                           if row["result"] == "merged" and sha in (row["sha"], *row.get("carried", ()))), None)
            rejections = self._route_rejections(actor, route_id)
            for item in request["findings"]:
                finding_id = item["finding_id"]
                if finding_id in rejections:
                    rejected[finding_id].append({"agent_id": actor.id, "route_id": route_id, "units": item["units"],
                                                 "evidence": rejections[finding_id]})
                elif merged:
                    fixes[finding_id].append({"agent_id": actor.id, "sha": merged["sha"], "route_id": route_id,
                                              "units": item["units"]})
                else:
                    raise _Stopped(f"No repair or rejection recorded for {finding_id} on {actor.id}")

        repaired = [item for item in findings if fixes[item["finding_id"]]]
        green = self._run_finding_tests(batch, "green", [item for item in repaired if item.get("red_ref")])
        missing = [finding_id for finding_id, check in green.items() if check["status"] == "not_found"]
        if missing:
            raise _Stopped("Finding test selectors matched no test after merge: " + ", ".join(missing))
        coverage = coverage or {}
        if coverage and not final:
            before = next(row["start_head"] for row in self._actor_events(owners["integration"], "TurnStarted")
                          if row.get("step") == "finding-tests")
            for key, check in coverage.items():
                fixes[key] = self._coverage_changes(check, before)
        reviewed = {} if final else self._finding_rechecks(
            batch, [item for item in findings if rejected[item["finding_id"]] or not item.get("red_ref")],
            fixes, rejections=rejected, coverage=coverage,
        )
        retry, reasons = [], set()
        for item in findings:
            finding_id = item["finding_id"]
            review = reviewed.get(finding_id)
            decision = review["verdict"] if review else None
            if decision in {"repair_test", "repair_product", "invalid_finding"}:
                next_item = {**item, "dispute_decision": decision, "retry_evidence": review["evidence"],
                             "review_tests": review["tests"], "recheck_ref": review["version"]}
                if decision == "repair_product":
                    next_item["units"] = review["units"]
                else:
                    next_item.pop("red_ref", None)
                if decision == "invalid_finding":
                    if (None, finding_id) not in done:
                        self._append(owners["integration"], "FindingDisposition", finding_id=finding_id,
                                     units=item["units"], result="invalid_finding", recheck_ref=review["version"],
                                     evidence=review["evidence"])
                    if not review["tests"]:
                        continue
                retry.append(next_item)
                reasons.add(decision)
                continue
            if review and decision not in {"ok", "resolved"}:
                retry.append({**item, "retry_evidence": review["evidence"]})
                reasons.add("recheck_not_ok")
                continue
            if finding_id in coverage:
                check = coverage[finding_id]
                if (None, finding_id) not in done:
                    self._append(owners["integration"], "FindingDisposition", finding_id=finding_id, units=item["units"],
                                 result="coverage_unreviewed" if final else "coverage_added", sha=check["head"],
                                 **self._coverage_paths(check), green_ref=check["log_ref"], evidence=check["coverage_evidence"],
                                 **({"reviewed": False} if final else {"recheck_ref": review["version"]}))
                continue
            if finding_id in green:
                check = green[finding_id]
                red = self._red_findings().get(finding_id)
                if (red is None or red["log_ref"] != item["red_ref"] or red["test"] != check["test"]
                        or red["level"] != check["level"] or red["version"] >= check["version"]):
                    raise _Stopped(f"Finding test evidence is missing for {finding_id}")
                if check["status"] != "passed":
                    retry.append({**item, "retry_evidence": check["log_ref"]})
                    reasons.add("green_failed")
                    continue
                evidence = {"red_ref": red["log_ref"], "green_ref": check["log_ref"]}
                result = "fixed"
            elif item.get("red_ref"):
                raise _Stopped(
                    f"owner rejected {finding_id} although its test {item['test']} reproduces it "
                    f"({item['red_ref']}); the owner must decide"
                )
            elif final and item.get("dispute_decision") == "repair_product" and not fixes[finding_id]:
                raise _Stopped(f"No repair submitted after reviewer directed product work for {finding_id}")
            elif final:
                evidence = {}
                result = "fixed_unreviewed"
            else:
                evidence = {"recheck_ref": review["version"]}
                result = "fixed_reviewed"
            if final:
                evidence["reviewed"] = False
            for fix in fixes[finding_id]:
                if (fix["route_id"], finding_id) not in done:
                    self._append(owners[fix["agent_id"]], "FindingDisposition", finding_id=finding_id, result=result,
                                 **{k: v for k, v in fix.items() if k != "agent_id"}, **evidence)
            for rejection in rejected[finding_id]:
                if (rejection["route_id"], finding_id) not in done:
                    self._append(owners[rejection["agent_id"]], "FindingDisposition", finding_id=finding_id,
                                 result="rejected_unreviewed" if final else "rejected",
                                 **({"reviewed": False} if final else {"recheck_ref": review["version"]}),
                                 **{k: v for k, v in rejection.items() if k != "agent_id"})
        return retry, reasons

    def _qa_events(self, kind):
        """This epoch's QA rows of `kind`, without those an owner `rerun-qa-review` set aside."""

        if self._uses_sa and (self._in_sa or self._in_su) and kind in {"QaCalibration", "QaSlots", "QaResources", "QaBrowserQueue"}:
            kind = "Acc" + kind[2:]
        cuts = _set_aside(self.events)
        return [row for row in self._actor_events(self.actors["integration"], kind)
                if row.get("qa_epoch", 0) == self.record.get("qa_epoch", 0) and _counts(row, cuts)]

    def _qa_event(self, kind, **fields):
        if self._uses_sa and (self._in_sa or self._in_su) and kind in {"QaCalibration", "QaSlots", "QaResources", "QaBrowserQueue"}:
            kind = "Acc" + kind[2:]
        epoch = self.record.get("qa_epoch", 0)
        return self._on_main(lambda: self._append(self.actors["integration"], kind, qa_epoch=epoch, **fields))

    def _qa_prefix(self):
        return f"qa-{self.record.get('qa_epoch', 0)}"

    def _qa_local(self, name):
        path = self.h / qa_packets.QA_LOCAL / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # Strict resolve of the existing directory: a non-strict resolve of a path whose directory a parallel QA turn
        # is creating could come back in another form on Windows and stop the run (2026-11-29, a flaky parallel test).
        actual, expected = path.parent.resolve(strict=True), self.h.resolve(strict=True) / qa_packets.QA_LOCAL
        if actual != expected and expected not in actual.parents or path.is_symlink():
            raise _Stopped(f"QA snapshot path must remain inside H ({actual} is not {expected})")
        git._git(self.h, "check-ignore", "-q", "--", path.relative_to(self.h).as_posix())
        return path

    def _qa_snapshot(self, name, value):
        path = self._qa_local(name)
        self.ctx.store._write_json(path, value)
        return path.relative_to(self.h).as_posix()

    def _qa_sources(self, scenarios, only=None):
        """Committed and new journey files; `only` limits the static check to these SCs' files (a parallel batch
        must not judge another group's half-written journey)."""

        files = git._paths(git._git(
            self.h, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "tests/qa/",
        ).stdout)
        expected = {qa_packets.spec_for(sc): sc for sc in scenarios}
        failures = []
        present = {}
        for file in sorted(files):
            path = self.h / file
            if not path.exists() and not path.is_symlink():
                continue
            if file not in expected or path.resolve() != path or not path.is_file():
                failures.append({"code": "QA3", "file": file, "detail": "Expected a regular approved SC journey file"})
                continue
            if only is None or expected[file] in only:
                present[file] = expected[file]
        checked = self.ctx.qa_source_checker(self.h, list(present))
        if set(checked) != set(present):
            raise _Stopped("The QA source checker omitted journey files")
        for file, issues in checked.items():
            if not isinstance(issues, list) or any(
                not isinstance(issue, dict) or issue.get("code") not in {"QA2", "QA3"}
                or not isinstance(issue.get("detail"), str) for issue in issues
            ):
                raise _Stopped("Invalid result from the QA source checker")
            failures.extend({**issue, "file": file, "sc": present[file]} for issue in issues)
        return present, failures

    def _qa_moved_only_by_qa(self, start):
        """H may only have moved by Harness QA journey commits since `start` (other groups of a parallel batch)."""

        head = self._head(self.h)
        if head == start:
            return True
        if git._git(self.h, "merge-base", "--is-ancestor", start, head, check=False).returncode:
            return False
        subjects = git._git(self.h, "log", "--format=%s", f"{start}..{head}").stdout.decode("utf-8", "replace")
        return all(line.startswith("H-OC qa-") and line.endswith(" journeys") for line in subjects.splitlines())

    def _qa_commit(self, files, message):
        """Commit exactly the given paths on H (main thread only, so parallel QA groups never mix commits)."""

        if not files:
            return None
        if self._merge_head(self.h):
            raise _Stopped("A merge is in progress on H")
        git._git(self.h, "add", "--all", "--", *files)
        staged = git._git(self.h, "diff", "--cached", "--name-only", "-z", "HEAD", "--", *files).stdout
        if not staged:
            return None
        git._git(self.h, "commit", "-m", message, "--", *files)
        return self._head(self.h)

    def _qa_cap(self, groups):
        """At most min(groups, SDLC_HOC_QA_PARALLEL) QA groups of a batch run at once."""

        return max(1, min(groups, int(self.ctx.qa_parallel or 1)))

    def _qa_size(self, step, groups, cap, envs, free_before):
        """How many app copies a batch starts with, from what this machine measures (owner 2026-11-30, model in
        docs/evaluation/UC4/H-OC-r4/step5c-qa-parallel-sizing-model.md). S = copy + agent: the copy costs what qa-c1
        took to start, the agent is `_AGENT_MB`; P = one browser run, from a calibration visit of qa-c1 per QA epoch
        (repair rounds reuse it); d = the share of time an agent holds a browser slot (`_qa_share`). The browser runs
        to budget are B(n), the least k with P(X > k) <= `_QUEUE_RISK` for X ~ Binomial(n, d); rarer overlaps wait in
        the browser queue. Start = the largest n <= cap with n * S + B(n) * P <= free RAM - L, where the line L is the
        reserve (`safe`) or the floor plus one browser run (`risky`, SDLC_HOC_QA_RAM_MODE). A failed calibration
        starts one group and adds none."""

        probe = self.ctx.memory_probe or hoc_resources.free_ram_mb
        total = self.ctx.memory_total()
        reserve, floor = total * self.ctx.ram_reserve_percent // 100, total * self.ctx.ram_floor_percent // 100
        after = probe()
        copy_mb = max(_MIN_COPY_MB, free_before - after) if after is not None else _MIN_COPY_MB
        calibration = next((row for row in reversed(self._qa_events("QaCalibration")) if row["exit_code"] == 0), None)
        reused = calibration is not None
        if not reused:
            measured = self.ctx.qa_calibrate(
                self.h, next(iter(envs.values())), **({"probe": self.ctx.memory_probe} if self.ctx.memory_probe else {}))
            calibration = self._qa_event("QaCalibration", step=step, browser_mb=measured.get("browser_mb"),
                                         exit_code=measured.get("exit_code"), free_before_mb=measured.get("free_before_mb"),
                                         samples=measured.get("samples"))
        browser = calibration["browser_mb"]
        ok = calibration["exit_code"] == 0 and isinstance(browser, int)
        steady, share = copy_mb + _AGENT_MB, self._qa_share()
        line, slots = reserve, 1
        if ok:
            line = reserve if self.ctx.qa_ram_mode == "safe" else min(reserve, floor + browser)
            slots = next((n for n in range(cap, 0, -1)
                          if n * steady + hoc_resources.browser_slots(n, share, risk=_QUEUE_RISK) * browser
                          <= free_before - line), 1)
            self._qa_group_mb, self._qa_turn_mb = steady + browser, _AGENT_MB + browser
            self._memory.reserve_mb = line  # the guard's soft line (new groups, resumes) follows the chosen mode
            self._browsers.configure(browser_mb=browser, line_mb=line)
        self._qa_event("QaSlots", step=step, reason="start", groups=groups, parallel=self.ctx.qa_parallel, cap=cap,
                       mode=self.ctx.qa_ram_mode, free_mb=free_before, reserve_mb=reserve, floor_mb=floor, line_mb=line,
                       copy_mb=copy_mb, agent_mb=_AGENT_MB, browser_mb=browser, share=share,
                       browser_slots=hoc_resources.browser_slots(slots, share, risk=_QUEUE_RISK),
                       calibration="reused" if reused else "measured" if ok else "failed", slots=slots)
        return slots

    def _qa_share(self):
        """The share of their time this run's QA agents held a browser slot (QaBrowserQueue rows of earlier batches),
        or `_DEFAULT_SHARE` before any."""

        kind = "AccBrowserQueue" if self._uses_sa else "QaBrowserQueue"
        rows = [row for row in self.events if row["type"] == kind]
        held, turns = sum(row["held_seconds"] for row in rows), sum(row["turn_seconds"] for row in rows)
        return round(held / turns, 3) if held > 0 and turns > 0 else _DEFAULT_SHARE

    def _qa_queue_report(self, step, since):
        """One QaBrowserQueue row for the batch: its browser runs and the time its QA writer turns took."""

        runs = self._browsers.runs
        turns = sum((datetime.fromisoformat(row["ended_at"]) - datetime.fromisoformat(row["started_at"])).total_seconds()
                    for row in self.events[since:] if row["type"] == "TurnMeasured"
                    and (_qa_writer(str(row["role"])) or self._uses_sa and row["role"] == "acceptance-adapter"))
        self._qa_event("QaBrowserQueue", step=step, runs=len(runs),
                       held_seconds=round(sum(run["held_seconds"] for run in runs), 1),
                       waited_seconds=round(sum(run["waited_seconds"] for run in runs), 1),
                       max_waited_seconds=max((run["waited_seconds"] for run in runs), default=0),
                       turn_seconds=round(turns, 1))

    @contextmanager
    def _qa_services(self, step="", cap=1, groups=1, *, force_copies=False):
        """The services for every QA writer of a batch: when up to `cap` > 1 groups may run at once and the profile
        knows how, app copies: as many as the measured RAM allows (`_qa_size`), more while groups wait and RAM frees
        up, and one browser queue for their Playwright runs (owner 2026-11-29: groups must not share what they write;
        2026-11-30: even one slot gets a copy, since a copy is made from the main database only while nothing is
        connected to it). Else one shared run."""

        if self._qa_env is not None or self._qa_envs is not None:
            yield
            return
        if self.ctx.qa_group_session is not None and (cap > 1 or force_copies):
            total = self.ctx.memory_total() if self.ctx.memory_total else None
            sized = bool(total and self.ctx.ram_reserve_percent and self.ctx.qa_calibrate and self._memory)
            probe = self.ctx.memory_probe or hoc_resources.free_ram_mb
            free = probe() if sized else None
            names = ["qa-c1"] if free is not None else [f"qa-c{n}" for n in range(1, cap + 1)]
            self._browsers = hoc_resources.BrowserQueue(probe=probe, interval=min(1.0, self.ctx.memory_interval or 1.0)) \
                if free is not None else None
            since = len(self.events)
            with self.ctx.qa_group_session(self.h, names, **({"browser_gate": self._browsers} if self._browsers else {})) \
                    as envs:
                slots = self._qa_size(step, groups, cap, envs, free) if free is not None else cap
                for n in range(len(envs) + 1, slots + 1):
                    envs.add(f"qa-c{n}")
                self._qa_envs, self._qa_pool, self._qa_queue = {}, list(envs.values())[::-1], []
                done, grown = Event(), []
                grower = Thread(target=self._qa_grow, args=(envs, cap, done, grown), daemon=True) \
                    if slots < cap and self._qa_group_mb and callable(getattr(envs, "add", None)) else None
                if grower:
                    grower.start()
                try:
                    yield
                finally:
                    done.set()
                    if grower:
                        grower.join()  # an add in progress finishes inside the session that will drop it
                    if self._browsers is not None:
                        self._browsers.close()
                    self._qa_envs, self._qa_pool = None, []
                    self._qa_group_mb = self._qa_turn_mb = None
                    for row in grown:
                        self._qa_event("QaSlots", step=step, **row)
                    if self._browsers is not None:
                        self._qa_queue_report(step, since)
                    self._browsers = None
            return
        if self.ctx.qa_session is None:
            yield
            return
        with self.ctx.qa_session(self.h) as env:
            self._qa_env = env
            try:
                yield
            finally:
                self._qa_env = None

    def _run_jobs(self, jobs, width):
        """Run (fn, args) jobs on up to `width` threads while the main thread serves journal writes; results in job
        order. The first failure is raised after every job has finished."""

        if width <= 1 or len(jobs) <= 1:
            return [fn(*args) for fn, args in jobs]
        futures = []
        with ThreadPoolExecutor(max_workers=width) as pool:
            for fn, args in jobs:
                future = pool.submit(copy_context().run, fn, *args)
                future.add_done_callback(lambda _: self.requests.put(None))
                futures.append(future)
            while not all(future.done() for future in futures):
                self._serve(self.requests.get())
            while True:
                try:
                    self._serve(self.requests.get_nowait())
                except Empty:
                    break
        results, failure = [], None
        for future in futures:
            try:
                results.append(future.result())
            except BaseException as exc:  # noqa: BLE001 - re-raised below after every job finished
                failure = failure or exc
                results.append(None)
        if failure is not None:
            raise failure
        return results

    def _qa_clean_after_batch(self):
        if self.stop.is_set():
            return
        left = sorted(row[3:] for row in git._paths(git._status(self.h)))
        if left:
            raise _Stopped("QA turns left uncommitted changes on H: " + ", ".join(left[:10]))

    def _qa_turn(self, step, group, all_packets, *, feedback=None, role="qa"):
        prior = next((row for row in self._qa_events("QaTurnChecked") if row["step"] == step), None)
        if prior:
            return prior
        head = self._head(self.h)
        started = next((row for row in self._qa_events("QaTurnStarted") if row["step"] == step), None)
        if started and not self._qa_moved_only_by_qa(started["head"]):
            raise _Stopped("An interrupted QA turn left an unrecorded H commit")
        if not started:
            self._qa_event("QaTurnStarted", step=step, head=head, group=group, role=role)
        facts = self._qa_snapshot(f"sc-packets-{role}.json", {
            "scenarios": {sc: all_packets[sc] for sc in group}, "seed_facts": self.ctx.integration_facts,
            "design": hoc_qa.design_excerpt(
                self.ctx.design_markdown, [unit["id"] for sc in group for unit in all_packets[sc]["units"]],
            ),
            "unit_ids": sorted(self.unit_owners),  # the self-check reads Product fixes rows like the gate
        })
        command = f"{e2e_command(qa_packets.QA_CONFIG)} --output={qa_packets.qa_output(role)}"
        task = qa_packets.qa_packet(group, facts, command, role=role, feedback=feedback)
        kind = "qa_fix" if feedback else "qa"
        reply = self._call(self.actors["integration"], role, self.h, kind, task)
        if self._merge_head(self.h) or not self._qa_moved_only_by_qa(head):
            raise _Stopped("A QA worker changed the Harness-owned Git state")
        own = {qa_packets.spec_for(sc) for sc in group}
        status = {row[3:] for row in git._paths(git._status(self.h))}
        touched = set()
        for raw in reply.touched:
            path = (self.h / raw).resolve()
            touched.add(path.relative_to(self.h).as_posix() if path.is_relative_to(self.h) else raw)
        # Sequential runs see only this turn's changes in H; a parallel batch attributes by the turn's own edits and
        # checks the rest of H once the batch is over (`_qa_clean_after_batch`).
        mine = (touched | (status if self.ctx.qa_parallel <= 1 else set())) - {qa_packets.answer_draft(role)}
        locks = {os.path.normcase(path) for path in self._locked_tests()}
        issues = [
            {"code": "QA1", "file": path, "detail": "Outside this group's journeys, protected or finding-test locked"}
            for path in sorted(mine)
            if path not in own or not packets._is_repo_path(path)
            or packets.is_protected_path(path, self.protected_paths) or os.path.normcase(path) in locks]
        result = {"results": {}, "product_fixes": []}

        def parse(text):
            try:
                return qa_packets.parse_qa_answer(text, group, self.unit_owners.keys()), None
            except ValueError as exc:
                return None, {"code": exc.code if isinstance(exc, qa_packets.QaProtocolError) else "QA8",
                              "detail": str(exc)}

        if not issues:
            parsed, issue = parse(reply.completion.content)
            if issue and issue["code"] == "QA8":
                # An unreadable answer gets one format-only retry inside the same turn, outside every repair budget,
                # like every other H-OC role (`_formatted`); only a second unreadable answer becomes a gate issue.
                retry = self._call(
                    self.actors["integration"], role, self.h, kind,
                    f"Format-only retry. Do not change any file.\nThe Harness could not read your answer: "
                    f"{issue['detail']}\n\n{task}", format_only=True,
                )
                parsed, issue = parse(retry.completion.content)
            if issue:
                issues = [issue]
            else:
                result = parsed
        if not issues:
            present, issues = self._qa_sources(all_packets, only=set(group))
            for sc, row in result["results"].items():
                if row["spec"] and row["spec"] not in present:
                    issues.append({"code": "QA3", "sc": sc, "detail": f"Missing {row['spec']}"})
                if row["status"] == "product_defect" and not result["product_fixes"]:
                    issues.append({"code": "QA8", "sc": sc, "detail": "product_defect needs a Product fixes row"})
        sha = None
        if not issues:
            files = sorted((status | touched) & own)
            sha = self._on_main(self._qa_commit, files, f"H-OC {step} journeys")
        return self._qa_event("QaTurnChecked", step=step, group=group, sha=sha, issues=issues, role=role,
                              status="rejected" if issues else "accepted", **result)

    def _qa_repair(self, trigger, group, feedback, *, scope="round", origin=None):
        """Open one QA repair turn.

        scope "round": evidence failures, product fixes and reviewer verdicts; counted against `hoc_qa_repairs`.
        scope "turn": a QA turn's own gate issues (QA1, QA3, QA7, a second unreadable answer); each chain that starts
        at one QA turn gets `_FIX_BUDGET` such turns, like an agent's own-gate fixes in S3 (owner 2026-11-29: r4 SQ
        spent the whole shared budget on two answer-format rejections of one group).
        """

        started = next((row for row in self._qa_events("QaRepairStarted") if row["trigger"] == trigger), None)
        if started:
            return started
        repairs = self._qa_events("QaRepairStarted")
        if scope == "round":
            rounds = [row for row in repairs if row.get("scope", "round") == "round"]
            if len(rounds) + 1 > self._budget_limit(_QA_BUDGET):
                raise _Stopped(f"{_QA_BUDGET_EXHAUSTED} for {', '.join(group)}")
            number = len(rounds) + 1
        else:
            # An owner resume follows a fixed Harness defect, so fixes spent before it do not count (r4 SQ 2026-11-29:
            # qa-g1 spent its chain on a QA2 message that named no identifier; resume would have stopped at once).
            resumed = next((row["version"] for row in reversed(self.events) if row["type"] == "ExecutionResumed"), 0)
            chain = [row for row in repairs if row.get("scope") == "turn" and row.get("origin") == origin
                     and row["version"] > resumed]
            if len(chain) >= _FIX_BUDGET:
                raise _Stopped(f"QA turn fix budget exhausted for {', '.join(group)} ({origin})")
            number = len(chain) + 1
        return self._qa_event("QaRepairStarted", step=f"{self._qa_prefix()}-repair-{len(repairs) + 1}",
                              round=number, scope=scope, origin=origin, trigger=trigger, group=group,
                              feedback=feedback)

    def _qa_fix_turn(self, trigger, group, packets_by_sc, feedback, *, scope="round", origin=None, role="qa"):
        while True:
            repair = self._on_main(
                lambda: self._qa_repair(trigger, group, feedback, scope=scope, origin=origin))
            checked = self._qa_turn(repair["step"], group, packets_by_sc, feedback=repair["feedback"], role=role)
            if not checked["issues"]:
                return checked
            trigger = checked["version"]
            feedback = {"issues": checked["issues"]}
            scope, origin = "turn", origin or repair["step"]

    @contextmanager
    def _qa_copy(self, role):
        """Lend `role` an app copy for its whole turn chain, first come first served: a waiting group takes over a
        finished group's copy or one `_qa_grow` added (owner 2026-11-30)."""

        if self._qa_envs is None:
            yield self._qa_env
            return
        # shortcut: the copy keeps the earlier group's rows (as the main DB keeps earlier runs'); re-copy it from the
        # template on hand-over if a journey ever depends on a pristine copy.
        with self._qa_copies:
            self._qa_queue.append(role)
            try:
                while not (self._qa_pool and self._qa_queue[0] == role):
                    if self.stop.is_set():
                        raise _Interrupted("Execution is stopping")
                    self._qa_copies.wait(1)
            finally:
                self._qa_queue.remove(role)
            self._qa_envs[role] = self._qa_pool.pop()
            self._qa_copies.notify_all()
        try:
            yield self._qa_envs[role]
        finally:
            with self._qa_copies:
                self._qa_pool.append(self._qa_envs.pop(role))
                self._qa_copies.notify_all()

    def _qa_grow(self, envs, cap, done, grown):
        """Add one app copy at a time while groups wait for one, no paused turn waits, and free RAM has held one more
        group above the reserve for `_GROW_SAMPLES` samples (owner 2026-11-30). A copy that fails to start ends the
        growth, never the run: the batch goes on with the copies it has."""

        while not done.wait(self.ctx.memory_interval or 5.0):
            guard = self._memory
            with self._qa_copies:
                wanted = bool(self._qa_queue) and not self._qa_paused and len(envs) < cap
            if not wanted or guard is None or not guard.claim(guard.reserve_mb + self._qa_group_mb, _GROW_SAMPLES):
                continue
            name, free = f"qa-c{len(envs) + 1}", guard.free_mb
            try:
                env = envs.add(name)
            except Exception as exc:  # noqa: BLE001 - recorded; the batch keeps its copies
                grown.append({"reason": "grow_failed", "copy": name, "free_mb": free, "at": _now(),
                              "detail": str(exc)[:300]})
                return
            with self._qa_copies:
                self._qa_pool.append(env)
                self._qa_copies.notify_all()
            grown.append({"reason": "grow", "copy": name, "slots": len(envs), "cap": cap, "free_mb": free, "at": _now()})
            if len(envs) >= cap:
                return

    def _qa_written(self, step):
        """Whether the group turn at `step` and its own-gate fix chain already ended in the journal, the way
        `_qa_write_on_copy` and `_qa_fix_turn` would replay them."""

        checked = {row["step"]: row for row in self._qa_events("QaTurnChecked")}
        repairs = {row["trigger"]: row for row in self._qa_events("QaRepairStarted")}
        turn = checked.get(step)
        while turn is not None and turn["issues"]:
            repair = repairs.get(turn["version"])
            turn = checked.get(repair["step"]) if repair else None
        return turn is not None

    @contextmanager
    def _qa_batch(self, step, cap, groups, steps):
        """The memory guard and services of a QA batch, none when every turn of it is already in the journal (owner
        2026-11-30: each resume rebuilt the database, app copies and web builds of finished batches, ~10 min)."""

        if all(self._qa_written(item) for item in steps):
            yield
            return
        with self._qa_guard(step), self._qa_services(step, cap, groups):
            yield

    def _qa_write(self, step, index, group, all_packets, feedback=None):
        """One group's QA turn and its own-gate fix chain, in that group's Codex session."""

        with self._qa_copy(f"qa-g{index + 1}"):
            return self._qa_write_on_copy(step, index, group, all_packets, feedback)

    def _qa_write_on_copy(self, step, index, group, all_packets, feedback):
        role = f"qa-g{index + 1}"
        guard = self._memory
        if guard is not None and not any(row["step"] == step for row in self._qa_events("QaTurnStarted")):
            # no new group while the reserve is broken or a paused turn still waits for memory (it resumes first)
            waited = guard.wait_until_ok(lambda: not self._qa_live, held=lambda: self._qa_paused > 0)
            if waited:
                self._qa_event("QaMemoryWait", step=step, role=role, free_mb=guard.free_mb,
                               reserve_mb=guard.reserve_mb, waited_seconds=waited, detail="before the group started")
        turn = self._qa_turn(step, group, all_packets, feedback=feedback, role=role)
        if turn["issues"]:
            turn = self._qa_fix_turn(turn["version"], group, all_packets, {"issues": turn["issues"]},
                                     scope="turn", origin=turn["step"], role=role)
        return turn

    def _qa_round(self, trigger, feedback, groups, all_packets):
        """One repair round over every group that needs it (one hoc_qa_repairs round per batch, owner 2026-11-29)."""

        indexes = sorted(feedback)
        scs = [sc for index in indexes for sc in groups[index]]
        round_event = self._qa_repair(trigger, scs, {"groups": [index + 1 for index in indexes]}, scope="round")
        step = round_event["step"]
        cap = self._qa_cap(len(indexes))
        with self._qa_batch(step, cap, len(indexes), [f"{step}-g{index + 1}" for index in indexes]):
            turns = self._run_jobs(
                [(self._qa_write, (f"{step}-g{index + 1}", index, groups[index], all_packets, feedback[index]))
                 for index in indexes],
                cap,  # groups beyond the copies queue for one (`_qa_copy`)
            )
        self._qa_clean_after_batch()
        return step, dict(zip(indexes, turns))

    def _qa_evidence_attempt(self, step, all_packets, choices):
        event = next((row for row in self._qa_events("QaEvidenceRun") if row["step"] == step), None)
        if event:
            return event, json.loads((self.ctx.store.repo_root / event["ref"]).read_text(encoding="utf-8"))
        head = git._clean_head(self.h)
        self._audit_finding_locks(head, self._red_findings().values())
        _, issues = self._qa_sources(all_packets)
        directory = self.dir / "qa" / step
        if issues:
            evidence = {"schema": "qa_evidence_v1", "head": head, "status": "failed", "scenarios": {},
                        "issues": issues, "failed_specs": []}
        else:
            raw, exit_code = self.ctx.qa_runner(
                self.h, store=self.ctx.store, run_id=self.ctx.run_id, verification_policy=self.ctx.verification_policy,
            )
            if git._clean_head(self.h) != head:
                raise _Stopped("H changed during SQ verification")
            try:
                evidence = hoc_qa.build_evidence(
                    raw, exit_code=exit_code, head=head, packets=all_packets, choices=choices,
                    root=self.h, output=self.h / QA_OUTPUT, directory=directory, relative=self.ctx.store.relative,
                )
            except (ValueError, KeyError, TypeError) as exc:
                raise _Stopped(f"QA evidence report is invalid: {exc}") from exc
        path = directory / "evidence.json"
        self.ctx.store._write_json(path, evidence)
        event = self._qa_event("QaEvidenceRun", step=step, head=head, status=evidence["status"],
                               failed_specs=evidence["failed_specs"], ref=self.ctx.store.relative(path))
        return event, evidence

    def _qa_evidence(self, step, all_packets, choices):
        first, evidence = self._qa_evidence_attempt(step, all_packets, choices)
        cuts = _set_aside(self.events)
        baseline = next((row for row in reversed(self.events) if row["type"] == "QaEvidenceRun"
                         and row["version"] < first["version"] and row["status"] == "passed" and _counts(row, cuts)),
                        None)
        if not baseline or not first["failed_specs"] or any(not issue.get("sc") for issue in evidence["issues"]) or any(
            git._git(self.h, "diff", "--quiet", "--no-ext-diff", baseline["head"], first["head"], "--",
                     f":(literal){file}", check=False).returncode != 0 for file in first["failed_specs"]
        ):
            return first, evidence
        second, rerun = self._qa_evidence_attempt(step + "-flaky", all_packets, choices)
        if first["head"] != second["head"]:
            raise _Stopped("H changed during a flaky QA rerun")
        if not any(row["step"] == step for row in self._qa_events("QaFlakyRerun")):
            self._qa_event("QaFlakyRerun", step=step, specs=first["failed_specs"], first_ref=first["ref"],
                           rerun_ref=second["ref"], status=second["status"])
        return second, rerun

    def _qa_view(self, evidence, group, tag=""):
        view = json.loads(json.dumps({sc: evidence["scenarios"][sc] for sc in group if sc in evidence["scenarios"]}))
        folder = f"view{tag}"
        # SQ evidence lives under qa/, SU's under ux/ (reviewer-qa judges ux-adapted journeys, owner 2026-12-01)
        roots = ((self.dir / "qa").resolve(), (self.dir / "ux").resolve())
        stale = self.h / qa_packets.QA_LOCAL / folder
        if stale.is_dir() and not stale.is_symlink():
            for old in stale.iterdir():
                old.unlink()
        for item in view.values():
            for test in item["tests"]:
                for entry in [test, *test["steps"]]:
                    frames = []
                    for number, ref in enumerate(entry.get("frames", ()), 1):
                        source = (self.ctx.store.repo_root / ref).resolve()
                        if not any(source.is_relative_to(root) for root in roots) or not source.is_file():
                            raise _Stopped("Missing QA evidence frame")
                        dest = self._qa_local(f"{folder}/{source.parent.name}-{source.name}")
                        dest.write_bytes(source.read_bytes())
                        # every image carries its step (owner 2026-11-30): the copy is labeled, the evidence is not
                        hoc_qa.label_image(dest, f"{entry['id']} | frame {number} of {len(entry['frames'])} "
                                                 "during the step")
                        frames.append(dest.relative_to(self.h).as_posix())
                    if frames:
                        entry["frames"] = frames
                    for kind, ref in entry["attachments"].items():
                        source = (self.ctx.store.repo_root / ref).resolve()
                        if not any(source.is_relative_to(root) for root in roots) or not source.is_file():
                            raise _Stopped("Missing QA evidence attachment")
                        dest = self._qa_local(f"{folder}/{source.parent.name}-{source.name}")
                        dest.write_bytes(source.read_bytes())
                        if kind == "screenshot":
                            hoc_qa.label_image(dest, f"{entry['id']} | " + (
                                "screenshot at the end of the step" if entry is not test else "failure screenshot"))
                        entry["attachments"][kind] = dest.relative_to(self.h).as_posix()
        return view

    def _qa_review(self, step, group, all_packets, evidence, number=None):
        previous = next((row for row in self._qa_events("QaReview") if row["step"] == step and row["group"] == group), None)
        if previous:
            return previous
        pairs = {(sc, ac) for sc in group for ac in all_packets[sc]["required"]}
        verdicts = []
        if pairs:
            tag = f"-g{number}" if number else ""
            view = self._qa_view(evidence, group, tag)
            reading = self._qa_snapshot(f"review-evidence{tag}.json", view)
            readable = self._qa_local(f"review-evidence{tag}.md")
            readable.write_text(hoc_qa.evidence_text(view, self.h), encoding="utf-8")
            facts = self._qa_snapshot(f"review-scenarios{tag}.json", {sc: all_packets[sc] for sc in group})
            units = {unit["id"] for sc in group for unit in all_packets[sc]["units"]}
            findings = self._actor_events(self.actors["integration"], "FinalReview")[-1]["findings"]
            relevant = {item["finding_id"] for item in findings if units.intersection(item["units"])}
            tests = sorted({row["test"] for row in self._actor_events(self.actors["integration"], "FindingTest")
                            if row["finding_id"] in relevant})
            exemptions = {
                (sc, ac) for sc, ac in pairs
                if evidence["scenarios"][sc]["choice"]["status"] == "not_observable"
                and set(all_packets[sc]["required"][ac]) <= set(evidence["scenarios"][sc]["choice"]["exempt"])
            }
            role, steps = f"reviewer-qa-g{number}" if number else "reviewer-qa", hoc_qa.review_steps(evidence, group)
            # what the reviewer's self-check reads its table against: exactly what the parse below uses
            self._qa_snapshot(qa_packets.review_check_name(role),
                              {"pairs": sorted(pairs), "steps": steps, "exemptions": sorted(exemptions)})
            head = git._clean_head(self.h)
            # the same session reviews the group again after a repair: say so (owner 2026-11-30, r4 epoch 5)
            earlier = [row for row in self._qa_events("QaReview") if row["group"] == group and row["step"] != step]
            # in SU the session last reviewed this group in SQ (owner 2026-12-01): always a new header
            again = None if not earlier and not self._in_su else {"step": step, "head": head, "problems": [
                row for row in (earlier[-1]["verdicts"] if earlier else []) if row["verdict"] != "satisfied"]}
            packet = qa_packets.review_packet(group, reading, facts,
                                              [evidence["scenarios"][sc]["choice"]["spec"] for sc in group
                                               if evidence["scenarios"][sc]["choice"]["spec"]], tests, role=role,
                                              again=again)
            _, verdicts = self._formatted(
                self.actors["integration"], role, self.h, "qa_review", packet,
                lambda answer: qa_packets.parse_qa_review(answer, pairs, steps, exemptions), read_only=True,
            )
            if git._clean_head(self.h) != head:
                raise _Stopped("The read-only QA reviewer changed H")
        return self._qa_event("QaReview", step=step, group=group, verdicts=verdicts)

    def _qa(self):
        all_packets, groups = hoc_qa.build_scenarios(
            self.ctx.requirement_trace, self.ctx.design_trace, self.ctx.design_markdown,
        )
        width = max(1, int(self.ctx.qa_parallel or 1))
        index_of = {sc: index for index, group in enumerate(groups) for sc in group}
        prefix = self._qa_prefix()
        step = f"{prefix}-write"
        cap = self._qa_cap(len(groups))
        with self._qa_batch(step, cap, len(groups), [f"{prefix}-group-{index + 1}" for index in range(len(groups))]):
            turns = self._run_jobs(
                [(self._qa_write, (f"{prefix}-group-{index + 1}", index, group, all_packets))
                 for index, group in enumerate(groups)],
                cap,  # groups beyond the copies queue for one (`_qa_copy`)
            )
        self._qa_clean_after_batch()
        choices, product, reviews = {}, [], {}
        asked = {index for index, turn in enumerate(turns) if turn["product_fixes"]}  # groups that asked for fixes
        for turn in turns:
            choices.update(turn["results"])
            product.extend(turn["product_fixes"])
        step = f"{prefix}-initial"
        while not self.stop.is_set():
            observed, evidence = self._qa_evidence(step, all_packets, choices)
            feedback, trigger = {}, observed["version"]
            if evidence["issues"] or product:
                # Only groups with an issue or a Product fixes row repair; the fixes are routed after the round and the
                # next evidence run covers every SC (owner 2026-11-30: r4 epoch 4 would have rerun four green groups).
                affected = {row["sc"] for row in evidence["issues"] if row.get("sc")}
                affected.update(sc for sc, row in choices.items() if row["status"] == "product_defect")
                affected.update(sc for index in (asked if product else ()) for sc in groups[index])
                if any(not row.get("sc") for row in evidence["issues"]):
                    affected.update(all_packets)
                for index in sorted({index_of[sc] for sc in affected}):
                    group = groups[index]
                    feedback[index] = {
                        "issues": [row for row in evidence["issues"] if not row.get("sc") or row["sc"] in group],
                        "evidence": self._qa_view(evidence, group, f"-g{index + 1}"), "product_fixes": product,
                    }
            else:
                # Review every group not yet satisfied at once, then repair all of them in one round (r4 SQ:
                # reviewing and repairing one group at a time cost about 30 minutes per group and round).
                pending = [index for index in range(len(groups)) if index not in reviews]
                with staged_qa_files(self.h, tool_only=True):  # the reviewers' self-check (owner 2026-11-30)
                    rows = self._run_jobs(
                        [(self._qa_review, (step, groups[index], all_packets, evidence, index + 1))
                         for index in pending],
                        len(pending) if width > 1 else 1,
                    )
                for index, row in zip(pending, rows):
                    bad = [verdict for verdict in row["verdicts"] if verdict["verdict"] != "satisfied"]
                    if bad:
                        feedback[index] = {"verdicts": bad, "evidence": self._qa_view(evidence, groups[index],
                                                                                      f"-g{index + 1}")}
                        trigger = max(trigger, row["version"])
                    else:
                        reviews[index] = row["verdicts"]
            if not feedback:
                latest = self._actor_events(self.actors["integration"], "PipelineFinished")[-1]
                if latest["status"] != "passed" or latest["head"] != self._head(self.h):
                    pipeline = self._pipeline(step + "-final")
                    if pipeline["status"] != "passed":
                        trigger = pipeline["version"]
                        feedback = {index: {"pipeline": self._pipeline_fix(pipeline)} for index in range(len(groups))}
                if not feedback:
                    verdicts = [row for index in range(len(groups)) for row in reviews[index]]
                    flaky = self._qa_events("QaFlakyRerun")
                    evidence.update(verdicts=verdicts, flaky_reruns=flaky)
                    self.ctx.store._write_json(self.dir / "qa_evidence_v1.json", evidence)
                    (self.dir / "qa_evidence_v1.md").write_text(
                        hoc_qa.evidence_markdown(evidence, verdicts, flaky), encoding="utf-8",
                    )
                    return
            while True:
                step, fixed = self._qa_round(trigger, feedback, groups, all_packets)
                product = []
                for index, turn in fixed.items():
                    choices.update(turn["results"])
                    product.extend(turn["product_fixes"])
                    reviews.pop(index, None)
                if not product:
                    break
                self._route_fixes(step, "integration", product)
                if self.stop.is_set():
                    return
                pipeline = self._pipeline(step + "-product")
                if pipeline["status"] == "passed":
                    product = []
                    break
                trigger = pipeline["version"]
                feedback = {index: {"pipeline": self._pipeline_fix(pipeline)} for index in range(len(groups))}

    def _ux_events(self, kind):
        return [row for row in self._actor_events(self.actors["integration"], kind)
                if row.get("ux_epoch") == self._stage_epoch("SU")]

    def _ux_step(self, kind, step):
        return next((row for row in self._ux_events(kind) if row["step"] == step), None)

    def _ux_event(self, kind, **fields):
        return self._append(self.actors["integration"], kind, **fields)

    def _ux_reserve(self, kind, step, *, cost, **fields):
        previous = self._ux_step(kind, step)
        if previous:
            return previous
        used = sum(row["cost"] for event in ("UxRoundStarted", "UxRepairStarted") for row in self._ux_events(event))
        if used + cost > self._budget_limit(_UX_BUDGET):
            raise _Stopped(f"{_UX_BUDGET_EXHAUSTED} at {step}")
        return self._ux_event(kind, step=step, cost=cost, **fields)

    def _ux_read(self, event):
        return json.loads((self.ctx.store.repo_root / event["ref"]).read_text(encoding="utf-8"))

    def _ux_evidence(self, step, packets_by_sc, head, *, tag):
        # SQ's flaky rule (owner 2026-12-01): SU never edits tests/qa, so a red journey whose spec is unchanged since the
        # passed SQ evidence runs once more on the same H; a product race must not stop SU or reach the web-only agent.
        first, evidence = self._ux_evidence_attempt(step, packets_by_sc, head, tag=tag)
        specs = evidence["failed_specs"]
        if first["status"] == "passed" or not specs or any(not issue.get("sc") for issue in evidence["issues"]) or any(
            git._git(self.h, "diff", "--quiet", "--no-ext-diff", self.record["ux_base_head"], head, "--",
                     f":(literal){file}", check=False).returncode != 0 for file in specs
        ):
            return first, evidence
        second, rerun = self._ux_evidence_attempt(step + "-flaky", packets_by_sc, head, tag=tag)
        if not self._ux_step("UxFlakyRerun", step):
            self._ux_event("UxFlakyRerun", step=step, specs=specs, first_ref=first["ref"], rerun_ref=second["ref"],
                           status=second["status"])
        return second, rerun

    def _ux_acceptance(self, step, packets_by_sc, head, *, tag):
        number = 0
        while True:
            attempt = step if not number else f"{step}-acceptance-{number}"
            event, evidence = self._ux_evidence_attempt(attempt, packets_by_sc, head, tag=tag)
            if evidence["status"] == "passed" and not evidence["issues"]:
                return event, evidence, []
            verdict = acceptance.repair_su_checks(self, attempt, evidence)
            if not verdict["rerun"]:
                return event, evidence, verdict["product"]
            number += 1

    def _ux_evidence_attempt(self, step, packets_by_sc, head, *, tag):
        previous = self._ux_step("UxEvidenceRun", step)
        if previous:
            return previous, self._ux_read(previous)
        if git._clean_head(self.h) != head:
            raise _Stopped(f"H moved before SU evidence {step}")
        ctx = self.ctx
        directory = self.dir / "ux" / step
        try:
            env = {"SDLC_QA_UX": "1", "SDLC_QA_AXE_PATH": str(hoc_ux.axe_script(ctx.store.runtime_root))}
            if self._uses_sa:
                evidence = acceptance.stage_evidence(self, step, directory=directory, extra_env=env)
            else:
                raw, code = ctx.qa_runner(self.h, store=ctx.store, run_id=ctx.run_id,
                                          verification_policy=ctx.verification_policy, extra_env=env)
                evidence = hoc_qa.build_evidence(
                    raw, exit_code=code, head=head, packets=packets_by_sc,
                    choices={sc: packet["choice"] for sc, packet in packets_by_sc.items()},
                    root=self.h, output=self.h / QA_OUTPUT, directory=directory, relative=ctx.store.relative, ux=True,
                )
        except (HarnessError, ValueError, KeyError, TypeError) as exc:
            raise _Stopped(f"SU evidence {step} is inconclusive: {exc}") from exc
        if git._clean_head(self.h) != head:
            raise _Stopped(f"H changed during SU evidence {step}")
        hoc_ux.label_shots(evidence, ctx.store.repo_root, tag)
        path = directory / "evidence.json"
        ctx.store._write_json(path, evidence)
        return self._ux_event("UxEvidenceRun", step=step, head=head, status=evidence["status"], tag=tag,
                              ref=ctx.store.relative(path)), evidence

    def _ux_view_path(self, step, document):
        ref = f"{qa_packets.QA_LOCAL}/ux/{step}/{document}"
        git._git(self.h, "check-ignore", "-q", "--", ref)

    def _ux_dossier(self, step, evidence, scope, ac_web):
        previous = self._ux_step("UxDossier", step)
        if previous:
            return previous["view"], self._ux_read(previous)
        ax, notes = hoc_ux.axe_items(evidence)
        dossier = hoc_ux.dossier(evidence, ax, notes, scope, ac_web)
        self._ux_view_path(step, "dossier.md")
        view = hoc_ux.ux_view(dossier, source_root=self.ctx.store.repo_root, h=self.h, name=step)
        path = self.dir / "ux" / step / "dossier.json"
        self.ctx.store._write_json(path, dossier)
        self._ux_event("UxDossier", step=step, view=view, ref=self.ctx.store.relative(path))
        return view, dossier

    def _ux_check(self, facts):
        self._qa_snapshot("ux-check.json", facts)

    def _ux_mcp(self, session, role):
        log = self.ctx.store.artifact_path(self.ctx.run_id, f"codex_{role}_{uuid4().hex}_mcp.log")
        return session["mcp"](role, log)

    def _ux_review(self, step, view, dossier, head):
        previous = self._ux_step("UxReview", step)
        if previous:
            return previous
        facts = {"pages": list(dossier["pages"]), "steps": {
            page: [visit["step"] for visit in item["visits"]] for page, item in dossier["pages"].items()}}
        if self._uses_sa:
            facts["acceptance"] = True
        self._ux_check(facts)
        role = "reviewer-ux"
        with staged_qa_files(self.h, tool_only=True), self.ctx.ux_session(self.h) as session:
            packet = ux_packets.review_packet(view, web_url=session["web_url"], ax=dossier["ax"],
                                              guidance=session["guidance"], acceptance=self._uses_sa)
            reply, (findings, outside) = self._formatted(
                self.actors["integration"], role, self.h, "ux_review", packet,
                lambda answer: ux_packets.parse_ux_review(answer, pages=facts["pages"], steps_by_page=facts["steps"],
                                                          acceptance=self._uses_sa),
                read_only=True, mcp=self._ux_mcp(session, role),
            )
        if git._clean_head(self.h) != head:
            raise _Stopped("The read-only UX reviewer changed H")
        return self._ux_event("UxReview", step=step, findings=findings, outside_web=outside, session_id=reply.session_id)

    def _ux_tree(self):
        with git._preview_index(self.h) as env:
            return git._git(self.h, "write-tree", env=env).stdout.strip().decode("ascii")

    def _ux_commit(self, step, checked):
        previous = self._ux_step("UxCommit", step)
        if previous:
            return previous
        head = git._head_without_merge(self.h)
        files = checked["files"]
        message = f"H-OC {step}"
        if head == checked["base"]:
            if self._ux_tree() != checked["tree"]:
                raise _Stopped(f"H no longer matches the checked files for {step}")
            if files:
                head = self._qa_commit([f":(literal){file}" for file in files], message)
                if not head:
                    raise _Stopped(f"No commit was created for the checked files at {step}")
        if files:
            # The checked snapshot is durable even if the process died between git commit and its journal row.
            parent, tree, subject = git._git(self.h, "show", "-s", "--format=%P%n%T%n%s", head).stdout.decode().splitlines()
            if (parent, tree, subject) != (checked["base"], checked["tree"], message):
                raise _Stopped(f"H has an unexpected commit for {step}")
        if git._clean_head(self.h) != head or (not files and head != checked["base"]):
            raise _Stopped(f"H changed while recording the SU commit for {step}")
        if checked.get("test_disputes"):
            recorded = {row["file"] for row in self._ux_events("TestDispute") if row["sha"] == head}
            for row in checked["test_disputes"]:
                if row["file"] not in recorded:
                    self._ux_event("TestDispute", sha=head, **row)
        return self._ux_event("UxCommit", step=step, head=head, sha=head if files else None,
                              rows=checked["rows"], files=files)

    def _ux_fix(self, step, head, round_base, view, ax, findings, ac_web, web_package, feedback):
        committed = self._ux_step("UxCommit", step)
        if committed:
            return committed
        since = next((row["version"] for row in reversed(self.events) if row["type"] == "ExecutionResumed"), 0)
        failures = 0
        attempt = 0
        while True:
            turn = f"{step}-turn-{attempt + 1}"
            checked = self._ux_step("UxTurnChecked", turn)
            if checked is None:
                if git._head_without_merge(self.h) != head:
                    raise _Stopped(f"H moved before the UX turn {turn}")
                try:
                    checked = self._ux_check_turn(turn, head, round_base, view, ax, findings, ac_web, web_package, feedback)
                except ValueError as exc:
                    self._ux_event("UxTurnChecked", step=turn, status="invalid", reason=str(exc))
                    raise _Stopped(f"Invalid UX fixes after the format retry: {exc}") from exc
            if checked["status"] == "accepted":
                return self._ux_commit(step, checked)
            if checked["status"] == "invalid" and checked["version"] > since:
                raise _Stopped(f"Invalid UX fixes after the format retry: {checked['reason']}")
            failures += checked["version"] > since
            feedback = checked.get("issues", checked.get("reason"))
            if failures > _FIX_BUDGET:
                raise _Stopped(f"UX turn fix budget exhausted at {step}: {feedback}")
            attempt += 1

    def _ux_check_turn(self, turn, head, round_base, view, ax, findings, ac_web, web_package, feedback):
        answer = self._ux_step("UxFixAnswer", turn)
        locks = self._test_first_locks()
        if answer is None:
            ids = {"ax_ids": [row["id"] for row in ax], "ux_ids": [row["id"] for row in findings]}
            facts = {**ids, "web_package": web_package}
            if self._uses_sa:
                facts["acceptance"] = True
            if round_base != head:
                facts["round_base"] = round_base
            self._ux_check(facts)
            # the whole QA fixture and config: ux runs the journeys it adapts (owner 2026-12-01)
            with staged_qa_files(self.h, **({"tool_only": True} if self._uses_sa else {})), self.ctx.ux_session(self.h) as session:
                packet = ux_packets.fix_packet(
                    view, ax=ax, findings=findings, web_package=web_package, ac_web=ac_web, web_url=session["web_url"],
                    checks=[shell_join(self.commands[stage]) for stage in ("typecheck", "unit")],
                    guidance=session["guidance"],
                    tests={"journeys": e2e_command(qa_packets.QA_CONFIG), "e2e": e2e_command(AGENT_CONFIG)},
                    acceptance=self._uses_sa,
                )
                if locks:
                    packet += "\n".join(packets.locked_test_lines(locks.keys(), where="after the UX fixes table"))
                if round_base != head:
                    packet = ("List all changes since the start of this round, including changes already committed "
                              "in it. The self-check compares against the same round base.\n\n" + packet)
                if feedback:
                    direction = ("Some acceptance checks, browser specs or gates failed after your change. Repair "
                                 "the web code or the repository browser specs within scope." if self._uses_sa else
                                 "After your change some journeys, browser specs or checks failed, or the QA reviewer "
                                 "found a scenario no longer proven. Where only a UI detail the AC does not require moved, "
                                 "update the test (web steps only, same step list); otherwise fix the UI.")
                    packet = f"# Repair feedback\n{direction}\n{json.dumps(feedback, ensure_ascii=False)}\n\n" + packet
                reply, rows = self._formatted(self.actors["integration"], "ux", self.h, "ux_fix", packet,
                                              lambda text: ux_packets.parse_ux_fixes(text, **ids),
                                              mcp=self._ux_mcp(session, "ux"), env=session.get("test_env"))
            answer = self._ux_event("UxFixAnswer", step=turn, rows=rows, session_id=reply.session_id,
                                    **({"dispute_answer": reply.completion.content} if locks else {}))
        if git._head_without_merge(self.h) != head:
            raise _Stopped(f"The UX agent moved H during {turn}")
        files = sorted(row[3:] for row in git._paths(git._status(self.h)))
        changes = hoc_ux.working_changes(self.h, round_base) if round_base != head else files
        issues = ux_packets.check_ux_files(changes, answer["rows"], web_package=web_package, acceptance=self._uses_sa)
        if issues:
            return self._ux_event("UxTurnChecked", step=turn, status="rejected", issues=issues)
        disputes, causes = self._review_test_disputes(
            self.actors["integration"], ["integration"], self.h, answer.get("dispute_answer", "") + "\nDONE",
            self._test_first_edits(self.h, files=files),
        )
        if causes:
            return self._ux_event("UxTurnChecked", step=turn, status="rejected", issues=causes, causes=causes)
        tree = self._ux_tree()
        gate = self._gate(self.h)
        if git._head_without_merge(self.h) != head or self._ux_tree() != tree:
            raise _Stopped(f"The typecheck/unit gate changed H during {turn}")
        if not gate.ok:
            issues = [{"stage": gate.stage, "reason": gate.summary, "log_ref": gate.log_ref}]
            return self._ux_event("UxTurnChecked", step=turn, status="rejected", issues=issues)
        return self._ux_event("UxTurnChecked", step=turn, status="accepted", base=head, files=files, tree=tree,
                              gate=asdict(gate), rows=answer["rows"],
                              **({"test_disputes": list(disputes.values())} if disputes else {}))

    def _ux_after(self, step, before, packets_by_sc, view, ax, findings, ac_web, web_package, feedback, qa, groups):
        if self._uses_sa:
            return self._ux_after_lane(step, before, packets_by_sc, view, ax, findings, ac_web, web_package, feedback)
        head = base = before["head"]
        attempt = 0
        unsatisfied = set()  # QA groups whose last SU review was not satisfied: reviewed again whatever changed
        while True:
            turn = step if attempt == 0 else f"{step}-repair-{attempt}"
            start = head
            commit = self._ux_fix(turn, head, base, view, ax, findings, ac_web, web_package, feedback)
            head = commit["head"]
            observed, after = self._ux_evidence(turn + "-after", packets_by_sc, head, tag="after")
            issues = [*after["issues"], *hoc_ux.journey_step_changes(before, after)]
            pipeline = self._pipeline(turn + "-pipeline") if after["status"] == "passed" and not issues else None
            verdicts = {}
            if pipeline and pipeline["status"] == "passed":
                # ux adapted journeys itself (owner 2026-12-01): an independent reviewer-qa judges again every group
                # whose journeys this turn changed, and every group it found unproven before
                changed = set(git._changed(self.h, start, head))
                pending = sorted(unsatisfied | {index for index, group in enumerate(groups)
                                                if any(qa_packets.spec_for(sc) in changed for sc in group)})
                if pending:
                    with staged_qa_files(self.h, tool_only=True):
                        reviews = self._run_jobs(
                            [(self._qa_review, (f"{turn}-qa-review", groups[index], qa, after, index + 1))
                             for index in pending],
                            len(pending) if self.ctx.qa_parallel > 1 else 1,
                        )
                    verdicts = {index: bad for index, review in zip(pending, reviews)
                                if (bad := [row for row in review["verdicts"] if row["verdict"] != "satisfied"])}
                    unsatisfied = set(verdicts)
                if not verdicts:
                    return commit, observed, after
            attempt += 1
            repair_step = f"{step}-repair-{attempt}"
            repair = self._ux_step("UxRepairStarted", repair_step)
            if repair is None:
                if verdicts:
                    feedback = {"qa_review": [row for rows in verdicts.values() for row in rows]}
                elif pipeline:
                    feedback = {"pipeline": self._pipeline_fix(pipeline)}
                else:
                    feedback = {
                        "journey_issues": issues,
                        "failed_steps": [{"step": item["id"], "error": item["error"]}
                                         for scenario in after["scenarios"].values() for test in scenario["tests"]
                                         for item in test["steps"] if item.get("error")],
                    }
                repair = self._ux_reserve("UxRepairStarted", repair_step, cost=1, scope="verification", feedback=feedback)
            feedback = repair["feedback"]

    def _ux_after_lane(self, step, before, packets_by_sc, view, ax, findings, ac_web, web_package, feedback):
        head = base = before["head"]
        attempt = 0
        while True:
            turn = step if not attempt else f"{step}-repair-{attempt}"
            commit = self._ux_fix(turn, head, base, view, ax, findings, ac_web, web_package, feedback)
            head = commit["head"]
            pipeline = self._pipeline(turn + "-pipeline")
            if pipeline["status"] == "passed":
                observed, after, product = self._ux_acceptance(turn + "-after", packets_by_sc, head, tag="after")
                if not product:
                    return commit, observed, after
                repair_feedback = {"acceptance_checks": product}
            else:
                repair_feedback = {"pipeline": self._pipeline_fix(pipeline)}
            attempt += 1
            repair = self._ux_reserve("UxRepairStarted", f"{step}-repair-{attempt}", cost=1, scope="verification",
                                      feedback=repair_feedback)
            feedback = repair["feedback"]

    def _ux_comparison_steps(self, before, findings, changed):
        affected = (set(before["scenarios"]) if changed else set()) if self._uses_sa else set(
            hoc_ux.affected_scenarios(changed, self.ctx.design_trace, before["scenarios"]))
        cited = {row["step"] for row in findings}
        return [item["id"] for sc, item in hoc_ux._web_steps(before) if sc in affected or item["id"] in cited]

    def _ux_recheck(self, step, number, before, after, findings, fixes, ax_before, ax_after, next_ux_number):
        previous = self._ux_step("UxRecheck", step)
        if previous:
            return previous
        base, head = before["head"], after["head"]
        changed = git._changed(self.h, base, head)
        steps = self._ux_comparison_steps(before, findings, changed)
        if self._uses_sa:
            # A reviewed lane test repair can remove or move a visit. Pair only matching evidence.
            after_visits = {item["id"]: item for _, item in hoc_ux._web_steps(after)}
            steps = [item["id"] for _, item in hoc_ux._web_steps(before) if item["id"] in steps
                     and (current := after_visits.get(item["id"]))
                     and (current["title"], current.get("trial")) == (item["title"], item.get("trial"))
                     and any(key in current["attachments"] and key in item["attachments"]
                             for key in ("screenshot", "screenshot-phone"))]
        self._ux_view_path(step, "pairs.md")
        pairs = hoc_ux.pair_view(before, after, steps, source_root=self.ctx.store.repo_root, h=self.h, name=step,
                                available_only=self._uses_sa)
        pages = {}
        for _, item in hoc_ux._web_steps(after):
            pages.setdefault(hoc_ux.page_key(item["url"]), []).append(item["id"])
        diffs = {file: git._git(self.h, "diff", "--no-ext-diff", base, head, "--", f":(literal){file}")
                 .stdout.decode("utf-8", "replace") for file in sorted(changed)
                 if re.search(r"\.(?:test|spec|qa)\.", PurePosixPath(file).name)}  # unit tests, browser specs, journeys
        stat = git._git(self.h, "diff", "--stat", base, head).stdout.decode("utf-8", "replace")
        self._ux_check({"pages": list(pages), "steps": pages, "ux_ids": [row["id"] for row in findings],
                        "rows": fixes, "test_files": list(diffs), "next_ux_number": next_ux_number,
                        **({"acceptance": True} if self._uses_sa else {})})
        packet = ux_packets.recheck_packet(pairs, fixes=fixes, findings=findings, ax_before=ax_before, ax_after=ax_after,
                                           diff_stat=stat, round_number=number, head=head, test_diffs=diffs,
                                           next_ux_number=next_ux_number, acceptance=self._uses_sa)
        with staged_qa_files(self.h, tool_only=True):
            reply, (verdicts, new, tests) = self._formatted(
                self.actors["integration"], "reviewer-ux", self.h, "ux_recheck", packet,
                lambda text: ux_packets.parse_ux_recheck(text, findings=findings, rows=fixes, pages=pages,
                                                        steps_by_page=pages, test_files=diffs, next_ux_number=next_ux_number,
                                                        acceptance=self._uses_sa),
                read_only=True,
            )
        if git._clean_head(self.h) != head:
            raise _Stopped("The read-only UX recheck changed H")
        return self._ux_event("UxRecheck", step=step, head=head, pairs=pairs, verdicts=verdicts, steps=steps,
                              new_findings=new, test_changes=tests, session_id=reply.session_id)

    def _ux_finish(self, prefix, head, ax_before, ax_after, findings, outside, comparisons, *, behavior=(), suite=None):
        if git._clean_head(self.h) != head:
            raise _Stopped("H changed before the SU evidence could be finalized")
        pipeline = self._actor_events(self.actors["integration"], "PipelineFinished")[-1]
        if pipeline["head"] != head or pipeline["status"] != "passed":
            if self._pipeline(f"{prefix}-final-pipeline")["status"] != "passed":
                raise _Stopped("The final SU head has no passing pipeline")
        commits = self._ux_events("UxCommit")
        checks = self._ux_events("UxRecheck")
        path = self.dir / "ux_evidence_v1.json"
        grading_key = "acceptance_head" if self._uses_sa else "sq_head"
        result = {"schema": "ux_evidence_v1", "status": "passed", "head": head, "ux_epoch": self._stage_epoch("SU"),
                  grading_key: self.record["ux_base_head"], "ax_before": ax_before, "ax_after": ax_after,
                  "findings": findings, "outside_web": outside, "commits": [row["sha"] for row in commits if row["sha"]],
                  "comparisons": comparisons,
                  "fixes": [{**fix, "step": row["step"]} for row in commits for fix in row["rows"]],
                  "verdicts": [{**entry, "step": row["step"]} for row in checks for entry in row["verdicts"]],
                  "test_changes": [{**entry, "step": row["step"]} for row in checks for entry in row["test_changes"]],
                  "flaky_reruns": [{key: row[key] for key in ("step", "specs", "first_ref", "rerun_ref", "status")}
                                   for row in self._ux_events("UxFlakyRerun")],
                  "evidence": [{key: row[key] for key in ("step", "head", "tag", "status", "ref")}
                               for row in self._ux_events("UxEvidenceRun")]}
        owner_notes = []
        if self._uses_sa:
            event, final = suite
            if event["head"] != head or final["status"] != "passed" or final["issues"]:
                raise _Stopped("The final SU head has no passing acceptance suite")
            counts = {status: sum(check["status"] == status for check in final["checks"].values())
                      for status in ("passed", "failed", "error")}
            result["acceptance_suite"] = {"head": head, "status": "passed", "checks": counts, "evidence_ref": event["ref"]}
            result["behavior_findings"] = behavior
            ref = Path(os.path.relpath(self.ctx.store.repo_root / event["ref"], self.dir)).as_posix()
            owner_notes = ["", f"[Final acceptance suite]({ref}) passed {counts['passed']} checks at `{head}`.",
                           "", "## Behavior proposals for the owner", "",
                           *[f"- {row['id']} · {row['page']} · {row['problem']} · {row['proposal']}" for row in behavior]]
        self.ctx.store._write_json(path, result)
        path.with_suffix(".md").write_text("\n".join([
            "# SU UX evidence", "", f"{'Acceptance' if self._uses_sa else 'SQ'} head `{result[grading_key]}`", f"SU head `{head}`", "",
            f"AX findings before SU {len(ax_before)} and after SU {len(ax_after)}.",
            f"Reviewer findings {len(findings)}. Outside-web findings {len(outside)}.",
            *owner_notes,
            *(f"Flaky journey rerun at {row['step']}: {', '.join(row['specs'])} ({row['status']} on rerun)."
              for row in result["flaky_reruns"]), "",
            *(f"- UX commit `{sha}`" for sha in result["commits"]), "", "[Evidence and verdicts](ux_evidence_v1.json)", "",
        ]), encoding="utf-8")
        path.with_suffix(".html").write_text(evidence_html(result, root=self.ctx.store.repo_root, directory=self.dir),
                                            encoding="utf-8")
        self._ux_event("UxCompleted", step=prefix, head=head, ref=self.ctx.store.relative(path))

    def _ux(self):
        prefix = f"ux-{self._stage_epoch('SU')}"
        if self._ux_step("UxCompleted", prefix):
            return
        if self._uses_sa:
            cleanup_staged_sources(self.h)
        stage = "SA" if self._uses_sa else "SQ"
        if not self.record.get("acceptance_head" if self._uses_sa else "qa_done"):
            raise _Stopped(f"SU needs passing {stage} evidence")
        sq = json.loads((self.dir / (acceptance.EVIDENCE_JSON if self._uses_sa else "qa_evidence_v1.json")).read_text(encoding="utf-8"))
        if sq["status"] != "passed" or sq["issues"]:
            raise _Stopped(f"SU needs passing {stage} evidence")
        self._save(ux_base_head=sq["head"])
        web_package = self.ctx.ux_web_package
        if web_package is None or self.ctx.ux_session is None:
            raise _Stopped("SU needs a pinned web package and UX service session")
        packets_by_sc = sq["scenarios"]
        if self._uses_sa:
            qa, groups = {}, []
            ac_web = {row["id"]: {row["id"]: acceptance.check_text(row)} for row in acceptance.read_checks(
                lane_root(self.ctx.store, self.ctx.run_id)) if row["layer"] == "web"}
        else:
            qa, groups = hoc_qa.build_scenarios(self.ctx.requirement_trace, self.ctx.design_trace, self.ctx.design_markdown)
            ac_web = {sc: {ac["id"]: ac["web"] for ac in packet["acs"] if ac.get("web")} for sc, packet in qa.items()}
        start = self.record.get("ux_start_head", sq["head"])
        repo_files = git._paths(git._git(self.h, "ls-tree", "-rz", "--name-only", start).stdout)
        scope = hoc_ux.ui_scope(self.ctx.design_trace, web_package, repo_files)
        if self._uses_sa:
            before_run, before, _ = self._ux_acceptance(f"{prefix}-before", packets_by_sc, start, tag="before")
        else:
            before_run, before = self._ux_evidence(f"{prefix}-before", packets_by_sc, start, tag="before")
        if before["status"] != "passed" or before["issues"]:
            raise _Stopped(f"SU before evidence is inconclusive at {start}: {before['issues']}")
        view, initial = self._ux_dossier(f"{prefix}-before", before, scope, ac_web)
        review = self._ux_review(f"{prefix}-review", view, initial, before["head"])
        behavior = [row for row in review["findings"] if row.get("kind") == "behavior"]
        findings = [row for row in review["findings"] if row.get("kind") != "behavior"]
        all_findings = findings.copy()
        ax_before = ax = ax_after = initial["ax"]
        feedback = None
        comparisons = []
        number = 1
        while ax or findings:
            step = f"{prefix}-round-{number}"
            self._ux_reserve("UxRoundStarted", step, cost=int(number > 1), round=number, head=before["head"])
            if number > 1:
                view, _ = self._ux_dossier(step + "-input", before, scope, ac_web)
            commit, after_run, after = self._ux_after(
                step, before, packets_by_sc, view, ax, findings, ac_web, web_package, feedback, qa, groups,
            )
            ax_after, _ = hoc_ux.axe_items(after)
            next_ux_number = max((int(row["id"][3:]) for row in (*all_findings, *behavior)), default=0) + 1
            check = self._ux_recheck(step + "-recheck", number, before, after, findings, commit["rows"], ax, ax_after,
                                     next_ux_number)
            steps = check.get("steps")
            if steps is None:
                steps = self._ux_comparison_steps(before, findings, git._changed(self.h, before["head"], after["head"]))
            comparisons.append({"round": number, "steps": steps, "before_ref": before_run["ref"],
                                "after_ref": after_run["ref"], "ax_before": ax, "ax_after": ax_after})
            fresh = [row for row in check["new_findings"] if row.get("kind") != "behavior"]
            all_findings.extend(fresh)
            behavior.extend(row for row in check["new_findings"] if row.get("kind") == "behavior")
            remaining = [row for row in check["verdicts"] if row["verdict"] in {"not_resolved", "regressed", "rejection_refused"}]
            weakened = [row for row in check["test_changes"] if row["verdict"] == "weakened"]
            weakened_files = {row["file"] for row in weakened}
            repair_ids = {row["id"] for row in commit["rows"] if weakened_files.intersection(row["files"])}
            open_ids = {row["id"] for row in remaining} | repair_ids
            findings = [row for row in findings if row["id"] in open_ids] + fresh
            carried = [row for row in ax if row["id"] in repair_ids and not any(
                all(row[key] == item[key] for key in ("page", "rule", "selector")) for item in ax_after)]
            ax = [*ax_after, *({**row, "id": f"AX-{index}"} for index, row in enumerate(carried, len(ax_after) + 1))]
            feedback = {"verdicts": remaining, "test_changes": weakened}
            before_run, before = after_run, after
            number += 1
        self._ux_finish(prefix, before["head"], ax_before, ax_after, all_findings, review["outside_web"], comparisons,
                        **({"behavior": behavior, "suite": (before_run, before)} if self._uses_sa else {}))

    def _checkpoint(self) -> None:
        self._audit_test_first_head()
        integration = self.actors["integration"]
        pipeline = self._actor_events(integration, "PipelineFinished")[-1]
        tip = self._head(self.h)
        if pipeline["status"] != "passed" or pipeline["head"] != tip:
            raise _Stopped("The final H head has no passing pipeline")
        self._audit_coverage_additions(self.record.get("ux_base_head") or tip)
        findings = self._actor_events(integration, "FinalReview")[-1]["findings"]
        dispositions = self._project_report_events(
            "FindingDisposition", "finding_id", "units", "result", "sha", "evidence", "red_ref", "green_ref", "recheck_ref",
            "coverage_path", "coverage_paths", "reviewed",
        )
        observations = self._project_report_events(
            "FindingTest", "version", "finding_id", "step", "test", "level", "phase", "status", "head", "log_ref", "locked_files", "cases",
        )
        rechecks = self._project_report_events(
            "FindingRecheck", "version", "finding_id", "step", "verdict", "evidence", "units", "tests", "fixes", "rejections",
        )
        test_choices = {row["finding_id"]: row for check in self._actor_events(integration, "TurnChecked")
                        if check["result"] in {"queued", "no_changes"} and check.get("gate", {}).get("ok")
                        for row in check.get("finding_tests", ())}
        reported_findings = []
        for item in findings:
            finding_id = item["finding_id"]
            tests = [row for row in observations if row["finding_id"] == finding_id]
            outcomes = [row for row in dispositions if row["finding_id"] == finding_id]
            choice = test_choices[finding_id]
            reported_findings.append({
                **item, **{key: choice[key] for key in ("test", "level", "untestable_reason")},
                "not_reproduced": any(row["step"] == "finding-tests-retry" and row["phase"] == "red"
                                      and row["status"] == "passed" for row in tests),
                "red_ref": next((row["log_ref"] for row in reversed(tests)
                                 if row["phase"] == "red" and row["status"] == "failed"), None),
                "green_ref": next((row["green_ref"] for row in reversed(outcomes) if row.get("green_ref")), None),
                "finding_tests": tests, "rechecks": [row for row in rechecks if row["finding_id"] == finding_id],
                "dispositions": outcomes,
            })
        diff_stat = {}
        ctx = self.ctx
        tasks = {"base": ctx.plan["base"], **{group["group_id"]: group for group in ctx.plan["groups"]},
                 "integration": ctx.plan["integration"]}
        for task, item in tasks.items():
            files = sorted(packets._task_files(item))
            diff_stat[task] = git._git(
                self.h, "diff", "--stat", self.record["approval_commit"],
                tip, "--", *(f":(literal){path}" for path in files),
            ).stdout.decode("utf-8", errors="replace") if files else ""
        report = {
            "schema": "hoc_execution_report_v1", "head": tip, "approval_commit": self.record["approval_commit"],
            "pipeline": pipeline, "diff_stat": diff_stat, "base_report": ctx.store.relative(self.report_path),
            "findings": reported_findings,
            "scope_extensions": self._project_report_events("ScopeExtended", "groups", "files", "evidence"),
            "scope_rejections": [row for row in self._project_report_events("TurnChecked", "groups", "causes")
                                 if row.get("causes")],
            "integration_routes": [row for row in self._project_report_events("FixRequested", "groups", "kind", "requests")
                                   if row["kind"] == "integration"],
            "flaky_specs": [
                {**test, **{key: row[key] for key in ("step", "head", "first_log_ref", "rerun_log_ref")}}
                for row in self._actor_events(integration, "FlakyRerun") if row["rerun_status"] == "passed"
                for test in row["failing_tests"]
            ],
            "browser_failures": [
                {"stage": row["stage"], "log_ref": row["log_ref"]} for row in self._actor_events(integration, "PipelineFinished")
                if row["stage"] == "browser_e2e"
            ],
        }
        if self.ctx.test_first:
            report["test_first"] = self._test_first_report()
        if self._uses_sa:
            path = self.dir / acceptance.EVIDENCE_JSON
            sa = json.loads(path.read_bytes())
            head = self.record["ux_base_head"] if self.record.get("ux_done") else tip
            if self.record["acceptance_head"] != head or sa["head"] != head or sa["status"] != "passed" or sa["issues"]:
                raise _Stopped("The final H checkpoint has no passing SA evidence")
            report["acceptance_head"] = head
            report["acceptance"] = {**sa["metrics"], "evidence_ref": ctx.store.relative(path),
                                    "evidence_page": ctx.store.relative(self.dir / acceptance.EVIDENCE_MD)}
        elif self.ctx.qa_enabled:
            path = self.dir / "qa_evidence_v1.json"
            qa = json.loads(path.read_text(encoding="utf-8"))
            sq_head = self.record["ux_base_head"] if self.record.get("ux_done") else tip
            if qa["head"] != sq_head or qa["status"] != "passed":
                raise _Stopped("The final H head has no passing SQ evidence")
            report["qa"] = {
                "head": qa["head"], "scenario_count": len(qa["scenarios"]),
                "evidence_ref": ctx.store.relative(path),
                "evidence_page": ctx.store.relative(self.dir / "qa_evidence_v1.md"),
            }
        if self.record.get("ux_done"):
            ux = json.loads((self.dir / "ux_evidence_v1.json").read_text(encoding="utf-8"))
            page = self.dir / "ux_evidence_v1.html"
            grading_key = "acceptance_head" if self._uses_sa else "sq_head"
            if (ux["head"] != tip or ux[grading_key] != self.record["ux_base_head"] or ux["status"] != "passed"
                    or git._clean_head(self.h) != tip or not page.is_file()):
                raise _Stopped("The final H head has no passing SU evidence")
            report["ux"] = {
                **{key: ux[key] for key in (grading_key, "findings", "verdicts", "fixes", "test_changes", "outside_web", "commits")},
                "ax_before": len(ux["ax_before"]), "ax_after": len(ux["ax_after"]),
                "evidence_page": ctx.store.relative(page),
            }
            if self._uses_sa:
                suite = ux["acceptance_suite"]
                if suite["head"] != tip or suite["status"] != "passed":
                    raise _Stopped("The final SU head has no passing acceptance suite")
                report["ux"]["acceptance_suite"] = suite
                report["ux"]["behavior_findings"] = ux["behavior_findings"]
        ctx.store._write_json(self.execution_report, report)
        self._write_notes(report)
        self._stage_finish("S6")
        ctx.store._write_json(self.metrics_path, execution_metrics(self.events, ux_epoch=self._stage_epoch("SU")))

    def _project_report_events(self, kind, *fields):
        return [{key: row[key] for key in ("agent_id", *fields) if key in row}
                for row in self.events if row["type"] == kind]

    def _write_notes(self, report: dict[str, object]) -> None:
        lines = ["# H-OC execution review", "", f"Head {report['head']}", "", "## Pipeline", ""]
        lines.extend(f"- {stage['stage_id']} · {stage['status']}" for stage in report["pipeline"]["stages"])
        lines += ["", "## Findings", ""]
        if not report["findings"]:
            lines.append("None.")
        for item in report["findings"]:
            lines.append(f"- {item['finding_id']} · {item['problem']}")
            if item["test"]:
                label = " (did not reproduce)" if item["not_reproduced"] else ""
                lines.append(f"  - {item['level']} · {item['test']}{label}")
            if item["untestable_reason"]:
                lines.append(f"  - Untestable · {item['untestable_reason']}")
            for test in item["finding_tests"]:
                lines.append(f"  - {test['phase']} · {test['status']} · {test['log_ref']}")
            for recheck in item["rechecks"]:
                lines.append(f"  - Recheck · {recheck['verdict']} · {recheck['evidence']}")
            for row in item["dispositions"]:
                lines.append(f"  - {row['agent_id']} · {row['result']} · {row.get('sha') or row.get('evidence')}")
                if row.get("reviewed") is False:
                    lines.append("    Final revision checked by the Harness only.")
        lines += ["", "## Task diffs", ""]
        for task, stat in report["diff_stat"].items():
            lines.append(f"- {task} · {stat.strip().splitlines()[-1].strip() if stat else 'No changes'}")
        lines += ["", "## Scope and integration", ""]
        for extension in report["scope_extensions"]:
            for path, evidence in extension.get("evidence", {}).items():
                lines.append(f"- {extension['agent_id']} extended {path} · {evidence['reason']}")
        for rejected in report["scope_rejections"]:
            for cause in rejected["causes"]:
                lines.append(f"- {rejected['agent_id']} · {cause['cause']} · {cause['file']}")
        for route in report["integration_routes"]:
            lines.append(f"- Product fixes for {route['agent_id']} · {', '.join(row['unit'] for row in route['requests'])}")
        for failure in report["browser_failures"]:
            lines.append(f"- {failure['stage']} failed · {failure['log_ref']}")
        for spec in report["flaky_specs"]:
            lines.append(f"- Flaky spec {spec['path']}:{spec['line']} · {spec['title']} · {spec['step']} · "
                         f"{spec['first_log_ref']} → {spec['rerun_log_ref']}")
        if report.get("qa"):
            lines += ["", "[QA theo kịch bản](qa_evidence_v1.md)"]
        if report.get("acceptance"):
            lines += ["", f"Grade the A/B comparison at acceptance head `{report['acceptance_head']}`.",
                      "[Acceptance evidence](acceptance_evidence_v1.md)"]
        if report.get("ux"):
            if not self._uses_sa:
                lines += ["", f"Grade the A/B comparison at the SQ head `{report['ux']['sq_head']}`, before SU commits."]
            else:
                suite = report["ux"]["acceptance_suite"]
                lines += ["", f"SU acceptance suite passed {suite['checks']['passed']} checks at `{suite['head']}`."]
            lines += ["", "[SU UX evidence](ux_evidence_v1.html)"]
        lines += ["", "[Base report](base_report_v1.json)", ""]
        self.execution_notes.write_text("\n".join(lines), encoding="utf-8")
