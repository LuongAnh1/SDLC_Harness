from pathlib import PurePosixPath

import pytest

from sdlc_harness.agents.execution.qa import QA_SELF_CHECK
from sdlc_harness.agents.execution.ux import (
    OUTSIDE_WEB,
    TEST_CHANGES,
    UX_FINDINGS,
    UX_FINDINGS_WITH_KIND,
    UX_FIXES,
    UX_RECHECK,
    check_ux_files,
    fix_packet,
    parse_ux_fixes,
    parse_ux_recheck,
    parse_ux_review,
    recheck_packet,
    review_packet,
    ux_test,
)


CONTEXT = {"pages": ["editor", "article"], "steps_by_page": {"editor": ["SC-1-T1-S1"], "article": ["SC-2-T1-S2"]}}
FINDING = ("UX-1", "editor", "SC-1-T1-S1", "phone", "The error reads title title is already taken",
           "Show the API message once")
AX = {"id": "AX-1", "rule": "listitem", "impact": "serious", "page": "editor", "selector": ".errors > li",
      "sizes": ["desktop", "phone"], "steps": ["SC-1-T1-S1"], "help": "Use a list", "help_url": "https://axe.example/list",
      "html": "<li>Missing title</li>"}
FILE = "apps/web/src/editor/Editor.tsx"
STYLE = "apps/web/src/styles.css"
WEB_TEST = "apps/web/src/pages/ArticlePage.test.tsx"
WEB_SPEC = "apps/web/src/pages/Profile.spec.tsx"


def table(title, columns, *rows):
    cells = [columns, ["---"] * len(columns), *rows]
    return f"## {title}\n" + "\n".join("| " + " | ".join(row) + " |" for row in cells)


def review(*findings, outside=()):
    return table("UX findings", UX_FINDINGS, *findings) + "\n\n" + table("Outside web", OUTSIDE_WEB, *outside)


def fixes(*rows):
    return table("UX fixes", UX_FIXES, *rows)


def recheck(*rows):
    return table("UX recheck", UX_RECHECK, *rows)


def test_review_accepts_findings_without_a_unit_and_reports_outside_web():
    assert parse_ux_review(review(), **CONTEXT) == ([], [])
    findings, outside = parse_ux_review(review(FINDING, outside=[("article", "API returns unclear errors")]), **CONTEXT)
    assert findings == [{"id": "UX-1", "page": "editor", "step": "SC-1-T1-S1", "shot": "phone",
                         "problem": FINDING[-2], "proposal": FINDING[-1]}]
    assert outside == [{"page": "article", "problem": "API returns unclear errors"}]


@pytest.mark.parametrize("kind", ["presentation", "behavior", "", "cosmetic"])
def test_acceptance_review_and_recheck_require_kind(kind):
    with_kind = table("UX findings", UX_FINDINGS_WITH_KIND, (FINDING[0], kind, *FINDING[1:]))
    initial = with_kind + "\n\n" + table("Outside web", OUTSIDE_WEB)
    followup = recheck() + "\n\n" + with_kind
    if kind in {"presentation", "behavior"}:
        assert parse_ux_review(initial, acceptance=True, **CONTEXT)[0][0]["kind"] == kind
        assert parse_ux_recheck(followup, findings=[], rows=[], acceptance=True, **CONTEXT)[1][0]["kind"] == kind
    else:
        with pytest.raises(ValueError, match="Kind must be presentation or behavior"):
            parse_ux_review(initial, acceptance=True, **CONTEXT)
        with pytest.raises(ValueError, match="Kind must be presentation or behavior"):
            parse_ux_recheck(followup, findings=[], rows=[], acceptance=True, **CONTEXT)


def test_acceptance_review_rejects_legacy_header_and_packets_request_kind():
    with pytest.raises(ValueError, match="Kind"):
        parse_ux_review(review(FINDING), acceptance=True, **CONTEXT)
    text = review_packet("evidence.md", web_url="http://localhost", ax=[], guidance=PurePosixPath("guide.mjs"),
                            acceptance=True)
    assert "| UX-n | Kind | Page |" in text and "Behavior proposals go only to the owner" in text


