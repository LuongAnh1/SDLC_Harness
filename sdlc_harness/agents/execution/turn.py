"""Soạn lượt viết code và lượt sửa cho các vai `base`, `agent-i` và `integration`.

Mỗi vai nhận task, file được phép sửa và test từ Plan. Packet nêu các giới hạn khi
chạy lệnh và yêu cầu báo lại kết quả để Harness kiểm sau lượt.

    `turn_test_intents` → các yêu cầu kiểm thử của lượt
    `turn_packet` → agent viết code hoặc sửa lỗi → `parse_turn_end`
    `parse_test_first` và `parse_test_disputes` đọc các bảng trả lời về test"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
import json
import re
from ...repo_context.plan_facts import clean_path

from .answers import answer_lines, parse_turn_end, plain_cell_path, table_rows, unique_rows
from .findings import finding_line, request_lines
from .scope import is_protected_path, plan_tasks, task_lines, write_scope


_INTENT_RULE = (
    "an intent states what must be proven, not a literal assert; "
    "if an intent contradicts the Requirement, follow the Requirement and say so in your answer"
)


_FORBIDDEN_RULE = (  # G15, enforced by the Codex transport
    "Never run docker, database clients or migrations, seed scripts, `npm run test:e2e` or other browser-test runs "
    "(except the command a Running your specs section gives), servers or dev/preview scripts, network clients, "
    "package installs, git commands that change commits, refs, branches or the stash, or process control. Inline "
    "node or python may read files but not open connections or start processes. The Harness kills such a command "
    "as it starts and hands the turn back to you with the reason; a third time in one turn stops the run."
)


SEED_TEST_INSTRUCTIONS = """

## Checking a seed scenario

