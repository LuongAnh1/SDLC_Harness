"""Điều phối đánh giá và sửa giao diện ở SU.

SU dùng kết quả SQ hoặc SA đã đạt trên phiên bản đầu vào. Dossier ghi lại
bằng chứng theo trang để reviewer so sánh trước và sau khi sửa.

    _ux → _ux_dossier → _ux_review
        → _ux_after → _ux_recheck → _ux_finish

SU chỉ chạy khi bật UX ở mode B. Vòng sửa bổ sung được tính vào ngân sách UX. Kết quả
kiểm lại và bằng chứng của các vòng nằm trong báo cáo cuối."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path, PurePosixPath
import re
from shlex import join as shell_join
from uuid import uuid4

from ..engine import merge_queue as git
from ....agents.execution.turn import locked_test_lines
from ....agents.execution.qa import QA_CONFIG, QA_LOCAL, spec_for
from ....agents.execution.ux import (
    check_ux_files,
    fix_packet,
    parse_ux_fixes,
    parse_ux_recheck,
    parse_ux_review,
    recheck_packet,
    review_packet,
)
from ....core.errors import HarnessError
from ...acceptance.lane import lane_root
from ...acceptance.runtime import cleanup_staged_sources
from ...acceptance import stage as acceptance
from ..engine.e2e import AGENT_CONFIG, e2e_command
from ..ux.report import evidence_html
from ..qa import evidence as hoc_qa
from . import dossier as hoc_ux
from ..qa.runtime import OUTPUT as QA_OUTPUT
from ..qa.runtime import staged_qa_files
from ..engine.shared import _FIX_BUDGET, _Stopped, _UX_BUDGET, _UX_BUDGET_EXHAUSTED


class _UxStage:
    """Điều phối các lượt đánh giá và sửa giao diện."""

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
        ref = f"{QA_LOCAL}/ux/{step}/{document}"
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
            packet = review_packet(view, web_url=session["web_url"], ax=dossier["ax"],
                                              guidance=session["guidance"], acceptance=self._uses_sa)
            reply, (findings, outside) = self._formatted(
                self.actors["integration"], role, self.h, "ux_review", packet,
                lambda answer: parse_ux_review(answer, pages=facts["pages"], steps_by_page=facts["steps"],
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
                packet = fix_packet(
                    view, ax=ax, findings=findings, web_package=web_package, ac_web=ac_web, web_url=session["web_url"],
                    checks=[shell_join(self.commands[stage]) for stage in ("typecheck", "unit")],
                    guidance=session["guidance"],
                    tests={"journeys": e2e_command(QA_CONFIG), "e2e": e2e_command(AGENT_CONFIG)},
                    acceptance=self._uses_sa,
                )
                if locks:
                    packet += "\n".join(locked_test_lines(locks.keys(), where="after the UX fixes table"))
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
                                              lambda text: parse_ux_fixes(text, **ids),
                                              mcp=self._ux_mcp(session, "ux"), env=session.get("test_env"))
            answer = self._ux_event("UxFixAnswer", step=turn, rows=rows, session_id=reply.session_id,
                                    **({"dispute_answer": reply.completion.content} if locks else {}))
        if git._head_without_merge(self.h) != head:
            raise _Stopped(f"The UX agent moved H during {turn}")
        files = sorted(row[3:] for row in git._paths(git._status(self.h)))
        changes = hoc_ux.working_changes(self.h, round_base) if round_base != head else files
        issues = check_ux_files(changes, answer["rows"], web_package=web_package, acceptance=self._uses_sa)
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
                                                if any(spec_for(sc) in changed for sc in group)})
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
        packet = recheck_packet(pairs, fixes=fixes, findings=findings, ax_before=ax_before, ax_after=ax_after,
                                           diff_stat=stat, round_number=number, head=head, test_diffs=diffs,
                                           next_ux_number=next_ux_number, acceptance=self._uses_sa)
        with staged_qa_files(self.h, tool_only=True):
            reply, (verdicts, new, tests) = self._formatted(
                self.actors["integration"], "reviewer-ux", self.h, "ux_recheck", packet,
                lambda text: parse_ux_recheck(text, findings=findings, rows=fixes, pages=pages,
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
