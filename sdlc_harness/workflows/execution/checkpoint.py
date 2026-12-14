"""Tổng hợp bằng chứng và báo cáo trình owner ở S6.

Báo cáo gắn kết quả pipeline, finding và các bước QA, nghiệm thu hoặc UX đã bật
với phiên bản cuối của worktree tích hợp.

    _checkpoint → _audit_test_first_head → kiểm pipeline tại HEAD
        → _project_report_events → _write_notes → _stage_finish

Pipeline phải đạt tại đúng commit. Workflow nhận báo cáo để mở checkpoint
cuối cho owner duyệt."""

from __future__ import annotations

import json

from ...agents.execution import merge_queue as git
from ...agents.execution import packets
from ..acceptance import stage as acceptance
from .report import execution_metrics
from .engine.shared import _Stopped


class _CheckpointStage:
    """Kiểm phiên bản cuối và lập báo cáo cho checkpoint."""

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
