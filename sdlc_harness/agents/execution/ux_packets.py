"""Soạn lượt đánh giá, sửa và kiểm lại giao diện cho hai vai UX.

`reviewer-ux` ghi finding theo trang và bước đã quan sát. `ux` nêu rõ từng file sửa.
Workflow cần đối chiếu bảng trả lời với thay đổi thực tế trước khi chấm lại.

    `review_packet` → `parse_ux_review` lấy finding và vấn đề ngoài web
    `fix_packet` → `parse_ux_fixes` → `check_ux_files` đối chiếu diff và phạm vi
    `recheck_packet` → `parse_ux_recheck` kiểm verdict và ID mới

Harness phát hiện bảng thiếu, ID sai hoặc file sửa ngoài phạm vi. Reviewer kết luận
finding đã được giải quyết hay còn xuất hiện trong bằng chứng mới."""

from __future__ import annotations

from pathlib import PurePosixPath
import re

from .qa_packets import JOURNEY, QA_LOCAL, QA_SELF_CHECK, _cells, answer_draft, find_table

UX_CHECK = f"{QA_LOCAL}/ux-check.json"
UX_FINDINGS = ("UX-n", "Page", "Step", "Shot", "Problem", "Proposal")
UX_FINDINGS_WITH_KIND = (UX_FINDINGS[0], "Kind", *UX_FINDINGS[1:])
OUTSIDE_WEB = ("Page", "Problem")
UX_FIXES = ("ID", "Status", "Files", "Evidence")
UX_RECHECK = ("UX-n", "Verdict", "Evidence")
TEST_CHANGES = ("File", "Verdict", "Evidence")
_UX_ID = re.compile(r"UX-[1-9][0-9]*")
_VERDICTS = {"fixed": ("resolved", "not_resolved", "regressed"),
             "rejected": ("rejection_accepted", "rejection_refused")}
_DESIGN_LIMIT = "Never redesign a page, introduce a new theme or change the app's overall visual style."
E2E_DIR = "tests/e2e/"


def _frame(title, columns):
    return [f"## {title}", "| " + " | ".join(columns) + " |", "| " + " | ".join(["---"] * len(columns)) + " |"]


def _review_check(role, option, frame):
    command = f"python {QA_SELF_CHECK} {role} {option} -"
    return [
        f"Before you answer, pipe your tables to {command} to run the Harness's own checks. Fix what it prints "
        "and answer only when it prints OK, with the same tables.",
        "Run it as one PowerShell command with a here-string, the tables between the two marker lines and "
        "the closing '@ at the start of its line:",
        "@'", *frame, f"'@ | {command}",
        "Never wrap it in python -c or another interpreter.",
    ]


def _guidance(script) -> str:
    # The skill says `npx -y modern-web-guidance@latest`, which G15 blocks; the Harness pins its CLI (owner 2026-12-01).
    command = f'node "{script.as_posix()}"'
    return (f"The modern-web-guidance skill's CLI is installed: where the skill says npx, run `{command} search "
            f"\"<query>\"` and `{command} retrieve \"<id>\"` instead. It needs no network.")


_KINDS = (
    "Classify every UX-n in Kind. Use presentation for layout, spacing, contrast, hierarchy, consistency, phone "
    "layout or accessibility polish. Use behavior for proposals that change what a check or AC states, including "
    "messages, navigation, permissions, data shown or which controls exist. Behavior proposals go only to the owner."
)


