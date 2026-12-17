"""H-OC Phase 2 Markdown design flow with a fake phase worker: draft, frame fix, parallel review, revision 1,
scoped re-review in the same sessions, final unreviewed revision 2, JSON conversion, step review and resume."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.events import event_scope
from sdlc_harness.workers.answers import LlmCompletion
from sdlc_harness.workers.phase import phase_worker, pin_phase_worker
from sdlc_harness.workers.step_review import LlmStepReviewRequired
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows.design import flow as flow
from sdlc_harness.workflows.design.workflow import HocDesignWorkflow
from tests.workers.test_codex import phase_runner, phase_worktree
from tests.design.test_trace import DESIGN, FILES, TRACE as BASE_TRACE

RUN_ID = "run_20261126_120000_abcdef12"
TRACE = {
    **BASE_TRACE,
    "acceptance_criteria": [
        {"id": "AC-1", "covers": ["UC-1"], "text": "Lists items.", "api": "200", "web": "a list"},
        {"id": "AC-2", "covers": ["UC-2"], "text": "Hides drafts.", "api": "404", "web": "redirect"},
    ],
}
UNFRAMED = DESIGN.replace("- Uses: U-3\n`/items`", "`/items`")  # U-4 lacks Uses
REVISED = DESIGN.replace("Reads published items.", "Reads published items with a row lock.")
FINAL = REVISED.replace("`GET /api/items` answers 200;", "`GET /api/items` answers 200 sorted by date;")
CONVERTED = {
    "schema_version": "design_trace_v1",
    "units": [
        {"id": "U-1", "kind": "data", "status": "modify", "files": ["db/schema.prisma"], "serves": ["IMP-1"], "decided_by": ["Q-1"], "uses": []},
        {"id": "U-2", "kind": "query", "status": "new", "files": ["db/items.ts"], "serves": ["AC-1", "AC-2"], "decided_by": ["DD-1"], "uses": ["U-1"]},
        {"id": "U-3", "kind": "endpoint", "status": "modify", "files": ["api/items.ts"], "serves": ["AC-1", "AC-2"], "decided_by": ["Q-2"], "uses": ["U-2"]},
        {"id": "U-4", "kind": "screen", "status": "modify", "files": ["web/Items.tsx"], "serves": ["AC-1"], "decided_by": [], "uses": ["U-3"]},
    ],
    "scenario_paths": [{"scenario": "SC-1", "units": ["U-4", "U-3", "U-2"]}, {"scenario": "SC-2", "units": ["U-3", "U-2"]}],
    "endpoint_branches": [],
    "design_decisions": [{"id": "DD-1", "decision": "filter in the query", "reason": "one place"}],
}


class FakeWorker:
    """Stands in for the phase worker: files live in a temp worktree; each turn writes what the scripted agent would."""

    root: Path
    calls: list[tuple[str, str]] = []
    outside: list[str] = []
    lock = threading.Lock()
    group_level = "blocking"
    final_level = "blocking"
    second_level = "blocking"
    fix_status = "fixed"

    def __init__(self, settings, *, run_id: str, pin=None, reviewer=False):
        self.model = "reviewer" if reviewer else "writer"
        self.counter = 0

    def self_check(self, task: str, code: int) -> str:
        command = re.search(r"`python (\S+) ([^`]+)`", task)
        assert command, "every Designer turn names the Harness frame check"
        result = subprocess.run([sys.executable, command[1], *command[2].split()], cwd=self.root,
                                capture_output=True, encoding="utf-8")
        assert result.returncode == code, result.stdout + result.stderr
        return result.stdout

    def stage(self, label: str, suffix: str, text: str) -> str:
        ref = f"docs/sdlc-local/{label}-{sha256(text.encode()).hexdigest()[:16]}{suffix}"
        (self.root / ref).write_text(text, encoding="utf-8")
        return ref

    def local_ref(self, name: str) -> str:
        return f"docs/sdlc-local/{name}"

    def reserve(self, prefix: str, suffix: str) -> str:
        with FakeWorker.lock:
            FakeWorker.counter_all = getattr(FakeWorker, "counter_all", 0) + 1
            return f"docs/sdlc-local/{prefix}-{FakeWorker.counter_all}{suffix}"

    def read(self, ref: str) -> str:
        return (self.root / ref).read_text(encoding="utf-8")

    def write(self, ref: str, text: str) -> None:
        (self.root / ref).write_text(text, encoding="utf-8")

    def remove(self, ref: str) -> None:
        (self.root / ref).unlink(missing_ok=True)

    def worktree(self) -> Path:
        return self.root

    def repo_file_checker(self):
        for name in FILES:  # The staged self-check looks at real files in the worktree.
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).touch()
        return lambda path: path in FILES

    def paths_outside_worktree(self, session_id: str) -> list[str]:
        return list(FakeWorker.outside)

    def turn(self, *, task, timeout, role=None, output_ref=None, editable_refs=(), allow_ok=False, exclusive=True):
        design = self.root / "docs/sdlc-local/design.md"
        out = self.root / output_ref
        answer = output_ref
        flat = " ".join(task.split())  # prompts wrap lines; match phrases across the wrap
        if "# Design the change" in task:
            kind = "draft"
            # N6: the old seed rule ("never undo what users have since done") drove seed rewrites UC4 never asked for.
            assert "undo or remove what users have since done" not in flat
            assert "must never delete or change records that users created" in flat
            design.write_text(UNFRAMED, encoding="utf-8")
            self.self_check(task, 1)  # r5 P9: the Designer sees the frame issues in its own turn.
        elif "checked the frame of your design" in task:
            kind = "frame"
            design.write_text(DESIGN, encoding="utf-8")
            self.self_check(task, 0)
        elif "resolves these findings: F-1" in task:
            kind = "revise-1"
            assert "not reviewed again" not in task
            # N6: 38 of 38 findings were fixed, none rejected, and the design grew from 46 KB to 74 KB.
            assert "The severity a finding states does not matter" not in flat
            assert "the smallest change that resolves it" in flat and "only the assigned blocking findings" in flat
            packet = self.read(task.split("The review of your design is at ")[1].split(". Revise")[0])
            assert "F-1" in packet and "F-2" not in packet and "unneeded extra alert" not in packet
            design.write_text(REVISED, encoding="utf-8")
            out.write_text("- F-1 fixed U-2 takes a row lock\n", encoding="utf-8")
            assert "- F-1: no response line" in self.self_check(task, 1)
            out.write_text("- F-1: fixed - U-2 takes a row lock\n", encoding="utf-8")
            self.self_check(task, 0)
        elif "resolves these findings: F-3" in task:
            kind = "revise-2"
            assert "not reviewed again" in task
            design.write_text(FINAL, encoding="utf-8")
            out.write_text("- F-3: fixed - U-3 sorts by date\n", encoding="utf-8")
        elif "This turn is group 1" in task:
            kind = "group"
            # N6: 21 of 22 findings were blocking, including weaknesses Conduit had before the change.
            assert "is not a finding unless a requirement asks to change it" in flat
            assert "an unusual chain of events" in flat and "the smallest change to the design" in flat
            out.write_text(
                "## Group 1 (SC-1, SC-2)\n| AC | Branches | Verdict | Evidence |\n| --- | --- | --- | --- |\n"
                f"| AC-1 (list) | U-4, U-3, U-2 | problem: G1-1 | x |\n| AC-2 | U-3 | ok | x |\n\nFindings:\n1. G1-1 — {self.group_level} — race\n",
                encoding="utf-8",
            )
        elif "This turn checks what no single scenario owns" in task:
            kind = "global"
            out.write_text(
                "# Review — Global\n| UC | Units | Verdict | Evidence |\n| --- | --- | --- | --- |\n"
                "| UC-2 | U-2 | ok | x |\n| UC-1 | U-1 | ok | x |\n\n"
                "| Unit | Existing behavior | Change | Required by | Verdict |\n| --- | --- | --- | --- | --- |\n\n"
                "| Check | Verdict | Evidence |\n| --- | --- | --- |\n| Migration | ok | U-1 |\n\nFindings: none\n",
                encoding="utf-8",
            )
        elif "All groups and the global checks are in" in task:
            kind = "final-1"
            assert "You are the independent Design Reviewer" in flat and "lower it to `minor`" in flat
            out.write_text(f"### F-1 — {self.final_level} — race on the list query\n### F-2 — minor — unneeded extra alert\n", encoding="utf-8")
        elif "Your earlier verdicts for the acceptance criteria" in task:
            kind = "regroup"
            assert "- AC-1: ledger cites U-2" in task and "AC-2" not in task.split("Criteria to check again")[1].split("Write")[0]
            out.write_text("## Group 1 round 2\n| AC | B | Verdict | E |\n| --- | --- | --- | --- |\n| AC-1 | U-2 | ok | x |\n\nFindings: none\n",
                           encoding="utf-8")
        elif "Your earlier verdicts for the rows" in task:
            kind = "reglobal"
            assert "- UC-2 (cites U-2)" in task
            out.write_text("## Global round 2\n| Row | Units | Verdict | Evidence |\n| --- | --- | --- | --- |\n| UC-2 | U-2 | ok | x |\n",
                           encoding="utf-8")
        elif "The re-checks of this round are in" in task:
            kind = "final-2"
            assert "A rejection is accepted when" in flat
            out.write_text(f"## Fix checks\n| Finding | Status | Evidence |\n| --- | --- | --- |\n| F-1 | {self.fix_status} | lock |\n\n"
                           f"## Findings\n### F-3 — {self.second_level} — list order unstated\n", encoding="utf-8")
        elif "Convert the design to the trace JSON" in task:
            kind = "convert"
            out.write_text("{not json", encoding="utf-8")
        else:
            kind = "json-fix"
            assert "failed these Harness checks" in task
            out.write_text(json.dumps(CONVERTED), encoding="utf-8")
        with FakeWorker.lock:
            FakeWorker.calls.append((kind, role))
        return LlmCompletion(content=answer, finish_reason="stop"), f"ses_{role.replace('-', '')}"


class DesignFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        FakeWorker.root = base / "worktree"
        (FakeWorker.root / "docs/sdlc-local").mkdir(parents=True)
        FakeWorker.calls = []
        FakeWorker.outside = []
        self.store = RuntimeStore(repo_root=base, runtime_root=base / "runtime")
        self.settings = load_settings(root=base, runtime_root=self.store.runtime_root)
        self.store.run_dir(RUN_ID).mkdir(parents=True)
        self.patch = patch.object(flow, "phase_worker", FakeWorker)
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()

    def run_flow(self, review: dict[str, object]):
        return flow.run_markdown_design(
            settings=self.settings, phase_worker_config=pin_phase_worker(self.settings), store=self.store, run_id=RUN_ID,
            requirement_markdown="# Requirements\n", requirement_trace=TRACE,
            component_roots={}, step_review=review,
        )

    def test_owner_stop_in_design_remains_resumable(self):
        trace = self.store.write_json_artifact(RUN_ID, "req.json", TRACE)
        md = trace.with_suffix(".md")
        md.write_text("# Requirement", encoding="utf-8")
        self.store.write_state({"run_id": RUN_ID, "phase_worker_config": pin_phase_worker(self.settings),
                                "approved_artifacts": {"requirement_trace": str(trace), "requirement_markdown": str(md)}})
        with patch.object(FakeWorker, "turn", side_effect=HarnessError("run_stop_requested", "pause")):
            response = HocDesignWorkflow(self.settings)._run_hoc_design(run_id=RUN_ID)
        self.assertEqual(response["last_error"]["error_code"], "run_stop_requested")
        self.assertIn("continue_run", response["allowed_next_actions"])
        self.assertEqual(response["summary_for_user"], "Đã dừng theo yêu cầu của owner. Chạy tiếp bằng continue_run.")

    def test_the_whole_flow_with_step_review(self) -> None:
        mode = {"enabled": True, "review_input": False, "review_output": True}
        pauses: list[str] = []
        result = None
        for _ in range(60):
            try:
                result = self.run_flow({**mode, **({"call_id": pauses[-1], "decision": "approve"} if pauses else {})})
                break
            except LlmStepReviewRequired as pause:
                pauses.append(pause.progress["call_id"])
        self.assertIsNotNone(result, pauses)
        kinds = [kind for kind, _ in FakeWorker.calls]
        # Every turn ran once: a pending output is re-raised without a new call until it is approved.
        self.assertEqual(sorted(kinds), sorted([
            "draft", "frame", "group", "global", "final-1", "revise-1", "regroup", "reglobal", "final-2", "revise-2",
            "convert", "json-fix",
        ]))
        roles = dict(FakeWorker.calls)
        self.assertEqual((roles["group"], roles["regroup"], roles["global"], roles["reglobal"]),
                         ("reviewer-g1", "reviewer-g1", "reviewer-global", "reviewer-global"))
        self.assertEqual((roles["final-1"], roles["final-2"], roles["revise-2"]), ("reviewer-final", "reviewer-final", "designer"))
        self.assertEqual(len(pauses), len(kinds))
        self.assertEqual(result.open_findings, ["F-3"])
        self.assertEqual([row["id"] for row in result.minor_findings], ["F-2"])
        self.assertEqual(result.unreviewed_revision["revision"], 2)
        self.assertFalse(result.unreviewed_revision["reviewed"])
        self.assertEqual([u["decision_refs"] for u in result.trace["units"]], [["D-1"], [], ["D-2"], []])
        self.assertIn("U3 --> U2", (self.store.repo_root / result.diagram_artifact).read_text(encoding="utf-8"))
        record = json.loads(self.store.artifact_path(RUN_ID, flow.FLOW_RECORD).read_text(encoding="utf-8"))
        self.assertEqual([item["kind"] for item in record["drafts"]], ["draft", "frame_fix"])
        self.assertEqual(record["review"]["final"]["blocking"], ["F-1"])
        self.assertEqual(record["rereview"]["scope"]["groups"][0]["recheck_acs"], {"AC-1": "ledger cites U-2"})
        self.assertEqual(record["rereview"]["remaining"], ["F-3"])
        self.assertEqual(len(record["revisions"]), 2)
        self.assertEqual((self.store.repo_root / result.markdown_artifact).read_text(encoding="utf-8"), FINAL)
        # Resuming a finished flow calls nothing again.
        before = len(FakeWorker.calls)
        self.run_flow({"enabled": False})
        self.assertEqual(len(FakeWorker.calls), before)

    def test_a_path_outside_the_worktree_fails_closed(self) -> None:
        FakeWorker.outside = ["D:/other-clone/design.md"]
        with self.assertRaises(HarnessError) as raised:
            self.run_flow({"enabled": False})
        self.assertEqual(raised.exception.error_code, "design_read_outside_worktree")

    def test_only_minor_source_reports_skip_both_consolidation_and_revision(self) -> None:
        with patch.object(FakeWorker, "group_level", "minor"):
            result = self.run_flow({"enabled": False})
        self.assertTrue(result.consolidation_skipped)
        self.assertEqual([row["id"] for row in result.minor_findings], ["G1-1"])
        self.assertTrue((self.store.repo_root / result.minor_findings[0]["artifact"]).is_file())
        self.assertEqual(set(dict(FakeWorker.calls)), {"draft", "frame", "group", "global", "convert", "json-fix"})
        before = len(FakeWorker.calls)
        self.assertEqual(self.run_flow({"enabled": False}), result)
        self.assertEqual(len(FakeWorker.calls), before)

    def test_consolidation_downgrades_all_blockers(self) -> None:
        with patch.object(FakeWorker, "final_level", "minor"):
            result = self.run_flow({"enabled": False})
        self.assertFalse(result.consolidation_skipped)
        self.assertIn("final-1", dict(FakeWorker.calls))
        self.assertNotIn("revise-1", dict(FakeWorker.calls))
        self.assertEqual([row["id"] for row in result.minor_findings], ["F-1", "F-2"])

    def test_confirmed_fix_and_new_minor_reach_checkpoint_without_revision_two(self) -> None:
        with patch.object(FakeWorker, "second_level", "minor"):
            result = self.run_flow({"enabled": False})
        self.assertEqual([row["id"] for row in result.minor_findings], ["F-2", "F-3"])
        self.assertEqual(result.open_findings, [])
        self.assertIsNone(result.unreviewed_revision)
        self.assertNotIn("revise-2", dict(FakeWorker.calls))
        record = json.loads(self.store.artifact_path(RUN_ID, flow.FLOW_RECORD).read_bytes())
        self.assertEqual(record["rereview"]["final"]["fix_checks"], {"F-1": "fixed"})

    def test_invalid_severity_cannot_count_as_no_blockers(self) -> None:
        check = flow.dt.classification_issues
        self.assertTrue(check("Findings:\n1. G1-1 race", r"G1-\d+"))
        self.assertTrue(check("| AC-1 | U-1 | problem | U-3 |\nFindings: none", r"G1-\d+"))
        self.assertTrue(check("| AC-1 | U-1 | problem: G1-2 | U-3 |\n1. G1-1 — minor — detail", r"G1-\d+"))
        self.assertTrue(check("### F-1 — blocking — one\n### F-1 — minor — two", r"F-\d+"))
        self.assertTrue(check("## Global\nFindings: none", r"GL-\d+"))

    def test_remaining_issue_downgraded_on_recheck_is_only_an_observation(self) -> None:
        with patch.object(FakeWorker, "second_level", "minor"), patch.object(FakeWorker, "fix_status", "downgraded to minor"):
            result = self.run_flow({"enabled": False})
        self.assertEqual({row["id"] for row in result.minor_findings}, {"F-1", "F-2", "F-3"})
        self.assertEqual(result.open_findings, [])
        self.assertNotIn("revise-2", dict(FakeWorker.calls))

    def test_pinned_codex_design_runs_independent_reviewers_in_parallel(self) -> None:
        settings = load_settings(root=self.store.repo_root, runtime_root=self.store.runtime_root)
        pinned = load_settings(root=self.store.repo_root, runtime_root=self.store.runtime_root, overrides={
            "SDLC_PHASE_WORKER": "codex", "SDLC_PHASE_CODEX_MODEL": "pinned-designer",
            "SDLC_PHASE_CODEX_REVIEWER_MODEL": "pinned-reviewer",
        })
        trace = self.store.write_json_artifact(RUN_ID, "requirement-trace.json", TRACE)
        markdown = self.store.artifact_path(RUN_ID, "requirements.md")
        markdown.write_text("# Requirements\n", encoding="utf-8")
        state = {"run_id": RUN_ID, "phase_worker_config": pin_phase_worker(pinned), "latest_artifacts": {
            "requirement_trace": self.store.relative(trace), "requirement_markdown_draft": self.store.relative(markdown),
        }}
        for name in FILES:
            path = FakeWorker.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        fake = FakeWorker(settings, run_id=RUN_ID)
        working_together = threading.Barrier(2, timeout=10)

        def script(root, task, role, model):
            self.assertEqual(root, FakeWorker.root.resolve())
            if "This turn is group 1" in task or "This turn checks what no single scenario owns" in task:
                working_together.wait()
            output = task.rsplit("relative path: ", 1)[1].split()[0]
            completion, _ = fake.turn(task=task, timeout=1, role=role, output_ref=output)
            changed = [output]
            if "resolves these findings:" in task:
                changed.append("docs/sdlc-local/design.md")
            return completion.content, changed

        with patch.object(flow, "phase_worker", phase_worker), phase_worktree(FakeWorker.root), phase_runner(script) as calls, event_scope(
            runtime_root=self.store.runtime_root, command="approve-checkpoint", run_id=RUN_ID,
        ) as events:
            response = HocDesignWorkflow(settings)._start_hoc_design(state=state, run_id=RUN_ID)
        self.assertEqual(response["status"], "waiting_design_approval", response.get("last_error"))
        self.assertEqual(response["pending_checkpoint"]["open_findings"], ["F-3"])
        self.assertEqual([row["id"] for row in response["pending_checkpoint"]["minor_findings"]], ["F-2"])
        self.assertEqual(len(calls), 12)
        for role, model, effort, _ in calls:
            self.assertEqual((model, effort), ("pinned-designer", "max") if role == "designer" else
                             ("pinned-reviewer", "high"))
        for role in ("reviewer-g1", "reviewer-global", "reviewer-final"):
            self.assertEqual([previous for name, _, _, previous in calls if name == role], [0, 1])
        rows = [json.loads(line) for line in events.store.event_path(RUN_ID).read_text(encoding="utf-8").splitlines()]
        reviews = [row for row in rows if row["type"] == "codex_call_completed" and
                   row["data"]["role"].startswith("phase-reviewer-")]
        self.assertEqual(len(reviews), 6)
        self.assertTrue(all(row["data"]["total_tokens"] == 112 for row in reviews))


if __name__ == "__main__":
    unittest.main()
