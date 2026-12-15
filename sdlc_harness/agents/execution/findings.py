"""Giao test cho từng finding và đọc kết quả sửa hoặc từ chối finding.

    `finding_tests_packet` → `parse_finding_tests` → test gắn với từng `F-n`
    `finding_selectors` và `finding_paths` lấy ca kiểm và đường dẫn từ finding
    `parse_product_fixes` và `parse_rejected_findings` đọc hai bảng kết quả

Harness đối chiếu ID, file và loại test. Reviewer đánh giá bản sửa có giải quyết finding hay chưa."""

from __future__ import annotations

from collections.abc import Collection, Mapping
import re

from .answers import is_repo_path, optional_turn_table, unique_rows


def parse_product_fixes(answer: str, units: Collection[str] | None) -> list[dict[str, str]]:
    rows = optional_turn_table(answer, "## Product fixes", ("Unit", "Failing check", "Evidence"))
    # r5 P31: one row may name several units (`U-4, U-6`); each unit gets the request.
    split = [(unit, check, evidence) for cell, check, evidence in rows
             for unit in (re.findall(r"\bU-[1-9][0-9]*\b", cell) or [cell])]
    unknown = sorted({unit for unit, _, _ in split} - set(units)) if units is not None else []
    if unknown:
        raise ValueError(f"G14 product fixes cite unknown units: {', '.join(unknown)}. Use approved unit IDs (U-n).")
    return [{"unit": unit, "failing_check": check, "evidence": evidence} for unit, check, evidence in split]


def parse_rejected_findings(answer: str, finding_ids: Collection[str]) -> dict[str, str]:
    rows = unique_rows(optional_turn_table(answer, "## Rejected findings", ("F-n", "Evidence")), "F-n")
    if rows.keys() - set(finding_ids):
        raise ValueError("G14 rejection cites a finding not assigned to this owner")
    return {finding: evidence[0] for finding, evidence in rows.items()}


def finding_line(item: Mapping[str, object]) -> str:
    return (f"- {item['finding_id']} · {', '.join(item['units'])} · {', '.join(item['refs'])} · "
            f"{item['problem']} · {item['evidence']}")


def finding_tests_packet(findings, *, correction, locked, unit_dirs=(), final_revision=False):
    lines = [
        "", "## Write finding tests", "",
        "Write a test for each finding that asserts the behavior the approved Requirement or Design requires.",
        "This commit may contain only browser specs under the e2e roots or unit test files.",
        "A reproduced test locks its relative imports through the run. Use a package import for product code "
        "the fix needs to edit.",
        ("Follow the review decision for each final revision. Report the actual outcome even if the corrected "
         "case already passes on H." if final_revision else
         "For a product defect, the named test must fail on current H for the reported reason."),
        "Report a raw repo-relative spec path or path:line and level api or ui.",
        "For a finding about missing coverage, keep and name the new test even when it passes on current H. "
        "Add a `## Coverage additions` section with `| F-n | Evidence |` rows explaining the missing case the "
        "test now proves. " + ("This is the final revision. The Harness checks it mechanically and records that "
                               "the changed evidence has not been reviewed again." if final_revision else
                               "The Harness runs it and reviewer-final checks the test diff and result."),
        "For path:line, use the line where the test( call starts. Do not use an assertion or failure-report line. "
        "Omit :line to select every test in the file only if all its cases belong to this finding. "
        "In a shared spec, name each case by path:line. For several cases use one row and separate the "
        "selectors with semicolons, e.g. tests/e2e/list.spec.ts:12; tests/e2e/list.spec.ts:24. "
        "A selected case belongs to exactly one finding.",
        "If the finding cannot be tested, leave Test and Level blank and explain in Untestable reason.",
        "For a test, leave Untestable reason blank. Use the normal Out of scope section for proposed scope extensions.",
    ]
    if unit_dirs:
        lines += [
            "For a unit row, create a new unit test file containing only that finding's test(s).",
            *(["You may also revise the unit test file created for this finding in the first repair."] if final_revision else []),
            "Report the file with level unit and no :line. The same product defect and coverage rules apply.",
            "Unit test directories: " + ", ".join(sorted(unit_dirs)),
        ]
    else:
        lines.append("Unit finding tests are unavailable in this run. Use an Untestable reason if one is needed.")
    if locked:
        lines.append("Previously reproduced finding tests are locked: " + ", ".join(sorted(locked)))
    for item in findings:
        lines.append(finding_line(item))
        if correction:
            message = item.get("coverage_feedback") or item.get("retry_evidence") or (
                "Your test passes on current H; reproduce the defect or show that this finding is missing coverage."
                if item["status"] == "passed" else "Your selector matched no test; correct the selector or spec."
            )
            lines.append(f"  - {item.get('test') or 'No selected test'} · {message}")
            if item.get("dispute_decision") or item.get("coverage_evidence"):
                targets = item.get("review_tests", [finding_case_name(case) for case in finding_selectors(item)])
                lines.append("  - Authorized case edits: " + "; ".join(targets) + ". Preserve all other existing cases "
                             "and their order. Prefer a separate spec for additional cases. If the shared source also "
                             "needs edits, identify each change (e.g. a shared import or an added case) and its "
                             "finding in the file's Out of scope reason for scope review. Report current line numbers "
                             "after edits. Declare all retained cases.")
            if item.get("dispute_decision") == "invalid_finding":
                lines.append("  - This finding is closed. Remove or correct only its unsupported checks. If all were "
                             "removed, leave Test and Level blank and explain the removal under Untestable reason.")
            if item.get("dispute_decision") == "repair_test":
                lines.append("  - Submit the corrected test even if it passes on current H. The Harness runs it before routing product work.")
    lines += [
        "", "Return exactly one row per listed finding, then DONE after any other required sections.",
        *(["Name a test for each corrected finding. If it was previously untestable and remains so, explain why."]
          if final_revision else ["A correction must name a test for each listed finding."] if correction else []),
        "## Finding tests", "| F-n | Test | Level | Untestable reason |", "| --- | --- | --- | --- |", "",
    ]
    return "\n".join(lines)


