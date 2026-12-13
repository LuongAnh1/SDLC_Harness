"""Soạn nhiệm vụ QA và kiểm kết quả theo từng kịch bản, tiêu chí nghiệm thu và bước chạy.

Vai `qa` ghi spec và bằng chứng cho từng `SC-n`. Vai `reviewer-qa` đọc bằng chứng
để chấm từng cặp kịch bản và `AC-n`. Luồng nghiệm thu dùng bảng verdict tương ứng.

    `qa_packet` → `parse_qa_answer` kiểm spec, trạng thái và phạm vi kịch bản
    `review_packet` → `parse_qa_review` đối chiếu cặp SC/AC và các bước
    `acceptance_review_packet` → `parse_acceptance_review` đối chiếu bằng chứng nghiệm thu

Thiếu dòng, trùng ID hoặc trích bước không có trong bằng chứng đều bị từ chối.
Reviewer dựa vào Requirement để phân biệt lỗi sản phẩm với sai khác so với Design."""

from __future__ import annotations

import json
import re

from .packets import _unique_rows, parse_turn_end

LAYERS = ("web", "api", "data")
JOURNEY = re.compile(r"tests/qa/sc-([1-9][0-9]*)\.qa\.ts")
QA_CONFIG = "docs/sdlc-local/qa/playwright.qa.config.ts"
QA_LOCAL = "docs/sdlc-local/qa"
# The SQ gates as a tool the agent runs before it answers (owner 2026-11-29: parallel sessions cannot learn the gate
# rules from each other, so every machine check is a tool in the session; workflows/execution/qa/self_check.py).
QA_SELF_CHECK = "docs/sdlc-local/qa/self_check.py"


def qa_output(role: str) -> str:
    """The Playwright output directory of one QA role: parallel groups shared `test-results/hoc-qa` and every run wiped
    the others' results (r4 SQ epoch 3, 2026-11-29: qa-g5 lost SC-11's output to qa-g1's run)."""

    return f"test-results/hoc-qa-{role}"


def answer_draft(role: str) -> str:
    """Where a QA role writes its draft answer for the self-check (ignored by Git, allowed by QA1)."""

    return f"{QA_LOCAL}/answer-{role}.md"
# Must equal `deny` in workflows/assets/hoc_qa_source.cjs (tests compare them).
QA_DENIED_NAMES = ("require", "eval", "Function", "process", "module", "global", "globalThis", "Deno", "Bun")
QA_RESULT = ("SC", "Spec", "Status", "Evidence")
# design_deviation (owner 2026-11-30, U-24/F-1): the product differs from the Design but still meets the AC; it is
# listed for the owner and never routed as a product fix (a unit owner may still follow the Design).
QA_STATUSES = ("pass", "product_defect", "design_deviation", "not_observable")
# Requirement over Design (owner 2026-11-30: epoch-4 qa-g5 spent its turn deciding whether U-24's 400 or the Design's
# 200 was right). The same order the Validator and the coding agents already follow.
REQUIREMENT_FIRST = (
    "The ACs (the Requirement) are what must hold; the Design excerpt only explains how the product was meant to do "
    "it. Judge against the ACs: a product that misses an AC is product_defect; a product that meets the AC but differs "
    "from the Design is design_deviation (cite the Design ID and the AC). Never spend the turn deciding whether the "
    "Requirement or the Design is right: the Requirement always wins."
)
QA_VERDICTS = ("satisfied", "not_satisfied", "weak_evidence")
# The reviewer's own words for the same order (owner 2026-11-30: r4 epoch 4 reviewers g1 and g2 took the QA writers'
# "product_defect" from REQUIREMENT_FIRST as a verdict, twice, and stopped the run).
REVIEW_REQUIREMENT_FIRST = (
    "The ACs (the Requirement) are what must hold; the Design excerpt only explains how the product was meant to do "
    "it, and the Requirement always wins. Verdict is exactly one of satisfied, not_satisfied or weak_evidence: an AC "
    "the product misses is not_satisfied, an AC the evidence does not prove is weak_evidence, and an AC the product "
    "meets is satisfied even where the product differs from the Design (a journey the QA agent marked "
    "design_deviation)."
)
# Owner 2026-11-30 (r4 epoch 4 SC-8, SC-12): an absence check passed on a page still loading or one the app had
# redirected away from, so the evidence showed another state than the one the AC is about.
WEB_END_STATE = (
    "In a web step, first assert the page is in the state the AC is about (its URL, and content that only shows once "
    "that page has loaded), then check what must be absent: a check that something is missing passes on a page that "
    "is still loading or that the app navigated away from."
)
QA_REVIEW = ("SC", "AC", "Verdict", "Steps", "Problem")
PRODUCT_FIXES = ("Unit", "Failing check", "Evidence")


