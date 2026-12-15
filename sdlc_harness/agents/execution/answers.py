"""Đọc phần kết lượt, bảng Markdown và đường dẫn trong câu trả lời của agent.

    `parse_turn_end` → đọc trạng thái kết lượt hoặc lý do bị chặn
    `path_table` → `table_rows` → `unique_rows` để kiểm từng dòng theo khóa
    `plain_cell_path` đọc đường dẫn từ ô chứa chữ, dấu nháy hoặc liên kết

Các vai dùng chung quy tắc đọc bảng. Câu trả lời sai cấu trúc được báo lỗi."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class TurnEnd:
    status: str
    path: str | None = None
    reason: str | None = None


def is_repo_path(path: str) -> bool:
    return not set(path.casefold().split("/")) & {"", ".", "..", ".git"} and not re.search(
        r"[\\:\x00-\x1f\x7f-\x9f]", path
    )


def answer_lines(answer: str) -> list[str]:
    lines = [line.removesuffix("\r") for line in answer.split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def parse_turn_end(answer: str) -> TurnEnd:
    """Parse the last non-empty line. The caller checks that a BLOCKED path is outside scope."""

    lines = answer_lines(answer)
    line = lines[-1] if lines else ""
    if line == "DONE":
        return TurnEnd("done")
    blocked = re.fullmatch(r'BLOCKED: (?:"([^"]+)"|([^\s"]+)) +(\S.*)', line)
    if blocked:
        path = blocked[1] or blocked[2]
        if is_repo_path(path):
            return TurnEnd("blocked", path, blocked[3])
    raise ValueError("Turn protocol error: expected DONE or BLOCKED: <repo-relative file> <why>")


def table_rows(lines: Sequence[str], header: tuple[str, ...], *, allow_empty_cells=False) -> list[tuple[str, ...]]:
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
        if len(values) != len(header) - 1 or (not allow_empty_cells and not all(values)) or not is_repo_path(path):
            raise ValueError(f"Invalid or duplicate {header[0]} row for {path!r}")
    return rows[2:]


def unique_rows(rows: list[tuple[str, ...]], label: str) -> dict[str, tuple[str, ...]]:
    result = {}
    for key, *values in rows:
        if key in result:
            raise ValueError(f"Invalid or duplicate {label} row for {key!r}")
        result[key] = tuple(values)
    return result


def path_table(lines: Sequence[str], header: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    return unique_rows(table_rows(lines, header), header[0])


def optional_turn_table(answer: str, title: str, header: tuple[str, ...], *, allow_empty_cells=False) -> list[tuple[str, ...]]:
    parse_turn_end(answer)
    lines = answer_lines(answer)[:-1]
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
    return table_rows(section[start:stop], header, allow_empty_cells=allow_empty_cells)


_MD_LINK = re.compile(r"^\[[^\]]*\]\(<?([^)>]+)>?\)$")


def _unwrap_path_cell(cell: str) -> str:
    """The first cell of every H-OC table without backticks, quotes or a Markdown link around it. Other whitespace
    stays, so a control character is still rejected (r4 2026-12-03: agent-3 wrote `smoke.ts` in backticks in its Out of
    scope table twice and the run stopped; the turn packets themselves list paths in backticks)."""

    text = cell.strip(" ")
    unwrapped = text.strip("`\"'")
    link = _MD_LINK.match(unwrapped)
    return link.group(1) if link else unwrapped


def plain_cell_path(cell: str) -> str:
    """A path cell as agents write it: bare, in backticks or quotes, or as a Markdown link to the file."""

    text = cell.strip().strip("`\"'").strip()
    link = _MD_LINK.match(text)
    return (link.group(1) if link else text).strip().strip("`").strip()
