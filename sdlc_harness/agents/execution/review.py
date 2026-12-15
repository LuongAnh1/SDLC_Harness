"""Giao việc cho reviewer ở bước base và final, rồi đọc kết quả đánh giá.

Reviewer nhận phần thay đổi cần chấm hoặc finding cần kiểm lại. Harness đối chiếu ID
và cấu trúc câu trả lời. Reviewer kết luận bản sửa có giải quyết finding hay chưa.

    `reviewer_base_packet` hoặc `reviewer_final_packet` → `parse_base_review`
    `reviewer_base_recheck_packet` hoặc `finding_recheck_packet` → `parse_finding_recheck`
    `parse_dispute_review` đọc quyết định khi có tranh chấp về test"""

from __future__ import annotations

from collections.abc import Collection, Sequence
import re

from .answers import answer_lines, path_table
from .findings import finding_line


def _review_test_first(test_first_ref: str | None) -> list[str]:
    if test_first_ref is None:
        return []
    # r5 P23/P35, owner 2026-12-03: "proves its claimed ACs" made reviewer-base and reviewer-final report that one
    # unit test does not prove whole ACs; that list is the Plan's and a unit test proves only its unit's part.
    proves = (
        "Proves repeats the ACs the approved Plan's test intent assigns to the file; a unit test checks only its "
        "unit's part of them, and other tests and the acceptance lane cover the rest. Check that each red test "
        "exercises behavior its ACs need from its units; do not report that one file alone does not prove a whole AC."
    )
    return [
        f"Read the test-first evidence in `{test_first_ref}`, including each file's Proves, Expect, red/green log refs, "
        "Why, and accepted disputes. Check every already_holds claim and every accepted dispute against the approved "
        f"Requirement and Design. {proves} Report any error as a normal F-n finding.",
    ]


def reviewer_base_packet(units: Sequence[str], diff_ref: str, *, test_first_ref: str | None = None) -> str:
    return "\n".join([
        "# reviewer-base", "", "Read-only review. Do not change any file.",
        f"Read the base diff in `{diff_ref}` and the approved Requirement and Design in `docs/sdlc-local/`.",
        f"Review the base units {', '.join(units) or 'none'}. Use only their unit IDs and approved Requirement/Design IDs.",
        *_review_test_first(test_first_ref),
        "", "Return `none` or a `## Findings` section with this table.",
        "", "| F-n | Units | Requirement/Design ID | Problem | Evidence |",
        "| --- | --- | --- | --- | --- |", "",
    ])


def reviewer_final_packet(
    plan_ref: str, diff_ref: str, pipeline_ref: str, *, test_first_ref: str | None = None,
) -> str:
    return "\n".join([
        "# reviewer-final", "", "Read-only review. Do not change any file.",
        "Read the approved Requirement and Design in `docs/sdlc-local/`.",
        f"Review the Plan in `{plan_ref}`, the full diff in `{diff_ref}` and the pipeline result in `{pipeline_ref}`.",
        *_review_test_first(test_first_ref),
        "Return `none` or a `## Findings` section with this table. Cite approved unit and Requirement/Design IDs.",
        "", "| F-n | Units | Requirement/Design ID | Problem | Evidence |",
        "| --- | --- | --- | --- | --- |", "",
    ])


def parse_base_review(answer: str, units: Collection[str], known_ids: Collection[str]) -> list[dict[str, object]]:
    """Validate findings against the reviewed units and approved IDs."""

    lines = answer_lines(answer.strip())
    if lines and lines[0].strip() == "## Findings":
        lines = answer_lines("\n".join(lines[1:]).strip())
    elif lines != ["none"]:
        raise ValueError("Expected ## Findings or none")
    if lines == ["none"]:
        return []
    rows = path_table(lines, ("F-n", "Units", "Requirement/Design ID", "Problem", "Evidence"))
    findings = []
    for finding, (unit_text, id_text, problem, evidence) in rows.items():
        unit_ids = [value.strip() for value in unit_text.split(",")]
        refs = [value.strip() for value in id_text.split(",")]
        if not re.fullmatch(r"F-[1-9][0-9]*", finding) or set(unit_ids) - set(units) or set(refs) - set(known_ids):
            raise ValueError(f"Unknown ID in base finding {finding!r}")
        findings.append({"finding_id": finding, "units": unit_ids, "refs": refs, "problem": problem, "evidence": evidence})
    return findings


_RECHECK_TABLE = (
    "", "Return exactly one row per finding with Verdict ok or not_ok and evidence.",
    "| F-n | Verdict | Evidence |", "| --- | --- | --- |", "",
)


def reviewer_base_recheck_packet(findings, *, before: str, head: str, diff_ref: str) -> str:
    return "\n".join([
        f"## Review again: base repair at H {head}", "", "Read-only review. Do not change any file.",
        f"Read `{diff_ref}`, the complete base repair diff from {before} to {head}, and the approved Requirement and Design.",
        "Check whether the repair addresses each finding below. Use this repair diff and the current files for evidence. "
        "Do not report new findings or reuse your earlier findings table.",
        "", *(finding_line(item) for item in findings), *_RECHECK_TABLE,
    ])