def review_packet(view_md, *, web_url, ax, guidance, role="reviewer-ux", acceptance=False) -> str:
    findings = _frame("UX findings", UX_FINDINGS_WITH_KIND if acceptance else UX_FINDINGS)
    outside = _frame("Outside web", OUTSIDE_WEB)
    return "\n".join([
        "# Review UX evidence", "",
        f"Read `{view_md}` and open the labeled images with view_image from the directory named in the dossier.",
        "Review every page the journeys visit, regardless of who owns the code. Report problems with a clear "
        "effect on users, including unclear draft, error and empty-list states. Also report targeted improvements "
        "that make the UI look and read better, such as spacing, alignment, visual hierarchy, contrast, "
        "consistency between pages and the phone layout.",
        "Tie every finding to a concrete element, page and step so the agent can fix it or reject it with evidence. "
        + _DESIGN_LIMIT,
        f"You may view the live dev app at {web_url} through the chrome-devtools MCP server and load the "
        "ui-ux-pro-max skill. Keep H read-only. Submit forms that change data only if needed to reach a state.",
        _guidance(guidance),
        "Names, titles, descriptions and tag names with uuid suffixes (qa-author-<uuid>, sc1-draft-tag-<uuid>, "
        "'Web draft') are generated test data. Judge an element's state (draft, published, error) from its markers, "
        "its aria and the step title, never from words in that data.",
        "The machine already decided these AX-n and will send them to ux: " + (", ".join(row["id"] for row in ax) or "none"),
        "Do not repeat them as UX-n. Give each UX-n a concrete problem and proposal. Use no severity. "
        "Number findings UX-1, UX-2 and so on, with Shot desktop or phone.",
        *([_KINDS] if acceptance else []),
        "Report problems whose fix needs a change outside the web package, such as in the API or database, "
        "only under Outside web. Include both headings and tables even when empty.", "",
        *_review_check(role, "--ux-review", [*findings, "<your rows>", "", *outside, "<your rows>"]),
        "", *findings, "", *outside,
    ])


def _ax_lines(ax):
    return [f"- {item['id']} {item['impact']} {item['rule']} on {item['page']} `{item['selector']}` "
            f"({', '.join(item['sizes'])}) at {', '.join(item['steps'])}. {item['help']} {item['help_url']}\n"
            f"  HTML `{item['html']}`" for item in ax]


def _finding_lines(findings):
    return [f"- {row['id']} {row['page']} {row['step']} {row['shot']}. "
            f"{row['problem']} Proposal: {row['proposal']}" for row in findings]


def fix_packet(view_md, *, ax, findings, web_package, ac_web, web_url, checks, guidance, tests, acceptance=False) -> str:
    draft = answer_draft("ux")
    return "\n".join([
        "# Fix UX findings", "",
        f"Read `{view_md}` and use view_image on the labeled screenshots.",
        f"Use the live dev app at {web_url} through chrome-devtools MCP. Find the component and source file with "
        "the react_* tools and check accessibility fixes with lighthouse_audit.",
        "Load ui-ux-pro-max and make targeted changes to the elements cited in the findings. " + _DESIGN_LIMIT,
        _guidance(guidance),
        f"Fix every AX-n. For an AX-n or UX-n, you may edit any file of the web package `{web_package}`, "
        "including its unit tests, and the web parts of the tests named below. Edit nothing else.",
        "Fix or reject every UX-n with evidence. Reject a proposal that contradicts an AC's web text, the Design "
        "or another page.",
        "Never change the texts and controls named by the AC web texts below.",
        # owner 2026-12-01: the agent that changes the UI also adapts the tests that pin its details (r4 SU epochs 4-5)
        *(["The Harness runs the independent acceptance checks. The repository browser specs in tests/e2e are the "
           f"only browser tests in your write scope. Run them with `{tests['e2e']}` and list changed files in the fixed row."]
          if acceptance else [
        "The QA journeys (tests/qa/sc-<n>.qa.ts) and the repository's browser specs (tests/e2e) check this UI. When "
        "your change moves a detail they assert that the AC does not require (exact text, role, selector, one of "
        "several outcomes the AC allows), update that assertion. Keep every AC assertion and never weaken one.",
        "In a journey, change only web steps: keep every qaStep with its AC refs, layer and title, in the same order. "
        "The Harness compares each journey's step list before and after your change and rejects any other change. "
        "Never edit api or data steps, imports, or tests/qa files other than sc-<n>.qa.ts.",
        "Before you answer, run the journeys and browser specs that cover the pages you changed against the live app "
        f"of this session: `{tests['journeys']}` and `{tests['e2e']}`. List every changed test file in the fixed row "
        "of the finding it belongs to."]),
        "In every test you touch, adjust only expectations tied to the changed UI and preserve the strength of every "
        "check.",
        "", "### Web acceptance criteria",
        *(f"- {sc} {ac} {text}" for sc, criteria in ac_web.items() for ac, text in criteria.items()),
        "", "### Machine AX findings", *_ax_lines(ax),
        "", "### Reviewer UX findings", *_finding_lines(findings),
        "", "Run these checks before answering:", *(f"- `{command}`" for command in checks),
        "Return exactly one row per AX-n and UX-n. Use fixed or rejected. AX-n must be fixed. "
        "Every fixed row lists changed repo paths separated by commas and every rejected row gives evidence.",
        f"Write the table to {draft} and run python {QA_SELF_CHECK} ux --ux-fixes {draft}. Fix what it prints "
        "and answer only when it prints OK, with the same table.", "", *_frame("UX fixes", UX_FIXES),
    ])


