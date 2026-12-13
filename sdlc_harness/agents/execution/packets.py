"""Soạn nhiệm vụ cho các vai viết code và reviewer, rồi đọc kết quả từng lượt.

`base`, `agent-i` và `integration` nhận danh sách task, file được phép sửa và test
từ Plan. Reviewer nhận phần thay đổi cần chấm hoặc finding `F-n` cần kiểm lại.

    `turn_packet` → lượt viết code hoặc sửa lỗi → `parse_turn_end`
    `write_scope` + file thực sự đổi → `classify_outside_files`
        → nếu cần xét thêm: `reviewer_scope_packet` → `parse_scope_review`
    `finding_tests_packet` → `parse_finding_tests` → test gắn với từng `F-n`

Harness kiểm vai sở hữu task, phạm vi file, ID và cấu trúc câu trả lời. Sai hợp đồng
thì báo lỗi. Reviewer xét lý do mở rộng phạm vi và thay đổi có giải quyết finding."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
import re

from ...repo_context.plan_facts import clean_path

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


@dataclass(frozen=True)
class TurnEnd:
    status: str
    path: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class OutsideFile:
    kind: str
    tasks: tuple[str, ...]
    agents: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeVerdict:
    verdict: str
    reason: str


def _is_repo_path(path: str) -> bool:
    return not set(path.casefold().split("/")) & {"", ".", "..", ".git"} and not re.search(
        r"[\\:\x00-\x1f\x7f-\x9f]", path
    )


def _answer_lines(answer: str) -> list[str]:
    lines = [line.removesuffix("\r") for line in answer.split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def parse_turn_end(answer: str) -> TurnEnd:
    """Parse the last non-empty line. The caller checks that a BLOCKED path is outside scope."""

    lines = _answer_lines(answer)
    line = lines[-1] if lines else ""
    if line == "DONE":
        return TurnEnd("done")
    blocked = re.fullmatch(r'BLOCKED: (?:"([^"]+)"|([^\s"]+)) +(\S.*)', line)
    if blocked:
        path = blocked[1] or blocked[2]
        if _is_repo_path(path):
            return TurnEnd("blocked", path, blocked[3])
    raise ValueError("Turn protocol error: expected DONE or BLOCKED: <repo-relative file> <why>")


def _slice_tests(plan: Mapping[str, object], group: Mapping[str, object], number: int) -> dict[str, list[str]]:
    """Assign each file to the last slice that implements a unit it tests."""
    slices = group["slices"]
    unit_slice = {unit: index for index, units in enumerate(slices, 1) for unit in units}
    test_slice: dict[str, int] = {}
    for test in plan.get("tests", ()):
        path = clean_path(test["path"])
        last = max((unit_slice.get(unit, 0) for unit in test.get("units") or ()), default=0)
        test_slice[path] = max(test_slice.get(path, 0), last)
    for intent in plan.get("test_intents", ()):
        if intent["task"] == group["group_id"] and (anchor_slice := unit_slice.get(intent.get("anchor"))):
            path = clean_path(intent["path"])
            test_slice[path] = max(test_slice.get(path, 0), anchor_slice)
    # An older plan may have a file but no unit reference. Run it once after the group has implemented its units.
    return {key: [path for path in group[key] if (test_slice.get(clean_path(path)) or len(slices)) == number]
            for key in ("tests", "new_tests")}


def _tasks(plan: Mapping[str, object], tasks: Sequence[str]) -> list[Mapping[str, object]]:
    if not tasks:
        raise ValueError("A turn must name at least one Plan task")
    if tuple(tasks) in {("base",), ("integration",)}:
        return [plan[tasks[0]]]

    groups = {group["group_id"]: group for group in plan["groups"]}
    selected = []
    for task in tasks:
        group_id, marker, number = task.partition("#")
        group = groups[group_id]
        if marker:
            if not re.fullmatch(r"[1-9][0-9]*", number) or int(number) > len(group["slices"]):
                raise ValueError(f"Unknown Plan slice {task}")
            index = int(number)
            units = group["slices"][index - 1]
            files = [path for unit in plan["units"] if unit["id"] in units for path in unit["files"]]
            group = {**group, "units": units, "files": files, **_slice_tests(plan, group, index)}
        selected.append(group)
    return selected


def turn_test_intents(
    plan: Mapping[str, object], tasks: Sequence[str], *, selected: Sequence[Mapping[str, object]] | None = None,
) -> list[Mapping[str, object]]:
    """Use the same Plan slices for intent delivery and the write scope."""
    whole_tasks = set()
    sliced_files = set()
    for task, part in zip(tasks, _tasks(plan, tasks) if selected is None else selected):
        parent, marker, _ = task.partition("#")
        if marker:
            sliced_files.update((parent, clean_path(path)) for key in ("tests", "new_tests") for path in part[key])
        else:
            whole_tasks.add(parent)
    return [intent for intent in plan["test_intents"] if intent["task"] in whole_tasks
            or (intent["task"], clean_path(intent["path"])) in sliced_files]


def _task_files(task: Mapping[str, object]) -> set[str]:
    return {clean_path(path) for key in ("files", "tests", "new_tests") for path in task[key]}


def _barrel_paths(plan: Mapping[str, object], barrels: Iterable[str]) -> set[str]:
    return set(barrels) | {
        row["file"] for row in plan["conflicts"] if row["resolution"] == "barrel_union"
    }


def write_scope(
    plan: Mapping[str, object], tasks: Sequence[str], *, barrels: Iterable[str]
) -> frozenset[str]:
    """Design files, attached tests and shared barrels for the selected Plan tasks."""

    return frozenset(_barrel_paths(plan, barrels).union(*map(_task_files, _tasks(plan, tasks))))


def is_protected_path(path: str, protected_paths: Collection[str]) -> bool:
    key = os.path.normcase(path).replace("\\", "/")
    for path in protected_paths:
        prefix = os.path.normcase(path).replace("\\", "/").rstrip("/")
        if key == prefix or key.startswith(prefix + "/"):
            return True
    return False


def classify_outside_files(
    plan: Mapping[str, object],
    files: Iterable[str],
    *,
    mode: str,
    agent_id: str,
    barrels: Iterable[str],
    claims: Mapping[str, str],
    concurrent: Collection[str] | None = None,
) -> dict[str, OutsideFile]:
    """Classify paths using task ownership and accepted claims, excluding barrels.

    `concurrent` lists the agents that may edit files while this turn runs (``None``: every scheduled agent and
    claimant). The base turn passes none: no agent has branched yet, so a later task's file is `shared`, which the
    reviewer may accept, never `parallel` (owner 2026-11-28).
    """

    if mode not in {"a", "b"}:
        raise ValueError(f"Unknown H-OC execution mode {mode!r}")
    task_files = {task: _task_files(plan[task]) for task in ("base", "integration")}
    task_files.update((group["group_id"], _task_files(group)) for group in plan["groups"])
    group_agents = {
        group: agent["agent_id"]
        for agent in plan["schedule"][f"mode_{mode}"]["agents"]
        for group in agent["groups"]
    }
    result = {}
    for path in sorted(set(files) - _barrel_paths(plan, barrels)):
        owners = tuple(sorted(task for task, paths in task_files.items() if path in paths))
        agents = {group_agents[task] for task in owners if mode == "b" and task in group_agents}
        if path in claims:
            agents.add(claims[path])
        agents.discard(agent_id)
        if concurrent is not None:
            agents &= set(concurrent)
        kind = "parallel" if agents else "shared" if owners else "unowned"
        result[path] = OutsideFile(kind, owners, tuple(sorted(agents)))
    return result


def _table_rows(lines: Sequence[str], header: tuple[str, ...], *, allow_empty_cells=False) -> list[tuple[str, ...]]:
    rows = []
    for line in "\n".join(lines).strip().split("\n"):
        cells = re.split(r"(?<!\\)\|", line.strip())
        if len(cells) < 3 or cells[0] or cells[-1]:
            raise ValueError(f"Expected a Markdown table with columns {', '.join(header)}")
        path, *values = cells[1:-1]
        rows.append((_unwrap_path_cell(path).replace(r"\|", "|"), *(cell.strip().replace(r"\|", "|") for cell in values)))
    if (len(rows) < 3 or rows[0] != header or len(rows[1]) != len(header)
            or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])):
        raise ValueError(f"Expected a non-empty Markdown table with columns {', '.join(header)}")
    for path, *values in rows[2:]:
        if len(values) != len(header) - 1 or (not allow_empty_cells and not all(values)) or not _is_repo_path(path):
            raise ValueError(f"Invalid or duplicate {header[0]} row for {path!r}")
    return rows[2:]


def _unique_rows(rows: list[tuple[str, ...]], label: str) -> dict[str, tuple[str, ...]]:
    result = {}
    for key, *values in rows:
        if key in result:
            raise ValueError(f"Invalid or duplicate {label} row for {key!r}")
        result[key] = tuple(values)
    return result


def _path_table(lines: Sequence[str], header: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    return _unique_rows(_table_rows(lines, header), header[0])


def parse_out_of_scope(answer: str, *, files: Collection[str] | None = None) -> dict[str, str]:
    """Read file reasons from the Out of scope section before the turn's status line."""

    parse_turn_end(answer)
    lines = _answer_lines(answer)[:-1]
    headings = [index for index, line in enumerate(lines) if line.strip() == "## Out of scope"]
    if len(headings) != 1:
        raise ValueError("Expected one ## Out of scope section before the turn status")
    section = lines[headings[0] + 1:]
    end = next((i for i, line in enumerate(section) if re.match(r"#{1,6} ", line.strip())), len(section))
    reasons = {path: values[0] for path, values in _path_table(section[:end], ("File", "Why")).items()}
    if files is not None and reasons.keys() != set(files):
        raise ValueError("Out of scope reasons do not match the actual changed files. List exactly: " + ", ".join(sorted(files)))
    return reasons


