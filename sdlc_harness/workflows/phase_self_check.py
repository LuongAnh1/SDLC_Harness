"""Sinh lệnh tự kiểm để agent Phase 1–3 phát hiện lỗi ngay trong lượt viết.

Workflow truyền hàm kiểm và dữ liệu của lượt. Với Codex, script được đặt trong
worktree cạnh đầu ra mà agent cần kiểm.

    `instruction` → ghi dữ liệu và script → agent chạy `run`
        → đọc đầu ra đã giao → gọi hàm kiểm → in lỗi hoặc `OK`

Lệnh chỉ đọc đầu vào đã định trong `docs/sdlc-local`. Mã thoát 1 báo lỗi hợp
đồng, mã 2 báo lỗi đọc dữ liệu. Workflow quyết định khi nào được đi tiếp."""

from collections.abc import Callable
import json
from pathlib import Path

from ..core.console import utf8_console
from ..llm.phase_worker import CodexPhaseWorker

Checker = Callable[[str, dict, Callable[[str], bool]], list[str]]


def instruction(worker, label: str, output_ref: str, checker: Checker, data: dict) -> str:
    if not isinstance(worker, CodexPhaseWorker):
        return ""

    input_ref = worker.stage(label, ".json", json.dumps(data, ensure_ascii=False))
    source = str(Path(__file__).resolve().parents[2])
    script = (
        "import sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {source!r})\n"
        "from sdlc_harness.workflows.phase_self_check import run\n"
        f"from {checker.__module__} import {checker.__name__}\n"
        f"raise SystemExit(run(Path(__file__).resolve().parents[2], {input_ref!r}, {output_ref!r}, {checker.__name__}))\n"
    )
    script_ref = worker.stage(label, ".py", script)
    return (
        f"\n\nAfter writing {output_ref}, run `python -B {script_ref}` from the worktree root. "
        "Fix the reported issues and rerun the check before replying. Reply only when it prints OK."
    )


def run(root: Path, input_ref: str, output_ref: str, checker: Checker) -> int:
    utf8_console()

    def read(ref: str) -> str:
        path = root / ref
        if path.resolve() != path or not path.is_relative_to(root / "docs/sdlc-local"):
            raise ValueError(f"{ref} is outside the assigned output directory.")
        return path.read_bytes().decode("utf-8")

    def repo_file_exists(ref: str) -> bool:
        # Match the worker's check for cited repository files and directories.
        path = (root / ref.strip().strip("/")).resolve()
        return path != root and path.is_relative_to(root) and path.exists()

    try:
        data = json.loads(read(input_ref))
        output = read(output_ref)
    except (OSError, ValueError) as exc:
        print(f"Cannot read the self-check inputs: {exc}")
        return 2

    issues = checker(output, data, repo_file_exists)
    if issues:
        print("The Harness check found these issues:")
        print("\n".join(f"- {issue}" for issue in issues))
        return 1
    print("OK: the Harness check passes.")
    return 0
