"""The QA agent's self-check: the SQ gates as a tool it runs inside its own turn (owner 2026-11-29).

Parallel QA sessions cannot learn the gate rules from each other (r4 SQ epoch 2: 5 of 7 turn checks were rejected on
QA2), so the agent runs the Harness's own checks before it answers, and only answers once they print OK:

- QA1: changed files outside tests/qa/ or not named like a journey;
- QA2/QA3: the static journey checker of the gate (`check_sources`);
- QA3-QA7: the group's journeys run with the QA config and an output directory of their own, then the gate's
  `build_evidence` reads the report (every required AC/layer pair, one AC per web step, data step, attachments);
- QA8 (+QA3/QA7 of the table): `--answer` reads the draft answer with the gate's `parse_qa_answer`.

A QA reviewer (`reviewer-qa-g<n>`) checks its verdict table with `--review -` (standard input, its sandbox is
read-only): the gate's `parse_qa_review` against the pairs, step statuses and exemptions the Harness staged.

The Harness stages a launcher (`docs/sdlc-local/qa/self_check.py`) that imports this module; nothing here writes
outside H's ignored `docs/sdlc-local/qa/` and `test-results/`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from ..agents.developer import hoc_qa_packets as packets
from ..agents.developer import hoc_ux_packets as ux_packets
from ..verification.runner import _run_bounded
from . import hoc_qa, hoc_ux
from .hoc_e2e import _npx
from .hoc_qa_runtime import _failure, check_sources
from ..core.console import utf8_console

_ROLE = re.compile(r"qa(-g[1-9][0-9]*)?")
_REVIEWER = re.compile(r"reviewer-qa(-g[1-9][0-9]*)?")

LAUNCHER = '''"""Staged by the Harness for this run: the SQ gates as a self-check (do not edit)."""
import os, subprocess, sys
sys.dont_write_bytecode = True
HARNESS, PYTHON = {harness!r}, {python!r}
if os.path.normcase(os.path.abspath(sys.executable)) != os.path.normcase(PYTHON):
    raise SystemExit(subprocess.call([PYTHON, __file__, *sys.argv[1:]]))
sys.path.insert(0, HARNESS)
from sdlc_harness.workflows.hoc_qa_selfcheck import main
raise SystemExit(main(sys.argv[1:]))
'''


def launcher(harness_root: Path, python: str) -> str:
    return LAUNCHER.format(harness=str(harness_root), python=os.path.abspath(python))


def _changed(root: Path) -> list[str]:
    status = subprocess.run(["git", "status", "--porcelain", "-z", "-uall"], cwd=root, capture_output=True,
                            check=True).stdout.decode("utf-8", errors="surrogateescape")
    entries, paths = iter(status.split("\0")), []
    for entry in entries:
        if entry:
            paths.append(entry[3:].replace("\\", "/"))
            if entry[0] in "RC":
                paths.append(next(entries, "").replace("\\", "/"))  # a rename's source path
    return [path for path in paths if path]


def check(root: Path, role: str, *, answer: Path | None = None, run: bool = True,
          notes: list[str] | None = None) -> list[str]:
    """Every gate issue the Harness would raise for this group, as readable lines (empty = OK); `notes` collects
    remarks that are not issues."""

    notes = [] if notes is None else notes
    if not _ROLE.fullmatch(role):
        return [f"unknown role {role!r}: pass your own role, e.g. qa-g1"]
    facts = json.loads((root / packets.QA_LOCAL / f"sc-packets-{role}.json").read_text(encoding="utf-8"))
    scenarios = facts["scenarios"]
    group = list(scenarios)
    specs = [packets.spec_for(sc) for sc in group]
    issues = [f"QA1 {path}: only tests/qa/sc-<n>.qa.ts journeys may change"
              for path in _changed(root) if not packets.JOURNEY.fullmatch(path)]

    choices = {sc: {"spec": spec, "status": "pass", "evidence": "", "exempt": []} for sc, spec in zip(group, specs)}
    if answer is not None:
        try:
            parsed = packets.parse_qa_answer(Path(answer).read_text(encoding="utf-8"), group,
                                             facts.get("unit_ids") or ())
            choices = parsed["results"]
        except (OSError, ValueError) as exc:
            issues.append(f"{getattr(exc, 'code', 'QA8')} answer: {exc}")

    present = [spec for spec in specs if (root / spec).is_file()]
    issues += [f"QA3 {sc}: missing {spec}" for sc, spec in zip(group, specs)
               if spec not in present and choices.get(sc, {}).get("status") != "not_observable"]
    for file, found in check_sources(root, present).items():
        issues += [f"{item['code']} {file}: {item['detail']}" for item in found]
    if issues or not run or not present:
        return issues

    output = root / packets.qa_output(role)
    local = root / packets.QA_LOCAL / f"self-check-{role}"
    shutil.rmtree(local, ignore_errors=True)
    local.mkdir(parents=True)
    report = local / "report.json"
    argv = [_npx(_failure), "playwright", "test", *present, "--config", packets.QA_CONFIG, "--reporter=json",
            "--retries=0", f"--output={output.relative_to(root).as_posix()}"]
    result = _run_bounded(argv, cwd=str(root), timeout=900,
                          env={**os.environ, "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report)})
    try:
        raw = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"QA3 journeys: Playwright wrote no report (exit {result.returncode}): "
                + (result.stderr or result.stdout or "")[-600:]]
    evidence = hoc_qa.build_evidence(
        raw, exit_code=result.returncode, head="self-check", packets={sc: scenarios[sc] for sc in group},
        choices={sc: choices.get(sc, {"spec": packets.spec_for(sc), "status": "pass", "exempt": []}) for sc in group},
        root=root, output=output, directory=local / "attachments",
        relative=lambda path: Path(path).resolve().relative_to(root.resolve()).as_posix(),
    )
    # A journey of an SC answered `product_defect` is meant to fail until the unit owner fixes the product: the
    # turn gate never runs journeys, so the self-check must not ask for a green run there (r4 SQ epoch 3: qa-g1
    # reported U-24's 400 correctly and then got stuck on "SC-1 ... reported failed").
    defects = {sc for sc, choice in choices.items() if choice.get("status") == "product_defect"}
    kept = [item for item in evidence["issues"] if not (item.get("sc") in defects and _run_outcome(item))]
    notes.extend(f"{sc} is answered product_defect: its failing journey is expected; the Harness routes your Product "
                 "fixes rows to the unit owner. Every step it runs still needs its evidence: make the defect fail in the "
                 "step that observes it" for sc in sorted(defects))
    return [f"{item['code']} {item.get('sc') or 'run'}: {item['detail']}" for item in kept]


def check_review(root: Path, role: str, text: str) -> list[str]:
    """A QA reviewer's table read with the gate's own `parse_qa_review` and the data the Harness staged for this role
    (owner 2026-11-30: r4 epoch 4 reviewers g1 and g2 wrote an unknown verdict twice and stopped the run)."""

    data = json.loads((root / packets.QA_LOCAL / packets.review_check_name(role)).read_text(encoding="utf-8"))
    try:
        packets.parse_qa_review(text, {tuple(pair) for pair in data["pairs"]}, data["steps"],
                                {tuple(pair) for pair in data["exemptions"]})
    except ValueError as exc:
        return [f"review: {exc}"]
    return []


def acceptance_review_main(root: Path) -> int:
    try:
        steps = json.loads((root / "review-checks.json").read_bytes())
        packets.parse_acceptance_review(sys.stdin.read(), steps)
    except (OSError, ValueError) as exc:
        print(exc)
        return 1
    print("OK")
    return 0


def _check_ux(root: Path, mode: str, text: str) -> list[str]:
    data = json.loads((root / ux_packets.UX_CHECK).read_text(encoding="utf-8"))
    try:
        if mode == "ux_fixes":
            rows = ux_packets.parse_ux_fixes(text, ax_ids=data["ax_ids"], ux_ids=data["ux_ids"])
            changed = hoc_ux.working_changes(root, data["round_base"]) if "round_base" in data else _changed(root)
            issues = ux_packets.check_ux_files(changed, rows, web_package=data["web_package"],
                                              acceptance=data.get("acceptance", False))
            return [f"{issue['code']} {issue['file']}: {issue['detail']}" for issue in issues]
        review = {"pages": data["pages"], "steps_by_page": data["steps"], "acceptance": data.get("acceptance", False)}
        if mode == "ux_review":
            ux_packets.parse_ux_review(text, **review)
        else:
            ux_packets.parse_ux_recheck(text, findings=[{"id": ident} for ident in data["ux_ids"]],
                                      rows=data["rows"], test_files=data["test_files"],
                                      next_ux_number=data.get("next_ux_number"), **review)
    except ValueError as exc:
        return str(exc).splitlines()
    return []


def _run_outcome(item: dict) -> bool:
    """An issue that only says the journey did not pass (failed test, missing passing step). A step without its
    evidence (QA6) is never one (owner 2026-11-30: r4 epoch 4 qa-g5 asserted U-24's 400 in an api step that made no
    call; the evidence run rejected it and would again after the fix)."""

    detail = str(item.get("detail") or "")
    return (item["code"] == "QA3" and " reported " in detail) or (item["code"] == "QA4" and "has no passing" in detail) \
        or (item["code"] == "QA5" and "No passing" in detail)


def main(argv: list[str]) -> int:
    utf8_console()
    parser = argparse.ArgumentParser(prog="self_check.py", description="Run the Harness's SQ or SU gates.")
    parser.add_argument("role", help="your QA or UX role, e.g. qa-g1 or reviewer-ux")
    parser.add_argument("--answer", type=Path, help="your draft answer (the ## QA result table and DONE)")
    parser.add_argument("--no-run", action="store_true", help="static checks only, do not run the journeys")
    parser.add_argument("--review", help="a QA reviewer's table: a file, or - to read it from standard input")
    ux_modes = parser.add_mutually_exclusive_group()
    ux_modes.add_argument("--ux-review", help="initial UX review table, or - for standard input")
    ux_modes.add_argument("--ux-recheck", help="UX recheck table, or - for standard input")
    ux_modes.add_argument("--ux-fixes", type=Path, help="the UX fixes draft answer file")
    args = parser.parse_args(argv)
    root = Path.cwd()
    notes: list[str] = []
    ux_mode = next((mode for mode in ("ux_review", "ux_recheck", "ux_fixes") if getattr(args, mode) is not None), None)
    try:
        if ux_mode or args.role in {"ux", "reviewer-ux"}:
            role = "ux" if ux_mode == "ux_fixes" else "reviewer-ux"
            if not ux_mode or args.role != role:
                print("use reviewer-ux --ux-review -, reviewer-ux --ux-recheck -, or ux --ux-fixes <answer file>")
                return 2
            source = getattr(args, ux_mode)
            text = (sys.stdin.buffer.read().decode("utf-8", errors="replace") if source == "-"
                    else Path(source).read_text(encoding="utf-8"))
            issues = _check_ux(root, ux_mode, text)
        elif _REVIEWER.fullmatch(args.role):
            if not args.review:
                print("pass your table with --review - (standard input) or --review <file>")
                return 2
            # a read-only reviewer cannot write a draft file, so its table usually arrives on standard input
            text = (sys.stdin.buffer.read().decode("utf-8", errors="replace") if args.review == "-"
                    else Path(args.review).read_text(encoding="utf-8"))
            issues = check_review(root, args.role, text)
        else:
            issues = check(root, args.role, answer=args.answer, run=not args.no_run, notes=notes)
    except Exception as exc:  # the tool must always tell the agent something readable
        print(f"self-check could not run: {type(exc).__name__}: {exc}")
        return 1 if ux_mode else 2
    for note in notes:
        print(f"note: {note}")
    if issues:
        print(f"{len(issues)} issue(s); fix them and run the self-check again before you answer:")
        print("\n".join(f"- {line}" for line in issues))
        return 1
    print("OK: the Harness gates pass for " + args.role
          + ("" if args.answer or args.review or ux_mode else " (answer table not checked)"))
    return 0