def parse_scope_review(answer: str, files: Collection[str]) -> dict[str, ScopeVerdict]:
    """Require one accept or reject verdict with a reason for every reviewed file."""

    rows = _path_table(_answer_lines(answer), ("File", "Verdict", "Reason"))
    if rows.keys() != set(files):
        raise ValueError("Scope review file set differs from the requested files")
    result = {}
    for path, (verdict, reason) in rows.items():
        if verdict not in {"accept", "reject"}:
            raise ValueError(f"Invalid scope review verdict for {path!r}: {verdict!r}")
        result[path] = ScopeVerdict(verdict, reason)
    return result


_EXISTING_CHECK_REVIEW = ("File", "Verdict", "Approved ID", "Evidence")


def parse_existing_check_review(answer, files, *, reasons, known_ids):
    rows = _path_table(_answer_lines(answer), _EXISTING_CHECK_REVIEW)
    if rows.keys() != set(files):
        raise ValueError("Existing check review must cover every requested file")
    for path, (verdict, refs, _) in rows.items():
        if verdict == "justified":
            ids = {ref.strip().strip("`") for ref in refs.split(",")}
            cited = set(re.findall(r"\b[A-Z]+-\d+(?:\.\d+)*\b", reasons.get(path, "")))
            if not ids <= set(known_ids) & cited:
                raise ValueError(f"Justified change to {path} needs approved IDs cited in Test disputes")
        elif verdict not in {"preserved", "weakened"} or refs != "none":
            raise ValueError(f"Invalid verdict or ID for existing check {path}")
    return {path: dict(verdict=verdict, approved_ids=refs, evidence=evidence)
            for path, (verdict, refs, evidence) in rows.items()}