@pytest.mark.parametrize(("column", "value", "message"), [
    (0, "AX-1", "unique UX-n"), (0, "UX-0", "unique UX-n"), (1, "login", "unknown page"),
    (2, "SC-2-T1-S2", "not a visit"), (3, "tablet", "desktop or phone"),
    (4, "", "Problem and Proposal"), (5, "", "Problem and Proposal"),
])
def test_review_rejects_invalid_findings_with_row_context(column, value, message):
    row = list(FINDING)
    row[column] = value
    with pytest.raises(ValueError, match=f"UX findings row 1.*{message}"):
        parse_ux_review(review(row), **CONTEXT)


@pytest.mark.parametrize("row", [("login", "Problem"), ("article", "")])
def test_review_validates_every_outside_cell(row):
    with pytest.raises(ValueError, match="Outside web row 1"):
        parse_ux_review(review(outside=[row]), **CONTEXT)


@pytest.mark.parametrize(("answer", "message"), [
    (review().replace("## UX findings", "## Findings"), "UX findings heading"),
    (review().replace("## Outside web", "## Outside scope"), "Outside web heading"),
    (review().replace("| Page | Problem |", ""), "Outside web: expected one table"),
    (review().replace("| Shot | Problem |", "| Shot | Unit | Problem |"), "UX findings: expected one table"),
    (review().replace("| --- |", "| x |", 1), "separator row"),
    (review(FINDING[:-1]), "Invalid UX-n table row"),
    (review(FINDING, FINDING), "UX findings row 2 .*unique"),
])
def test_review_rejects_missing_or_invalid_tables_and_duplicate_ids(answer, message):
    with pytest.raises(ValueError, match=message):
        parse_ux_review(answer, **CONTEXT)


def test_fixes_requires_all_ids_and_reads_changed_paths_and_rejection_evidence():
    rows = parse_ux_fixes(fixes(("AX-1", "fixed", f"`{FILE}`, {STYLE}", ""),
                                  ("UX-1", "rejected", "", "AC-1 requires the current label")),
                             ax_ids=["AX-1"], ux_ids=["UX-1"])
    assert rows == [{"id": "AX-1", "status": "fixed", "files": [FILE, STYLE], "evidence": ""},
                    {"id": "UX-1", "status": "rejected", "files": [], "evidence": "AC-1 requires the current label"}]
    assert parse_ux_fixes(fixes(), ax_ids=[], ux_ids=[]) == []


@pytest.mark.parametrize(("ax_row", "ux_row", "message"), [
    (("AX-1", "rejected", "", "No"), ("UX-1", "fixed", FILE, ""), "AX-1.*cannot be rejected"),
    (("AX-1", "fixed", "", ""), ("UX-1", "fixed", FILE, ""), "AX-1.*must list Files"),
    (("AX-1", "fixed", FILE, ""), ("UX-1", "rejected", "", ""), "UX-1.*give Evidence"),
    (("AX-1", "fixed", FILE, ""), ("UX-1", "done", FILE, ""), "UX-1.*fixed or rejected"),
    (("AX-1", "fixed", FILE, ""), ("AX-1", "fixed", FILE, ""), "duplicate ID"),
    (("AX-2", "fixed", FILE, ""), ("UX-1", "fixed", FILE, ""), "unknown ID"),
    (("AX-1", "fixed", FILE, ""), ("UX-1", "fixed", f"{FILE},", ""), "repo-relative paths"),
    (("AX-1", "fixed", FILE, ""), ("UX-1", "fixed", "apps/web/../api/file.ts", ""), "repo-relative paths"),
    (("AX-1", "fixed", FILE, ""), ("UX-1", "fixed", r"C:\web\file.ts", ""), "repo-relative paths"),
])
def test_fixes_rejects_invalid_rows(ax_row, ux_row, message):
    with pytest.raises(ValueError, match=message):
        parse_ux_fixes(fixes(ax_row, ux_row), ax_ids=["AX-1"], ux_ids=["UX-1"])