class QaProtocolError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def spec_for(sc: str) -> str:
    return f"tests/qa/{sc.lower()}.qa.ts"


def _cells(line: str) -> list[str] | None:
    text = line.strip()
    if len(text) < 2 or not (text.startswith("|") and text.endswith("|")):
        return None
    return [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", text)[1:-1]]


def find_table(answer: str, header: tuple[str, ...], *, allow_empty_cells: bool = False) -> list[tuple[str, ...]]:
    """Rows of the first Markdown table whose header row is `header`, wherever it sits in the answer.

    Owner 2026-11-29: keep the answer frame light and normalise it mechanically. A missing `##` heading or a summary
    line around the table is not a protocol error (r4 SQ: three correct answers were rejected for exactly that); the
    table ends at the first line that is not a table row. Its own rows stay strict.
    """

    lines = answer.replace("\r\n", "\n").split("\n")
    wanted = [name.casefold() for name in header]
    for index, line in enumerate(lines):
        cells = _cells(line)
        if cells is None or [cell.casefold() for cell in cells] != wanted:
            continue
        separator = _cells(lines[index + 1]) if index + 1 < len(lines) else None
        if not separator or len(separator) != len(header) or not all(
            re.fullmatch(r":?-{3,}:?", cell) for cell in separator
        ):
            raise QaProtocolError("QA8", f"Expected a separator row under the {', '.join(header)} header")
        rows = []
        for row in lines[index + 2:]:
            cells = _cells(row)
            if cells is None:
                break
            if len(cells) != len(header) or (not allow_empty_cells and not all(cells)):
                raise QaProtocolError("QA8", f"Invalid {header[0]} table row: {row.strip()[:120]}")
            rows.append(tuple(cells))
        return rows
    return []


_LINK = re.compile(r"^\[[^\]]*\]\(<?([^)>]+)>?\)$")


def _spec_path(cell: str) -> str:
    """`tests/qa/...` from a bare path, an absolute path or a Markdown link to it (agents link files they wrote)."""

    text = cell.strip().strip("`")
    link = _LINK.match(text)
    if link:
        text = link.group(1).strip()
    text = text.replace("\\", "/")
    start = text.find("tests/qa/")
    return text[start:] if start >= 0 else text


def qa_packet(group, facts, command, *, role="qa", feedback=None) -> str:
    draft = answer_draft(role)
    lines = [
        "# QA journeys", "",
        f"Read the frozen SC packets at {facts}.", "Write only under tests/qa/ and use one file per SC.",
        *(f"- {sc} → {spec_for(sc)}" for sc in group),
        'Import only test, expect, qaStep, uniqueName and reseed from "../../docs/sdlc-local/qa/harness".',
        "await reseed() makes the Harness run the repository's seed again on your database; use it only for "
        "scenarios about loading the seed, never run a seed yourself.",
        "Start each test title with its SC ID followed by ' · '. Put every check inside qaStep(refs, layer, title, fn).",
        "Never use these names anywhere in a journey, not even as a local variable, property or key: "
        + ", ".join(QA_DENIED_NAMES) + ". Do not use test.step, test.info, test.extend, test.use or import().",
        f"Before you answer, write your answer (the tables below and DONE) to {draft} and run "
        f"python {QA_SELF_CHECK} {role} --answer {draft}. It runs the Harness's own gates on your group: changed "
        "files, imports and names, test titles, your journeys, every required AC/layer step, attachments and the "
        "answer table. Fix every issue it prints and run it again; answer only when it prints OK, with the same "
        "text as the draft.",
        REQUIREMENT_FIRST,
        # owner 2026-12-01: journeys that pinned API text and roles broke on every UI improvement in r4 SU
        "Assert what the AC requires. When an AC allows several outcomes, accept each of them. Do not assert text "
        "generated by the API or a library unless the AC names that text.",
        "Cover every condition and outcome each AC states, including its refusals and edge cases. "
        "related_acs lists other ACs served by the same units: your journeys must not contradict them. "
        "A web step cites exactly one AC. "
        "Cite approved ACs from that SC. Include a passing data step for each SC with data_required. "
        "The data_units field lists the units that require it. A data step may use an empty AC list.",
        "Use the api and db fixtures for API evidence and SELECT queries. Use the page fixture for web evidence.",
        "Evidence is captured per qaStep: an api step records every API response it makes, in call order; a web step "
        "records the page at the end of the step. Give each state an AC needs its own step.",
        WEB_END_STATE,
        "Create unique data with uniqueName and compare before and after. Use seed records only as defined in the seed.",
        f"Run your journeys with {command}.",
        "Return one row per listed SC. Status is pass, product_defect, design_deviation or not_observable.",
        "Use design_deviation when the product differs from the Design but still meets every AC: the journey proves the "
        "AC and passes, Evidence cites the Design ID (U-n or DD-n) and the AC that still holds, and no Product fixes row "
        "is needed for it.",
        "For not_observable, prefix Evidence with the exempt layers and a colon, e.g. 'web,api: no observable interface'.",
        "Spec may be empty only for not_observable. Include the Product fixes section only when product repairs are needed.",
        "", "## QA result", "| SC | Spec | Status | Evidence |", "| --- | --- | --- | --- |",
        "", "## Product fixes", "| Unit | Failing check | Evidence |", "| --- | --- | --- |",
        "", "End with DONE.",
    ]
    if feedback:
        lines += ["", "## Repair evidence", json.dumps(feedback, ensure_ascii=False, indent=2)]
    return "\n".join(lines)


def parse_qa_answer(answer, group, units):
    if parse_turn_end(answer).status != "done":
        raise QaProtocolError("QA8", "Expected DONE")
    try:
        rows = _unique_rows(find_table(answer, QA_RESULT, allow_empty_cells=True), "SC")
    except QaProtocolError:
        raise
    except ValueError as exc:
        raise QaProtocolError("QA8", str(exc)) from exc
    if not rows:
        raise QaProtocolError("QA8", "Missing a table with columns SC | Spec | Status | Evidence")
    if set(rows) != set(group):
        raise QaProtocolError("QA7", "Expected exactly one row for each requested SC")
    result = {}
    for sc, (raw_spec, status, evidence) in rows.items():
        spec = _spec_path(raw_spec) if raw_spec else ""
        if status not in QA_STATUSES or not evidence:
            raise QaProtocolError("QA8", f"Invalid status or missing evidence for {sc}")
        if status == "design_deviation" and not (re.search(r"\b(U|DD)-\d+\b", evidence)
                                                and re.search(r"\bAC-\d+\b", evidence)):
            raise QaProtocolError("QA8", f"{sc} design_deviation needs the Design ID (U-n or DD-n) and the AC that "
                                         "still holds in Evidence")
        if spec != spec_for(sc) and (spec or status != "not_observable"):
            raise QaProtocolError("QA3", f"Expected {spec_for(sc)} for {sc}")
        exempt = []
        if status == "not_observable":
            prefix, sep, why = evidence.partition(":")
            exempt = [layer.strip() for layer in prefix.split(",")]
            if not sep or not why.strip() or set(exempt) - set(LAYERS) or len(set(exempt)) != len(exempt):
                raise QaProtocolError("QA8", f"{sc} needs named exempt layers and a reason")
        result[sc] = {"spec": spec, "status": status, "evidence": evidence, "exempt": exempt}
    fixes = [{"unit": unit, "failing_check": check, "evidence": evidence}
             for unit, check, evidence in find_table(answer, PRODUCT_FIXES)]
    if {row["unit"] for row in fixes} - set(units):
        raise QaProtocolError("QA7", "Product fixes contain an unknown unit")
    return {"results": result, "product_fixes": fixes}


def review_check_name(role: str) -> str:
    """The file in QA_LOCAL with what the Harness checks a QA reviewer's table against (pairs, steps, exemptions)."""

    return f"review-check{role.removeprefix('reviewer-qa')}.json"


def review_packet(group, evidence_ref, facts_ref, journeys, finding_tests, role="reviewer-qa", again=None):
    """`again` ({"step", "head", "problems"}) marks a review of a group this session reviewed before: r4 epoch 5
    (owner 2026-11-30) reviewers g1 and g4 got the same packet in the same session after a repair and returned their
    earlier table word for word, without opening the new evidence, citing step IDs that had moved."""

    header = [] if again is None else [
        f"## Review again: {again['step']} at H {again['head'][:12]}",
        "The QA agent repaired its journeys after your last review in this session and the Harness ran every journey "
        "again: the evidence, the readable listing and the scenario files below are new, and step IDs may have moved. "
        "Your earlier table does not carry over. Re-read the current files and judge every SC and AC again; cite only "
        "step IDs of the current evidence.",
        "Your earlier problems, to check against the new evidence:",
        *(f"- {row['sc']} {row['ac']} {row['verdict']}: {row['problem']}" for row in again["problems"]),
        *([] if again["problems"] else ["- none (the group was repaired for another reason)"]),
        "",
    ]
    return "\n".join([
        "# Review QA evidence", "", *header, f"Review {facts_ref} and {evidence_ref} for {', '.join(group)}.",
        f"A readable listing of the same evidence (every step with its API calls and attachment paths) is "
        f"{evidence_ref.rsplit('.', 1)[0]}.md; read it instead of scripting the JSON.",
        "Open the evidence attachments and compare them against the approved ACs. Review any exemption reasons.",
        REVIEW_REQUIREMENT_FIRST,
        "An api step's response attachment lists every API response of that step in call order; a web step's "
        "screenshot, ARIA snapshot and URL show the page at the end of that step, and its frames show the page "
        "during the step. Each image shows its step ID in a bar above it: judge an image as evidence of that step.",
        "For an SC with data_required, use data_units to see why it requires a passing data step.",
        "Journey sources: " + ", ".join(journeys),
        "Related S5 finding tests: " + (", ".join(finding_tests) or "none"),
        "Return each requested SC and AC once. Cite comma-separated step IDs belonging to that SC.",
        "For satisfied, cite passing steps or explicitly accept a complete not_observable exemption in Problem.",
        "For not_satisfied or weak_evidence, state the problem.",
        # owner 2026-11-30: every machine-checkable part of a parallel agent's answer is a tool it runs itself
        f"Before you answer, pipe your table to python {QA_SELF_CHECK} {role} --review - (it reads standard input, "
        "since you cannot write files, and checks the table with the Harness's own reader: the columns, every SC and "
        "AC once, the verdict words, the cited steps). Fix what it prints and run it again; answer only when it prints "
        "OK, with the same table.",
        # r4 epoch 5: four reviewers found the here-string; one tried `python -c "import subprocess ..."` and G15 stopped
        # it (an inline script that starts a process). Show the form that works.
        "Run it as one PowerShell command with a here-string, the table between the two marker lines and the closing "
        "'@ at the start of its line:",
        "@'", "| SC | AC | Verdict | Steps | Problem |", "| --- | --- | --- | --- | --- |", "<your rows>",
        f"'@ | python {QA_SELF_CHECK} {role} --review -",
        "Never wrap it in python -c or another interpreter: the Harness stops inline scripts that start processes.",
        "", "| SC | AC | Verdict | Steps | Problem |", "| --- | --- | --- | --- | --- |",
    ])


def parse_qa_review(answer, pairs, steps, exemptions=()):
    rows = find_table(answer, QA_REVIEW, allow_empty_cells=True)
    if not rows:
        raise ValueError("Missing a table with columns SC | AC | Verdict | Steps | Problem")
    return _parse_review_rows(rows, pairs, steps, exemptions)


def acceptance_review_packet(checks, *, again=False):
    return "\n".join([
        *(["## Review again", "Re-read the current evidence. Step IDs and observations may have changed."] if again else []),
        "# Review acceptance evidence",
        "Read checks.md, addendum.md and review-evidence.json. Resolve attachment paths from its evidence_root.",
        REVIEW_REQUIREMENT_FIRST,
        "Judge every check independently. Verify the observable outcome from the evidence, including every timing trial.",
        "Web evidence shows the page and ARIA at the end of the step. API and data attachments show observed responses and rows.",
        "Return each requested check once. For satisfied, cite only passing step IDs for that check. For not_satisfied "
        "or weak_evidence, state the problem.",
        "Pipe the table to python review_check.py and fix any issues before answering. Use the same table for your answer.",
        "@'", "| Check | Verdict | Steps | Problem |", "| --- | --- | --- | --- |", "<your rows>",
        "'@ | python review_check.py", "", "Checks: " + ", ".join(checks),
    ])


def acceptance_steps(evidence):
    return {check: {step["id"]: step["status"] for test in scenario["tests"] for step in test["steps"]}
            for check, scenario in evidence["scenarios"].items()}


def parse_acceptance_review(answer, steps):
    header = ("Check", "Verdict", "Steps", "Problem")
    if sum([cell.casefold() for cell in (_cells(line) or ())] == [cell.casefold() for cell in header]
           for line in answer.splitlines()) != 1:
        raise ValueError("Expected one acceptance evidence verdict table")
    rows = find_table(answer, header, allow_empty_cells=True)
    parsed = _parse_review_rows([(check, check, verdict, refs, problem) for check, verdict, refs, problem in rows],
                                {(check, check) for check in steps}, steps, ())
    return [{"check": row["ac"], "verdict": row["verdict"], "steps": row["steps"], "problem": row["problem"]}
            for row in parsed]


def _parse_review_rows(rows, pairs, steps, exemptions):
    seen, result = set(), []
    for sc, ac, verdict, refs, problem in rows:
        key = (sc, ac)
        ids = [step.strip() for step in refs.split(",")] if refs else []
        if key not in pairs or key in seen or any(step not in steps.get(sc, {}) for step in ids):
            raise ValueError("QA reviewer cited an unknown or duplicate SC, AC or step")
        if verdict == "satisfied":
            if (not ids and (key not in exemptions or not problem)) or any(steps[sc][step] != "passed" for step in ids):
                raise ValueError("Satisfied requires passing steps or an accepted complete exemption")
        elif verdict not in QA_VERDICTS:
            raise ValueError(f"{sc} {ac}: Verdict {verdict!r} is not allowed; use exactly one of {', '.join(QA_VERDICTS)}")
        elif not problem:
            raise ValueError(f"{sc} {ac}: a {verdict} row must state the problem")
        seen.add(key)
        result.append({"sc": sc, "ac": ac, "verdict": verdict, "steps": ids, "problem": problem})
    if seen != pairs:
        raise ValueError("QA reviewer must cover every requested SC and AC")
    return result