def reviewer_existing_checks_packet(files, *, reasons, diff):
    return "\n".join([
        "# reviewer-scope existing checks", "", "Read-only review. Do not change any file.",
        "Read the approved Requirement and Design in `docs/sdlc-local/`. Review each changed pre-existing check "
        "regardless of file ownership. Compare the old and new behavior, including removed cases, weaker expected "
        "results, skipped execution and changes to setup that no longer exercise the same behavior.",
        "Use `preserved` when the old checks still prove the same behavior, including equivalent replacements. "
        "Use `justified` only when the writer's Test disputes explanation cites approved Requirement or Design IDs "
        "that explicitly change every dropped or weakened expectation in the scenario it tested. A condition for "
        "reruns does not change what holds on a fresh database. Use `weakened` otherwise when coverage is lost.",
        "", "## Files and writer explanations", "",
        *(f"- `{path}`: {reasons.get(path, 'No Test disputes row')}" for path in sorted(files)),
        "", "## Diff", "", "```diff", diff.rstrip(), "```", "",
        "Return only the table below with one row per file. Give concrete evidence from the old and new check and, "
        "for `justified`, explain exactly what the cited text changes. Use comma-separated IDs for `justified` and "
        "`none` for the other verdicts.",
        "| " + " | ".join(_EXISTING_CHECK_REVIEW) + " |", "| --- | --- | --- | --- |", "",
    ])