def test_fixes_reports_missing_ids_and_heading():
    with pytest.raises(ValueError, match="missing rows for UX-1"):
        parse_ux_fixes(fixes(("AX-1", "fixed", FILE, "")), ax_ids=["AX-1"], ux_ids=["UX-1"])
    with pytest.raises(ValueError, match="UX fixes heading"):
        parse_ux_fixes("DONE", ax_ids=[], ux_ids=[])


def test_file_gate_allows_ux_and_ax_in_web_including_unit_tests():
    errors_file = "apps/web/src/components/Errors.tsx"
    api_file = "apps/api/src/editor.ts"
    unlisted = "apps/web/src/other.scss"
    unchanged = "apps/web/src/untouched.css"
    rows = parse_ux_fixes(fixes(("AX-1", "fixed", f"{FILE}, {api_file}", ""),
                                  ("UX-1", "fixed", f"{errors_file}, {WEB_TEST}, {unchanged}", ""),
                                  ("UX-2", "rejected", unlisted, "Conflict with AC-1")),
                             ax_ids=["AX-1"], ux_ids=["UX-1", "UX-2"])
    issues = check_ux_files([FILE, api_file, errors_file, WEB_TEST, unlisted], rows, web_package="apps/web")
    assert {(issue["code"], issue["file"]) for issue in issues} == {
        ("UX1", api_file), ("UX3", unlisted), ("UX3", unchanged),
    }


@pytest.mark.parametrize("web_package", ["apps/web", "."])
def test_file_gate_lets_ux_adapt_journeys_and_browser_specs_only(web_package):
    # owner 2026-12-01: ux adapts the journeys and tests/e2e specs its UI change breaks, nothing else of tests/
    allowed = ["tests/qa/sc-1.qa.ts", "tests/e2e/editor.spec.ts"]
    refused = ["tests/qa/helpers.ts", "docs/sdlc-local/qa/harness.ts" if web_package == "." else "apps/api/src/x.ts"]
    rows = parse_ux_fixes(fixes(("AX-1", "fixed", ", ".join(allowed + refused), "")), ax_ids=["AX-1"], ux_ids=[])
    issues = check_ux_files(allowed + refused, rows, web_package=web_package)
    assert sorted(issue["file"] for issue in issues if issue["code"] == "UX1") == sorted(
        file for file in refused if web_package != "." or file.startswith("tests/qa/"))
    assert all(ux_test(file) for file in allowed) and not any(ux_test(file) for file in refused)


@pytest.mark.parametrize("verdict", ["resolved", "not_resolved", "regressed", "rejection_accepted", "rejection_refused"])
def test_recheck_accepts_all_verdicts_for_the_right_status(verdict):
    status = "rejected" if verdict.startswith("rejection_") else "fixed"
    evidence = "" if verdict == "resolved" else "Compared before and after"
    rows, fresh, tests = parse_ux_recheck(recheck(("UX-1", verdict, evidence)), findings=[{"id": "UX-1"}],
                                            rows=[{"id": "UX-1", "status": status}])
    assert rows == [{"id": "UX-1", "verdict": verdict, "evidence": evidence}] and fresh == tests == []


@pytest.mark.parametrize(("status", "rows", "message"), [
    ("fixed", [], "missing rows for UX-1"),
    ("fixed", [("UX-2", "resolved", "")], "unknown ID"),
    ("fixed", [("UX-1", "resolved", "")] * 2, "duplicate ID"),
    ("fixed", [("UX-1", "rejection_accepted", "Proof")], "not allowed for status 'fixed'"),
    ("rejected", [("UX-1", "regressed", "Proof")], "not allowed for status 'rejected'"),
    ("fixed", [("UX-1", "regressed", "")], "Evidence is required"),
    ("rejected", [("UX-1", "rejection_refused", "")], "Evidence is required"),
])
def test_recheck_rejects_invalid_verdict_rows(status, rows, message):
    with pytest.raises(ValueError, match=message):
        parse_ux_recheck(recheck(*rows), findings=[{"id": "UX-1"}], rows=[{"id": "UX-1", "status": status}])


