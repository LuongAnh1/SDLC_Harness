"""Đọc, ghi và phát lại journal thực thi của một run.

Các luồng agent dùng chung một sổ sự kiện. Phiên bản sự kiện xác định thứ tự,
còn epoch phân biệt các lần chạy lại QA và UX.

    _read_events → _projectable → _state
    _stage_start → _append → _stage_finish
    resume_after_stop → append_resumed

Khi hết ngân sách, owner dùng `extend_integration_budget` để tăng giới hạn.
`rerun_last_review` đánh dấu các lượt review cần làm lại, giữ lịch sử trong sổ."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import get_ident

from ....agents.execution import agent_state as states
from ....agents.execution import merge_queue as git
from ....core.errors import HarnessError
from ....events import emit_current
from ....storage.runtime import RuntimeStore
from ..report import is_finding_repair_round
from .shared import (
    _Actor, _FIX_BUDGET, _Interrupted, _QA_BUDGET, _QA_BUDGET_EXHAUSTED, _Stopped, _UX_BUDGET,
    _UX_BUDGET_EXHAUSTED, _now,
)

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
_INTEGRATION_BUDGET = "integration_repairs"
_BUDGET_PREFIXES = {_INTEGRATION_BUDGET: _BUDGET_EXHAUSTED, _QA_BUDGET: _QA_BUDGET_EXHAUSTED,
                    _UX_BUDGET: _UX_BUDGET_EXHAUSTED}
_BUDGET_EPOCHS = {_QA_BUDGET: "qa_epoch", _UX_BUDGET: "ux_epoch"}
# SU spends rounds on UI fixes and on the tests ux adapts to them (owner 2026-12-01); the others keep two
_DEFAULT_LIMITS = {_UX_BUDGET: 3}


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


class _Journal:
    """Ghi sự kiện và dựng lại trạng thái thực thi từ journal."""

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
