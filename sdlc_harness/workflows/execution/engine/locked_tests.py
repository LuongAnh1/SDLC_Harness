"""Giữ nguyên các test đã khóa trong lúc agent sửa code.

Harness ghi nhận đường dẫn và Git blob của test để so lại khi ghép commit.
Các finding có test đỏ được theo dõi đến khi có bằng chứng sửa xong.

    _test_first_job → _check_test_first_answer → _record_test_first
    _test_first_locks → _audit_test_first_head
    _finding_locks → _audit_finding_locks

Khi agent đề nghị sửa test đã khóa, reviewer xét lý do trong
`_review_test_disputes`. Bản sửa phải qua kiểm tra trước khi nhận commit."""

from __future__ import annotations

from collections.abc import Collection, Mapping
import json
from pathlib import PurePosixPath

from . import merge_queue as git
from ....agents.execution.answers import parse_turn_end
from ....agents.execution.findings import finding_paths, is_e2e_spec, is_unit_test
from ....agents.execution.scope import (
    OutsideFile,
    is_protected_path,
    parse_existing_check_review,
    parse_scope_review,
    plan_tasks,
    reviewer_existing_checks_packet,
    reviewer_scope_packet,
)
from ....agents.execution.turn import parse_test_disputes, parse_test_first, turn_packet
from ....repo_context.plan_facts import stage_entry_files
from ....repo_context.providers import relative_import_closure
from ....verification.registry import resolve_verification_stage_specs
from ....verification.runner import missing_new_module
from ..report import test_first_report
from ..agent_tools import finding_edits as hoc_finding_edits, turn_selfcheck as hoc_turn_selfcheck
from .shared import _INTERRUPT, _Stopped, _TestFirstChecked, _now

_CHECK_STAGES = {"typecheck", "unit", "api_database_integration", "service_health", "browser_e2e", "repository_e2e"}


