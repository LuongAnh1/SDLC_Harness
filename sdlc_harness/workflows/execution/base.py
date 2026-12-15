"""Chuẩn bị worktree và xây phần base của Plan ở S0–S2.

Base tạo nền cho các nhóm làm việc ở S3. Harness chuẩn bị đầu vào, tạo worktree
cho từng nhóm và kiểm phần dùng chung trước khi đồng bộ sang các nhóm.

    _stage_inputs → _prepare
        → _create_agents song song với _base
        → checkpoint base nếu bật → _sync_agents

Reviewer kiểm base và các finding đã sửa. Khi cần duyệt base, kết quả được
trả về workflow để chờ quyết định của owner."""

from __future__ import annotations

from collections.abc import Mapping

from .engine import agent_state as states
from .engine import merge_queue as git
from ...agents.execution.review import (
    parse_base_review,
    parse_finding_recheck,
    reviewer_base_packet,
    reviewer_base_recheck_packet,
)
from .agent_tools import turn_selfcheck as hoc_turn_selfcheck
from .engine.shared import _Actor, _S5_SCOPE_REVIEW_LIMIT, _Stopped, _TestFirstChecked, _now


class _BaseStage:
    """Chuẩn bị worktree, xây base và xử lý review base."""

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
                reviewer_base_packet(units, ref, test_first_ref=self._stage_test_first(base=True)),
                lambda text: parse_base_review(text, units, self.ctx.known_ids), read_only=True,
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
            reviewer_base_recheck_packet(findings, before=before, head=head, diff_ref=ref) + self_check,
            lambda text: parse_finding_recheck(text, ids), read_only=True,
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
