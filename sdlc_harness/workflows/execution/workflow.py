"""Điều khiển checkpoint, ngân sách sửa và các lệnh phục hồi của Phase 4.

Duyệt Plan ghim cấu hình thực thi. Mỗi lần tiếp tục, workflow đọc lại state và
journal để chọn công đoạn còn thiếu, rồi lưu kết quả và các lệnh owner có thể dùng.

    `approve_plan_checkpoint` → `_freeze` → `_advance`
        → `waiting_hoc_base_review` nếu bật → `approve_base_checkpoint`
        → `continue_execution` → `waiting_hoc_execution_review`
        → `approve_final_checkpoint` → `hoc_execution_approved`

Run bị chặn có thể nhận `resume_execution` hoặc `adjust_budget` theo nguyên nhân.
Các lệnh chạy lại QA, UX hoặc toàn phase kiểm mốc Git và cất kết quả cũ trước khi tiếp tục."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import copy2
from uuid import uuid4

from ...core.config import Settings
from ...core.errors import HarnessError
from ...workers.codex import CodexWorker
from ...repo_context.plan_facts import clean_path
from ...storage import RuntimeActionLock
from ...storage.runtime import RuntimeStore, utc_now_iso
from ...workspaces.agent_worktrees import AgentWorktrees
from .engine.merge_gate import make_merge_gate
from ..manifest import write_phase_manifest
from ..acceptance.lane import lane_root
from ..acceptance.runtime import cleanup_staged_sources
from ..acceptance.stage import EVIDENCE_JSON as SA_JSON, EVIDENCE_MD as SA_MD
from .engine.e2e import integration_e2e_session, run_selected_tests
from .qa.control import seed_argv
from .agent_tools.seed_tool import seed_test_session
from .qa.runtime import calibrate_browser, qa_group_session, qa_session
from .ux.dossier import web_package
from .ux.runtime import acceptance_browser, ux_session
from ...verification.parallel_services import parallel_services_spec
from ..graph import node_for
from .flow import run_hoc_execution
from .engine.journal import append_resumed, extend_integration_budget, last_review, rerun_last_review, resume_after_stop
from .engine.shared import HocExecutionContext
from ...verification.policy import verification_policy_for_state

_PHASE = "hoc_execution"
_PLAN_STATUS = "waiting_implementation_plan_review"
_RUNNING = "hoc_executing"
_BASE_REVIEW = "waiting_hoc_base_review"
_FINAL_REVIEW = "waiting_hoc_execution_review"
_PLAN_INPUTS = ("plan_graph", "plan_graph_report", "plan_repo_facts")
_APPROVED_INPUTS = ("requirement_markdown", "requirement_trace", "design_markdown", "design_trace")
_RUN_ACTIONS = ["continue_run", "get_status", "restart_execution", "cancel_run"]
_REVIEW_ACTIONS = ["approve_checkpoint", "get_status", "restart_execution", "cancel_run"]
_BLOCKED_ACTIONS = ["get_status", "restart_execution", "cancel_run"]


def _uses_sa(state):
    return (state.get("acceptance_lane_config") or {}).get("target", 0) >= 3
INTEGRATION_BUDGET_ID = "hoc_integration_repairs"
QA_BUDGET_ID = "hoc_qa_repairs"
UX_BUDGET_ID = "hoc_ux_repairs"


class HocExecutionWorkflow:
    """Advance the H-OC flow from approval or continue-run without entering the H-API lanes."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)

    def approve_plan_checkpoint(self, *, run_id: str, checkpoint_id: str | None = None) -> dict[str, object]:
        state = self.store.read_state(run_id)
        checkpoint = self._checkpoint(state, _PLAN_STATUS, "implementation_plan_review", checkpoint_id)
        config = {
            "worker": self.settings.hoc_worker,
            "model": self.settings.hoc_codex_model,
            "effort": self.settings.hoc_codex_effort,
            "reviewer_model": self.settings.hoc_codex_reviewer_model,
            "reviewer_effort": self.settings.hoc_codex_reviewer_effort,
            "mode": self.settings.hoc_execution_mode,
            "pause_after_base": self.settings.hoc_base_review_pause,
            "qa_enabled": self.settings.hoc_qa_enabled,
            "ux_enabled": self.settings.hoc_ux_enabled or (
                _uses_sa(state) and self.settings.hoc_execution_mode == "b" and not self.settings.hoc_ux_enabled_explicit
            ),
            "test_first": self.settings.hoc_test_first,
            "qa_parallel": self.settings.hoc_qa_parallel,
            "turn_timeout": self.settings.hoc_turn_timeout,
            "ram_reserve_percent": self.settings.hoc_ram_reserve_percent,
            "ram_floor_percent": self.settings.hoc_ram_floor_percent,
            "qa_copies": self.settings.hoc_qa_copies,
            "qa_ram_mode": self.settings.hoc_qa_ram_mode,
        }
        if config["worker"] == "opencode":
            raise HarnessError("hoc_worker_unavailable", "The H-OC execution worker opencode is unavailable.", run_id=run_id)
        if config["worker"] != "codex" or config["mode"] not in {"a", "b"}:
            raise HarnessError("hoc_execution_config_invalid", "Invalid H-OC worker or execution mode.", run_id=run_id)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        with worktrees.manager.hoc_execution_lock(run_id), worktrees.manager.locked_workspace(run_id) as record:
            state = self.store.read_state(run_id)
            latest = state["latest_artifacts"]
            if checkpoint.get("artifact_path") != latest.get("plan_graph"):
                raise HarnessError("checkpoint_not_current", "The Plan checkpoint refers to another Plan.", run_id=run_id)
            verification_policy_for_state(state, run_id=run_id)
            lane_design = state.get("acceptance_design")
            if lane_design and lane_design["approval_commit"] != record.head_sha:
                raise HarnessError("acceptance_baseline_changed", "The Design-approved acceptance baseline changed.",
                                   run_id=run_id)
            approved = state["approved_artifacts"]
            refs = {key: latest.get(key) for key in _PLAN_INPUTS}
            refs.update({key: approved.get(key) for key in _APPROVED_INPUTS})
            pinned = self._freeze(run_id, refs)
            state["hoc_execution"] = {
                "config": config, "input_artifacts": pinned, "approval_commit": record.head_sha,
                "plan_checkpoint": checkpoint, "base_approved": False,
            }
            write_phase_manifest(self.store, self.settings, run_id, "execution", models=config, started_mid_phase=False)
            state["approved_artifacts"] = {**approved, **{key: pinned[key]["ref"] for key in _PLAN_INPUTS}}
            self._running(state)
        return self._advance(run_id)

    def approve_base_checkpoint(self, *, run_id: str, checkpoint_id: str | None = None) -> dict[str, object]:
        state = self.store.read_state(run_id)
        self._checkpoint(state, _BASE_REVIEW, "hoc_base_review", checkpoint_id)
        self._require_no_restart(state)
        state["hoc_execution"]["base_approved"] = True
        self._running(state)
        return self._advance(run_id)

    def approve_final_checkpoint(self, *, run_id: str, checkpoint_id: str | None = None) -> dict[str, object]:
        state = self.store.read_state(run_id)
        checkpoint = self._checkpoint(state, _FINAL_REVIEW, "hoc_execution_review", checkpoint_id)
        self._require_no_restart(state)
        state["approved_artifacts"]["hoc_execution_review"] = checkpoint
        actions = ["get_status", "restart_execution", "rerun_qa"]
        if self.can_rerun_ux(state):
            actions.append("rerun_ux")
        return self._update(state, status="hoc_execution_approved", pending_checkpoint=None,
                            allowed_next_actions=actions, last_error=None,
                            summary_for_user="Anh đã duyệt báo cáo thực thi H-OC.")

    def continue_execution(self, *, run_id: str) -> dict[str, object]:
        state = self.store.read_state(run_id)
        self._require_no_restart(state)
        if state.get("status") != _RUNNING:
            return self._response(state)
        return self._advance(run_id)

    def adjust_budget(self, *, run_id: str, budget_id: str, limit: int, reason: str) -> dict[str, object]:
        """Raise the spent repair budget and allow the owner to resume in place."""

        if budget_id not in {INTEGRATION_BUDGET_ID, QA_BUDGET_ID, UX_BUDGET_ID}:
            raise HarnessError("budget_id_invalid", "H-OC supports hoc_integration_repairs, hoc_qa_repairs and hoc_ux_repairs.",
                               run_id=run_id)
        if not reason.strip():
            raise HarnessError("budget_reason_required", "A budget change needs a reason.", run_id=run_id)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        with worktrees.manager.hoc_execution_lock(run_id):
            state = self.store.read_state(run_id)
            if state.get("current_phase") != _PHASE or state.get("status") != "blocked" or state.get("hoc_restart"):
                raise HarnessError("budget_not_exhausted", "Only a blocked H-OC run can get a larger budget.",
                                   run_id=run_id)
            self._require_no_restart(state)
            event = extend_integration_budget(self.store, run_id, limit=limit, reason=reason.strip(),
                                              budget=budget_id.removeprefix("hoc_"))
            state.setdefault("recoveries", []).append({
                "code": "adjust_budget", "budget_id": budget_id, "previous_limit": event["previous"], "limit": limit,
                "reason": reason.strip(), "recovered_at": utc_now_iso(),
            })
            return self._update(
                state, status=_RUNNING, pending_checkpoint=None, pending_step_review=None,
                allowed_next_actions=_RUN_ACTIONS, last_error=None,
                summary_for_user=f"Đã nâng ngân sách {budget_id} lên {limit} vòng. Anh chạy continue-run để thực thi tiếp.",
            )

    def resume_execution(self, *, run_id: str, reason: str) -> dict[str, object]:
        """Owner action: continue a blocked H-OC run whose stop was not a spent budget, in place."""

        if not reason.strip():
            raise HarnessError("execution_resume_reason_required", "A resume needs a reason.", run_id=run_id)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        with worktrees.manager.hoc_execution_lock(run_id):
            state = self.store.read_state(run_id)
            if state.get("current_phase") != _PHASE or state.get("status") != "blocked" or state.get("hoc_restart"):
                raise HarnessError("execution_resume_unavailable", "Only a blocked H-OC run can resume.", run_id=run_id)
            self._require_no_restart(state)
            event = resume_after_stop(self.store, run_id, reason=reason.strip())
            state.setdefault("recoveries", []).append({
                "code": "resume_execution", "stopped_reason": event["stopped_reason"], "reason": reason.strip(),
                "recovered_at": utc_now_iso(),
            })
            return self._update(
                state, status=_RUNNING, pending_checkpoint=None, pending_step_review=None,
                allowed_next_actions=_RUN_ACTIONS, last_error=None,
                summary_for_user="Đã cho chạy tiếp sau lần dừng. Anh chạy continue-run để thực thi tiếp.",
            )

    def _flow_record(self, run_id):
        path = self.store.run_dir(run_id) / "hoc_execution" / "flow_v1.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def can_rerun_ux(self, state, record=None):
        if (state.get("current_phase") != _PHASE or state.get("hoc_restart") or state.get("hoc_qa_rerun")
                or (state.get("hoc_execution") or {}).get("config", {}).get("mode") != "b"):
            return False
        if state.get("hoc_ux_rerun"):
            return True
        run_id = state["run_id"]
        record = self._flow_record(run_id) if record is None else record
        if not record.get("acceptance_head" if _uses_sa(state) else "qa_done"):
            return False
        status = state["status"]
        if status in {_FINAL_REVIEW, "hoc_execution_approved"}:
            return True
        if status not in {"blocked", _RUNNING} or record.get("ux_done"):
            return False
        path = self.store.run_dir(run_id) / "hoc_execution" / "agent_events.jsonl"
        if not path.is_file():
            return False
        # A status read can overlap a journal append.
        for line in path.read_bytes().split(b"\n")[:-1][::-1]:
            row = json.loads(line)
            if row["type"] == "StageStarted":
                return row["stage"] == "SU" and row.get("ux_epoch", 0) == record.get("ux_epoch", 0)
        return False

    def rerun_ux(self, *, run_id: str, reason: str, from_commit: str | None = None) -> dict[str, object]:
        if not reason.strip():
            raise HarnessError("ux_rerun_reason_required", "A UX rerun needs a reason.", run_id=run_id)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        with worktrees.manager.hoc_execution_lock(run_id):
            state = self.store.read_state(run_id)
            run = self.store.run_dir(run_id).resolve()
            execution = run / "hoc_execution"
            record = self._flow_record(run_id)
            if not self.can_rerun_ux(state, record):
                raise HarnessError("ux_rerun_unavailable", "UX rerun needs a mode B run with passing SQ and a "
                                   "final checkpoint or an interrupted SU.", run_id=run_id)
            h = worktrees.root(None)
            if _uses_sa(state):
                cleanup_staged_sources(h)
            marker = state.get("hoc_ux_rerun")
            if marker is None:
                head, sq = self._rerun_heads(worktrees, h, execution, run_id, "ux", state, record)
                target = self._ux_rerun_target(worktrees, h, head, sq, from_commit or head, run_id)
                if (state["status"] in {_FINAL_REVIEW, "hoc_execution_approved"}
                        and worktrees._git(h, "status", "--porcelain").stdout.strip()):
                    raise HarnessError("ux_rerun_unavailable", "H has uncommitted changes.", run_id=run_id)
                if worktrees._has_merge(h):
                    raise HarnessError("ux_rerun_unavailable", "H has an unfinished merge.", run_id=run_id)
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                marker = {"from_status": state["status"], "reason": reason.strip(), "h_from": head,
                          "from_commit": target, "sq_head": sq, "directory": f"ux_rerun_{stamp}",
                          "epoch": record.get("ux_epoch", 0) + 1, "stopped_reason": (record.get("stopped") or {}).get("reason")}
                state["hoc_ux_rerun"] = marker
                self.store.write_state(state)
            audit = run / "audit" / marker["directory"]
            if audit.resolve() != audit or audit.parent != run / "audit":
                raise HarnessError("ux_rerun_unavailable", "Invalid UX rerun audit path.", run_id=run_id)
            audit.mkdir(parents=True, exist_ok=True)
            self._reset_for_ux(worktrees, h, marker["h_from"], marker["from_commit"], audit)
            self._archive_ux(run, audit, state)
            record.pop("stopped", None)
            record.update(ux_epoch=marker["epoch"], ux_done=False, execution_ready=False,
                          ux_base_head=marker["sq_head"], ux_start_head=marker["from_commit"])
            self.store._write_json(execution / "flow_v1.json", record)
            append_resumed(execution / "agent_events.jsonl", reason=f"rerun-ux epoch {marker['epoch']}: "
                           f"{marker['reason']}", stopped_reason=marker["stopped_reason"], ux_epoch=marker["epoch"])
            state.pop("hoc_ux_rerun")
            state.pop("hoc_call_active", None)
            state["hoc_execution"]["ux_rerun"] = True
            state["approved_artifacts"].pop("hoc_execution_review", None)
            state.setdefault("recoveries", []).append({
                "code": "rerun_ux", "from_status": marker["from_status"], "reason": marker["reason"],
                "audit_dir": self.store.relative(audit), "ux_epoch": marker["epoch"], "recovered_at": utc_now_iso(),
                "h_from": marker["h_from"], "from_commit": marker["from_commit"],
            })
            self._running(state)
        return self._advance(run_id)

    @classmethod
    def _rerun_heads(cls, worktrees, h, execution, run_id, kind, state, record):
        sa = _uses_sa(state)
        sq = cls._sq_head(execution, run_id, acceptance=sa) if kind == "ux" else None
        head = worktrees._git(h, "rev-parse", "HEAD").stdout.decode().strip()
        if kind == "qa" and record.get("acceptance_head" if sa else "qa_done") and "ux_epoch" in record:
            sq = cls._sq_head(execution, run_id, acceptance=sa)
            cls._ux_rerun_target(worktrees, h, head, sq, sq, run_id)
        return head, sq

    @staticmethod
    def _sq_head(execution, run_id, *, acceptance=False):
        path = execution / (SA_JSON if acceptance else "qa_evidence_v1.json")
        evidence = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if evidence.get("status") != "passed" or evidence.get("issues") or not evidence.get("head"):
            raise HarnessError("ux_rerun_unavailable", "The passing acceptance head is missing." if acceptance else
                               "The passing SQ head is missing.", run_id=run_id)
        return evidence["head"]

    @staticmethod
    def _ux_rerun_target(worktrees, h, head, sq_head, from_commit, run_id):
        target = worktrees._git(h, "rev-parse", "--verify", "--quiet", "--end-of-options",
                                f"{from_commit}^{{commit}}", check=False).stdout.decode().strip()
        if (not target or not worktrees._ancestor(h, target, head) or not worktrees._ancestor(h, sq_head, target)):
            raise HarnessError("ux_rerun_commit_invalid", f"{from_commit} must be an ancestor of H at or above SQ.",
                               run_id=run_id)
        subjects = worktrees._git(h, "log", "--format=%s", f"{target}..{head}").stdout.decode("utf-8").splitlines()
        if any(not subject.startswith("H-OC ux-") for subject in subjects):
            raise HarnessError("ux_rerun_commit_invalid", "Going back would drop a non-SU commit.", run_id=run_id)
        return target

    @staticmethod
    def _reset_for_ux(worktrees, h, head, target, audit):
        tip = worktrees._git(h, "rev-parse", "HEAD").stdout.decode().strip()
        if tip not in {head, target} or worktrees._has_merge(h):
            raise HarnessError("ux_rerun_unavailable", "H moved during UX recovery.")
        if tip != target:
            bundle = audit / "h_ux_commits.bundle"
            if not bundle.exists():
                worktrees._git(h, "bundle", "create", str(bundle), "HEAD", f"^{target}")
            saved = worktrees._git(h, "bundle", "list-heads", str(bundle), "HEAD").stdout.decode().strip()
            if saved != f"{head} HEAD":
                raise HarnessError("ux_rerun_unavailable", "The UX bundle does not preserve H.")
        if worktrees._git(h, "status", "--porcelain").stdout.strip():
            worktrees._save_dirty(h, audit, "h_uncommitted_ux")
            untracked = worktrees._git(h, "ls-files", "--others", "--exclude-standard", "-z").stdout
            for file in os.fsdecode(untracked).split("\0"):
                if not file:
                    continue
                source, saved = h / file, audit / "h_untracked_ux" / file
                if (not source.parent.resolve().is_relative_to(h.resolve())
                        or not saved.parent.resolve().is_relative_to(audit)):
                    raise HarnessError("ux_rerun_unavailable", f"Cannot archive untracked file {file}.")
                saved.parent.mkdir(parents=True, exist_ok=True)
                if not saved.exists() and not saved.is_symlink():
                    temporary = saved.with_name(f".{saved.name}.{uuid4().hex}.tmp")
                    copy2(source, temporary, follow_symlinks=False)
                    temporary.replace(saved)
            worktrees._git(h, "reset", "--hard", target)
            worktrees._git(h, "clean", "-fd", "--")
            worktrees._require_clean(h)
        elif tip != target:
            worktrees._git(h, "reset", "--hard", target)

    def _archive_ux(self, run, audit, state):
        execution = run / "hoc_execution"
        self._archive(execution / "ux", audit / "ux")
        for path in sorted(execution.glob("ux_evidence_v1.*")):
            self._archive(path, audit / path.name)
        for pattern in ("codex_ux[-_]*", "codex_reviewer[-_]ux[-_]*", "hoc_ux_*"):
            for path in sorted((run / "artifacts").glob(pattern)):
                self._archive(path, audit / path.name)
        for key in tuple(state["latest_artifacts"]):
            if key.startswith("hoc_ux_"):
                del state["latest_artifacts"][key]

    def rerun_qa(self, *, run_id: str, reason: str, from_commit: str | None = None) -> dict[str, object]:
        """Start a new SQ epoch: archive the previous one, keep every S0–S5 event.

        Without `from_commit` H stays as it is. With it (owner 2026-11-29) H goes back to that commit first, which
        may only drop journey commits (`tests/qa/`): the dropped commits are bundled into the audit directory. A run
        stopped or interrupted during SQ (blocked, or killed while running) can rerun QA too.
        """
        if not reason.strip():
            raise HarnessError("qa_rerun_reason_required", "A QA rerun needs a reason.", run_id=run_id)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        with worktrees.manager.hoc_execution_lock(run_id):
            state = self.store.read_state(run_id)
            node = node_for(str(state.get("status")))
            run = self.store.run_dir(run_id).resolve()
            execution = run / "hoc_execution"
            record_path = execution / "flow_v1.json"
            record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.is_file() else {}
            sa = _uses_sa(state)
            stopped_in_sq = (state.get("current_phase") == _PHASE and state.get("status") in {"blocked", _RUNNING}
                             and bool(record.get("integration_done")) and bool(record.get("final_review_done")))
            if (not (node and node.rerun_qa or stopped_in_sq) or state.get("hoc_restart")
                    or state.get("hoc_ux_rerun")):
                raise HarnessError("qa_rerun_unavailable", "The run has no finished or stopped SQ stage to rerun.",
                                   run_id=run_id)
            h = worktrees.root(None)
            if sa:
                cleanup_staged_sources(h)
            marker = state.get("hoc_qa_rerun")
            if not marker:
                if not (record.get("execution_ready") or stopped_in_sq):
                    raise HarnessError("qa_rerun_unavailable", "The H-OC checkpoint is incomplete.", run_id=run_id)
                head, sq = self._rerun_heads(worktrees, h, execution, run_id, "qa", state, record)
                target = self._qa_rerun_target(worktrees, h, sq or head, from_commit, run_id) if from_commit else None
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                marker = {"from_status": state["status"], "reason": reason.strip(), "h_from": head,
                          "from_commit": target, "directory": f"qa_rerun_{stamp}",
                          "epoch": record.get("qa_epoch", 0) + 1,
                          "sq_head": sq, "ux_epoch": record.get("ux_epoch", 0) + 1 if sq else None}
                state["hoc_qa_rerun"] = marker
                self.store.write_state(state)
            audit = run / "audit" / marker["directory"]
            if audit.resolve() != audit or audit.parent != run / "audit":
                raise HarnessError("qa_rerun_unavailable", "Invalid QA rerun audit path.", run_id=run_id)
            audit.mkdir(parents=True, exist_ok=True)
            if marker.get("sq_head"):
                tip = worktrees._git(h, "rev-parse", "HEAD").stdout.decode().strip()
                if tip != marker.get("from_commit") or tip == marker["h_from"]:
                    self._reset_for_ux(worktrees, h, marker["h_from"], marker["sq_head"], audit)
                self._archive_ux(run, audit, state)
                record.update(ux_epoch=marker["ux_epoch"], ux_done=False)
                record.pop("ux_base_head", None)
                record.pop("ux_start_head", None)
            if marker.get("from_commit"):
                self._reset_for_qa(worktrees, h, marker, audit)
            if sa:
                with RuntimeActionLock(self.store.runtime_root / "locks" / f"acceptance-{run_id}.lock", run_id=run_id,
                                       error_code="acceptance_lane_locked"):
                    lane = lane_root(self.store, run_id)
                    bundle = audit / "acceptance.bundle"
                    if not bundle.exists():
                        worktrees._git(lane, "bundle", "create", str(bundle), "HEAD")
                    lane_head = worktrees._git(lane, "rev-parse", "HEAD").stdout.decode().strip()
                    lane_audit = audit / "acceptance_dirty"
                    lane_audit.mkdir(exist_ok=True)
                    self._reset_for_ux(worktrees, lane, lane_head, lane_head, lane_audit)
                record.pop("acceptance_head", None)
            for name in ((SA_JSON, SA_MD, "sa") if sa else ("qa_evidence_v1.json", "qa_evidence_v1.md", "qa")):
                self._archive(execution / name, audit / name)
            artifact_dir = run / "artifacts"
            # [-_] also takes the parallel group roles (codex_qa-g1_<hex>_answer.txt, codex_qa_g1_session_v1.json).
            for pattern in (("acceptance_chrome_*", "acceptance_browser_mcp_*") if sa else
                            ("codex_qa[-_]*", "codex_reviewer[-_]qa[-_]*", "hoc_qa_*")):
                for path in artifact_dir.glob(pattern):
                    self._archive(path, audit / path.name)
            stopped = record.pop("stopped", None)
            record.update(qa_epoch=marker["epoch"], qa_done=False, execution_ready=False, final_review_done=True)
            self.store._write_json(record_path, record)
            # A new epoch is an owner resume: an earlier AgentStopped no longer stops the replay.
            append_resumed(execution / "agent_events.jsonl", reason=f"rerun-qa epoch {marker['epoch']}: "
                           f"{marker['reason']}", stopped_reason=(stopped or {}).get("reason"))
            state.pop("hoc_qa_rerun")
            state.pop("hoc_call_active", None)
            state["hoc_execution"]["qa_rerun"] = True
            state["hoc_execution"].pop("ux_rerun", None)
            state["approved_artifacts"].pop("hoc_execution_review", None)
            for key in (("hoc_acceptance_evidence", "hoc_acceptance_evidence_markdown") if sa else
                        ("hoc_qa_evidence", "hoc_qa_evidence_markdown")):
                state["latest_artifacts"].pop(key, None)
            state.setdefault("recoveries", []).append({
                "code": "rerun_qa", "from_status": marker["from_status"], "reason": marker["reason"],
                "audit_dir": self.store.relative(audit), "qa_epoch": marker["epoch"], "recovered_at": utc_now_iso(),
                **({"h_from": marker["h_from"], "from_commit": marker["from_commit"]} if marker.get("from_commit")
                   else {}),
            })
            self._running(state)
        return self._advance(run_id)

    def rerun_qa_review(self, *, run_id: str, reason: str) -> dict[str, object]:
        """Owner action (2026-11-30): set the last QA review round of the current epoch aside and review the same
        evidence again, without a repair round (`rerun_last_review`; r4 epoch 5: two re-reviews repeated their earlier
        verdicts). H goes back to that evidence's head first: only journey commits may be dropped (bundled into
        audit/) and only uncommitted journey edits (kept in audit/)."""

        if not reason.strip():
            raise HarnessError("qa_review_rerun_reason_required", "A QA review rerun needs a reason.", run_id=run_id)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        with worktrees.manager.hoc_execution_lock(run_id):
            state = self.store.read_state(run_id)
            run = self.store.run_dir(run_id).resolve()
            execution = run / "hoc_execution"
            record_path = execution / "flow_v1.json"
            record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.is_file() else {}
            if (state.get("current_phase") != _PHASE or state.get("status") not in {"blocked", _RUNNING}
                    or state.get("hoc_restart") or state.get("hoc_ux_rerun")
                    or not record.get("final_review_done") or record.get("qa_done")):
                raise HarnessError("qa_review_rerun_unavailable",
                                   "Only an H-OC run stopped or interrupted during SQ can review its QA evidence again.",
                                   run_id=run_id)
            events = [json.loads(line) for line in (execution / "agent_events.jsonl").read_bytes().splitlines()
                      if line.strip()]
            step, _, target = last_review(events, record.get("qa_epoch", 0), run_id=run_id)
            h = worktrees.root(None)
            head = worktrees._git(h, "rev-parse", "HEAD").stdout.decode().strip()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            audit = run / "audit" / f"qa_review_rerun_{stamp}"
            audit.mkdir(parents=True, exist_ok=True)
            self._back_to_evidence(worktrees, h, head, target, audit, run_id)
            event = rerun_last_review(self.store, run_id, reason=reason.strip(), head=target)
            state.pop("hoc_call_active", None)
            state.setdefault("recoveries", []).append({
                "code": "rerun_qa_review", "from_status": state["status"], "reason": reason.strip(), "step": step,
                "set_aside_from": event["from_version"], "h_from": head, "audit_dir": self.store.relative(audit),
                "recovered_at": utc_now_iso(),
            })
            self._running(state)
        return self._advance(run_id)

    @classmethod
    def _back_to_evidence(cls, worktrees, h, head, target, audit, run_id):
        """H at the reviewed evidence head: journey commits after it bundled, uncommitted journey edits kept, anything
        else refused (rerun-safe: a second call finds H there)."""

        if head != target:
            cls._qa_rerun_target(worktrees, h, head, target, run_id)  # an ancestor, only tests/qa/ in between
            worktrees._git(h, "bundle", "create", str(audit / "h_qa_commits.bundle"), "HEAD", f"^{target}")
            worktrees._git(h, "reset", "-q", "--hard", target)
        dirty = [line[3:] for line in worktrees._git(h, "status", "--porcelain", "-uall").stdout.decode().splitlines()]
        outside = [path for path in dirty if not path.startswith("tests/qa/")]
        if outside:
            raise HarnessError("qa_review_rerun_unavailable", "H has uncommitted changes outside tests/qa/: "
                               + ", ".join(outside[:5]), run_id=run_id)
        if dirty:  # an interrupted QA turn's edits
            (audit / "h_uncommitted_qa.diff").write_bytes(worktrees._git(h, "diff", "HEAD", "--", "tests/qa").stdout)
            untracked = worktrees._git(h, "ls-files", "--others", "--exclude-standard", "--", "tests/qa").stdout
            for path in untracked.decode().splitlines():
                (audit / "h_untracked_qa" / path).parent.mkdir(parents=True, exist_ok=True)
                (audit / "h_untracked_qa" / path).write_bytes((h / path).read_bytes())
            worktrees._git(h, "reset", "-q", "--hard", "HEAD")
            worktrees._git(h, "clean", "-fdq", "--", "tests/qa")
        if worktrees._git(h, "status", "--porcelain").stdout.strip():
            raise HarnessError("qa_review_rerun_unavailable", "H is not clean at the reviewed evidence head.",
                               run_id=run_id)

    @staticmethod
    def _qa_rerun_target(worktrees, h, head, from_commit, run_id):
        """The full sha of `from_commit` when going back there only drops journeys (tests/qa/)."""

        found = worktrees._git(h, "rev-parse", "--verify", "--quiet", f"{from_commit}^{{commit}}", check=False)
        target = found.stdout.decode().strip()
        if found.returncode or not target:
            raise HarnessError("qa_rerun_commit_invalid", f"{from_commit} is not a commit of H.", run_id=run_id)
        if worktrees._git(h, "merge-base", "--is-ancestor", target, head, check=False).returncode:
            raise HarnessError("qa_rerun_commit_invalid", f"{from_commit} is not an ancestor of H.", run_id=run_id)
        changed = [path for path in worktrees._git(h, "diff", "--name-only", target, head).stdout.decode().splitlines()
                   if not path.startswith("tests/qa/")]
        if changed:
            raise HarnessError("qa_rerun_commit_invalid", "Going back would drop changes outside tests/qa/ ("
                               + ", ".join(changed[:5]) + "); use restart-execution instead.", run_id=run_id)
        return target

    @staticmethod
    def _reset_for_qa(worktrees, h, marker, audit):
        """Bundle the journey commits after `from_commit`, keep H's QA scratch files, reset H (rerun-safe)."""

        target = marker["from_commit"]
        if worktrees._git(h, "rev-parse", "HEAD").stdout.decode().strip() != target:
            bundle = audit / "h_qa_commits.bundle"
            if not bundle.exists():
                worktrees._git(h, "bundle", "create", str(bundle), "HEAD", f"^{target}")
            worktrees._git(h, "reset", "--hard", target)
        worktrees._git(h, "clean", "-fdq", "--", "tests/qa")
        local = h / "docs" / "sdlc-local" / "qa"
        if local.is_dir() and not (audit / "h_local_qa").exists():
            local.rename(audit / "h_local_qa")
        if worktrees._git(h, "status", "--porcelain").stdout.strip():
            raise HarnessError("qa_rerun_unavailable", "H is not clean after going back for the QA rerun.")

    def restart_execution(self, *, run_id: str, reason: str) -> dict[str, object]:
        if not reason.strip():
            raise HarnessError("execution_restart_reason_required", "An execution restart needs a reason.", run_id=run_id)
        state = self.store.read_state(run_id)
        if state.get("current_phase") != _PHASE or state.get("status") not in {
            _RUNNING, _BASE_REVIEW, _FINAL_REVIEW, "blocked", "hoc_execution_approved",
        } or not isinstance(state.get("hoc_execution"), dict):
            raise HarnessError("execution_restart_not_allowed", "This run cannot restart H-OC execution.", run_id=run_id)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        manager = worktrees.manager
        with manager.hoc_execution_lock(run_id), manager.registry_lock(), manager.run_lock(run_id):
            state = self.store.read_state(run_id)
            record = manager.read(run_id)
            manager._validate_record(record, state=state, verify_git=False)
            h = worktrees.root(None)
            run_dir = self.store.run_dir(run_id).resolve()
            if state.get("hoc_ux_rerun"):
                self._require_no_restart(state)
            restart = state.get("hoc_restart")
            if restart is None:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                restart = {
                    "directory": f"execution_restart_{stamp}", "reason": reason.strip(),
                    "from_status": state["status"], "head": worktrees._git(h, "rev-parse", "HEAD").stdout.decode().strip(),
                }
                state["hoc_restart"] = restart
                self.store.write_state(state)
            audit = run_dir / "audit" / restart["directory"]
            if audit.resolve() != audit or audit.parent != run_dir / "audit":
                raise HarnessError("execution_restart_failed", "Invalid H-OC restart audit path.", run_id=run_id)
            audit.mkdir(parents=True, exist_ok=True)
            backup = audit / "state.json"
            if not backup.exists():
                self.store._write_json(backup, state)
            worktrees.restart_locked(
                approval_commit=state["hoc_execution"]["approval_commit"], archived_tip=restart["head"], audit=audit,
            )
            for name in ("hoc_execution", "hoc_execution_inputs"):
                self._archive(run_dir / name, audit / name)
            artifacts = run_dir / "artifacts"
            for pattern in ("harness_manifest_execution_*", "codex_*", "hoc_gate_*", "hoc_pipeline_*", "hoc_selected_tests_*", "hoc_qa_*", "hoc_ux_*", "hoc_e2e_*"):
                for path in sorted(artifacts.glob(pattern)):
                    self._archive(path, audit / path.name)
            manager.refresh_locked(record)

            state = self.store.read_state(run_id)
            plan_checkpoint = state.pop("hoc_execution")["plan_checkpoint"]
            state.pop("hoc_call_active", None)
            state.pop("hoc_restart")
            for key in (*_PLAN_INPUTS, "hoc_execution_review"):
                state["approved_artifacts"].pop(key, None)
            state["latest_artifacts"] = {
                key: value for key, value in state["latest_artifacts"].items() if not key.startswith("hoc_")
            }
            state.setdefault("recoveries", []).append({
                "code": "restart_execution", "from_status": restart["from_status"], "reason": restart["reason"],
                "audit_dir": self.store.relative(audit), "recovered_at": utc_now_iso(),
            })
            return self._update(
                state, status=_PLAN_STATUS, current_phase="implementation_planning", pending_checkpoint=plan_checkpoint,
                allowed_next_actions=["approve_checkpoint", "get_status", "cancel_run"], last_error=None,
                summary_for_user="Đã lưu audit và khôi phục checkpoint Plan H-OC để anh duyệt lại.",
            )

    def _advance(self, run_id: str) -> dict[str, object]:
        state = self.store.read_state(run_id)
        state["hoc_call_active"] = True
        self.store.write_state(state)
        worktrees = AgentWorktrees(self.settings, run_id=run_id)
        result, failure = None, None
        try:
            result = run_hoc_execution(self._context(state, worktrees))
        except HarnessError as exc:
            if exc.error_code == "run_workspace_locked":
                raise
            failure = exc
        except Exception as exc:
            failure = HarnessError("hoc_execution_failed", str(exc), run_id=run_id)

        manager = worktrees.manager
        try:
            with manager.run_lock(run_id):
                manager.refresh_locked(manager.read(run_id))
        except HarnessError as exc:
            failure = exc
        state = self.store.read_state(run_id)
        state["hoc_call_active"] = False
        if result is not None:
            state["latest_artifacts"].update({f"hoc_{key}": ref for key, ref in result.artifacts.items()})
        if failure is not None and failure.error_code in {"llm_transport_failed", "run_stop_requested"}:
            actions = state.get("allowed_next_actions", _RUN_ACTIONS)
            if self.can_rerun_ux(state) and "rerun_ux" not in actions:
                actions = [*actions, "rerun_ux"]
            return self._update(state, last_error=failure.to_response(), allowed_next_actions=actions,
                                summary_for_user=("Đã dừng theo yêu cầu của owner. Chạy tiếp bằng continue_run." if failure.error_code == "run_stop_requested"
                                                  else "Worker bị gián đoạn. Anh có thể tiếp tục lượt đang dở."))
        known_results = {"base_done", "wave_done", "integration_done", "base_review_pending",
                         "final_review_done", "execution_review_pending"}
        if failure is None and result.status not in known_results | {"stopped"}:
            failure = HarnessError("hoc_execution_failed", f"Unknown execution result {result.status!r}.", run_id=run_id)
        if failure is not None or result.status == "stopped":
            failure = failure or HarnessError("hoc_execution_stopped", result.reason, run_id=run_id)
            last_error = failure.to_response()
            if result and result.agent:
                last_error["agent"] = result.agent
            budget = failure.message.startswith(("Integration repair budget exhausted", "QA repair budget exhausted",
                                                 "UX repair budget exhausted"))
            record = self._flow_record(run_id)
            in_su = self.can_rerun_ux(state, record)
            qa_actions = (["rerun_qa"] if _uses_sa(state) else ["rerun_qa", "rerun_qa_review"]) if record.get("final_review_done") else []
            return self._update(state, status="blocked", last_error=last_error,
                                allowed_next_actions=_BLOCKED_ACTIONS + (["adjust_budget"] if budget
                                                                         else ["resume_execution"])
                                + (["rerun_qa", "rerun_ux"] if in_su else qa_actions),
                                summary_for_user=f"Thực thi H-OC đã dừng: {failure.message}")
        if result.status in {"base_done", "wave_done", "integration_done", "final_review_done"}:
            return self._running(state)
        if result.status == "base_review_pending":
            kind = "hoc_base_review"
            return self._update(
                state, status=_BASE_REVIEW, last_error=None, allowed_next_actions=_REVIEW_ACTIONS,
                pending_checkpoint={
                    "type": kind, "checkpoint_id": f"checkpoint_{kind}_{run_id}",
                    "artifact_ref": "base_report_v1", "artifact_path": result.artifacts["base_report"],
                },
                summary_for_user="Báo cáo base đã sẵn sàng để anh duyệt.",
            )
        if result.status == "execution_review_pending":
            kind = "hoc_execution_review"
            actions = [*_REVIEW_ACTIONS, "rerun_qa"]
            if self.can_rerun_ux({**state, "status": _FINAL_REVIEW}):
                actions.append("rerun_ux")
            return self._update(
                state, status=_FINAL_REVIEW, last_error=None, allowed_next_actions=actions,
                pending_checkpoint={
                    "type": kind, "checkpoint_id": f"checkpoint_{kind}_{run_id}",
                    "artifact_ref": "hoc_execution_report_v1", "artifact_path": result.artifacts["execution_report"],
                    "review_projection_ref": result.artifacts["execution_report_markdown"],
                    "metrics_ref": result.artifacts["execution_metrics"],
                    **({"qa_evidence_ref": result.artifacts["qa_evidence_markdown"]}
                       if "qa_evidence_markdown" in result.artifacts else {}),
                    **({"acceptance_evidence_ref": result.artifacts["acceptance_evidence_markdown"]}
                       if "acceptance_evidence_markdown" in result.artifacts else {}),
                    **({"ux_evidence_ref": result.artifacts["ux_evidence_html"]}
                       if "ux_evidence_html" in result.artifacts else {}),
                },
                summary_for_user="Báo cáo thực thi H-OC và metrics đã sẵn sàng để anh duyệt.",
            )

    def _context(self, state: dict[str, object], worktrees: AgentWorktrees) -> HocExecutionContext:
        run_id = state["run_id"]
        execution = state["hoc_execution"]
        config = execution["config"]
        data = {}
        for key, source in execution["input_artifacts"].items():
            raw = self._artifact(run_id, source["ref"]).read_bytes()
            if sha256(raw).hexdigest() != source["sha256"]:
                raise HarnessError("hoc_execution_input_changed", f"Frozen execution input changed: {key}.", run_id=run_id)
            data[key] = raw.decode("utf-8")
        plan = json.loads(data["plan_graph"])
        design = json.loads(data["design_trace"])
        requirement = json.loads(data["requirement_trace"])
        facts = json.loads(data["plan_repo_facts"])
        if plan["schema_version"] != "plan_graph_v1":
            raise ValueError("Unsupported H-OC Plan schema.")
        policy = verification_policy_for_state(state, run_id=run_id)
        baseline = execution["approval_commit"]
        root = worktrees.root(None)
        files = worktrees._git(root, "ls-tree", "-r", "--name-only", "-z", worktrees._commit(root, baseline)).stdout
        tracked = set(files.decode("utf-8", errors="surrogateescape").split("\0"))
        design_files = {clean_path(path) for unit in design["units"] for path in unit["files"]}
        known_ids = set(_trace_ids(requirement)) | set(_trace_ids(design))
        known_ids.update(row["scenario"] for row in design.get("scenario_paths", []))
        web_roots = ((state.get("profile_snapshot") or {}).get("resolved_component_roots") or {}).get("web", ())
        ux_web_package = web_package(facts.get("package_dirs", ()), web_roots)
        seed_session = None
        if parallel_services_spec(policy.project_profile_id) and seed_argv(policy, run_id=run_id):
            seed_session = partial(seed_test_session, store=self.store, run_id=run_id, verification_policy=policy)
        return HocExecutionContext(
            settings=self.settings, store=self.store, run_id=run_id, plan=plan, mode=config["mode"],
            requirement_markdown=data["requirement_markdown"], design_markdown=data["design_markdown"],
            known_ids=known_ids, barrels=facts["barrels"],
            verification_policy=policy, worker=CodexWorker(
                self.settings, run_id=run_id, model=config["model"], effort=config["effort"],
                reviewer_model=config["reviewer_model"], reviewer_effort=config["reviewer_effort"],
            ),
            # r4 SQ 2026-11-29: 1800 s cut the two heaviest QA groups at 5 slots; runs pinned before the key keep
            # reading the setting.
            worktrees=worktrees, timeout=int(config.get("turn_timeout", self.settings.hoc_turn_timeout)),
            gate_factory=partial(make_merge_gate, store=self.store, run_id=run_id, verification_policy=policy),
            e2e_session=partial(integration_e2e_session, store=self.store, run_id=run_id, verification_policy=policy),
            seed_test_session=seed_session, selected_test_runner=partial(run_selected_tests, seed_session=seed_session),
            pause_after_base=config["pause_after_base"] and not execution["base_approved"],
            approval_commit=baseline, new_design_files=design_files - tracked,
            plan_report=data["plan_graph_report"], integration_facts=_integration_facts(policy.stage_ids, plan),
            qa_enabled=config.get("qa_enabled", False) or execution.get("qa_rerun", False),
            ux_enabled=config.get("ux_enabled", False) or execution.get("ux_rerun", False),
            test_first=config.get("test_first", False),
            acceptance_target=(state.get("acceptance_lane_config") or {}).get("target"),
            acceptance_browser=partial(acceptance_browser, store=self.store, run_id=run_id) if _uses_sa(state) else None,
            qa_parallel=int(config.get("qa_parallel", self.settings.hoc_qa_parallel)),
            ram_reserve_percent=int(config.get("ram_reserve_percent", self.settings.hoc_ram_reserve_percent)),
            ram_floor_percent=int(config.get("ram_floor_percent", self.settings.hoc_ram_floor_percent)),
            qa_calibrate=calibrate_browser,
            qa_ram_mode=str(config.get("qa_ram_mode", self.settings.hoc_qa_ram_mode)),
            requirement_trace=requirement, design_trace=design,
            qa_session=partial(qa_session, store=self.store, run_id=run_id, verification_policy=policy),
            qa_group_session=partial(qa_group_session, store=self.store, run_id=run_id, verification_policy=policy)
            if (config.get("qa_copies", self.settings.hoc_qa_copies) or _uses_sa(state)) and parallel_services_spec(policy.project_profile_id)
            else None,
            ux_web_package=ux_web_package,
            ux_session=partial(ux_session, store=self.store, run_id=run_id, verification_policy=policy,
                               web_package=ux_web_package) if ux_web_package is not None else None,
        )

    def _freeze(self, run_id: str, refs: dict[str, object]) -> dict[str, dict[str, str]]:
        sources = {key: self._artifact(run_id, ref) for key, ref in refs.items()}
        directory = self.store.run_dir(run_id).resolve() / "hoc_execution_inputs"
        if directory.resolve() != directory:
            raise HarnessError("hoc_execution_input_invalid", "The frozen input directory is redirected.", run_id=run_id)
        directory.mkdir(exist_ok=True)
        pinned = {}
        for key, source in sources.items():
            raw = source.read_bytes()
            target = directory / f"{key}{source.suffix}"
            if target.resolve() != target:
                raise HarnessError("hoc_execution_input_invalid", "A frozen input path is redirected.", run_id=run_id)
            target.write_bytes(raw)
            pinned[key] = {"ref": self.store.relative(target), "source": refs[key], "sha256": sha256(raw).hexdigest()}
        return pinned

    def _artifact(self, run_id: str, ref: object) -> Path:
        if isinstance(ref, str) and ref:
            path = (self.store.repo_root / ref).resolve()
            if path.is_relative_to(self.store.run_dir(run_id).resolve()) and path.is_file():
                return path
        raise HarnessError("hoc_execution_input_invalid", f"Run artifact is missing or outside the run: {ref!r}.", run_id=run_id)

    @staticmethod
    def _archive(source: Path, target: Path) -> None:
        if source.exists() or source.is_symlink():
            source.rename(target)

    @staticmethod
    def _checkpoint(state, status, kind, checkpoint_id):
        checkpoint = state.get("pending_checkpoint")
        if state.get("status") != status or not isinstance(checkpoint, dict) or checkpoint.get("type") != kind or (
            checkpoint_id is not None and checkpoint.get("checkpoint_id") != checkpoint_id
        ):
            raise HarnessError("checkpoint_not_current", "The requested checkpoint is not current.", run_id=state["run_id"])
        return checkpoint

    @staticmethod
    def _require_no_restart(state) -> None:
        if state.get("hoc_restart") or state.get("hoc_qa_rerun") or state.get("hoc_ux_rerun"):
            raise HarnessError("execution_restart_pending", "Continue the pending execution restart or stage rerun.",
                               run_id=state["run_id"])

    def _running(self, state: dict[str, object]) -> dict[str, object]:
        return self._update(
            state, status=_RUNNING, current_phase=_PHASE, pending_checkpoint=None, pending_step_review=None,
            allowed_next_actions=_RUN_ACTIONS, last_error=None,
            summary_for_user="Thực thi H-OC đang ở ranh giới công đoạn.",
        )

    def _update(self, state: dict[str, object], **fields: object) -> dict[str, object]:
        state.update(fields, updated_at=utc_now_iso())
        self.store.write_state(state)
        return self._response(state)

    @staticmethod
    def _response(state: Mapping[str, object]) -> dict[str, object]:
        return {"ok": True, "created_new_run": False, **{key: state.get(key) for key in (
            "source_ref", "run_id", "current_phase", "status", "latest_artifacts", "pending_checkpoint",
            "pending_step_review", "allowed_next_actions", "last_error", "summary_for_user", "workspace",
        )}}


def _trace_ids(value):
    if isinstance(value, dict):
        if isinstance(value.get("id"), str):
            yield value["id"]
        # r5 P35: a Design decision on a new question is {"id": "D-33", "question_id": "Q-38"}; reviewers cite Q-38.
        if isinstance(value.get("question_id"), str):
            yield value["question_id"]
        for nested in value.values():
            yield from _trace_ids(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _trace_ids(nested)


def _integration_facts(stages: tuple[str, ...], plan: Mapping[str, object]) -> str:
    roots = plan["test_rules"]["e2e_roots"]
    lines = ["Pinned verification stage order: " + ", ".join(stages), "E2E roots: " + (", ".join(roots) or "none")]
    if "browser_e2e" in stages and {"database_ready", "migrate_and_seed"} <= set(stages[:stages.index("browser_e2e")]):
        lines.append("Database preparation and seeding run once before browser E2E. All specs share that seeded database.")
    lines.extend((
        "Each spec creates its own uniquely named data and asserts only on that data. Never assume the size of a whole list.",
        "The integration check files verify the seed state.",
    ))
    return "\n".join(lines)
