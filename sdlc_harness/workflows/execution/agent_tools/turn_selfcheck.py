"""Cho agent Phase 4 kiểm bản nháp câu trả lời ngay trong worktree.

Workflow đặt ngữ cảnh và lệnh tự kiểm trước mỗi lượt. Agent có thể kiểm giao thức
kết thúc, phạm vi sửa, test đã khóa hoặc bảng đối chiếu finding theo nhiệm vụ được giao.

    `stage` → ghi `turn_check.json` và `turn_check.py`
        → `main` đọc bản nháp → `check` gọi parser tương ứng

Lệnh báo lỗi để agent sửa trong cùng lượt. Gate của workflow vẫn kiểm lại kết quả
và thay đổi thực tế trước khi nhận commit."""

import argparse
import json
from pathlib import Path
import sys

from ....agents.execution.answers import parse_turn_end
from ....agents.execution.findings import parse_product_fixes, parse_rejected_findings
from ....agents.execution.review import parse_dispute_review, parse_finding_recheck
from ....agents.execution.scope import parse_out_of_scope
from ....agents.execution.turn import parse_test_disputes, parse_test_first
from ..engine import merge_queue as git
from ....core.console import utf8_console
from . import finding_edits as hoc_finding_edits


def stage(worktrees, agent, **context) -> str:
    """Put the command and the assigned IDs in this turn's ignored worktree files."""
    data_ref = worktrees.stage_local_file(agent, name="turn_check.json", text=json.dumps(context, ensure_ascii=False))
    source = str(Path(__file__).resolve().parents[4])
    script = (
        "import sys\nfrom pathlib import Path\nsys.dont_write_bytecode = True\n"
        f"sys.path.insert(0, {source!r})\n"
        "from sdlc_harness.workflows.execution.agent_tools.turn_selfcheck import main\n"
        f"raise SystemExit(main(Path(__file__).resolve().parents[2], {data_ref!r}, sys.argv[1:]))\n"
    )
    script_ref = worktrees.stage_local_file(agent, name="turn_check.py", text=script)
    command = f"python -B {script_ref} -"
    draft = "complete verdict table" if "recheck_findings" in context or "dispute_context" in context else "complete draft (including its last line)"
    return (
        "\n\n## Check your draft answer\n\n"
        + (f"Run `python -B {script_ref} --regions` to inspect shared-spec edits and protected cases. "
           "You can edit the file or explain the displayed diff before submitting. An explained diff still needs "
           "scope review.\n" if context.get("region_targets") else "")
        + f"Before replying, pipe your {draft} to `{command}`. "
        "Fix the reported error and repeat until it prints OK, then submit that same answer. "
        "For PowerShell, for example:\n\n"
        f"```powershell\n@'\n<your complete draft answer>\n'@ | {command}\n```\n"
    )


def check(root: Path, data: dict, answer: str) -> None:
    if "dispute_context" in data:
        parse_dispute_review(answer, data["dispute_context"])
        return
    if "recheck_findings" in data:
        parse_finding_recheck(answer, data["recheck_findings"])
        return

    scope = set(data["scope"])
    status = parse_turn_end(answer)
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
        parse_test_first(answer, intent_files=intent_files, changed_tests=changed)
        return

    locks = data.get("locked_tests", {})
    edits = git.locked_test_edits(root, locks, changed | set(data.get("required_locked_tests", ())))
    outside = data.get("outside_files") or sorted(changed - scope - edits.keys())
    if data.get("region_targets"):
        _, regions, feedback = hoc_finding_edits.assess(root, data["region_base"],
                                                       {p: set(lines) for p, lines in data["region_targets"].items()}, answer)
        if feedback:
            raise ValueError("\n".join(f"{p}: {message}" for p, message in feedback.items()))
        if regions:
            print("Shared edits with writer explanations, pending scope review: " + ", ".join(regions))
    if outside or any(line.strip() == "## Out of scope" for line in answer.splitlines()):
        parse_out_of_scope(answer, files=outside or None)
    disputes = parse_test_disputes(answer)
    for path, (_, blob) in edits.items():
        if not blob:
            raise ValueError(f"{path}: Keep the locked test as a regular file")
        if path not in disputes:
            raise ValueError(f"{path}: No Test disputes row for the locked test")
    parse_product_fixes(answer, data.get("units"))
    parse_rejected_findings(answer, data.get("findings", ()))


def main(root: Path, data_ref: str, argv: list[str]) -> int:
    utf8_console()
    parser = argparse.ArgumentParser(prog="turn_check.py", description="Check a draft Phase 4 answer.")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("answer", nargs="?", choices=["-"], help="read the answer from standard input")
    inputs.add_argument("--regions", action="store_true", help="inspect shared finding test edits in this worktree")
    args = parser.parse_args(argv)
    try:
        data = json.loads((root / data_ref).read_bytes())
        if not args.regions:
            answer = sys.stdin.buffer.read().decode("utf-8")
    except (OSError, ValueError) as exc:
        print(f"Cannot read the turn-check inputs: {exc}")
        return 2
    try:
        if args.regions:
            if not data.get("region_targets"):
                parser.error("This turn has no shared finding tests assigned")
            regions = {}
            hoc_finding_edits.verify(root, data["region_base"], {p: set(lines) for p, lines in data["region_targets"].items()},
                                     regions=regions)
            for path, edit in regions.items():
                print(f"{path} requires an Out of scope reason and scope review:\n{edit['diff']}")
            if not regions:
                print("OK: no shared edits require a scope review.")
            return 0
        check(root, data, answer)
    except ValueError as exc:
        print(f"Check failed: {exc}")
        return 1
    except (OSError, git._GitError) as exc:
        print(f"Cannot check the worktree: {exc}")
        return 2
    print("OK: the Harness answer checks pass.")
    return 0