def finding_selectors(row):
    if row.get("selectors"):
        return row["selectors"]
    return [{key: row[key] for key in ("path", "line", "level")}] if row.get("path") else []


def finding_paths(row):
    return list(dict.fromkeys(case["path"] for case in finding_selectors(row)))


def finding_case_name(case):
    return f"{case['path']}:{case['line']}" if case.get("line") else case["path"]


def parse_finding_tests(answer, ids, scope, roots, *, new_unit_paths=(), changed_paths=(), correction=False,
                        allow_untestable=(), previous_unit_owners=None, previous_selections=()):
    rows = unique_rows(optional_turn_table(
        answer, "## Finding tests", ("F-n", "Test", "Level", "Untestable reason"), allow_empty_cells=True,
    ), "F-n")
    if rows.keys() != set(ids):
        raise ValueError("## Finding tests must list each requested F-n exactly once")
    coverage = unique_rows(optional_turn_table(answer, "## Coverage additions", ("F-n", "Evidence")), "F-n")
    if coverage.keys() - rows.keys():
        raise ValueError("## Coverage additions cites a finding outside this turn")
    selections = []
    claimed = {}
    for previous in previous_selections:
        if previous["finding_id"] not in rows:
            for case in finding_selectors(previous):
                claimed.setdefault(case["path"], {})[case["line"]] = previous["finding_id"]
    for finding_id, (test, level, reason) in rows.items():
        cases = []
        if test and level == "unit":
            path = test
            if reason or not is_repo_path(path) or path not in new_unit_paths:
                raise ValueError(f"Expected a new unit test file for {finding_id}, without a line selector: {test!r}")
            if (previous_unit_owners or {}).get(path, finding_id) != finding_id:
                raise ValueError(f"The unit test file for another finding cannot be reused for {finding_id}")
            cases.append({"path": path, "line": None, "level": level})
        elif test:
            for selector in test.split(";"):
                path, sep, line = selector.strip().partition(":")
                if (reason or level not in {"api", "ui"} or not is_repo_path(path) or path not in scope
                        or not is_e2e_spec(path, roots) or (sep and not re.fullmatch(r"[1-9][0-9]*", line))):
                    raise ValueError(f"Invalid browser test for {finding_id}: {selector!r}")
                cases.append({"path": path, "line": int(line) if sep else None, "level": level})
        elif not reason or level or (correction and finding_id not in allow_untestable):
            raise ValueError(f"Expected a test or an untestable reason for {finding_id}")
        for case in cases:
            owners = claimed.setdefault(case["path"], {})
            line = case["line"]
            overlap = next((owner for other, owner in owners.items() if other == line or None in (line, other)), None)
            if overlap:
                raise ValueError(f"Overlapping test selections for {overlap} and {finding_id} in {case['path']}")
            owners[line] = finding_id
        if finding_id in coverage and (not cases or any(case["path"] not in changed_paths for case in cases)):
            raise ValueError(f"Coverage addition for {finding_id} must name a test file changed in this turn")
        selections.append({"finding_id": finding_id, "test": test or None, "untestable_reason": reason or None,
                           **(cases[0] if cases else {"path": None, "line": None, "level": None}),
                           **({"selectors": cases} if len(cases) > 1 else {}),
                           **({"coverage_evidence": coverage[finding_id][0]} if finding_id in coverage else {})})
    return selections


def _under_e2e_root(path: str, roots: Collection[str]) -> bool:
    return any(path.startswith(root.rstrip("/") + "/") for root in roots)


def is_e2e_spec(path: str, roots: Collection[str]) -> bool:
    return re.search(r"\.spec\.[cm]?[jt]sx?$", path) is not None and _under_e2e_root(path, roots)


def is_unit_test(path: str, rules: Mapping[str, object]) -> bool:
    return path.endswith(tuple(rules.get("test_suffixes", ()))) and not _under_e2e_root(
        path, rules.get("e2e_roots", ()),
    )


def request_lines(requests):
    return [finding_line(item) if "finding_id" in item else f"- {item['unit']} · {item['failing_check']} · {item['evidence']}"
            for item in requests]