@pytest.mark.parametrize(("ident", "step", "message"), [
    ("UX-2", "SC-2-T1-S2", ""), ("UX-1", "SC-2-T1-S2", "continue numbering"),
    ("UX-3", "SC-2-T1-S2", "continue numbering"), ("UX-2", "SC-1-T1-S1", "not a visit"),
])
def test_recheck_new_findings_continue_numbering_and_cite_current_visits(ident, step, message):
    answer = recheck(("UX-1", "resolved", "")) + "\n\n" + table("UX findings", UX_FINDINGS,
        (ident, "article", step, "desktop", "A control moved", "Restore its placement"))
    args = {"findings": [{"id": "UX-1"}], "rows": [{"id": "UX-1", "status": "fixed"}], **CONTEXT}
    if message:
        with pytest.raises(ValueError, match=message):
            parse_ux_recheck(answer, **args)
    else:
        _, fresh, _ = parse_ux_recheck(answer, **args)
        assert fresh[0]["id"] == "UX-2" and fresh[0]["page"] == "article"


def test_recheck_returns_a_test_verdict_for_each_changed_file():
    answer = recheck() + "\n\n" + table("Test changes", TEST_CHANGES,
                                         (f"`{WEB_TEST}`", "kept", ""), (WEB_SPEC, "weakened", "The error check was removed"))
    verdicts, fresh, tests = parse_ux_recheck(answer, findings=[], rows=[], test_files=[WEB_TEST, WEB_SPEC])
    assert verdicts == fresh == []
    assert tests == [{"file": WEB_TEST, "verdict": "kept", "evidence": ""},
                     {"file": WEB_SPEC, "verdict": "weakened", "evidence": "The error check was removed"}]


@pytest.mark.parametrize(("files", "rows", "message"), [
    ([WEB_TEST], None, "Test changes heading"),
    ([WEB_TEST], [], "missing rows for"),
    ([], [], "Omit ## Test changes"),
    ([WEB_TEST], [(WEB_TEST, "kept", "")] * 2, "duplicate file"),
    ([WEB_TEST], [(WEB_SPEC, "kept", "")], "unknown file"),
    ([WEB_TEST], [(WEB_TEST, "passed", "")], "Verdict must be kept or weakened"),
    ([WEB_TEST], [(WEB_TEST, "weakened", "")], "Evidence is required for weakened"),
])
def test_recheck_rejects_missing_or_unexpected_test_verdicts(files, rows, message):
    answer = recheck()
    if rows is not None:
        answer += "\n\n" + table("Test changes", TEST_CHANGES, *rows)
    with pytest.raises(ValueError, match=message):
        parse_ux_recheck(answer, findings=[], rows=[], test_files=files)