def finding_recheck_packet(findings, fixes, *, rejections, coverage, dispute_context=None):
    lines = [
        "# reviewer-final recheck", "", "Read-only review. Do not change any file.",
        "Read the approved Requirement and Design in `docs/sdlc-local/` and the evidence listed for each finding.",
        ("Evaluate the approved behavior, test setup, latest Harness results and each owner's evidence."
         if dispute_context else "Check every repair, rejection and coverage addition below. Return ok only when "
         "all evidence supports resolving it. For not_ok, identify whose evidence is inadequate and what is missing."),
    ]
    for item in findings:
        finding_id = item["finding_id"]
        lines.append(finding_line(item))
        lines.extend(f"  - Diff by {fix['agent_id']} · {fix['sha']} · {fix['diff_ref']}" for fix in fixes[finding_id])
        lines.extend(f"  - Rejection by {row['agent_id']} ({', '.join(row['units'])}): {row['evidence']}"
                     for row in rejections.get(finding_id, ()))
        if rejections.get(finding_id):
            lines.append("  - Check the rejection against the original finding, current code and any test evidence.")
            if item.get("red_ref"):
                lines.append(f"  - Harness-recorded failing test: {item['test']} ({item['red_ref']}).")
            elif item.get("not_reproduced"):
                lines.append(f"  - The selected test {item['test']} did not reproduce the finding on H.")
            elif item.get("untestable_reason"):
                lines.append(f"  - Integration reported this as untestable: {item['untestable_reason']}")
        if finding_id in coverage:
            row = coverage[finding_id]
            if row.get("local_log_ref"):
                lines.append(f"  - Read the selected test result in `{row['local_log_ref']}`.")
            lines += [
                f"  - Coverage addition {row['test']} passed on {row['head']} ({row['log_ref']}). "
                f"Writer's evidence: {row['coverage_evidence']}",
                "  - Confirm the finding was about missing or weak test coverage and the new assertions exercise "
                "the exact missing scenario. A passing run alone is insufficient.",
            ]
    if not dispute_context:
        return "\n".join([*lines, *_RECHECK_TABLE])
    lines += ["", "## Decision for each finding",
              "For a disputed finding choose repair_test if the case is wrong or insufficient. Name the exact "
              "selectors to correct in Tests, or new for missing coverage. Integration will update and rerun the test.",
              "Choose repair_product if the finding and test are valid and product work remains. Name only the "
              "responsible listed Units and explain each required repair. A red result alone does not establish this.",
              "Choose invalid_finding only when the finding itself contradicts or exceeds the approved contract. "
              "Cite the contract and list the finding's test selectors to clean up. The finding closes immediately.",
              "Only for a mixed response, choose resolved when a submitted repair already addresses the finding "
              "and the evidence supports closure. "
              "An outstanding failed test or incomplete coverage cannot be resolved.",
              "For an undisputed row use ok or not_ok as before. Use '-' for unused fields. Separate units "
              "with commas and test selectors with semicolons. Give concrete evidence and actionable feedback."]
    for key, row in dispute_context.items():
        lines.append(f"- {key}: {'disputed' if row['disputed'] else 'undisputed'}; units {', '.join(row['units'])}; "
                     f"cases {'; '.join(row['tests']) or 'none'}; latest Harness observation {row['status']}.")
        if row.get("log_ref"):
            lines.append(f"  - Latest recorded result: {row['log_ref']}")
    return "\n".join([*lines, "", "| F-n | Decision | Units | Tests | Evidence |", "| --- | --- | --- | --- | --- |"])


def parse_dispute_review(answer, context):
    rows = path_table(answer_lines(answer), ("F-n", "Decision", "Units", "Tests", "Evidence"))
    if rows.keys() != context.keys():
        raise ValueError("List each assigned finding exactly once")
    result = {}
    for key, (decision, unit_cell, test_cell, evidence) in rows.items():
        row = context[key]
        units = [] if unit_cell == "-" else [u.strip() for u in unit_cell.split(",")]
        tests = [] if test_cell == "-" else [t.strip() for t in test_cell.split(";")]
        allowed = {"resolved", "repair_test", "repair_product", "invalid_finding"} if row["disputed"] else {"ok", "not_ok"}
        if decision not in allowed or not evidence.strip() or evidence.strip() == "-":
            raise ValueError(f"{key}: choose one of {sorted(allowed)} with evidence")
        if decision == "resolved" and (row["status"] in {"failed", "not_found"} or not row.get("has_fix")):
            raise ValueError(f"{key}: resolved requires a submitted repair with no outstanding failed case")
        if (bool(units) != (decision == "repair_product") or set(units) - set(row["units"])
                or len(set(units)) != len(units)):
            raise ValueError(f"{key}: name responsible assigned units only for repair_product")
        if (set(tests) - set(row["tests"]) - ({"new"} if decision == "repair_test" else set())
                or len(set(tests)) != len(tests)
                or (decision == "repair_test" and not tests)
                or (decision == "invalid_finding" and set(tests) != set(row["tests"]))
                or (decision not in {"repair_test", "invalid_finding"} and tests)):
            raise ValueError(f"{key}: name the affected case selectors, or new for a missing test")
        result[key] = {"verdict": decision, "evidence": evidence, "units": units, "tests": tests}
    return result


def parse_finding_recheck(answer, ids):
    rows = path_table(answer_lines(answer), ("F-n", "Verdict", "Evidence"))
    if rows.keys() != set(ids) or any(verdict not in {"ok", "not_ok"} for verdict, _ in rows.values()):
        raise ValueError("Expected one ok/not_ok recheck verdict with evidence per requested F-n")
    return rows
