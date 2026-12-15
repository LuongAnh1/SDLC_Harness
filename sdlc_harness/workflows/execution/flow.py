"""Điều phối một lượt thực thi Phase 4 từ Plan đã duyệt.

`run_hoc_execution` lấy khóa của run. `_Execution` ghép các mixin để mọi stage
dùng chung journal, agent và worktree. `run` chọn stage theo mốc trong `flow_v1.json`.

    S0–S2 (base.py)       _prepare → _base → chờ owner nếu bật checkpoint base
    S3    (wave.py)       _wave → ghép commit đã qua gate
    S4    (integration.py) _integration → kiểm pipeline
    S5    (final_review.py) _final_review → xử lý finding
      → SA (../acceptance/stage.py) run_acceptance khi dùng luồng nghiệm thu
      → hoặc SQ (qa/stage.py) _qa khi bật QA
    SU    (ux/stage.py)   _ux khi bật UX ở mode B
    S6    (checkpoint.py) _checkpoint → chờ owner duyệt kết quả

Journal giữ lý do dừng để lần tiếp tục biết mốc nào còn hiệu lực."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from queue import Queue
from threading import Condition, Event, Lock, get_ident
from time import sleep

from .engine import merge_queue as git
from ...agents.execution.findings import is_unit_test
from ...agents.execution.scope import plan_barrel_paths, plan_tasks
from ...core.errors import HarnessError
from ...profiles import get_project_profile
from ...verification.registry import resolve_verification_stage_specs
from ..acceptance.lane import lane_root, lane_visibility, process_alive, spawn_lane
from ..acceptance import stage as acceptance
from .qa import resources as hoc_resources
from .base import _BaseStage
from .checkpoint import _CheckpointStage
from .final_review import _FinalReviewStage
from .integration import _IntegrationStage
from .engine.journal import _Journal
from .engine.locked_tests import _LockedTests
from .qa.stage import _QaStage
from .engine.shared import HocExecutionContext, HocExecutionResult, _Actor, _Stopped, _now
from .engine.turns import _Turns
from .ux.stage import _UxStage
from .wave import _WaveStage


def run_hoc_execution(context: HocExecutionContext) -> HocExecutionResult:
    """Advance the approved run by one stage boundary."""

    with context.worktrees.manager.hoc_execution_lock(context.run_id):
        return _Execution(context).run()


class _Execution(_BaseStage, _WaveStage, _IntegrationStage, _FinalReviewStage, _QaStage, _UxStage, _CheckpointStage,
                 _Turns, _LockedTests, _Journal):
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
            units = {task: plan_tasks(ctx.plan, [task])[0]["units"] for turn in turns for task in turn}
            self.actors[name] = _Actor(name, number, f"{workspace.branch}-{name}", turns, units)
        self.unit_owners = {}
        for actor in self.actors.values():
            for task, units in actor.units.items():
                for unit in units:
                    if unit in self.unit_owners and self.unit_owners[unit] != (actor.id, task):
                        raise ValueError(f"Ambiguous H-OC ownership for unit {unit!r}")
                    self.unit_owners[unit] = (actor.id, task)
        self.barrels = plan_barrel_paths(ctx.plan, ctx.barrels)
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
            for item in ctx.plan.get("tests", ()) if item.get("units") and is_unit_test(item["path"], self.test_rules)
        } if any(spec.stage_id == "unit" and spec.result_report for spec in specs) else set()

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