class _LockedTests:
    """Theo dõi và kiểm các test đã khóa trong quá trình thực thi."""

    def _red_findings(self) -> dict[str, dict[str, object]]:
        active = {}
        for row in self.events:
            if row["type"] == "FindingTest" and row["phase"] == "red" and row["status"] == "failed":
                active[row["finding_id"]] = row
            if row["type"] == "TurnChecked" and row["result"] in {"queued", "no_changes"}:
                for key in row.get("superseded_tests", ()):
                    active.pop(key, None)
                if moves := row.get("finding_case_moves"):
                    active = {key: hoc_finding_edits.relocate(red, moves) for key, red in active.items()}
        return active

    def _repo_blobs(self, head: str) -> dict[str, tuple[str, str]]:
        """Read mode and blob ID by repository path from the committed tree."""
        blobs = {}
        tree = git._git(self.h, "ls-tree", "-rz", "--full-tree", head).stdout
        for item in tree.split(b"\0"):
            if not item:
                continue
            entry, path = item.split(b"\t", 1)
            mode, kind, oid = entry.split()
            if kind == b"blob":
                blobs[path.decode("utf-8", errors="surrogateescape")] = (mode.decode("ascii"), oid.decode("ascii"))
        return blobs

    def _finding_locks(self, path: str, blobs: Mapping[str, tuple[str, str]]) -> dict[str, str]:
        if path not in blobs:
            raise _Stopped(f"Finding test {path} is missing from its committed tree")

        def read_text(file):
            mode, oid = blobs[file]
            if mode == "120000":
                raise _Stopped(f"Finding test {path} depends on a symlink: {file}")
            return git._git(self.h, "cat-file", "blob", oid).stdout.decode("utf-8-sig")

        paths = relative_import_closure(self.h, path, read_text=read_text, is_file=blobs.__contains__)
        paths.update(file for file in blobs if is_protected_path(file, self.protected_paths))
        for file in sorted(paths):
            if blobs[file][0] == "120000":
                raise _Stopped(f"Finding test {path} depends on a symlink: {file}")
        return {file: blobs[file][1] for file in sorted(paths)}

    def _selection_locks(self, selection, blobs):
        return {file: oid for path in finding_paths(selection) for file, oid in self._finding_locks(path, blobs).items()}

    def _recorded_locks(self, red: Mapping[str, object]) -> dict[str, str]:
        paths = set(finding_paths(red))
        if "locked_files" in red:
            locked = dict(red["locked_files"])
        else:
            locked = self._selection_locks(red, self._repo_blobs(red["head"]))
        for row in self.events:
            revised = paths.intersection(row.get("revised_case_files", ()))
            if revised and row["version"] > red["version"] and row.get("result") == "queued":
                blobs = self._repo_blobs(row["sha"])
                for path in revised:
                    if path in blobs:
                        locked[path] = blobs[path][1]
        return locked

    def _locked_tests(self) -> set[str]:
        return ({file for red in self._red_findings().values() for file in self._recorded_locks(red)}
                | {path for row in self._coverage_additions().values()
                   for path in row.get("coverage_paths", [row["coverage_path"]])})

    def _coverage_additions(self):
        return {row["finding_id"]: row for row in self.events
                if row["type"] == "FindingDisposition" and row["result"] in {
                    "coverage_added", "coverage_unreviewed", "corrected_test_passed", "cleanup_passed"}}

    def _audit_coverage_additions(self, head):
        for row in self._coverage_additions().values():
            for path in row.get("coverage_paths", [row["coverage_path"]]):
                reference = next((r["sha"] for r in reversed(self.events) if r["version"] > row["version"]
                                  and r.get("result") == "queued" and path in r.get("revised_case_files", ())), row["sha"])
                if git._git(self.h, "diff", "--quiet", reference, head, "--", f":(literal){path}", check=False).returncode:
                    raise _Stopped(f"Reviewed coverage test {path} changed after {row['finding_id']} was resolved")

    def _audit_finding_locks(self, head: str, reds: Collection[Mapping[str, object]]) -> None:
        if not reds:
            return
        blobs = self._repo_blobs(head)
        for red in reds:
            locked = self._recorded_locks(red)
            changed = {file for file, oid in locked.items() if file not in blobs or blobs[file][1] != oid}
            if not changed:
                # A newly added file can shadow an extensionless import without modifying its old target.
                current = self._selection_locks(red, blobs)
                changed = locked.keys() ^ current.keys()
            if changed:
                raise _Stopped(f"finding test {red['test']} changed after its red result: {', '.join(sorted(changed))}")

    def _allowed_red_unit_files(self) -> frozenset[str]:
        allowed = {}
        for row in self.events:
            if row["type"] == "TurnChecked" and row["result"] in {"queued", "no_changes"}:
                for key in row.get("superseded_tests", ()):
                    allowed.pop(key, None)
            if row["type"] != "FindingTest" or row["level"] != "unit":
                continue
            if row["phase"] == "red" and row["status"] == "failed":
                allowed[row["finding_id"]] = row["path"]
            elif row["phase"] == "green" and row["status"] == "passed":
                allowed.pop(row["finding_id"], None)
        return frozenset(allowed.values())

    def _pending_test_first(self, actor):
        checks = self._actor_events(actor, "TestFirstChecked")
        starts = self._actor_events(actor, "TurnStarted")
        return checks[-1] if checks and checks[-1]["version"] > starts[-1]["version"] else None

    def _test_first_locks(self):
        if not self.ctx.test_first:
            return {}
        locks = {}
        for event in self.events:
            if event["type"] == "TestFirstChecked":
                for file in event["files"]:
                    locks.setdefault(file["path"], {**file, "groups": event["groups"], "step": event["step"],
                                                     "turn_version": event["turn_version"]})
            elif event["type"] == "TestDispute" and self._active_test_first_event(event):
                locks[event["file"]]["blob"] = event["new_blob"]
        return locks

    def _active_test_first_event(self, event):
        epoch = self._stage_epoch("SU")
        if event.get("ux_epoch", epoch) == epoch:
            return True
        start = self.record.get("ux_start_head")
        # A rerun may keep a prefix of SU, including disputes already committed in that prefix.
        return bool(start and event["type"] == "TestDispute" and git._git(
            self.h, "merge-base", "--is-ancestor", event["sha"], start, check=False,
        ).returncode == 0)

    def _audit_test_first_head(self):
        locks = self._test_first_locks()
        if not locks:
            return
        blobs = self._repo_blobs(self._head(self.h))
        changed = self._mismatched_test_blobs(blobs, {path: lock["blob"] for path, lock in locks.items()})
        if changed:
            raise _Stopped("H does not contain the locked test-first blobs: " + ", ".join(sorted(changed)))

    def _check_test_first_blobs(self, root, checked):
        changed = [row["path"] for row in checked["files"] if git.worktree_blob(root, row["path"]) != row["blob"]]
        if changed:
            raise _Stopped("Test-first files changed before step C: " + ", ".join(changed))

    def _test_first_job(self, actor, root, started, inbox, interrupted):
        tasks, version = started["groups"], started["version"]
        scope, extensions = self._on_main(self._scope, actor, tasks)
        intents = self._unit_intents(tasks)
        test_scope = {path for path in scope if is_unit_test(path, self.test_rules)}
        intent_files = {row["path"] for row in intents}
        attached = {path for task in plan_tasks(self.ctx.plan, tasks) for path in task["tests"]}
        existing = sorted(test_scope & (attached | extensions))
        corrections = self._on_main(self._actor_events, actor, "TestFirstCorrection")
        prior = next((row for row in corrections if row["turn_version"] == version), None)
        correction = prior["problems"] if prior else []
        session_id = prior["session_id"] if prior else None
        self_check = hoc_turn_selfcheck.stage(self.ctx.worktrees, actor.number, scope=sorted(test_scope),
                                             intent_files=sorted(intent_files))
        while True:
            if self._head(root) != started["start_head"] or self._merge_head(root):
                raise _Stopped("Test-first turn changed the Harness-owned Git state")
            packet = turn_packet(
                self.ctx.plan, tasks, mode=self.ctx.mode, role=actor.id, barrels=self.barrels,
                new_design_files=self.ctx.new_design_files, typecheck=self.commands["typecheck"],
                unit=self.commands["unit"], events=inbox, extensions=extensions, protected_paths=self.protected_paths,
                test_first_step={"intents": intents, "existing_tests": existing, "correction": correction},
            ) + self_check
            if interrupted:
                packet = _INTERRUPT + "\n\n" + packet
            reply = self._call(actor, actor.id, root, "test_first", packet, continuation=packet if interrupted else None)
            interrupted = False
            if session_id is not None and reply.session_id != session_id:
                raise _Stopped("Test-first correction did not reuse its session")
            session_id = reply.session_id
            rows, problems = self._check_test_first_answer(root, started, reply.completion.content, test_scope, intent_files)
            if not problems:
                return _TestFirstChecked(rows, session_id)
            if correction:
                raise _Stopped("Test-first correction failed: " + "; ".join(f"{row['file']}: {row['problem']}" for row in problems))
            self._on_main(self._record_test_first_correction, actor, started, session_id, problems)
            correction = problems

    def _record_test_first_correction(self, actor, started, session_id, problems):
        self._append(actor, "TestFirstCorrection", groups=started["groups"], step=started["step"],
                     turn_version=started["version"], session_id=session_id, problems=problems)

    def _check_test_first_answer(self, root, started, answer, scope, intent_files):
        if self._head(root) != started["start_head"] or self._merge_head(root):
            raise _Stopped("Test-first turn changed the Harness-owned Git state")
        changed = {row[3:] for row in git._paths(git._status(root))}
        problems = [{"file": path, "problem": "only in-scope unit test files may change"} for path in sorted(changed - scope)]
        problems += [{"file": path, "problem": "intent file missing"} for path in sorted(intent_files)
                     if not (root / path).is_file()]
        if problems:
            return [], problems
        try:
            self._check_blocked(parse_turn_end(answer), scope)
            tests = parse_test_first(answer, intent_files=intent_files, changed_tests=changed)
        except ValueError as exc:
            return [], [{"file": "Test-first table", "problem": str(exc)}]
        locks = self._on_main(self._test_first_locks)
        rows = []
        for path, row in tests.items():
            blob = git.worktree_blob(root, path, write=True) if path in scope else None
            if not blob:
                problems.append({"file": path, "problem": "missing, unsafe or outside the unit test scope"})
                continue
            if path in locks and blob != locks[path]["blob"]:
                problems.append({"file": path, "problem": "locked test changed; restore the locked version"})
                continue
            gate = self.ctx.gate_factory(unit_file=path)(root)
            status = (gate.unit_statuses or {}).get(path)
            missing_new = status == "load_error" and missing_new_module(gate.summary, path, self.ctx.new_design_files)
            matches = ((row["expect"] == "red" and not gate.ok and (status == "failed" or missing_new))
                       or (row["expect"] == "already_holds" and gate.ok and status == "passed"))
            if matches and gate.log_ref:
                rows.append({**row, "path": path, "status": status, "log_ref": gate.log_ref, "blob": blob})
            else:
                problem = {
                    "load_error": f"cannot load: {gate.summary}",
                    "passed": "declared red but passes",
                    "failed": "declared already_holds but fails",
                }.get(status, f"unit gate produced no verified result: {gate.summary}")
                problems.append({"file": path, "problem": problem if gate.log_ref else "unit gate did not retain a log"})
        if self._head(root) != started["start_head"] or self._merge_head(root) or (
            changed != {row[3:] for row in git._paths(git._status(root))}
        ) or any(git.worktree_blob(root, row["path"]) != row["blob"] for row in rows):
            raise _Stopped("The unit gate changed the test-first snapshot")
        return rows, problems

    def _record_test_first(self, actor, started, checked):
        locks = self._test_first_locks()
        for row in checked.files:
            if row["path"] in locks and locks[row["path"]]["blob"] != row["blob"]:
                raise _Stopped(f"Test-first lock moved while checking {row['path']}")
        self._append(actor, "TestFirstChecked", groups=started["groups"], step=started["step"], files=checked.files,
                     turn_version=started["version"], session_id=checked.session_id, received_at=_now())
        self._snapshot(actor, local=True)

    def _test_first_edits(self, root, parent=None, files=None, required=()):
        locks = self._test_first_locks()
        if not locks:
            return {}
        if files is None:
            if parent:
                with git._preview_index(root) as env:
                    files = git._paths(git._git(root, "diff", "--cached", "--name-only", "--no-renames", "-z",
                                                parent, "--", env=env).stdout)
            else:
                files = {row[3:] for row in git._paths(git._status(root))}
        return git.locked_test_edits(root, locks, set(files).union(required), write=True)

    def _test_first_rejection(self, path, reason):
        return {"file": path, "cause": "test_first_locked", "detail": reason}

    def _review_test_disputes(self, actor, tasks, root, answer, edits):
        if not edits:
            return {}, ()
        try:
            why = parse_test_disputes(answer)
        except ValueError as exc:
            return {}, tuple(self._test_first_rejection(path, str(exc)) for path in edits)
        rejected = []
        disputed = {}
        for path, (lock, new) in edits.items():
            if not new or path not in why:
                reason = "Keep the locked test as a regular file" if not new else "No Test disputes row for the locked test"
                rejected.append(self._test_first_rejection(path, reason))
            else:
                disputed[path] = (lock, new)
        if not disputed:
            return {}, tuple(rejected)
        outside = {path: OutsideFile("test_first_locked", tuple(lock["groups"]))
                   for path, (lock, _) in disputed.items()}
        evidence = {path: {key: lock[key] for key in ("expect", "log_ref", "why")}
                    for path, (lock, _) in disputed.items()}
        diff = "\n\n".join(
            f"{path}\n" + git._git(root, "diff", "--no-ext-diff", lock["blob"], new, "--").stdout.decode("utf-8", "replace")
            for path, (lock, new) in disputed.items()
        )
        packet = reviewer_scope_packet(self.ctx.plan, tasks, outside=outside,
                                               reasons={path: why[path] for path in disputed}, diff=diff,
                                               test_first_evidence=evidence)
        _, verdicts = self._formatted(actor, f"reviewer-scope-{actor.id}", root, "reviewer-scope", packet,
                                      lambda text: parse_scope_review(text, disputed), read_only=True)
        accepted = {}
        for path, verdict in verdicts.items():
            lock, new = disputed[path]
            row = {"file": path, "old_blob": lock["blob"], "new_blob": new, "why": why[path], "reason": verdict.reason,
                   "groups": tasks, "test_first_turn": lock["turn_version"]}
            if verdict.verdict == "accept":
                accepted[path] = row
            else:
                self._on_main(self._append_test_dispute, actor, "TestDisputeRejected", row)
                rejected.append(self._test_first_rejection(path, verdict.reason))
        return accepted, tuple(rejected)

    def _append_test_dispute(self, actor, kind, fields):
        self._append(actor, kind, **fields)

    def _existing_integration_checks(self, root, changed):
        if not changed:
            return set()
        baseline = self.record["approval_commit"]
        existing = git._paths(git._git(
            root, "ls-tree", "-r", "-z", "--name-only", baseline, "--", *(f":(literal){path}" for path in changed),
        ).stdout)
        if not existing:
            return set()

        def read_manifest(path):
            return git._git(root, "show", f"{baseline}:{path}", check=False).stdout

        names = {}
        for directory in self.record["package_dirs"]:
            path = (PurePosixPath(directory) / "package.json").as_posix()
            try:
                manifest = json.loads(read_manifest(path))
            except ValueError:
                continue
            if isinstance(manifest, dict) and isinstance(manifest.get("name"), str):
                names[manifest["name"]] = directory
        commands = [(argv, stage.cwd)
                    for stage in resolve_verification_stage_specs(self.ctx.verification_policy, run_id=self.ctx.run_id)
                    if stage.stage_id in _CHECK_STAGES
                    for argv in (stage.argv, *stage.additional_argv)]
        entries = stage_entry_files(commands, names, read_manifest=read_manifest)
        planned = {row["path"] for row in self.ctx.plan.get("tests", ())}
        suffixes = tuple(self.test_rules.get("test_suffixes", ()))
        roots = self.test_rules.get("e2e_roots", ())
        return {path for path in existing if path in entries or path in planned or path.endswith(suffixes)
                or is_e2e_spec(path, roots)}

    def _review_existing_integration_checks(self, actor, root, answer, *, excluded):
        changed = {row[3:] for row in git._paths(git._status(root))}
        files = self._existing_integration_checks(root, changed - excluded)
        if not files:
            return {}
        reasons = parse_test_disputes(answer)
        diff = git.worktree_diff(root, sorted(files))
        task = reviewer_existing_checks_packet(files, reasons=reasons, diff=diff)
        _, verdicts = self._formatted(
            actor, "reviewer-scope-integration", root, "reviewer-scope", task,
            lambda text: parse_existing_check_review(text, files, reasons=reasons, known_ids=self.ctx.known_ids),
            read_only=True,
        )
        return verdicts

    def _check_test_first_commit(self, actor, root, parent, editable_head, reviewed, check, allowed, message, required):
        edits = self._test_first_edits(root, parent, required=required)
        causes = tuple(self._test_first_rejection(path, "The locked test or its reviewed edit changed")
                       for path, (lock, new) in edits.items()
                       if path not in reviewed or (lock["blob"], new) != (reviewed[path]["old_blob"], reviewed[path]["new_blob"]))
        if causes:
            return git.QueueResult("scope_rejected", files=tuple(row["file"] for row in causes)), causes
        if self._head(root) != editable_head or self._merge_head(root) != parent:
            raise _Stopped("A worker changed the Harness-owned Git state")
        # Serialize the check, commit and lock journal update. Run the real gate back on the worker.
        result = check(root, scope=allowed, barrels=(), gate=lambda _: git.GateResult(True, "scope", "", ""), message=message)
        if result.sha:
            if required or edits:
                locks = self._test_first_locks()
                expected = {path: locks[path]["blob"] for path in required}
                expected.update({path: new for path, (_, new) in edits.items()})
                changed = self._mismatched_test_blobs(self._repo_blobs(result.sha), expected)
                if changed:
                    raise _Stopped("Submitted commit differs from the checked tests: " + ", ".join(sorted(changed)))
            for path in edits:
                self._append(actor, "TestDispute", sha=result.sha, **reviewed[path])
        return result, ()

    @staticmethod
    def _mismatched_test_blobs(blobs, expected):
        return {path for path, oid in expected.items() if path not in blobs
                or not blobs[path][0].startswith("100") or blobs[path][1] != oid}

    def _merge_test_first_expectations(self, incoming):
        # Only enforce tests delivered to H or included in this queue item.
        # A parallel worker can already have locked a test in its own worktree.
        delivered = set(incoming)
        for row in self.events:
            if row["type"] == "MergeFinished" and row["result"] == "merged":
                delivered.update((row["sha"], *row.get("carried", ())))
        turns = {row["test_first_turn"] for row in self.events if row["type"] == "TurnChecked"
                 and row.get("sha") in delivered and row.get("test_first_turn") is not None}
        expected = {}
        for row in self.events:
            if row["type"] == "TestFirstChecked" and row["turn_version"] in turns:
                for file in row["files"]:
                    expected.setdefault(file["path"], file["blob"])
            elif row["type"] == "TestDispute" and row["sha"] in delivered and self._active_test_first_event(row):
                expected[row["file"]] = row["new_blob"]
        return expected

    def _test_first_report(self):
        return test_first_report([row for row in self.events if self._active_test_first_event(row)])

    def _stage_test_first(self, *, base=False):
        if not self.ctx.test_first:
            return None
        self._audit_test_first_head()
        turns = [row for row in self._test_first_report()["turns"] if row["files"] and (not base or row["agent_id"] == "base")]
        if not turns:
            return None
        lines = ["# Test-first", "", "| Turn | File | Proves | Expect | Status | T log ref | Green gate log ref | Why |",
                 "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        disputes = []

        def log(ref, name):
            path = self.ctx.store.repo_root / ref if ref else None
            if path and path.is_file():
                return self.ctx.worktrees.stage_local_file(None, name=name, text=path.read_text(encoding="utf-8"))
            return ref or ""

        def table_row(cells):
            return "| " + " | ".join(cell.replace("|", r"\|").replace("\n", "<br>") for cell in cells) + " |"

        for index, row in enumerate(turns, 1):
            turn = f"{row['agent_id']} · {', '.join(row['groups'])}"
            green = log(row["green_log_ref"], f"test-first-{index}-green.json")
            for ordinal, file in enumerate(row["files"], 1):
                red = log(file["log_ref"], f"test-first-{index}-{ordinal}-test.json")
                lines.append(table_row((turn, file["path"], file["proves"], file["expect"], file["status"],
                                        red, green, file["why"])))
            disputes.extend(row["disputes"])
        if disputes:
            lines += ["", "## Accepted disputes", "", "| File | Commit | Why | Reviewer reason |", "| --- | --- | --- | --- |"]
            lines.extend(table_row((row["file"], row["sha"], row["why"], row["reason"])) for row in disputes)
        return self.ctx.worktrees.stage_local_file(None, name="test_first.md", text="\n".join([*lines, ""]))
