"""Tạo gate kiểm commit cho hàng đợi ghép và lưu bằng chứng của Phase 4."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import threading
from uuid import uuid4

from ....agents.execution.merge_queue import GateResult
from ....core.errors import HarnessError
from ....verification.policy import VerificationStagePolicy
from ....storage.runtime import RuntimeStore
from ....verification.registry import resolve_verification_stage_specs
from ....verification.runner import VerificationRunner

_GATE_LOCK = threading.Lock()


def make_merge_gate(
    *,
    store: RuntimeStore,
    run_id: str,
    verification_policy: VerificationStagePolicy,
    extra_stage_ids: tuple[str, ...] = (),
    allowed_red_unit_files: frozenset[str] = frozenset(),
    finding_unit_files: frozenset[str] = frozenset(),
    unit_file: str | None = None,
    required_green_unit_files: frozenset[str] = frozenset(),
    typecheck_only: bool = False,
) -> Callable[[Path], GateResult]:
    """Adapt the pinned verification runner to the merge queue and retain its evidence."""

    runner = VerificationRunner()

    def gate(root: Path) -> GateResult:
        extras = set(extra_stage_ids)
        selected = {"typecheck", "unit"} | extras
        if typecheck_only:
            selected = {"typecheck"}
        elif unit_file is not None:
            selected = {"unit"}
        if ((unit_file is not None and (extras or allowed_red_unit_files or finding_unit_files or required_green_unit_files))
                or (typecheck_only and (extras or unit_file is not None or allowed_red_unit_files
                                       or finding_unit_files or required_green_unit_files))
                or extras - {"database_ready", "migrate_and_seed"} or len(extras) != len(extra_stage_ids)
                or not selected <= set(verification_policy.stage_ids)):
            raise HarnessError(
                "verification_stage_policy_invalid", "Invalid H-OC merge gate stages for the run policy.", run_id=run_id,
            )
        report = "unit" in selected and any(
            spec.stage_id == "unit" and spec.result_report is not None
            for spec in resolve_verification_stage_specs(verification_policy, run_id=run_id)
        )
        if not report and (unit_file is not None or allowed_red_unit_files or finding_unit_files or required_green_unit_files):
            raise HarnessError(
                "verification_stage_policy_invalid", "The unit stage has no per-test result report.", run_id=run_id,
            )
        report_options = {"report_unit_tests": True, "unit_file": unit_file} if report else {}
        with _GATE_LOCK:
            result = runner.run_harness_stages(
                target_path=root, run_id=run_id, verification_policy=verification_policy,
                stage_ids=tuple(stage for stage in verification_policy.stage_ids if stage in selected),
                **report_options,
            )
            log = store.write_json_artifact(run_id, f"hoc_gate_{uuid4().hex}.json", {
                **result.to_dict(), "allowed_red_unit_files": sorted(allowed_red_unit_files),
                "finding_unit_files": sorted(finding_unit_files),
                **({"required_green_unit_files": sorted(required_green_unit_files)} if required_green_unit_files else {}),
            })
        log_ref = store.relative(log)
        stages = {step.stage_id: step for step in result.stage_results}
        failed = [step for step in (*result.preparation_results, *result.stage_results) if step.status != "passed"]
        stage = failed[0].stage_id if failed else result.stage_results[-1].stage_id if result.stage_results else "preflight"
        ok = result.status == "passed" and not failed
        if typecheck_only:
            summary = result.reason
            if failed and stage == "typecheck":
                diagnostics = "\n".join(part.strip() for part in (failed[0].stdout, failed[0].stderr) if part.strip())
                if diagnostics:
                    summary += "\n" + diagnostics[:4000]
            return GateResult(ok and set(stages) == selected, stage, summary, log_ref)
        unit = stages.get("unit")
        if not report or set(stages) != selected or any(step is not unit for step in failed):
            return GateResult(ok and (not report or set(stages) == selected), stage, result.reason, log_ref)
        if unit_file is not None and unit.unit_load_error is not None:
            return GateResult(False, "unit", unit.unit_load_error, log_ref, {unit_file: "load_error"})
        if unit.unit_tests is None:
            return GateResult(False, "unit", unit.reason, log_ref)

        tests = unit.unit_tests
        failing = {path for path, rows in tests.items() if any(status == "failed" for _, status in rows)}
        if unit_file is not None:
            if set(tests) != {unit_file}:
                return GateResult(False, "unit", "Unit report does not match the selected file.", log_ref)
            passed = all(status == "passed" for _, status in tests[unit_file])
            return GateResult(passed, "unit", unit.reason if passed else f"Unit tests did not all pass in {unit_file}.",
                              log_ref, {unit_file: "passed" if passed else "failed"})
        unexpected = failing - allowed_red_unit_files - finding_unit_files
        if unexpected:
            return GateResult(False, "unit", "Unexpected failing unit test files: " + ", ".join(sorted(unexpected)),
                              log_ref)
        not_green = {path for path in required_green_unit_files
                     if not tests.get(path) or any(status != "passed" for _, status in tests[path])}
        if not_green:
            return GateResult(False, "unit", "Test-first files without all passing assertions: " + ", ".join(sorted(not_green)),
                              log_ref)
        statuses = {path: "failed" if path in failing else "passed" if path in tests else "not_found"
                    for path in sorted(finding_unit_files)}
        return GateResult(True, "unit", "Unit gate passed with only expected failures." if failing else result.reason,
                          log_ref, statuses or None)

    return gate