def reasons_only_packet(files: Iterable[str]) -> str:
    """Ask for the missing scope reasons without further edits."""

    return "\n".join([
        "# Out-of-scope reasons", "", "Do not change any file.", "",
        *(f"- `{path}`" for path in sorted(set(files))), "",
        "Add the `## Out of scope` table with columns `| File | Why |` for exactly these files.",
        "Use plain paths in the File column. End with `DONE` or `BLOCKED: <file> <why>`.", "",
    ])


def _task_lines(tasks: Sequence[str], selected: Sequence[Mapping[str, object]]) -> list[str]:
    return [f"- `{name}` · {', '.join(task['units'])}" for name, task in zip(tasks, selected)]


def reviewer_scope_packet(
    plan: Mapping[str, object],
    tasks: Sequence[str],
    *,
    outside: Mapping[str, OutsideFile],
    reasons: Mapping[str, str],
    diff: str,
    test_first_evidence: Mapping[str, Mapping[str, str]] | None = None,
    repair_requests: Sequence[Mapping[str, object]] = (),
) -> str:
    """Render a read-only review request for scope extensions and locked test edits."""

    if not outside or outside.keys() != reasons.keys():
        raise ValueError("Scope review requires reasons for exactly the outside files")
    kinds = {"shared", "unowned", "test_first_locked"}
    if repair_requests:
        kinds.add("parallel")
    if any(file.kind not in kinds for file in outside.values()):
        raise ValueError("Only shared or unowned files and locked test disputes can be reviewed")
    evidence = test_first_evidence or {}
    if evidence.keys() != {path for path, file in outside.items() if file.kind == "test_first_locked"}:
        raise ValueError("Scope review requires test-first evidence for exactly the locked files")
    lines = [
        "# reviewer-scope", "", "Read-only review. Do not change any file.",
        "Read the approved Requirement and `design.md` in `docs/sdlc-local/`.",
        "", "## Tasks and units", "", *_task_lines(tasks, _tasks(plan, tasks)),
        "", "## Outside files", "", "| File | Class | Owning tasks | Why |", "| --- | --- | --- | --- |",
    ]
    for path, file in sorted(outside.items()):
        cells = (path, file.kind, ", ".join(file.tasks) or "none", reasons[path])
        lines.append("| " + " | ".join(cell.replace("|", r"\|").replace("\n", "<br>") for cell in cells) + " |")
    if repair_requests:
        lines += ["", "## Routed product repair", *_request_lines(repair_requests),
                  "Decide for each file whether this edit is necessary for the assigned repair and stays within "
                  "the work it requires. Acceptance permits this edit for this turn only; scope approval does not resolve the finding.",
                  "Accept a necessary, scoped edit even if the finding still has an uncovered case. "
                  "Reject unrelated changes, work belonging to another task beyond this repair, or a regression "
                  "introduced by the diff. For a regression, identify the behavior that worked before this diff, "
                  "the changed code, and the impact on an owning or consuming task."]
        lines.extend(f"- {path} is assigned to {', '.join(file.agents)}."
                     for path, file in outside.items() if file.agents)
    if evidence:
        lines += ["", "## Test-first evidence", "", "| File | Expect | T log ref | Why |", "| --- | --- | --- | --- |"]
        for path, row in sorted(evidence.items()):
            cells = (path, row["expect"], row["log_ref"], row["why"])
            lines.append("| " + " | ".join(cell.replace("|", r"\|").replace("\n", "<br>") for cell in cells) + " |")
    lines += [
        "", "## Outside diff", "", "```diff", diff.rstrip("\n"), "```", "",
        ("For each shared or unowned file, decide whether the edit is needed for the turn's units and acceptable "
         "for the tasks that own or use the file.") if evidence else
        ("For each file, decide whether the edit is needed for the turn's units and acceptable for the tasks "
         "that own or use the file."),
    ]
    if evidence:
        lines.append(
            "For each test_first_locked file, accept only when the edit addresses an assertion that the approved "
            "Requirement or Design does not require, or that contradicts either. Reject any edit that drops or "
            "weakens an AC assertion."
        )
    lines += [
        # r4 2026-12-03: agent-3's U-13 made comment queries nullable and the integration task's smoke check stopped
        # compiling; the reviewer rejected the null checks as outside the turn and the agent had to stop the run.
        "The gate runs typecheck and unit tests on the whole repository, so this turn's contract change can break files "
        "of tasks that have not started yet (for example the integration task, which runs after every agent's work has "
        "merged). Accept a minimal edit that only keeps such a file compiling or its existing checks passing with this "
        "turn's change; reject an edit that does that task's own work.",
        "Return only a `| File | Verdict | Reason |` table with one row per listed file. "
        "Use plain paths, `accept` or `reject`, and a non-empty reason for each verdict.", "",
    ]
    return "\n".join(lines)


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

    lines = _answer_lines(answer.strip())
    if lines and lines[0].strip() == "## Findings":
        lines = _answer_lines("\n".join(lines[1:]).strip())
    elif lines != ["none"]:
        raise ValueError("Expected ## Findings or none")
    if lines == ["none"]:
        return []
    rows = _path_table(lines, ("F-n", "Units", "Requirement/Design ID", "Problem", "Evidence"))
    findings = []
    for finding, (unit_text, id_text, problem, evidence) in rows.items():
        unit_ids = [value.strip() for value in unit_text.split(",")]
        refs = [value.strip() for value in id_text.split(",")]
        if not re.fullmatch(r"F-[1-9][0-9]*", finding) or set(unit_ids) - set(units) or set(refs) - set(known_ids):
            raise ValueError(f"Unknown ID in base finding {finding!r}")
        findings.append({"finding_id": finding, "units": unit_ids, "refs": refs, "problem": problem, "evidence": evidence})
    return findings