def recheck_packet(pairs_md, *, fixes, findings, ax_before, ax_after, diff_stat, round_number, head, test_diffs=None,
                   next_ux_number=None, acceptance=False) -> str:
    recheck = _frame("UX recheck", UX_RECHECK)
    fresh = _frame("UX findings", UX_FINDINGS_WITH_KIND if acceptance else UX_FINDINGS)
    test_review, test_answer = [], []
    if test_diffs:
        test_answer = ["", *_frame("Test changes", TEST_CHANGES)]
        test_review = [
            "", "### Changed tests (web unit tests, journeys, browser specs)",
            "Review the separate test diffs below. Return one Test changes row per file. Use kept when only "
            "expectations tied to the changed UI moved and no check, step or AC assertion was removed or weakened. "
            "Use weakened otherwise and give Evidence.",
        ]
        for file, diff in test_diffs.items():
            test_review += ["", f"#### `{file}`", "```diff", diff, "```"]
    next_id = next_ux_number or _next_ux_number(row["id"] for row in findings)
    return "\n".join([
        f"## Recheck: round {round_number} at H {head}", "",
        "Your earlier table does not carry over. Re-read the current evidence and judge each UX-n of this round.",
        f"Read `{pairs_md}` and open the labeled before/after images at both sizes with view_image.",
        "For a fixed row, use resolved, not_resolved or regressed. For a rejected row, use rejection_accepted "
        "or rejection_refused. Return each UX-n once. Give evidence for every verdict except resolved.",
        f"Add a UX findings table only for problems this fix introduced. Continue numbering at UX-{next_id} and "
        "cite a concrete element on a current page, step and shot.",
        *([_KINDS] if acceptance else []),
        "", "### Diff stat", diff_stat,
        "", "### Findings under recheck", *_finding_lines(findings),
        "", "### Fixes submitted",
        *(f"- {row['id']} {row['status']} {', '.join(row['files'])} {row['evidence']}" for row in fixes),
        "", "### AX before", *_ax_lines(ax_before), "", "### AX after", *_ax_lines(ax_after),
        *test_review,
        "", *_review_check("reviewer-ux", "--ux-recheck", [
            *recheck, "<your rows>", "", *fresh, "<optional new rows>", *test_answer,
            *(["<one row per changed test file>"] if test_answer else []),
        ]),
        "", *recheck, "", *fresh, *test_answer,
    ])


def _sections(answer, title):
    parts = re.split(r"(?m)^##[ \t]+([^\r\n]+)\r?$", answer)
    return [body for heading, body in zip(parts[1::2], parts[2::2]) if heading.strip() == title]


def _table(answer, title, columns, *, optional=False):
    matches = _sections(answer, title)
    if not matches and optional:
        return []
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one ## {title} heading")
    body, = matches
    wanted = [column.casefold() for column in columns]
    if sum([cell.casefold() for cell in (_cells(line) or [])] == wanted for line in body.splitlines()) != 1:
        raise ValueError(f"## {title}: expected one table with columns {' | '.join(columns)}")
    return find_table(body, columns, allow_empty_cells=True)


