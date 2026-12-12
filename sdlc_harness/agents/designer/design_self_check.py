"""Designer self-check (owner 2026-12-03, r5 P9): the Harness's own Design frame checks, run by the Designer in its
session before it answers, so a frame or response-file slip is fixed in the same turn instead of costing a fix turn.

The flow stages a small script next to the design (docs/sdlc-local) that calls `main` with the worktree root and the
staged JSON input (requirement trace, route inventory and, in a revision, the findings and the design before it)."""

from __future__ import annotations

import json
from pathlib import Path

from ...core.console import utf8_console
from . import design_trace_v1 as dt

SCRIPT = (
    "import sys\nfrom pathlib import Path\nsys.path.insert(0, {source!r})\n"
    "from sdlc_harness.agents.designer.design_self_check import main\n"
    "raise SystemExit(main(Path(__file__).resolve().parents[2], {input_ref!r}, sys.argv[1:]))\n"
)


def script(input_ref: str) -> str:
    return SCRIPT.format(source=str(Path(__file__).resolve().parents[3]), input_ref=input_ref)


def issues(root: Path, data: dict, design: str, response: str | None) -> list[str]:
    def exists(ref: str) -> bool:  # Same rule as the worker's repo_file_checker.
        path = (root / ref.strip().strip("/")).resolve()
        return path != root and path.is_relative_to(root) and path.exists()

    found = dt.frame_issues(design, data["trace"], data["routes"], exists)
    findings = data.get("findings") or []
    if findings:
        if response is None:
            found.append("Pass the response file too: python <this script> <design.md> <response.md>.")
        else:
            answered = dt.responses(response)
            found.extend(f"{f}: not assigned to this revision." for f in answered if f not in findings)
            for finding in findings:
                if finding not in answered:
                    found.append(f"{finding}: no response line. Write `- {finding}: fixed - <what changed, naming the "
                                 f"U-n/DD-n/Q-n>` or `- {finding}: rejected - <why, with evidence>`.")
                elif answered[finding][0] == "rejected" and not answered[finding][1]:
                    found.append(f"{finding}: rejected without a reason after `rejected -`.")
        if data.get("before"):
            scope = dt.rereview_scope(data["before"], design, "", "", dt.scenarios(data["trace"]), [])
            found += scope["decision_issues"]
    return found


def main(root: Path, input_ref: str, argv: list[str]) -> int:
    utf8_console()
    root = root.resolve()
    if not 1 <= len(argv) <= 2:
        print("Usage: python <this script> <design.md> [<response.md>]")
        return 2
    try:
        data = json.loads((root / input_ref).read_text(encoding="utf-8"))
        design = (root / argv[0]).read_text(encoding="utf-8")
        response = (root / argv[1]).read_text(encoding="utf-8") if len(argv) == 2 else None
    except (OSError, ValueError) as exc:
        print(f"Cannot read an input: {exc}")
        return 2
    found = issues(root, data, design, response)
    if not found:
        print("OK: the Harness frame check passes.")
        return 0
    print(f"{len(found)} frame issue(s); fix each, run this check again, and answer only when it prints OK:")
    print("\n".join(f"- {issue}" for issue in found))
    return 1