def _optional_turn_table(answer: str, title: str, header: tuple[str, ...], *, allow_empty_cells=False) -> list[tuple[str, ...]]:
    parse_turn_end(answer)
    lines = _answer_lines(answer)[:-1]
    headings = [i for i, line in enumerate(lines) if line.strip() == title]
    if not headings:
        return []
    if len(headings) != 1:
        raise ValueError(f"Expected at most one {title} section")
    section = lines[headings[0] + 1:]
    end = next((i for i, line in enumerate(section) if re.match(r"#{1,6} ", line.strip())), len(section))
    # r5 P31: the table ends at its first non-table line, as for the test-first table (r4 F6): integration answers put
    # a summary sentence under `## Product fixes` and the strict reader stopped the run twice.
    section = section[:end]
    start = next((i for i, line in enumerate(section) if line.strip()), len(section))
    stop = next((i for i in range(start, len(section)) if not section[i].strip().startswith("|")), len(section))
    return _table_rows(section[start:stop], header, allow_empty_cells=allow_empty_cells)


_MD_LINK = re.compile(r"^\[[^\]]*\]\(<?([^)>]+)>?\)$")


def _unwrap_path_cell(cell: str) -> str:
    """The first cell of every H-OC table without backticks, quotes or a Markdown link around it. Other whitespace
    stays, so a control character is still rejected (r4 2026-12-03: agent-3 wrote `smoke.ts` in backticks in its Out of
    scope table twice and the run stopped; the turn packets themselves list paths in backticks)."""

    text = cell.strip(" ")
    unwrapped = text.strip("`\"'")
    link = _MD_LINK.match(unwrapped)
    return link.group(1) if link else unwrapped


def _plain_cell_path(cell: str) -> str:
    """A path cell as agents write it: bare, in backticks or quotes, or as a Markdown link to the file."""

    text = cell.strip().strip("`\"'").strip()
    link = _MD_LINK.match(text)
    return (link.group(1) if link else text).strip().strip("`").strip()