def _findings(rows, pages, steps_by_page, errors, *, acceptance=False):
    seen, findings = set(), []
    for number, row in enumerate(rows, 1):
        if acceptance:
            ident, kind, page, step, shot, problem, proposal = row
        else:
            ident, page, step, shot, problem, proposal = row
        name = f"UX findings row {number} ({ident})"
        if acceptance and kind not in {"presentation", "behavior"}:
            errors.append(f"{name}: Kind must be presentation or behavior")
        if not _UX_ID.fullmatch(ident) or ident in seen:
            errors.append(f"{name}: expected a unique UX-n ID")
        if page not in pages:
            errors.append(f"{name}: unknown page {page!r}")
        if step not in steps_by_page.get(page, ()):
            errors.append(f"{name}: step {step!r} is not a visit to {page!r}")
        if shot not in {"desktop", "phone"}:
            errors.append(f"{name}: Shot must be desktop or phone")
        if not problem or not proposal:
            errors.append(f"{name}: Problem and Proposal must both be filled")
        seen.add(ident)
        finding = dict(zip(("id", "page", "step", "shot", "problem", "proposal"),
                           (ident, page, step, shot, problem, proposal)))
        if acceptance:
            finding["kind"] = kind
        findings.append(finding)
    return findings


def _raise_issues(errors):
    if errors:
        raise ValueError("\n".join(errors))


def parse_ux_review(answer, *, pages, steps_by_page, acceptance=False):
    errors = []
    columns = UX_FINDINGS_WITH_KIND if acceptance else UX_FINDINGS
    findings = _findings(_table(answer, "UX findings", columns), pages, steps_by_page, errors, acceptance=acceptance)
    outside = []
    for number, (page, problem) in enumerate(_table(answer, "Outside web", OUTSIDE_WEB), 1):
        if page not in pages or not problem:
            errors.append(f"Outside web row {number} ({page}): use a known page and fill Problem")
        outside.append({"page": page, "problem": problem})
    _raise_issues(errors)
    return findings, outside


def _row_key(key, name, expected, seen, errors, *, label="ID"):
    if key not in expected:
        errors.append(f"{name}: unknown {label}")
    if key in seen:
        errors.append(f"{name}: duplicate {label}")
    seen.add(key)


def _repo_path(text):
    path = text.strip().strip("`").replace("\\", "/")
    parts = PurePosixPath(path)
    if parts.is_absolute() or not parts.parts or ".." in parts.parts or ":" in path or "\0" in path:
        return None
    return parts.as_posix()


def in_web_package(file, web_package) -> bool:
    path = _repo_path(file)
    return bool(path and web_package is not None and (web_package in {"", "."} or path.startswith(web_package + "/")))


def parse_ux_fixes(answer, *, ax_ids, ux_ids):
    ax_ids, expected = set(ax_ids), set(ux_ids)
    expected.update(ax_ids)
    seen, rows, errors = set(), [], []
    for number, (ident, status, files, evidence) in enumerate(_table(answer, "UX fixes", UX_FIXES), 1):
        name = f"UX fixes row {number} ({ident})"
        _row_key(ident, name, expected, seen, errors)
        paths = [_repo_path(file) for file in files.split(",")] if files else []
        if None in paths:
            errors.append(f"{name}: Files must contain comma-separated repo-relative paths")
        if ident in ax_ids and status == "rejected":
            errors.append(f"{name}: an AX-n cannot be rejected")
        if status not in _VERDICTS:
            errors.append(f"{name}: Status must be fixed or rejected")
        elif status == "fixed" and not paths:
            errors.append(f"{name}: a fixed row must list Files")
        elif status == "rejected" and not evidence:
            errors.append(f"{name}: a rejected row must give Evidence")
        rows.append({"id": ident, "status": status, "files": paths, "evidence": evidence})
    if expected - seen:
        errors.append("UX fixes is missing rows for " + ", ".join(sorted(expected - seen)))
    _raise_issues(errors)
    return rows


def ux_test(file) -> bool:
    """A journey or browser spec the ux agent adapts to its own UI change (owner 2026-12-01)."""

    path = _repo_path(file) or ""
    return bool(JOURNEY.fullmatch(path)) or path.startswith(E2E_DIR)


