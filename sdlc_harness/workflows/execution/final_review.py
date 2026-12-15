"""Kiểm finding của reviewer cuối bằng test đỏ và lần chạy lại ở S5.

Reviewer đọc Plan, diff và kết quả pipeline. Mỗi finding cần có bằng chứng
tái hiện và kết quả kiểm sau khi agent phụ trách sửa.

    _final_review → _resolve_findings
        → chọn test tái hiện, giao sửa và kiểm lại → _record_dispositions
        → _pipeline xác nhận phiên bản cuối của S5

Journal lưu kết quả từng finding để tiếp tục sau gián đoạn. Test tái hiện
còn đỏ chặn pipeline cuối."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from .engine import merge_queue as git
from ...agents.execution.findings import finding_case_name, finding_paths, finding_selectors
from ...agents.execution.review import (
    finding_recheck_packet,
    parse_base_review,
    parse_dispute_review,
    parse_finding_recheck,
    reviewer_final_packet,
)
from .agent_tools import finding_edits as hoc_finding_edits, turn_selfcheck as hoc_turn_selfcheck
from .engine.shared import _Stopped


class _FinalReviewStage:
    """Xác minh finding và ghi kết quả sửa ở S5."""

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
                reviewer_final_packet(plan_ref, diff_ref, pipeline_ref, test_first_ref=self._stage_test_first()),
                lambda text: parse_base_review(text, self.unit_owners.keys(), self.ctx.known_ids), read_only=True,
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
                        or finding_selectors(red) != finding_selectors(item)):
                    raise _Stopped(f"Finding test evidence is missing for {item['finding_id']}")
                proofs.append(red)
            self._audit_finding_locks(head, proofs)
        if any(row["head"] != head for row in results.values()):
            raise _Stopped("The finding test step resumed on a different H head")
        groups = [finding_selectors(row) for row in pending]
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
                                    "tests": [finding_case_name(c) for c in finding_selectors(item)],
                                    "status": obs.get("status", "untested"), "log_ref": obs.get("log_ref"),
                                    "has_fix": bool(fixes[key])}
                    if obs.get("log_ref") and (source := self.ctx.store.repo_root / obs["log_ref"]).is_file():
                        context[key]["log_ref"] = self.ctx.worktrees.stage_local_file(
                            None, name=f"finding-result-{key}.json", text=source.read_text(encoding="utf-8"))
            task = finding_recheck_packet(pending, diffs, rejections=rejections, coverage=coverage_evidence,
                                                  dispute_context=context)
            if context:
                task += hoc_turn_selfcheck.stage(self.ctx.worktrees, None, dispute_context=context)
            _, verdicts = self._formatted(
                actor, "reviewer-final", self.h, "finding_recheck",
                task, lambda text: (parse_dispute_review(text, context) if context else
                                    parse_finding_recheck(text, diffs)), read_only=True,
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
        paths = finding_paths(check)
        return {"coverage_path": paths[0], **({"coverage_paths": paths} if len(paths) > 1 else {})}

    @staticmethod
    def _coverage_changes(check, before):
        return [{"agent_id": "integration", "before": before, "sha": check["head"], "path": path}
                for path in finding_paths(check)]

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