Write a portable Playwright spec under tests/e2e with the suffix .seed.spec.ts.
Run the file from the worktree root with: python docs/sdlc-local/run_finding.py tests/e2e/<name>.seed.spec.ts
The launcher prepares a fresh seeded database and API, waits for Playwright and returns its results.
In the spec, use SEED_CASE_API_URL and SEED_CASE_DATABASE_URL as a pair when provided. For plain repository
Playwright/CI, use the repository's normal test API origin and DATABASE_URL. Reject a partially supplied pair.
Use that API for setup, mutations and assertions. Await the repository's own seed command against that exact
database between the mutation and the readback. For this repository, the launcher and npm test scripts provide
npm_execpath: invoke Node with [process.env.npm_execpath, "run", "db:seed"] from the repository root and set
DATABASE_URL in the child's environment to the chosen URL. Wait for success before asserting the readback.
Allow time for this step in the test timeout.
Keep Harness modules and control tokens out of the spec. Playwright discovery must work before opening a DB
or requiring credentials. In the plain repository run, keep reruns and mutations isolated from fixtures used
by other tests, including parallel execution and failures. Preserve the seed assertion in that run.
Use the file launcher for seed scenarios; ordinary Playwright checks use the normal command in this packet.
"""


def turn_test_intents(
    plan: Mapping[str, object], tasks: Sequence[str], *, selected: Sequence[Mapping[str, object]] | None = None,
) -> list[Mapping[str, object]]:
    """Use the same Plan slices for intent delivery and the write scope."""
    whole_tasks = set()
    sliced_files = set()
    for task, part in zip(tasks, plan_tasks(plan, tasks) if selected is None else selected):
        parent, marker, _ = task.partition("#")
        if marker:
            sliced_files.update((parent, clean_path(path)) for key in ("tests", "new_tests") for path in part[key])
        else:
            whole_tasks.add(parent)
    return [intent for intent in plan["test_intents"] if intent["task"] in whole_tasks
            or (intent["task"], clean_path(intent["path"])) in sliced_files]


def _feedback(events: Iterable[Mapping[str, object]]) -> list[str]:
    lines = []
    for event in events:
        kind = event["type"]
        if kind in {"TurnChecked", "MergeFinished"}:
            result = event["result"]
            if kind == "TurnChecked" and result in {"scope_rejected", "no_changes"}:
                line = f"- {result} for {', '.join(event['groups'])}"
            else:
                line = f"- `{event['sha']}` {result}"
            if event.get("gate"):
                gate = event["gate"]
                line += f" ({gate['stage']}) {gate['summary']} {gate['log_ref']}".rstrip()
            if event.get("queue_position") is not None:
                line += f" · queue position {event['queue_position']}"
            if event.get("files"):
                line += " · files " + ", ".join(event["files"])
            if event.get("suspects"):
                line += " · suspects " + ", ".join(event["suspects"])
            for key in ("held", "released", "carried"):
                if event.get(key):
                    line += f" · {key} " + ", ".join(event[key])
            lines.append(line)
        elif kind == "FixRequested":
            lines.append(f"- Fix requested for {', '.join(event['groups'])} ({event['kind']})")
        elif kind == "ScopeExtended":
            lines.append(f"- Scope extended for {', '.join(event['groups'])} · files {', '.join(event['files'])}")
        elif kind not in {"TurnStarted", "Delivered", "AgentStopped", "TestFirstChecked"}:
            raise ValueError(f"Unknown H-OC event type {kind!r}")
    return lines or ["- None."]


def _test_first_rows(
    answer: str, title: str, header: tuple[str, ...], *, allow_empty_cells=False, find_header=False,
) -> dict[str, tuple[str, ...]]:
    """Read one table section leniently, as QA's find_table does (owner 2026-11-29; r4 2026-12-03 agent-2 and agent-3
    lost a correction turn each to a summary line after the table and to a path in backticks): the table ends at its
    first non-table line and path cells lose backticks, quotes or a Markdown link. With `find_header` a missing heading
    is not an error either: the table is found by its header row."""

    parse_turn_end(answer)
    lines = answer_lines(answer)[:-1]
    headings = [i for i, line in enumerate(lines) if line.strip() == title]
    if len(headings) > 1:
        raise ValueError(f"Expected at most one {title} section")
    wanted = [name.casefold() for name in header]
    if headings:
        start = headings[0] + 1
    else:
        start = next((i for i, line in enumerate(lines) if find_header and line.strip().startswith("|")
                      and [cell.strip().casefold() for cell in line.strip().strip("|").split("|")] == wanted), None)
        if start is None:
            return {}
    table = []
    for line in lines[start:]:
        text = line.strip()
        if not text and not table:
            continue
        if not text.startswith("|"):
            break
        cells = re.split(r"(?<!\\)\|", text)
        if len(table) >= 2 and len(cells) >= 3:
            cells[1] = " " + plain_cell_path(cells[1]) + " "
        table.append("|".join(cells))
    return unique_rows(table_rows(table, header, allow_empty_cells=allow_empty_cells), "File")


def parse_test_first(
    answer: str, *, intent_files: Collection[str], changed_tests: Collection[str],
) -> dict[str, dict[str, str]]:
    """Require a declaration for exactly the union of intent and changed unit test files."""
    rows = _test_first_rows(answer, "## Test-first", ("File", "Proves", "Expect", "Why"), allow_empty_cells=True,
                            find_header=True)
    if not rows or rows.keys() != set(intent_files).union(changed_tests):
        raise ValueError("## Test-first must list exactly the unit intent files and changed unit tests")
    result = {}
    for path, (proves, expect, why) in rows.items():
        if not proves or expect not in {"red", "already_holds"} or (expect == "already_holds" and not why):
            raise ValueError(f"Invalid test-first declaration for {path!r}")
        result[path] = {"proves": proves, "expect": expect, "why": why}
    return result


def parse_test_disputes(answer: str) -> dict[str, str]:
    """Read the optional reasons for changing existing or locked test files."""
    return {path: values[0] for path, values in _test_first_rows(answer, "## Test disputes", ("File", "Why")).items()}


def locked_test_lines(files: Collection[str], *, where: str) -> list[str]:
    if not files:
        return []
    return [
        "", "## Locked unit tests", "",
        *[f"- `{path}`" for path in sorted(set(files))],
        "Make these locked tests pass with product changes. Edit a locked test only if it asserts something the "
        "approved Requirement or Design does not require or contradicts either. Keep that edit and list its plain "
        f"repo path and reason in a `## Test disputes` table {where}. Reviewer-scope decides.",
        "| File | Why |", "| --- | --- |",
    ]


def _fix_lines(fix: Mapping[str, object], *, routed_repair=False, finding_writer=False) -> list[str]:
    kind = fix["kind"]
    if kind == "scope_rejected":
        lines = [
            "- Failure `scope_rejected`. The Harness did not commit anything. Your changes are still in the worktree.",
        ]
        if fix.get("causes"):
            for cause in fix["causes"]:
                why = cause["cause"]
                if why not in {"parallel", "review_rejected", "finding_test_locked", "finding_test_only_tests",
                               "protected_path", "qa_journey_scope", "test_first_locked", "finding_region"}:
                    raise ValueError(f"Unknown scope rejection cause {why!r}")
                lines.append(f"- `{cause['file']}` · `{why}` · {cause['detail']}")
        else:
            lines.append("- Outside-scope files " + ", ".join(f"`{path}`" for path in fix["files"]))
        if fix.get("conflict_markers"):
            lines.append("- Resolve the remaining conflict markers in " + ", ".join(fix["conflict_markers"]) + ".")
            lines.append("- Explain any necessary out-of-scope resolution for review."
                         if routed_repair else "- Undo any other out-of-scope edit or return `BLOCKED: <file> <why>`.")
        elif any(cause["cause"] == "finding_region" for cause in fix.get("causes", ())):
            lines.append("- This is a writable repair. Follow the file feedback above and submit the full finding "
                         "table with current selectors and any Out of scope explanations.")
        elif finding_writer and any(cause["cause"] == "review_rejected" for cause in fix.get("causes", ())):
            lines.append("- This is a writable finding-test repair. Address each reviewer's reason above: revise "
                         "the rejected test file in place, or replace it with an equivalent test. Preserve the "
                         "required finding coverage and the other submitted cases. Respect all test locks. "
                         "Explain each remaining outside file and the correction in Out of scope. Run the "
                         "applicable test and turn self-checks, then submit the complete finding table for review.")
        elif routed_repair and fix.get("repair_scope_rejected"):
            lines.append("- Use the reviewer's feedback above to revise the edit and its Out of scope reason, "
                         "or restore the file and fix the defect within scope.")
            if "scope_reviews_remaining" in fix:
                lines.append(f"- Remaining scope reviews for this repair: {fix['scope_reviews_remaining']}.")
            else:
                lines.append("- A second refusal blocks this repair.")
        elif routed_repair and any(cause["cause"] == "parallel" for cause in fix.get("causes", ())):
            lines.append("- Files previously rejected as parallel can now be submitted for scope review. "
                         "Keep the necessary edits, explain each in Out of scope, and correct any other rejection.")
        else:
            lines.append("- Undo your changes to those files or return `BLOCKED: <file> <why>`.")
        return lines
    lines = [f"- Failure `{kind}`."]
    if fix.get("pending_conflicts"):
        lines.append("- The Harness started merging H. Resolve the pending conflicts in "
                     + ", ".join(fix["pending_conflicts"]) + ". The Harness will commit the merge.")
    elif fix.get("merged_latest", True):
        lines.append("- The Harness already merged the latest H into your branch.")
    if kind in {"own_gate_failed", "integration_gate_failed"}:
        if fix.get("log_ref"):
            lines.append(f"- Gate log `{fix['log_ref']}`")
        if fix.get("summary"):
            lines.append(f"- {fix['summary']}")
    if kind == "integration_gate_failed":
        lines.append("- Suspect commits " + (", ".join(fix["suspects"]) or "none"))
        if proof := fix.get("preexisting_gate"):
            lines.append(f"- G11 was already present on H `{proof['head']}` in {', '.join(proof['files'])}. "
                         "This repair uses no fix attempt.")
    elif kind == "merge_conflict":
        lines.append("- Conflicting files " + ", ".join(f"`{path}`" for path in fix["files"]))
    elif kind == "reviewer":
        if fix.get("findings"):
            for item in fix["findings"]:
                lines.append(finding_line(item))
                if item.get("red_ref"):
                    lines.append(f"  - Make {item['test']} turn green. Its red result is in {item['red_ref']}.")
                elif item.get("not_reproduced"):
                    lines.append(f"  - {item['test']} did not reproduce the finding.")
                elif item.get("untestable_reason"):
                    lines.append(f"  - Untestable: {item['untestable_reason']}.")
                if item.get("final_revision"):
                    lines.append("  - Final repair: address the outstanding evidence. Only machine checks follow.")
                elif item.get("not_reproduced") or item.get("untestable_reason"):
                    lines.append("  - Reviewer will recheck the fix.")
                if item.get("retry_evidence"):
                    lines.append(f"  - Previous fix evidence: {item['retry_evidence']}")
            if fix.get("final"):
                lines += [
                    "Fix each assigned finding or reject it with evidence in a `## Rejected findings` section.",
                    "| F-n | Evidence |", "| --- | --- |",
                ]
            else:
                lines.append("For each finding, explain the repair or give evidence for rejecting it.")
                lines.append(
                    "A finding that is right but needs a change outside your files or in a read-only Harness record "
                    "(such as the test-first record, whose Proves column comes from the approved Plan) is answered by "
                    "that explanation without a change; do not answer BLOCKED for it. The owner sees your answer at the "
                    "base checkpoint (r5 P23)."
                )
            return lines
        finding = fix["finding_id"]
        if not re.fullmatch(r"F-[1-9][0-9]*", finding):
            raise ValueError(f"Invalid reviewer finding ID {finding!r}")
        lines.append(f"- Reviewer finding `{finding}`")
    elif kind == "integration":
        if fix.get("requests"):
            lines += request_lines(fix["requests"])
        else:
            lines.append(f"- Pipeline failed at `{fix['stage']}`. Read the log at `{fix['log_ref']}`.")
            if fix.get("failures"):
                lines += [
                    "- Every failing test of that stage. A browser test stops at its first failure, so a later step "
                    "of the same test may fail the same way: check the whole spec before DONE.",
                    "", "```text", str(fix["failures"]).replace("```", "'''"), "```", "",
                ]
            if fix.get("error_contexts"):
                lines.append("- Page snapshot at each failure: " + ", ".join(f"`{path}`" for path in fix["error_contexts"]))
            lines += [
                "Fix the test side or request product fixes in a `## Product fixes` section before DONE.",
                "| Unit | Failing check | Evidence |", "| --- | --- | --- |",
            ]
    elif kind != "own_gate_failed":
        raise ValueError(f"Unknown fix kind {kind!r}")
    return lines


def turn_packet(
    plan: Mapping[str, object],
    tasks: Sequence[str],
    *,
    mode: str,
    role: str,
    barrels: Iterable[str],
    new_design_files: Collection[str],
    typecheck: Sequence[str],
    unit: Sequence[str],
    events: Iterable[Mapping[str, object]] = (),
    fix: Mapping[str, object] | None = None,
    extensions: Iterable[str] = (),
    integration_pass: int | None = None,
    integration_facts: str = "",
    e2e_command: str | None = None,
    expect_red: bool = False,
    protected_paths: Collection[str] = (),
    test_first_step: Mapping[str, object] | None = None,
    test_first_locked: Collection[str] = (),
    repair_requests: Sequence[Mapping[str, object]] = (),
) -> str:
    """Render a normal, fix, or test-first turn.

    A test_first_step supplies Plan-shaped intents, existing_tests paths, and optional correction rows (file, problem).
    """

    if mode not in {"a", "b"}:
        raise ValueError(f"Unknown H-OC execution mode {mode!r}")
    test_step = test_first_step is not None
    if test_step and test_first_locked:
        raise ValueError("The test-first steps must be sent separately")
    selected = plan_tasks(plan, tasks)
    shared_worktree = tuple(tasks) in {("base",), ("integration",)}
    parents = {task.partition("#")[0] for task in tasks}
    if shared_worktree:
        if role != tasks[0]:
            raise ValueError(f"{role!r} cannot run the {tasks[0]!r} task")
    else:
        agent = next((row for row in plan["schedule"][f"mode_{mode}"]["agents"] if row["agent_id"] == role), None)
        if agent is None or not parents <= set(agent["groups"]):
            raise ValueError(f"{role!r} does not own these Plan groups")
        if fix is None and list(tasks) not in agent["turns"]:
            raise ValueError(f"These Plan groups do not form a scheduled turn for {role!r}")

    lines = [
        f"# {'Fix' if fix is not None else 'Work'} turn for {role}", "",
        f"Mode {mode.upper()}.",
        "Work in the integration worktree H." if shared_worktree else "Work in your own agent worktree.",
        "Other agents work in parallel on separate files." if mode == "b" and not shared_worktree and test_step else
        "Other agents work in parallel on separate files (shared barrels are allowed)."
        if mode == "b" and not shared_worktree else "You are the only agent working on this task.",
        "Test-first step T. Write or update only the unit test files in the write scope. "
        "The Harness rejects changes to product code, fixtures, helpers, and any other non-test file."
        if test_step else "The Harness commits your changes and runs the gate.", "",
        "Read the approved Requirement and `design.md` in `docs/sdlc-local/`.",
    ]
    if role != "base":
        lines.append("The base commit is already in your branch.")
        if plan["base"]["units"]:
            lines.append(f"Base units: {', '.join(plan['base']['units'])}.")
    if fix is not None:
        lines += ["", "## Fix", "", *_fix_lines(fix, routed_repair=bool(repair_requests),
                                               finding_writer=expect_red and role == "integration")]
        if repair_requests and not (fix.get("requests") or fix.get("findings")):
            lines += ["", "## Routed failure", *request_lines(repair_requests)]
    if role == "integration":
        lines += [
            "", "Keep the behavior checked by existing repository tests and smoke checks. A failing check for behavior "
                "that still applies is a product defect. Keep its assertions and report it through `## Product fixes` "
                "during regular integration or a pipeline repair, using `| Unit | Failing check | Evidence |` rows.",
            "Before removing or weakening an existing check, give its path, the approved Requirement or Design ID, "
            "and why that text changes the exact behavior and conditions asserted in a `## Test disputes` table "
            "with columns `| File | Why |`. The reviewer checks the diff and these citations before commit.",
        ]
        if integration_pass is not None:
            lines += ["", "Work on check files and non-UI intents." if integration_pass == 1 else "Work on UI intents."]
        if integration_facts:
            lines += ["", "## Integration facts", "", integration_facts]
        if e2e_command:
            lines += [
                "", "## Running your specs", "",
                "The Harness has prepared the run database and the web build and started the API and web services "
                "for this turn. Run the browser specs you write or change, as often as you need, with exactly:",
                f"`{e2e_command}`",
                "Any other browser-test command stops the run.",
                "Use the command to run the selected finding tests on current H and check the expected outcome."
                if expect_red else "Make every spec you changed pass before DONE; the Harness still runs its own checks.",
            ]
            if not expect_red:
                # r5 P29: specs that failed on HTTP 500 led the integration agent to edit product code it does not
                # own; the running API does not reload, so it stopped the run. The pipeline repair routes such fixes.
                lines.append(
                    "If a spec fails only because the product does not do what the approved Requirement or Design "
                    "states, do not change product code: keep the spec, name the unit and the failing check in your "
                    "answer, and answer DONE. The Harness then runs the pipeline and routes the product fix to that "
                    "unit's owner, with fresh services."
                )

    lines += ["", "## Tasks and units", ""]
    lines += task_lines(tasks, selected)
    new_files = {clean_path(path) for path in new_design_files}
    new_files.update(clean_path(path) for task in selected for path in task["new_tests"])
    extended = set(extensions)
    scope = write_scope(plan, tasks, barrels=barrels) | extended
    tests = {clean_path(path) for task in selected for path in task["tests"]}
    intents = [
        intent for intent in turn_test_intents(plan, tasks, selected=selected)
        if integration_pass is None or (intent["level"] == "ui") == (integration_pass == 2)
    ]
    if test_step:
        intents = test_first_step["intents"]
        tests = set(test_first_step["existing_tests"])
        scope &= tests | {intent["path"] for intent in intents}
    lines += ["", "## Write scope", ""]
    lines += [
        f"- `{path}`" + (" (new)" if path in new_files else "") + (" (extended)" if path in extended else "")
        for path in sorted(scope) if not is_protected_path(path, protected_paths)
    ] or ["- None."]
    lines += ["", "## Existing tests", ""]
    lines += [f"- `{path}`" for path in sorted(tests)] or ["- None."]
    lines += ["", "## Test intents", "", "| Proves | Level | File | What it checks |", "| --- | --- | --- | --- |"]
    for intent in intents:
        cells = (", ".join(intent["proves"]), intent["level"], f"`{intent['path']}`", intent["intent"])
        lines.append("| " + " | ".join(cell.replace("|", r"\|").replace("\n", "<br>") for cell in cells) + " |")
    lines += ["", _INTENT_RULE, "", "## Allowed commands", ""]
    commands = (("unit", unit),) if test_step else (("typecheck", typecheck), ("unit", unit))
    lines += [f"- {stage} argv `{json.dumps(list(argv), ensure_ascii=False)}`"
              for stage, argv in commands]
    lines.append(_FORBIDDEN_RULE)
    if test_step:
        lines += [
            "", "Assert only what each intent's ACs require. You may run the unit tests with the unit argv above.",
            # r4 2026-12-03: Vite could not write its temp file in the sandbox and the base agent stopped the run with
            # BLOCKED, although the Harness itself runs every listed file outside the sandbox.
            "If the test runner cannot start in your sandbox (for example a permission error), do not return BLOCKED "
            "for that: still return the table with your expectation. The Harness runs each listed file outside your "
            "sandbox and sends you its real result when it differs.",
            "Each file must fail now because the intent's behavior is missing (`red`); a broken setup or typo does "
            "not count. If the current code already meets the "
            "intent and all tests in the file pass, declare `already_holds` and explain why for the reviewer to check.",
            "A test may import a new Design file that does not exist yet. Any other load error is rejected.",
            "Before the last line return a `## Test-first` table listing every unit intent file and every changed unit "
            "test file exactly once. Use plain repo paths and cite the relevant AC or IMP IDs in Proves. "
            "Expect is exactly `red` or `already_holds`.",
            "| File | Proves | Expect | Why |", "| --- | --- | --- | --- |",
        ]
        if test_first_step.get("correction"):
            lines += ["", "## Test-first correction", "", "Fix the following issues and return a corrected table."]
            lines += [f"- `{row['file']}` · {row['problem']}" for row in test_first_step["correction"]]
    else:
        lines += [
            "", "If you need to edit outside the write scope, keep the changes and add a `## Out of scope` table "
            "with columns `| File | Why |` before the last line. List each outside file and its reason using plain paths.",
            "A reviewer decides before anything is committed. " + (
                "For this repair, explain necessary edits to other agents' files for review of this turn's diff."
                if repair_requests else
                "No agent has started yet: the gate runs typecheck and unit tests on the whole repository, so you may "
                "edit a later task's file only as far as your base change breaks it (for example a type or a test "
                "fixture), never to do that task's own work."
                if role == "base" else "Files owned by or already claimed by another agent are never accepted."),
        ]
    lines += locked_test_lines(test_first_locked, where="before the last line")
    lines += [
        "If you cannot go on, return `BLOCKED: <file> <why>`. Use double quotes around a path with spaces. "
        "Otherwise end your answer with `DONE`.",
        "", "## Since your last turn", "", *_feedback(events), "",
    ]
    return "\n".join(lines)
