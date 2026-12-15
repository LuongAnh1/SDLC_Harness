"""Cắt Plan theo lượt và xét những file agent sửa ngoài phạm vi được giao.

    `write_scope` → tập file của các task mà vai được phép thực hiện
    `classify_outside_files` → phân loại file thực sự đổi ngoài tập đó
    `reviewer_scope_packet` → `parse_scope_review` → quyết định cho từng file cần xét

Harness kiểm vai sở hữu task và phạm vi file. Reviewer xét lý do mở rộng phạm vi."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
import os
import re
from ...repo_context.plan_facts import clean_path

from .answers import answer_lines, parse_turn_end, path_table
from .findings import request_lines


@dataclass(frozen=True)
class OutsideFile:
    kind: str
    tasks: tuple[str, ...]
    agents: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeVerdict:
    verdict: str
    reason: str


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


def plan_tasks(plan: Mapping[str, object], tasks: Sequence[str]) -> list[Mapping[str, object]]:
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


def plan_task_files(task: Mapping[str, object]) -> set[str]:
    return {clean_path(path) for key in ("files", "tests", "new_tests") for path in task[key]}


def plan_barrel_paths(plan: Mapping[str, object], barrels: Iterable[str]) -> set[str]:
    return set(barrels) | {
        row["file"] for row in plan["conflicts"] if row["resolution"] == "barrel_union"
    }


def write_scope(
    plan: Mapping[str, object], tasks: Sequence[str], *, barrels: Iterable[str]
) -> frozenset[str]:
    """Design files, attached tests and shared barrels for the selected Plan tasks."""

    return frozenset(plan_barrel_paths(plan, barrels).union(*map(plan_task_files, plan_tasks(plan, tasks))))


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
    task_files = {task: plan_task_files(plan[task]) for task in ("base", "integration")}
    task_files.update((group["group_id"], plan_task_files(group)) for group in plan["groups"])
    group_agents = {
        group: agent["agent_id"]
        for agent in plan["schedule"][f"mode_{mode}"]["agents"]
        for group in agent["groups"]
    }
    result = {}
    for path in sorted(set(files) - plan_barrel_paths(plan, barrels)):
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


def parse_out_of_scope(answer: str, *, files: Collection[str] | None = None) -> dict[str, str]:
    """Read file reasons from the Out of scope section before the turn's status line."""

    parse_turn_end(answer)
    lines = answer_lines(answer)[:-1]
    headings = [index for index, line in enumerate(lines) if line.strip() == "## Out of scope"]
    if len(headings) != 1:
        raise ValueError("Expected one ## Out of scope section before the turn status")
    section = lines[headings[0] + 1:]
    end = next((i for i, line in enumerate(section) if re.match(r"#{1,6} ", line.strip())), len(section))
    reasons = {path: values[0] for path, values in path_table(section[:end], ("File", "Why")).items()}
    if files is not None and reasons.keys() != set(files):
        raise ValueError("Out of scope reasons do not match the actual changed files. List exactly: " + ", ".join(sorted(files)))
    return reasons


def parse_scope_review(answer: str, files: Collection[str]) -> dict[str, ScopeVerdict]:
    """Require one accept or reject verdict with a reason for every reviewed file."""

    rows = path_table(answer_lines(answer), ("File", "Verdict", "Reason"))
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
    rows = path_table(answer_lines(answer), _EXISTING_CHECK_REVIEW)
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


def task_lines(tasks: Sequence[str], selected: Sequence[Mapping[str, object]]) -> list[str]:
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
        "", "## Tasks and units", "", *task_lines(tasks, plan_tasks(plan, tasks)),
        "", "## Outside files", "", "| File | Class | Owning tasks | Why |", "| --- | --- | --- | --- |",
    ]
    for path, file in sorted(outside.items()):
        cells = (path, file.kind, ", ".join(file.tasks) or "none", reasons[path])
        lines.append("| " + " | ".join(cell.replace("|", r"\|").replace("\n", "<br>") for cell in cells) + " |")
    if repair_requests:
        lines += ["", "## Routed product repair", *request_lines(repair_requests),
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
