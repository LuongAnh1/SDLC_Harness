"""Read a draft Phase 4 worker answer or base recheck with the Harness parsers."""

import argparse
import json
from pathlib import Path
import sys

from ..agents.developer import hoc_merge_queue as git, hoc_packets as packets
from ..core.console import utf8_console


def stage(worktrees, agent, **context) -> str:
    """Put the command and the assigned IDs in this turn's ignored worktree files."""
    data_ref = worktrees.stage_local_file(agent, name="turn_check.json", text=json.dumps(context, ensure_ascii=False))
    source = str(Path(__file__).resolve().parents[2])
    script = (
        "import sys\nfrom pathlib import Path\nsys.dont_write_bytecode = True\n"
        f"sys.path.insert(0, {source!r})\n"
        "from sdlc_harness.workflows.hoc_turn_selfcheck import main\n"
        f"raise SystemExit(main(Path(__file__).resolve().parents[2], {data_ref!r}, sys.argv[1:]))\n"
    )
    script_ref = worktrees.stage_local_file(agent, name="turn_check.py", text=script)
    command = f"python -B {script_ref} -"
    draft = "complete verdict table" if "recheck_findings" in context else "complete draft (including its last line)"
    return (
        "\n\n## Check your draft answer\n\n"
        f"Before replying, pipe your {draft} to `{command}`. "
        "Fix the reported error and repeat until it prints OK, then submit that same answer. "
        "For PowerShell, for example:\n\n"
        f"```powershell\n@'\n<your complete draft answer>\n'@ | {command}\n```\n"
    )


def check(root: Path, data: dict, answer: str) -> None:
    if "recheck_findings" in data:
        packets.parse_finding_recheck(answer, data["recheck_findings"])
        return

    scope = set(data["scope"])
    status = packets.parse_turn_end(answer)
    if status.status == "blocked":
        if status.path in scope:
            raise ValueError(f"G14 BLOCKED cited a path inside the turn scope: {status.path}")
        return

    intent_files = data.get("intent_files")
    check_worktree = data.get("check_worktree", False)
    changed = {row[3:] for row in git._paths(git._status(root))} if intent_files is not None or check_worktree else set()
    if intent_files is not None:
        if outside := changed - scope:
            raise ValueError("Only in-scope unit test files may change: " + ", ".join(sorted(outside)))
        if missing := [path for path in intent_files if not (root / path).is_file()]:
            raise ValueError("Missing intent files: " + ", ".join(missing))
        packets.parse_test_first(answer, intent_files=intent_files, changed_tests=changed)
        return

    locks = data.get("locked_tests", {})
    edits = git.locked_test_edits(root, locks, changed | set(data.get("required_locked_tests", ())))
    outside = data.get("outside_files") or sorted(changed - scope - edits.keys())
    if outside or any(line.strip() == "## Out of scope" for line in answer.splitlines()):
        packets.parse_out_of_scope(answer, files=outside or None)
    disputes = packets.parse_test_disputes(answer)
    for path, (_, blob) in edits.items():
        if not blob:
            raise ValueError(f"{path}: Keep the locked test as a regular file")
        if path not in disputes:
            raise ValueError(f"{path}: No Test disputes row for the locked test")
    packets.parse_product_fixes(answer, data.get("units"))
    packets.parse_rejected_findings(answer, data.get("findings", ()))


def main(root: Path, data_ref: str, argv: list[str]) -> int:
    utf8_console()
    parser = argparse.ArgumentParser(prog="turn_check.py", description="Check a draft Phase 4 answer.")
    parser.add_argument("answer", choices=["-"], help="read the answer from standard input")
    parser.parse_args(argv)
    try:
        data = json.loads((root / data_ref).read_bytes())
        answer = sys.stdin.buffer.read().decode("utf-8")
    except (OSError, ValueError) as exc:
        print(f"Cannot read the turn-check inputs: {exc}")
        return 2
    try:
        check(root, data, answer)
    except ValueError as exc:
        print(f"Fix the draft answer and run the check again: {exc}")
        return 1
    except (OSError, git._GitError) as exc:
        print(f"Cannot check the worktree: {exc}")
        return 2
    print("OK: the Harness answer checks pass.")
    return 0
