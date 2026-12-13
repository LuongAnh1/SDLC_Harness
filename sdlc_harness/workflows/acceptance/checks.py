"""Đọc các check nghiệm thu và bảng review theo hợp đồng Markdown.

Mỗi check cần một kết quả quan sát được và liên kết về AC đã duyệt. Phần bổ sung
ghi các quyết định còn thiếu để các bước viết test và adapter cùng dùng.

    `parse_check_draft` → `parse_checks` và `parse_addendum`
    Bản sửa → `append_only` và `check_appended_decisions` đối chiếu quyết định
    Bảng chấm → `parse_review`, `parse_test_review` hoặc `parse_baseline_review`

Parser kiểm ID, độ phủ và cấu trúc bảng. Reviewer chịu trách nhiệm đánh giá nội
dung check và cách phân loại lỗi."""

from collections.abc import Collection
import re

from ...agents.execution.qa_packets import _cells, find_table

AC_ID = re.compile(r"AC-[1-9]\d*")
_CHECK_ID = r"(?P<ac_id>AC-[1-9]\d*)\.[1-9]\d*"
_ROW = re.compile(
    rf"(?P<id>{_CHECK_ID})\s+\[(?P<layer>api|web|data)\]\s*(?P<timing>\[timing\])?\s*"
    r"Given\s+(?P<given>.+?)\s*;\s*When\s+(?P<when>.+?)\s*;\s*Then\s+(?P<then>.+)",
)
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_ALLOWED = re.compile(r"\s*;?\s+Allowed:\s*")
_DECISION = re.compile(r"(Q-[1-9]\d*)\s+\(agent decision,\s*acceptance\)")


def parse_checks(md: str, ac_ids: Collection[str]) -> list[dict[str, object]]:
    """Parse one observable outcome per check and require coverage of every approved AC."""
    expected = set(ac_ids)
    rows, seen, covered = [], set(), set()
    for raw in md.splitlines():
        line = _BULLET.sub("", raw.strip())
        line = re.sub(r"^(?:\*\*|`)(AC-\d+\.\d+)(?:\*\*|`)", r"\1", line)
        if line.startswith("Allowed:"):
            if not rows or rows[-1]["allowed"]:
                raise ValueError("Allowed must belong to a single check")
            rows[-1]["allowed"] = _outcomes(line.removeprefix("Allowed:"))
            continue
        if not re.match(r"^AC[-–]|^\S+\s+\[[^]]+\].*\bGiven\b", line):
            continue
        check, *allowed = _ALLOWED.split(line, maxsplit=1)
        match = _ROW.fullmatch(check.rstrip())
        if not match:
            raise ValueError(f"Invalid check: {line[:140]} ({_why_invalid(check)})")
        row = match.groupdict()
        ac_id = row["ac_id"]
        if ac_id not in expected or row["id"] in seen:
            raise ValueError(f"Unknown AC or duplicate check: {row['id']}")
        for part in ("given", "when", "then"):
            row[part] = row[part].strip()
            if not row[part]:
                raise ValueError(f"{row['id']} has an empty {part.title()}")
        seen.add(row["id"])
        covered.add(ac_id)
        rows.append({**row, "timing": row["timing"] is not None,
                     "allowed": _outcomes(allowed[0]) if allowed else []})
    if expected - covered:
        raise ValueError("Missing checks for " + ", ".join(sorted(expected - covered)))
    if not rows:
        raise ValueError("Expected at least one check")
    return rows


def _why_invalid(check: str) -> str:
    # r5 P4: a bare "Invalid check" sent the agent into the Harness source to learn the rule.
    form = "expected `AC-n.k [api|web|data] [timing] Given ...; When ...; Then ...`, Allowed: after Then"
    if not re.match(rf"{_CHECK_ID}\s+\[(?:api|web|data)\]", check):
        return "it must start with the check ID and one layer tag, such as `AC-3.2 [api]`; " + form
    missing = [word for word, pattern in (("Given", r"\bGiven\s"), ("When", r";\s*When\s"), ("Then", r";\s*Then\s"))
               if not re.search(pattern, check)]
    if missing:
        return "missing " + ", ".join(missing) + " (Given, When and Then are separated by semicolons); " + form
    return form


def _outcomes(text: str) -> list[str]:
    choices = [value.strip().replace(r"\|", "|") for value in re.split(r"(?<!\\)\|", text)]
    if len(choices) < 2 or not all(choices) or len(set(choices)) != len(choices):
        raise ValueError("Allowed needs at least two distinct outcomes separated by |")
    return choices


def parse_addendum(md: str, check_ids: Collection[str] | None) -> list[dict[str, str]]:
    rows, seen = [], set()
    for raw in md.splitlines():
        line = _BULLET.sub("", raw.strip()).strip("|").strip()
        if not line or line.startswith(("#", "```")):
            continue
        cells = [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", line)]
        if len(cells) == 5 and (all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)
                                or [cell.casefold() for cell in cells[1:]] == ["check", "ambiguity", "decision", "why"]):
            continue
        marker = _DECISION.fullmatch(cells[0].replace("`", "").replace("**", ""))
        if len(cells) != 5 or not marker or not all(cells):
            raise ValueError(f"Invalid addendum row: {line[:140]}")
        check, ambiguity, decision, why = cells[1:]
        check = check.strip("`")
        if marker[1] in seen or (check_ids is not None and check not in check_ids):
            raise ValueError(f"Duplicate decision or unknown check: {marker[1]}, {check}")
        seen.add(marker[1])
        rows.append({"id": marker[1], "check": check, "ambiguity": ambiguity, "decision": decision, "why": why})
    return rows