def check_ux_files(changed, rows, *, web_package, acceptance=False):
    changed = set(changed)
    listed = {file for row in rows for file in row["files"]}
    fixed = {file for row in rows if row["status"] == "fixed" for file in row["files"]}
    issues = []
    for file in sorted(changed):
        normalized = (_repo_path(file) or "").casefold()
        if normalized.startswith("tests/qa/") and acceptance:
            issues.append({"code": "UX1", "file": file, "detail": "The acceptance lane owns journey verification"})
        elif normalized.startswith("tests/qa/") and not ux_test(file):
            issues.append({"code": "UX1", "file": file, "detail": "Only tests/qa/sc-<n>.qa.ts journeys may change"})
        elif not (in_web_package(file, web_package) or ux_test(file)):
            issues.append({"code": "UX1", "file": file,
                           "detail": f"File is outside the web package {web_package}, the journeys and tests/e2e"})
        if file not in fixed:
            issues.append({"code": "UX3", "file": file, "detail": "No fixed row lists this changed file"})
    issues += [{"code": "UX3", "file": file, "detail": "Listed in UX fixes but did not change"}
               for file in sorted(listed - changed)]
    return issues


def _next_ux_number(ids):
    return max((int(ident[3:]) for ident in ids), default=0) + 1


def parse_ux_recheck(answer, *, findings, rows, pages=None, steps_by_page=None, test_files=(), next_ux_number=None,
                     acceptance=False):
    expected = {row["id"] for row in findings}
    statuses = {row["id"]: row["status"] for row in rows}
    seen, verdicts, errors = set(), [], []
    for number, (ident, verdict, evidence) in enumerate(_table(answer, "UX recheck", UX_RECHECK), 1):
        name = f"UX recheck row {number} ({ident})"
        _row_key(ident, name, expected, seen, errors)
        allowed = _VERDICTS.get(statuses.get(ident), ())
        if verdict not in allowed:
            errors.append(f"{name}: Verdict {verdict!r} is not allowed for status {statuses.get(ident)!r}")
        if verdict != "resolved" and not evidence:
            errors.append(f"{name}: Evidence is required for {verdict}")
        verdicts.append({"id": ident, "verdict": verdict, "evidence": evidence})
    if expected - seen:
        errors.append("UX recheck is missing rows for " + ", ".join(sorted(expected - seen)))

    fresh = _table(answer, "UX findings", UX_FINDINGS_WITH_KIND if acceptance else UX_FINDINGS, optional=True)
    if fresh and (pages is None or steps_by_page is None):
        errors.append("New UX findings require pages and steps from the current evidence")
    new_findings = _findings(fresh, pages or (), steps_by_page or {}, errors, acceptance=acceptance)
    first = next_ux_number or _next_ux_number(expected)
    continuing = {f"UX-{number}" for number in range(first, first + len(fresh))}
    for row in new_findings:
        if row["id"] not in continuing:
            errors.append(f"UX findings row ({row['id']}): new IDs must continue numbering at UX-{first}")
    test_changes = _test_changes(answer, set(test_files), errors)
    _raise_issues(errors)
    return verdicts, new_findings, test_changes


def _test_changes(answer, test_files, errors):
    if not test_files:
        if _sections(answer, "Test changes"):
            errors.append("Omit ## Test changes when no web test files changed")
        return []

    seen, changes = set(), []
    for number, (file, verdict, evidence) in enumerate(_table(answer, "Test changes", TEST_CHANGES), 1):
        name = f"Test changes row {number} ({file})"
        path = _repo_path(file)
        _row_key(path, name, test_files, seen, errors, label="file")
        if verdict not in {"kept", "weakened"}:
            errors.append(f"{name}: Verdict must be kept or weakened")
        elif verdict == "weakened" and not evidence:
            errors.append(f"{name}: Evidence is required for weakened")
        changes.append({"file": path, "verdict": verdict, "evidence": evidence})
    if test_files - seen:
        errors.append("Test changes is missing rows for " + ", ".join(sorted(test_files - seen)))
    return changes