def test_packets_carry_web_evidence_and_self_check_instructions():
    view = "docs/sdlc-local/qa/ux/before/dossier.md"
    url = "http://localhost:5179"
    guidance = PurePosixPath("D:/tools/qa-tools/node_modules/modern-web-guidance/skills/modern-web-guidance/modern-web.mjs")
    cli = f'node "{guidance}"'
    packet = review_packet(view, web_url=url, ax=[AX], guidance=guidance)
    assert f'`{cli} search "<query>"`' in packet and f'`{cli} retrieve "<id>"`' in packet
    for phrase in (view, url, "view_image", "qa-author-<uuid>", "sc1-draft-tag-<uuid>", "'Web draft'",
                   "from its markers, its aria and the step title", "ui-ux-pro-max", "AX-1", "Do not repeat them as UX-n",
                   "Use no severity", "draft, error and empty-list states", "Keep H read-only", "## Outside web",
                   "regardless of who owns the code", "effect on users", "spacing, alignment, visual hierarchy, contrast",
                   "the phone layout", "concrete element, page and step", "Never redesign a page", "a new theme",
                   "the app's overall visual style", "API or database"):
        assert phrase in packet
    assert "\n@'\n## UX findings\n| UX-n | Page | Step | Shot | Problem | Proposal |" in packet
    assert "## Outside web\n| Page | Problem |" in packet
    assert f"\n'@ | python {QA_SELF_CHECK} reviewer-ux --ux-review -\n" in packet

    findings, _ = parse_ux_review(review(FINDING), **CONTEXT)
    packet = fix_packet(view, ax=[AX], findings=findings, web_package="apps/web",
                           ac_web={"SC-1": {"AC-1": "Save draft button"}}, web_url=url,
                           checks=["npm run typecheck", "npm run test:unit"], guidance=guidance,
                           tests={"journeys": "npx.cmd playwright test <spec files> --config qa.config.ts",
                                  "e2e": "npx.cmd playwright test <spec files> --config e2e.config.ts"})
    assert f'`{cli} search "<query>"`' in packet and "where the skill says npx" in packet
    for phrase in (view, url, "AX-1 serious listitem", ".errors > li", "desktop, phone", "SC-1-T1-S1", "Use a list",
                   AX["html"], "UX-1", FINDING[-1], "For an AX-n or UX-n", "any file of the web package",
                   "including its unit tests", "Never redesign a page", "Save draft button",
                   "react_*", "lighthouse_audit", "ui-ux-pro-max", "npm run typecheck",
                   "npm run test:unit", "--ux-fixes", "## UX fixes",
                   # owner 2026-12-01: ux adapts the journeys and browser specs, web steps only, and runs them
                   "tests/qa/sc-<n>.qa.ts", "tests/e2e", "the AC does not require", "Keep every AC assertion",
                   "change only web steps", "same order", "compares each journey's step list", "api or data steps",
                   "--config qa.config.ts`", "--config e2e.config.ts`", "fixed row of the finding it belongs to"):
        assert phrase in packet
    assert "Never edit tests/qa" not in packet

    pairs = "docs/sdlc-local/qa/ux/round-2/pairs.md"
    args = {"fixes": [{"id": "UX-1", "status": "fixed", "files": [WEB_TEST], "evidence": "Proof"}],
            "findings": findings, "ax_before": [AX], "ax_after": [], "diff_stat": "1 file changed",
            "round_number": 2, "head": "ab12cd34"}
    assert "## Test changes" not in recheck_packet(pairs, **args)
    test_diff = '-expect(error).toHaveText("title title is already taken")\n+expect(error).toHaveText("title is already taken")'
    packet = recheck_packet(pairs, test_diffs={WEB_TEST: test_diff}, **args)
    assert packet.startswith("## Recheck: round 2 at H ab12cd34\n")
    example = packet.split("\n@'\n", 1)[1].split("\n'@ |", 1)[0]
    assert "## UX recheck" in example and "## UX findings" in example
    assert "## Test changes\n| File | Verdict | Evidence |" in example
    assert f"#### `{WEB_TEST}`\n```diff\n{test_diff}\n```" in packet
    assert "no check, step or AC assertion was removed or weakened" in packet
    assert "Changed tests (web unit tests, journeys, browser specs)" in packet
    for phrase in (pairs, "Your earlier table does not carry over", "only for problems this fix introduced", "UX-2",
                   "Proof", "1 file changed", "AX-1", "--ux-recheck -", "## UX recheck", "rejection_refused"):
        assert phrase in packet


def test_sq_journeys_assert_only_what_the_ac_requires():
    from sdlc_harness.agents.execution.qa import qa_packet

    # owner 2026-12-01: journeys pinned API text and roles and broke on every UI improvement in r4 SU
    packet = qa_packet(["SC-1"], "facts.json", "npx.cmd playwright test <spec files> --config qa.config.ts")
    for phrase in ("Assert what the AC requires", "accept each of them", "Do not assert text generated by the API"):
        assert phrase in packet
