"""Chạy pipeline tích hợp và chuyển yêu cầu sửa về agent phụ trách ở S4.

Sau mỗi lượt tích hợp, Harness chuyển các lỗi sản phẩm về nhóm sở hữu và kiểm
lại phiên bản đã ghép. Các stage sau cũng dùng bộ kiểm pipeline này.

    _integration → _drive_direct → _route_fixes
        → _pipeline → _repair_pipeline

Log của lần trượt đi cùng yêu cầu sửa. Khi hết ngân sách sửa tích hợp, run
dừng để owner có thể xem log và quyết định tăng giới hạn."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
import json
import re

from .engine import merge_queue as git
from ...agents.execution.answers import is_repo_path
from ...agents.execution.findings import is_e2e_spec
from ...verification.runner import HARNESS_LANE_STAGES, MAX_OUTPUT_CHARS, VerificationRunner
from .engine.e2e import fresh_run_database
from .engine.shared import _Stopped, _now

_FAILURE_TEXT = 12_000  # characters of failing-test detail a repair packet carries


class _IntegrationStage:
    """Kiểm pipeline và giao các lỗi tích hợp cho nhóm phụ trách."""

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
            if not is_repo_path(path) or not is_e2e_spec(path, roots):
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
