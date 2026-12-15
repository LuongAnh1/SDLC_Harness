"""Kiểm vùng được phép sửa trong file test đang khóa cho finding.

Khi nhiều case dùng chung một spec, workflow cần phân biệt thay đổi trong case
được giao với sửa đổi ảnh hưởng các case khác. Công cụ Node đối chiếu hai bản nguồn.

    `targets` lấy file và dòng → `verify` so với bản gốc
        → `assess` thu diff và lý do cho phần sửa chung → `relocate` cập nhật selector

Vùng sửa không hợp lệ sinh lỗi hoặc phản hồi cho agent. Phần sửa chung có giải
trình vẫn cần reviewer xét. Bằng chứng của lần chạy trước giữ selector gốc."""
import difflib
import hashlib
import json
import subprocess

from ... import ASSETS
from ....agents.execution.findings import finding_case_name, finding_selectors
from ....agents.execution.scope import parse_out_of_scope
from ..engine import merge_queue as git


def targets(findings):
    paths = {}
    for item in findings:
        selected = item.get("review_tests", ())
        if item.get("dispute_decision") is None and item.get("coverage_evidence"):
            selected = [finding_case_name(c) for c in finding_selectors(item)]
        for case in finding_selectors(item):
            if finding_case_name(case) in selected:
                paths.setdefault(case["path"], set()).add(case["line"])
    return paths


class RegionError(ValueError):
    def __init__(self, path, message):
        super().__init__(f"{path}: {message}")
        self.path = path


def verify(root, base, targets, *, regions=None):
    changed = set()
    removed = set()
    moved = {}
    for path, lines in targets.items():
        file = root / path
        if file.resolve() != file:
            raise RegionError(path, "Restore the regular file in the worktree")
        before = git._git(root, "show", f"{base}:{path}").stdout.decode("utf-8").replace("\r\n", "\n")
        contents = file.read_bytes() if file.exists() else b""
        after = contents.decode("utf-8").replace("\r\n", "\n")
        if before == after:
            continue
        if lines == {None}:
            changed.add(path)
            if not file.exists():
                removed.add(path)
            continue
        if None in lines:
            raise ValueError(f"Overlapping authorized selectors for {path}")

        def compare(review):
            return subprocess.run(["node", str(ASSETS / "hoc_finding_edits.cjs")], cwd=root, encoding="utf-8",
                                  input=json.dumps(dict(path=path, lines=sorted(lines), before=before, after=after,
                                                        review=review)), capture_output=True, timeout=30)

        proc = compare(False)
        if proc.returncode and regions is not None and file.is_file():
            proc = compare(True)
        if proc.returncode:
            reason = next((s for s in proc.stderr.splitlines() if s.startswith("Error:")), proc.stderr[:900])
            raise RegionError(path, f"Keep other cases and surrounding source intact. {reason}")
        result = json.loads(proc.stdout)
        if "oldView" in result:
            diff = "".join(difflib.unified_diff(result["oldView"].splitlines(keepends=True),
                                                result["newView"].splitlines(keepends=True),
                                                fromfile="before/" + path, tofile="after/" + path))
            if diff:
                regions[path] = {"diff": diff, "sha256": hashlib.sha256(contents).hexdigest()}
        changed.update(f"{path}:{line}" for line in result["changed"])
        removed.update(f"{path}:{line}" for line in result["removed"])
        if result["moved"]:
            moved[path] = result["moved"]
    return changed, removed, moved


def assess(root, base, targets, answer):
    regions, feedback = {}, {}
    try:
        result = verify(root, base, targets, regions=regions)
    except RegionError as exc:
        return None, regions, {exc.path: str(exc)}
    if regions:
        try:
            reasons = parse_out_of_scope(answer)
        except ValueError:
            reasons = {}
        for path, edit in regions.items():
            if not reasons.get(path):
                feedback[path] = ("Restore these shared-source edits or explain each retained edit and its finding "
                                  "in this file's Out of scope row.\n" + edit["diff"])
    return result, regions, feedback


def relocate(row, moved):
    """Project saved selectors onto an accepted revision, keeping the original evidence intact."""
    cases = finding_selectors(row)
    if not any(str(c["line"]) in moved.get(c["path"], {}) for c in cases):
        return row
    cases = [{**c, "line": moved.get(c["path"], {}).get(str(c["line"]), c["line"])} for c in cases]
    return {**row, **cases[0], "test": "; ".join(map(finding_case_name, cases)),
            **({"selectors": cases} if "selectors" in row else {})}