ADDENDUM_APPEND_ERROR = "addendum.md is append-only; restore the earlier bytes and append new rows"


def append_only(addendum: bytes, previous: bytes) -> bool:
    return addendum.startswith(previous) and (
        not previous or previous.endswith(b"\n") or addendum == previous
        or addendum[len(previous):].startswith((b"\n", b"\r\n"))
    )


def parse_check_draft(raw: bytes, addendum: bytes, previous: bytes, ac_ids: Collection[str]):
    errors = []
    ids, checks, decisions = None, [], []
    try:
        checks = parse_checks(raw.decode("utf-8"), ac_ids)
        ids = {row["id"] for row in checks}
    except ValueError as exc:
        errors.append(f"checks.md: {exc}")
    if not append_only(addendum, previous):
        errors.append(ADDENDUM_APPEND_ERROR)
    try:
        decisions = parse_addendum(addendum.decode("utf-8"), ids)
    except ValueError as exc:
        errors.append(f"addendum.md: {exc}")
    if errors:
        raise ValueError("\n".join(errors))
    return checks, decisions


def check_appended_decisions(addendum: bytes, previous: bytes, checks: Collection[str], expected: Collection[str]):
    if not append_only(addendum, previous):
        raise ValueError(ADDENDUM_APPEND_ERROR)
    earlier = parse_addendum(previous.decode("utf-8"), checks)
    decisions = parse_addendum(addendum.decode("utf-8"), checks)
    added = [row["check"] for row in decisions[len(earlier):]]
    if decisions[:len(earlier)] != earlier or set(added) != set(expected) or len(added) != len(expected):
        raise ValueError("Expected one new acceptance decision per ambiguous check")


def parse_review(answer: str, check_ids: Collection[str], ac_ids: Collection[str]) -> list[dict[str, str]]:
    headers = [tuple(cell.casefold() for cell in (_cells(line) or ())) for line in answer.splitlines()]
    if headers.count(("check", "verdict", "problem")) != 1 or headers.count(("ac", "missing outcome")) != 1:
        raise ValueError("Expected exactly one verdict table and one missing outcomes table")
    findings = _verdicts(answer, check_ids, "faithful", {"faithful", "adds", "drops", "wrong_layer"})
    for ac, missing in find_table(answer, ("AC", "Missing outcome")):
        ac = ac.strip("`")
        if ac not in ac_ids:
            raise ValueError(f"Unknown AC in missing outcomes: {ac!r}")
        findings.append({"ac_id": ac, "verdict": "drops", "problem": missing})
    return findings


def parse_test_review(answer: str, check_ids: Collection[str]) -> list[dict[str, str]]:
    count = sum(tuple(cell.casefold() for cell in (_cells(line) or ())) == ("check", "verdict", "problem")
                for line in answer.splitlines())
    if count != 1:
        raise ValueError("Expected exactly one test verdict table")
    return _verdicts(answer, check_ids, "tested", {"tested", "weak", "over_specified", "missing"})


def parse_action_review(answer: str, actions: Collection[str]) -> list[dict[str, str]]:
    return _verdicts(answer, actions, "honest", {"honest", "invents", "wrong_mapping"}, first="Action")


def parse_baseline_review(answer: str, checks: Collection[str]) -> list[dict[str, str]]:
    return _verdicts(answer, checks, "already_holds_ok", {"already_holds_ok", "too_weak"})


def parse_triage(answer: str, checks: Collection[str], units: Collection[str]) -> list[dict[str, str]]:
    header = ("Check", "Verdict", "Problem", "Unit")
    wanted = tuple(cell.casefold() for cell in header)
    if sum(tuple(cell.casefold() for cell in (_cells(line) or ())) == wanted for line in answer.splitlines()) != 1:
        raise ValueError("Expected one acceptance triage table")
    rows, seen = [], set()
    for check, verdict, problem, unit in find_table(answer, header, allow_empty_cells=True):
        check, unit = check.strip("`"), unit.strip("`")
        if check not in checks or check in seen or not problem or verdict not in {"adapter", "test", "product", "ambiguous"}:
            raise ValueError(f"Invalid acceptance triage for {check!r}")
        if (verdict == "product" and unit not in units) or (verdict != "product" and unit not in {"", "-"}):
            raise ValueError(f"Invalid product owner for {check!r}")
        rows.append({"check": check, "verdict": verdict, "problem": problem, "unit": unit})
        seen.add(check)
    if seen != set(checks) or not rows:
        raise ValueError("Triage requires exactly one verdict per open check")
    return rows


def parse_decision_review(answer: str, checks: Collection[str]) -> list[dict[str, str]]:
    return _verdicts(answer, checks, "faithful", {"faithful", "wrong"})


def _verdicts(answer: str, check_ids: Collection[str], passed: str, allowed: set[str], *, first="Check") -> list[dict[str, str]]:
    header = (first, "Verdict", "Problem")
    wanted = tuple(cell.casefold() for cell in header)
    if sum(tuple(cell.casefold() for cell in (_cells(line) or ())) == wanted for line in answer.splitlines()) != 1:
        raise ValueError(f"Expected exactly one {first} verdict table")
    verdicts = find_table(answer, header, allow_empty_cells=True)
    seen, findings = set(), []
    for check, verdict, problem in verdicts:
        check = check.strip("`")
        if check not in check_ids or check in seen or verdict not in allowed or (verdict != passed and not problem):
            raise ValueError(f"Invalid reviewer verdict for {check!r}")
        seen.add(check)
        if verdict != passed:
            findings.append({first.lower(): check, "verdict": verdict, "problem": problem})
    if seen != set(check_ids):
        raise ValueError(f"Reviewer must give exactly one verdict per {first.lower()}")
    return findings