def _test_first_rows(
    answer: str, title: str, header: tuple[str, ...], *, allow_empty_cells=False, find_header=False,
) -> dict[str, tuple[str, ...]]:
    """Read one table section leniently, as QA's find_table does (owner 2026-11-29; r4 2026-12-03 agent-2 and agent-3
    lost a correction turn each to a summary line after the table and to a path in backticks): the table ends at its
    first non-table line and path cells lose backticks, quotes or a Markdown link. With `find_header` a missing heading
    is not an error either: the table is found by its header row."""

    parse_turn_end(answer)
    lines = _answer_lines(answer)[:-1]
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
            cells[1] = " " + _plain_cell_path(cells[1]) + " "
        table.append("|".join(cells))
    return _unique_rows(_table_rows(table, header, allow_empty_cells=allow_empty_cells), "File")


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


def parse_product_fixes(answer: str, units: Collection[str] | None) -> list[dict[str, str]]:
    rows = _optional_turn_table(answer, "## Product fixes", ("Unit", "Failing check", "Evidence"))
    # r5 P31: one row may name several units (`U-4, U-6`); each unit gets the request.
    split = [(unit, check, evidence) for cell, check, evidence in rows
             for unit in (re.findall(r"\bU-[1-9][0-9]*\b", cell) or [cell])]
    unknown = sorted({unit for unit, _, _ in split} - set(units)) if units is not None else []
    if unknown:
        raise ValueError(f"G14 product fixes cite unknown units: {', '.join(unknown)}. Use approved unit IDs (U-n).")
    return [{"unit": unit, "failing_check": check, "evidence": evidence} for unit, check, evidence in split]


def parse_rejected_findings(answer: str, finding_ids: Collection[str]) -> dict[str, str]:
    rows = _unique_rows(_optional_turn_table(answer, "## Rejected findings", ("F-n", "Evidence")), "F-n")
    if rows.keys() - set(finding_ids):
        raise ValueError("G14 rejection cites a finding not assigned to this owner")
    return {finding: evidence[0] for finding, evidence in rows.items()}


def _finding_line(item: Mapping[str, object]) -> str:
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
        lines.append(_finding_line(item))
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
    rows = _unique_rows(_optional_turn_table(
        answer, "## Finding tests", ("F-n", "Test", "Level", "Untestable reason"), allow_empty_cells=True,
    ), "F-n")
    if rows.keys() != set(ids):
        raise ValueError("## Finding tests must list each requested F-n exactly once")
    coverage = _unique_rows(_optional_turn_table(answer, "## Coverage additions", ("F-n", "Evidence")), "F-n")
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
            if reason or not _is_repo_path(path) or path not in new_unit_paths:
                raise ValueError(f"Expected a new unit test file for {finding_id}, without a line selector: {test!r}")
            if (previous_unit_owners or {}).get(path, finding_id) != finding_id:
                raise ValueError(f"The unit test file for another finding cannot be reused for {finding_id}")
            cases.append({"path": path, "line": None, "level": level})
        elif test:
            for selector in test.split(";"):
                path, sep, line = selector.strip().partition(":")
                if (reason or level not in {"api", "ui"} or not _is_repo_path(path) or path not in scope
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
        "", *(_finding_line(item) for item in findings), *_RECHECK_TABLE,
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
        lines.append(_finding_line(item))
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
    rows = _path_table(_answer_lines(answer), ("F-n", "Decision", "Units", "Tests", "Evidence"))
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
    rows = _path_table(_answer_lines(answer), ("F-n", "Verdict", "Evidence"))
    if rows.keys() != set(ids) or any(verdict not in {"ok", "not_ok"} for verdict, _ in rows.values()):
        raise ValueError("Expected one ok/not_ok recheck verdict with evidence per requested F-n")
    return rows


def _request_lines(requests):
    return [_finding_line(item) if "finding_id" in item else f"- {item['unit']} · {item['failing_check']} · {item['evidence']}"
            for item in requests]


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
                lines.append(_finding_line(item))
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
            lines += _request_lines(fix["requests"])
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
    selected = _tasks(plan, tasks)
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
            lines += ["", "## Routed failure", *_request_lines(repair_requests)]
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
    lines += _task_lines(tasks, selected)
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

