"""Gọi agent và kiểm kết quả của từng lượt thực thi.

Cùng một bộ kiểm phạm vi và gate được dùng khi agent làm việc riêng và khi
lượt chạy trực tiếp trên worktree tích hợp.

    _turn_job → _call → kiểm câu trả lời và phạm vi → _gate
    _direct_turn → _record_check → _finish_direct_commit (khi có commit)

Journal ghi thời gian, kết quả và nguyên nhân dừng của lượt. Số lần trả lại
lượt do vi phạm quy tắc lệnh và thời gian chờ bộ nhớ đều có giới hạn."""

from __future__ import annotations

from collections.abc import Collection
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
from threading import Event

from . import agent_state as states
from . import merge_queue as git
from ....agents.execution.answers import TurnEnd, parse_turn_end
from ....agents.execution.findings import (
    finding_case_name,
    finding_line,
    finding_selectors,
    finding_tests_packet,
    is_e2e_spec,
    is_unit_test,
    parse_finding_tests,
    parse_product_fixes,
    parse_rejected_findings,
)
from ....agents.execution.scope import (
    classify_outside_files,
    is_protected_path,
    parse_out_of_scope,
    parse_scope_review,
    reasons_only_packet,
    reviewer_scope_packet,
    write_scope,
)
from ....agents.execution.turn import SEED_TEST_INSTRUCTIONS, turn_packet, turn_test_intents
from ....core.errors import HarnessError
from ....workers.codex import CodexMcp, CodexTurn
from ....repo_context.plan_facts import package_of
from ....repo_context.manifests import package_workspaces
from ....verification.registry import resolve_verification_preparation_specs
from .e2e import e2e_command
from ..agent_tools import finding_edits as hoc_finding_edits, turn_selfcheck as hoc_turn_selfcheck
from .shared import (
    _Actor, _Checked, _INTERRUPT, _Interrupted, _MEMORY_WAIT_SAMPLES, _Stopped, _TestFirstChecked, _now,
    _qa_role, _qa_writer,
)

_G15_RETURNS = 2  # G15 blocks one turn may get back before it stops the run (owner 2026-11-29)
_MEMORY_RETURNS = 6  # memory pauses and held-back browser runs one QA turn may wait out
_DB_STAGES = ("database_ready", "migrate_and_seed")
_UX_TURN_TIMEOUT = 3600  # ux fixes the UI, adapts journeys and browser specs and runs them in one turn (owner 2026-12-01)


class _Turns:
    """Gọi agent, kiểm phạm vi và ghi nhận kết quả lượt."""

    def _db_package(self) -> tuple[list[str], str | None]:
        specs = resolve_verification_preparation_specs(self.ctx.verification_policy, run_id=self.ctx.run_id)
        trigger = next((spec.trigger_path for spec in specs if spec.preparation_id == "generated_source_setup"), None)
        if trigger is None:
            return [], None
        dirs = [PurePosixPath(row["manifest"]).parent.as_posix() for row in package_workspaces(self.h)]
        package = package_of(trigger, dirs)
        return dirs, package if package or "." in dirs else None

    def _gate(
        self, root: Path, previous: str | None = None, *, finding_unit_files: frozenset[str] = frozenset(),
        required_green_unit_files: frozenset[str] = frozenset(),
    ) -> git.GateResult:
        extras = ()
        db_package = self.record.get("db_package")
        if previous and db_package is not None:
            changed = git._changed(root, previous, "HEAD")
            if any(package_of(path, self.record["package_dirs"]) == db_package for path in changed):
                extras = _DB_STAGES
        options = {}
        allowed = self._on_main(self._allowed_red_unit_files)
        if allowed:
            options["allowed_red_unit_files"] = allowed
        if finding_unit_files:
            options["finding_unit_files"] = finding_unit_files
        if required_green_unit_files:
            options["required_green_unit_files"] = required_green_unit_files
        return self.ctx.gate_factory(extra_stage_ids=extras, **options)(root)

    def _base_barrel_gate(self, root: Path) -> git.GateResult | None:
        if not self.barrels:
            return None
        # A repair may leave a failed base commit in HEAD's ancestry. Check the complete base delta.
        changed = git._changed(root, self.record["approval_commit"], "HEAD")
        return git.barrel_gate(root, changed & self.barrels)

    def _actor_events(self, actor: _Actor, kind: str) -> list[dict[str, object]]:
        return [event for event in self.events if event["type"] == kind and event["agent_id"] == actor.id]

    def _unfinished(self, actor: _Actor) -> dict[str, object] | None:
        starts = self._actor_events(actor, "TurnStarted")
        completed = (*self._actor_events(actor, "TurnChecked"), *self._actor_events(actor, "TestFirstChecked"))
        if starts and starts[-1]["version"] > max((row["version"] for row in completed), default=0):
            return starts[-1]
        return None

    def _call(
        self, actor: _Actor, role: str, root: Path, kind: str, task: str, *,
        read_only: bool = False, format_only: bool = False, blocked: int = 0, continuation: str | None = None,
        held: int = 0, mcp: CodexMcp | None = None, env: dict[str, str] | None = None,
    ) -> CodexTurn:
        """One worker turn. `continuation` is what a resumed Codex thread gets instead of `task` (the thread already
        holds the task; owner 2026-11-29: "continue" is enough), `task` stays complete for a fresh session. `env` is
        the environment of a session the caller already opened (SU's ux turn runs tests on its services).

        During a parallel QA batch the memory guard may pause the turn or hold back one of its browser runs; the
        turn then waits for memory and continues in its session (`held` counts those, `_MEMORY_RETURNS` at most)."""

        if self.stop.is_set():
            raise _Interrupted("Execution is stopping")
        start = _now()
        reply = None
        failure = None
        transport_failed = False
        returned = None
        memory = None
        guard = self._memory if _qa_writer(role) else None
        cancel = Event() if guard else None
        machine = {"cancel": cancel} if guard else {}
        if mcp is not None:
            machine["mcp"] = mcp
        try:
            if guard:
                with self._qa_live_lock:
                    self._qa_starts += 1
                    self._qa_live[role] = (self._qa_starts, cancel)
            measured = next((row for row in reversed(self.events)
                             if row["type"] == "TurnMeasured" and row["role"] == role
                             and (not self._in_su or row.get("ux_epoch") == self._stage_epoch("SU"))), None)
            if measured and measured.get("transport_failed"):
                continuation = continuation or (
                    f"Continue where you stopped: your previous turn was cut off ({measured.get('error')}). Your "
                    "work so far is in the worktree. Finish the same task and end your answer exactly as it asks.")
                if not task.startswith(_INTERRUPT):
                    task = _INTERRUPT + "\n\n" + task
            timeout = max(self.ctx.timeout, _UX_TURN_TIMEOUT) if role == "ux" else self.ctx.timeout
            if env is not None:
                session = lambda _root: nullcontext(env)  # noqa: E731 - the caller's open session
            elif _qa_writer(role):
                shared = (self._qa_envs or {}).get(role) or self._qa_env
                session = (lambda _root: nullcontext(shared)) if shared is not None else self.ctx.qa_session
            else:
                session = self.ctx.e2e_session if self._runs_specs(role, kind) else None
            if session:
                finding_writer = role == "integration" and (
                    kind == "finding_tests" or (kind == "fix" and (self._unfinished(actor) or {}).get("finding_tests")))
                seed_session = self.ctx.seed_test_session if finding_writer and not format_only else None
                with session(root) as turn_env, (seed_session(root) if seed_session else nullcontext({})) as seed_env:
                    reply = self.ctx.worker.turn(role=role, root=root, task=task, timeout=timeout,
                                                 read_only=read_only, env={**turn_env, **seed_env}, continuation=continuation, **machine)
            else:
                reply = self.ctx.worker.turn(role=role, root=root, task=task, timeout=timeout,
                                             read_only=read_only, continuation=continuation, **machine)
            if reply.outside:
                raise _Stopped("G13 outside worktree: " + ", ".join(reply.outside))
            if (read_only or format_only) and reply.touched:
                raise _Stopped(f"{kind} turn edited files")
            return reply
        except Exception as exc:
            failure = str(exc)
            if isinstance(exc, HarnessError) and exc.error_code in {"llm_transport_failed", "run_stop_requested"}:
                transport_failed = True
                with self.stop_lock:
                    if self.transport_error is None:
                        self.transport_error = exc
                    self.stop.set()
                raise _Interrupted(failure) from exc
            if isinstance(exc, HarnessError) and exc.error_code == "hoc_forbidden_command" and blocked < _G15_RETURNS:
                # G15 returns the turn to its agent in the same session (owner 2026-11-29): the worker killed the
                # command as it started, and all three G15 stops of r4 were harmless commands that stopped a run.
                returned = failure
            elif (isinstance(exc, HarnessError) and exc.error_code == "hoc_turn_paused"
                  and guard is not None and held < _MEMORY_RETURNS):
                memory = exc.error_code
            else:
                self._fail(actor, failure)
                raise
        finally:
            if guard:
                with self._qa_live_lock:
                    self._qa_live.pop(role, None)
                if self._browsers is not None:  # a killed Playwright never gives its browser slot back
                    self._browsers.release_holder(((self._qa_envs or {}).get(role) or {}).get("SDLC_QA_COPY", ""))
            self._on_main(self._measure, actor, kind, role, start, _now(), reply, failure, format_only, transport_failed)
        if memory == "hoc_turn_paused":
            waited, level = self._wait_after_pause(guard)
            self._qa_event("QaPaused", role=role, free_mb=guard.free_mb, reserve_mb=guard.reserve_mb, resume_mb=level,
                           waited_seconds=waited, detail=failure[:300])
            if waited is None:
                raise _Stopped(f"{role} was paused for memory and free RAM did not stay at {level} MB within "
                               f"{_MEMORY_WAIT_SAMPLES * guard.interval / 60:.0f} min; free RAM, then resume-execution")
            note = ("The Harness paused your previous turn because the machine ran short of memory; there is memory "
                    "again now. Continue where you stopped (your work so far is in the worktree) and end your answer "
                    "exactly as the task asks.")
            return self._call(actor, role, root, kind, note + "\n\n" + task, read_only=read_only,
                              format_only=format_only, blocked=blocked, continuation=note, held=held + 1, mcp=mcp,
                              env=env)
        action = "MCP tools" if returned.startswith("G15 forbidden MCP tool ") else "commands"
        note = (f"G15: the Harness stopped one of your {action} as it started.\n{returned}\nDo not run it again. "
                "Continue the same task without it and end your answer exactly as the task asks.")
        return self._call(actor, role, root, kind, note + "\n\n" + task, read_only=read_only,
                          format_only=format_only, blocked=blocked + 1, continuation=note, held=held, mcp=mcp, env=env)

    def _measure(self, actor, kind, role, start, end, reply, failure, format_only, transport_failed) -> None:
        self._append(actor, "TurnMeasured", turn_kind=kind, role=role, started_at=start, ended_at=end,
                     usage=reply.completion.usage if reply else {}, session_id=reply.session_id if reply else None,
                     error=failure, format_only=format_only, transport_failed=transport_failed,
                     **({"stage": "SA", "qa_epoch": self._stage_epoch("SA")} if self._in_sa else
                        {"qa_epoch": self.record.get("qa_epoch", 0)} if _qa_role(role) else {}))
        if _qa_writer(role):
            self._turn_alert(actor, role, start, end, failure)

    def _turn_alert(self, actor, role, start, end, failure) -> None:
        """Log (never block) a QA writer turn that ran far longer than its peers or hit the time limit (owner
        2026-11-29: an outlier turn usually means the Harness gave it a wrong context or tool)."""

        def minutes(row_start, row_end):
            return (datetime.fromisoformat(row_end) - datetime.fromisoformat(row_start)).total_seconds() / 60

        epoch = self.record.get("qa_epoch", 0)
        totals: dict[str, float] = {}  # a group's time is the sum of its turns (r4 epoch 3: g1 = 30 + 18 min)
        for row in self.events:
            if row["type"] == "TurnMeasured" and _qa_writer(str(row["role"])) and row.get("qa_epoch", 0) == epoch:
                totals[row["role"]] = totals.get(row["role"], 0.0) + minutes(row["started_at"], row["ended_at"])
        took = totals.get(role, minutes(start, end))
        if failure and "TimeoutExpired" in failure:
            reason = "the turn hit the turn time limit"
        else:
            peers = sorted(value for name, value in totals.items() if name != role)
            already = any(row["type"] == "TurnAlert" and row["role"] == role and row.get("qa_epoch", 0) == epoch
                          and "median" in row["reason"] for row in self.events)
            if already or len(peers) < 2 or took < 10 or took <= 1.5 * peers[len(peers) // 2]:
                return  # 10 min: short turns (and fake ones) jitter too much to compare
            reason = f"the group ran {took:.1f} min against a peer median of {peers[len(peers) // 2]:.1f} min"
        self._append(actor, "TurnAlert", role=role, minutes=round(took, 1), reason=reason, qa_epoch=epoch)

    def _formatted(self, actor, role, root, kind, task, parse, *, read_only=False, mcp=None, env=None):
        options = {"mcp": mcp} if mcp is not None else {}
        if env is not None:
            options["env"] = env
        reply = self._call(actor, role, root, kind, task, read_only=read_only, **options)
        try:
            return reply, parse(reply.completion.content)
        except ValueError as exc:
            # The retry names what was unreadable (r4 epoch 4: two QA reviewers, told nothing, repeated the same
            # verdict and stopped the run), like the QA writers' own retry in `_qa_turn`.
            reply = self._call(
                actor, role, root, kind,
                f"Format-only retry. Do not change any file.\nThe Harness could not read your answer: {exc}\n\n" + task,
                read_only=read_only, format_only=True, **options,
            )
        return reply, parse(reply.completion.content)

    def _scope(self, actor: _Actor, tasks: Collection[str]) -> tuple[frozenset[str], set[str]]:
        claims = self._claims()
        extensions = {path for path, owner in claims.items() if owner == actor.id
                      and not is_protected_path(path, self.protected_paths)}
        foreign = claims.keys() - extensions
        scope = write_scope(self.ctx.plan, list(tasks), barrels=self.barrels)
        allowed = (scope | extensions) - foreign - self._locked_tests()
        return frozenset(path for path in allowed if not is_protected_path(path, self.protected_paths)
                         and not self._qa_reserved(path)), extensions

    def _qa_reserved(self, path):
        return self.ctx.qa_enabled and os.path.normcase(path).replace("\\", "/").startswith("tests/qa/")

    def _accept(self, actor: _Actor, tasks: list[str], files: tuple[str, ...], evidence: dict) -> tuple[dict, ...]:
        claims = self._claims()
        conflicts = tuple(self._parallel(path, (), (claims[path],)) for path in files
                          if path in claims and claims[path] != actor.id)
        if not conflicts:
            self._append(actor, "ScopeExtended", groups=tasks, files=files, evidence=evidence)
        return conflicts

    def _parallel(self, path: str, tasks, agents) -> dict[str, str]:
        return {"file": path, "cause": "parallel",
                "detail": f"Tasks {', '.join(tasks) or 'none'} · agents {', '.join(agents)}"}

    def _check_blocked(self, status: TurnEnd, scope: Collection[str]) -> None:
        if status.status == "blocked":
            if status.path in scope:
                raise _Stopped(f"G14 BLOCKED cited a path inside the turn scope: {status.path}")
            raise _Stopped(f"BLOCKED: {status.path} {status.reason}")

    def _review_scope(self, actor, tasks, root, files, answer, scope, parent, repair_requests, *,
                      region_files=(), finding_writer=False):
        outside = classify_outside_files(
            self.ctx.plan, files, mode=self.ctx.mode, agent_id=actor.id, barrels=self.barrels,
            claims=self._on_main(self._claims),
            concurrent=None if self.record.get("wave_prepared") else (),  # before the wave only the base works
        )
        if set(outside) != set(files):
            raise _Stopped("A shared barrel was unexpectedly rejected by the scope check")
        strict = tuple(self._parallel(path, item.tasks, item.agents) for path, item in outside.items()
                       if item.kind == "parallel")
        if strict and not repair_requests:
            return strict, {}

        def reasons(text):
            entries = parse_out_of_scope(text)
            if entries.keys() - outside.keys() <= set(region_files) and outside.keys() <= entries.keys():
                return {path: entries[path] for path in outside}
            raise ValueError("Missing or unexpected Out of scope rows")

        try:
            why = reasons(answer)
        except ValueError:
            self_check = hoc_turn_selfcheck.stage(self.ctx.worktrees, actor.number, scope=sorted(scope),
                                                 outside_files=sorted(files))
            report = self._call(actor, actor.id, root, "reasons", reasons_only_packet(files) + self_check,
                                format_only=True)
            self._check_blocked(parse_turn_end(report.completion.content), scope)
            why = reasons(report.completion.content)
        diff = git.worktree_diff(root, files, against=parent or "HEAD")
        task = reviewer_scope_packet(self.ctx.plan, tasks, outside=outside, reasons=why, diff=diff,
                                             repair_requests=repair_requests)
        if finding_writer:
            task += ("\nJudge the need for each outside test file and the impact of its diff on other tests or "
                     "consumers. For an adverse impact, cite the changed code, when it runs, and what it affects. "
                     "The final finding review assesses overall coverage.")
        _, verdicts = self._formatted(
            actor, f"reviewer-scope-{actor.id}", root, "reviewer-scope", task,
            lambda text: parse_scope_review(text, files), read_only=True,
        )
        rejected = tuple({"file": path, "cause": "review_rejected", "detail": item.reason}
                         for path, item in verdicts.items() if item.verdict == "reject")
        evidence = {path: {"class": outside[path].kind, "why": why[path], "reason": item.reason}
                    for path, item in verdicts.items()}
        if repair_requests:
            for path, item in verdicts.items():
                evidence[path].update(verdict=item.verdict, agents=outside[path].agents, tasks=outside[path].tasks)
            if not rejected and git.worktree_diff(root, files, against=parent or "HEAD") != diff:
                raise _Stopped("The product repair diff changed during scope review")
            return rejected, evidence
        if rejected:
            return rejected, {}
        return self._on_main(self._accept, actor, tasks, files, evidence), {}

    def _start(self, actor, tasks, kind, *, fix=None, fixes=None, sync_head=None, step=None,
               route_id=None, integration_pass=None, count_fix=True, finding_tests=None, test_first=None):
        root = self.ctx.worktrees.root(actor.number)
        state = self._state(actor)
        inbox = states.undelivered(state, self._projectable())
        self._append(actor, "Delivered", delivered_version=state["state_version"])
        started = self._append(
            actor, "TurnStarted", groups=tasks, turn_kind=kind, fix=kind == "fix" and count_fix, fix_packet=fix,
            fixes=fixes, sync_head=sync_head, start_head=self._head(root), started_at=_now(),
            step=step, route_id=route_id, integration_pass=integration_pass, finding_tests=finding_tests,
            **({"test_first_version": test_first["version"]} if test_first else {}),
        )
        self._snapshot(actor, local=True)
        return started, inbox

    def _resume_inbox(self, actor, started) -> list[dict[str, object]]:
        earlier = [event for event in self._projectable() if event["version"] < started["version"]]
        deliveries = [event for event in earlier if event["type"] == "Delivered" and event["agent_id"] == actor.id]
        after = deliveries[-2]["delivered_version"] if len(deliveries) > 1 else 0
        self._snapshot(actor, local=True)
        return states.undelivered({"agent_id": actor.id, "delivered_version": after}, earlier)

    def _unit_intents(self, tasks):
        return [row for row in turn_test_intents(self.ctx.plan, tasks) if row["level"] == "unit"]

    def _start_code(self, actor, tasks, kind):
        if not self.ctx.test_first:
            return self._start(actor, tasks, kind)
        checked = self._pending_test_first(actor)
        if checked:
            root = self.ctx.worktrees.root(actor.number)
            self._check_test_first_blobs(root, checked)
            return self._start(actor, tasks, kind, test_first=checked)
        step = "test-first-" + "+".join(tasks)
        if self._unit_intents(tasks):
            return self._start(actor, tasks, "test_first", step=step)
        if not any(row["step"] == step for row in self._actor_events(actor, "TestFirstSkipped")):
            self._append(actor, "TestFirstSkipped", groups=tasks, step=step, reason="no_unit_intents")
        return self._start(actor, tasks, kind)

    def _turn_job(self, actor, started, inbox, interrupted=False) -> _Checked | _TestFirstChecked:
        if self.stop.is_set():
            raise _Interrupted("Execution is stopping")
        root = self.ctx.worktrees.root(actor.number)
        if started["turn_kind"] == "test_first":
            return self._test_first_job(actor, root, started, inbox, interrupted)
        tasks = started["groups"]
        kind, sync = started["turn_kind"], started.get("sync_head")
        fix = dict(started["fix_packet"]) if started.get("fix_packet") else None
        parent = self._merge_head(root)
        pending = ()
        current_head = self._head(root)
        if interrupted and current_head != started["start_head"]:
            parents = git._git(root, "show", "-s", "--format=%P", "HEAD").stdout.decode("ascii").split()
            if not sync or parents != [started["start_head"], sync]:
                raise _Stopped("Interrupted turn left an unrecorded commit")
        if sync and parent is None and current_head == started["start_head"]:
            if not interrupted or not git._status(root):
                pending = self.ctx.worktrees.merge(actor.number, sha=sync, attributes_file=self.attributes,
                                                   keep_conflict=True)
                parent = self._merge_head(root)
                if parent is None:
                    self._prepare(actor)
            elif git._git(root, "merge-base", "--is-ancestor", sync, "HEAD", check=False).returncode != 0:
                raise _Stopped("Interrupted repair has uncommitted edits before H was synced")
        if parent:
            pending = pending or tuple(sorted(git._paths(git._git(root, "diff", "--name-only", "-z",
                                                                  "--diff-filter=U", "--").stdout)))
        scope_tasks = list(actor.units) if parent else tasks
        scope, extensions = self._on_main(self._scope, actor, scope_tasks)
        route_id = started.get("route_id")
        route = self._on_main(self._routed_request, actor, route_id) if route_id else None
        repair_requests = (route["requests"] if route and route["kind"] == "integration"
                           and self.record.get("wave_done") and not self.record.get("integration_done") else ())
        if route and route["kind"] == "reviewer" and self.record.get("integration_done") and not self.record.get("final_review_done"):
            repair_requests = route["findings"]
        outside_conflicts = set(pending) - scope
        if repair_requests and outside_conflicts:
            locked_findings = self._on_main(self._locked_tests)
            outside_conflicts = {path for path in outside_conflicts if path in locked_findings or self._qa_reserved(path)
                                 or is_protected_path(path, self.protected_paths)
                                 or path.casefold().startswith("docs/sdlc-local/")}
        if outside_conflicts:
            raise _Stopped("Merge conflicts outside total agent scope: " + ", ".join(sorted(outside_conflicts)))
        if fix is not None:
            fix.update(merged_latest=bool(sync and not parent), pending_conflicts=pending)
        finding_tests = started.get("finding_tests")
        locked = self._on_main(self._locked_tests)
        authorized = {}
        if finding_tests and finding_tests.get("final_revision"):
            for item in finding_tests["findings"]:
                for path, lines in hoc_finding_edits.targets([item]).items():
                    if path in locked or item.get("dispute_decision"):
                        authorized.setdefault(path, set()).update(lines)
        scope = set(scope) | authorized.keys()
        test_first_locks = self._on_main(self._test_first_locks)
        test_first = next((row for row in reversed(self.events) if row["type"] == "TestFirstChecked"
                           and row["agent_id"] == actor.id and row["groups"] == tasks), None) if self.ctx.test_first else None
        required_tests = frozenset(row["path"] for row in test_first["files"]) if test_first else frozenset()
        packet = turn_packet(
            self.ctx.plan, tasks, mode=self.ctx.mode, role=actor.id, barrels=self.barrels,
            new_design_files=self.ctx.new_design_files, typecheck=self.commands["typecheck"], unit=self.commands["unit"],
            events=inbox, fix=fix, extensions=extensions, integration_pass=started.get("integration_pass"),
            integration_facts=self.ctx.integration_facts,
            e2e_command=e2e_command() if self._runs_specs(actor.id, kind) else None,
            expect_red=finding_tests is not None, protected_paths=self.protected_paths,
            test_first_locked=test_first_locks.keys(),
            repair_requests=repair_requests,
        )
        if locked and not finding_tests:
            packet += "\nFinding tests locked for the rest of the run: " + ", ".join(sorted(locked)) + "\n"
        if finding_tests:
            packet += finding_tests_packet(
                finding_tests["findings"], correction=finding_tests["correction"], locked=locked - authorized.keys(),
                unit_dirs=self.unit_dirs, final_revision=finding_tests.get("final_revision", False),
            )
            if self.ctx.seed_test_session and self._runs_specs(actor.id, kind):
                packet += SEED_TEST_INSTRUCTIONS
        declared = write_scope(self.ctx.plan, tasks, barrels=self.barrels) | extensions
        if parent:
            packet += ("\nA Git merge is pending. Explain any necessary resolution outside these files for review.\n"
                       if repair_requests else "\nA Git merge is pending. Resolve it within your total agent scope.\n")
            packet += "\n".join(f"- {path}" for path in sorted(scope))
        if declared - scope and not parent:
            packet += "\nThese files are outside your current write scope: " + ", ".join(sorted(declared - scope))
        ids = {item["finding_id"] for item in route["findings"]} if route and route["kind"] == "reviewer" else None
        answer_findings = ids if ids is not None else {item["finding_id"] for item in (fix or {}).get("findings", ())}
        origin = None
        if finding_tests:
            starts = self._on_main(self._actor_events, actor, "TurnStarted")
            origin = next(row["start_head"] for row in starts if row.get("step") == started["step"])
        packet += hoc_turn_selfcheck.stage(
            self.ctx.worktrees, actor.number, scope=sorted(scope), units=sorted(self.unit_owners), findings=sorted(answer_findings),
            # The merge gate compares a staged preview against MERGE_HEAD. Check table shape here without staging it.
            check_worktree=parent is None and not finding_tests,
            locked_tests={path: {"blob": lock["blob"]} for path, lock in test_first_locks.items()},
            required_locked_tests=sorted(required_tests),
            **({"region_base": origin, "region_targets": {p: list(lines) for p, lines in authorized.items()}}
               if authorized else {}),
        )
        if interrupted:
            packet = _INTERRUPT + "\n\n" + packet
        message = f"H-OC {actor.id} {kind}: {', '.join(tasks)}"
        editable_head = self._head(root)
        roots = self.test_rules.get("e2e_roots", ())

        def is_test(path):
            return is_e2e_spec(path, roots) or is_unit_test(path, self.test_rules)

        previous_selections = []
        if finding_tests and finding_tests["correction"]:
            previous_selections = [selection for row in self._on_main(self._actor_events, actor, "TurnChecked")
                                   if row["result"] in {"queued", "no_changes"}
                                   for selection in row.get("finding_tests", ())]

        case_moves = {}
        regions, region_feedback = {}, {}

        def parse(text):
            nonlocal regions, region_feedback
            case_moves.clear()
            status = parse_turn_end(text)
            if not finding_tests or status.status == "blocked":
                return status, None
            changed = {record[3:] for record in git._paths(git._status(root))}
            if any(not is_test(path) for path in changed):
                return status, None  # The test-only scope rejection takes precedence over the table.
            turn_files = (changed | git._changed(root, origin, editable_head)) - (locked - authorized.keys())
            new_unit_paths = set()
            previous_units = {}
            if finding_tests.get("final_revision"):
                previous_units = {row["path"]: row["finding_id"] for row in finding_tests["findings"]
                                  if row.get("level") == "unit"}
            if self.unit_dirs:
                for path in turn_files:
                    file = root / path
                    if (is_unit_test(path, self.test_rules) and PurePosixPath(path).parent.as_posix() in self.unit_dirs
                            and file.is_file() and file.resolve() == file
                            and (path in previous_units or not git._git(root, "ls-tree", "-z", origin, "--",
                                                                       f":(literal){path}").stdout)):
                        new_unit_paths.add(path)
            result, regions, region_feedback = hoc_finding_edits.assess(root, origin, authorized, text)
            if region_feedback:
                return status, None
            modified, removed, moves = result
            case_moves.update(moves)
            selection = parse_finding_tests(
                text, [item["finding_id"] for item in finding_tests["findings"]], scope | (changed - locked) | (locked & declared),
                roots, new_unit_paths=new_unit_paths, changed_paths=turn_files, correction=finding_tests["correction"],
                allow_untestable={item["finding_id"] for item in finding_tests["findings"]
                                  if finding_tests.get("final_revision") and (item.get("untestable_reason")
                                      or item.get("dispute_decision") == "invalid_finding")},
                previous_unit_owners=previous_units,
                previous_selections=[hoc_finding_edits.relocate(row, moves) for row in previous_selections],
            )
            if authorized or any(item.get("dispute_decision") for item in finding_tests["findings"]):
                by_id = {row["finding_id"]: row for row in selection}
                for item in finding_tests["findings"]:
                    if not item.get("dispute_decision"):
                        continue
                    choice = by_id[item["finding_id"]]
                    retained = set()
                    for case in finding_selectors(item):
                        if finding_case_name(case) not in removed:
                            retained.add(finding_case_name(hoc_finding_edits.relocate(case, moves)))
                    new = {finding_case_name(c) for c in finding_selectors(choice)}
                    targets = set(item["review_tests"])
                    if targets - {"new"} - modified or retained - new or (removed - retained).intersection(new):
                        raise ValueError(f"{item['finding_id']}: revise the specified cases and declare every retained case")
                    additions = [c for c in finding_selectors(choice) if finding_case_name(c) not in retained]
                    if item["dispute_decision"] == "repair_test" and (not new or
                            ("new" in targets and not any(c["path"] in turn_files for c in additions))):
                        raise ValueError(f"{item['finding_id']}: declare a corrected runnable test")
            return status, selection

        replay = self.record.get("scope_review_replay", {})
        last_check = next((row for row in reversed(self._actor_events(actor, "TurnChecked"))
                           if row.get("route_id") == route_id), None) if replay and route_id else None
        replaying = last_check is not None and last_check["version"] == replay["check_version"]
        if replaying:
            patch = git._git(root, "diff", "--no-ext-diff", "--binary", "HEAD").stdout
            if (parent or editable_head != replay["head"] or sha256(patch).hexdigest() != replay["patch_sha256"]
                    or git._git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout
                    or not states.repair_scope_rejected(last_check)):
                raise _Stopped("The worktree no longer matches the submitted scope review")
            answer, session_id = replay["answer"], last_check["session_id"]
            status, selection = parse(answer)
        else:
            reply, (status, selection) = self._formatted(actor, actor.id, root, kind, packet, parse)
            answer, session_id = reply.completion.content, reply.session_id
        self._check_blocked(status, scope)
        if started.get("test_first_version") and session_id != test_first["session_id"]:
            raise _Stopped("Test-first step C did not reuse the step T session")
        details = {"finding_tests": selection} if selection is not None else {}
        if regions and not region_feedback:
            reasons = parse_out_of_scope(answer)
            task = ("# reviewer-scope shared finding tests\nRead-only. Review the following shared-source changes "
                    "and their stated reasons. The diff omits the authorized test statements. Accept only changes "
                    "needed for these findings that preserve all other tests and their effective coverage. "
                    "Return one | File | Verdict | Reason | row per file, with accept or reject.\n" +
                    "\n".join(finding_line(item) for item in finding_tests["findings"]) + "\n" +
                    "\n".join(f"File: {p}\nWriter's reason: {reasons[p]}\n{edit['diff']}" for p, edit in regions.items()))
            _, verdicts = self._formatted(actor, "reviewer-scope-integration", root, "reviewer-scope", task,
                                          lambda text: parse_scope_review(text, regions), read_only=True)
            details["finding_region_review"] = {
                p: {**regions[p], "why": reasons[p], "verdict": v.verdict, "reason": v.reason}
                for p, v in verdicts.items()}
            for path, verdict in verdicts.items():
                if verdict.verdict == "reject":
                    region_feedback[path] = verdict.reason + "\n" + regions[path]["diff"]
        if region_feedback:
            causes = tuple({"file": p, "cause": "finding_region", "detail": why} for p, why in region_feedback.items())
            details["finding_region_repair"] = True
            return _Checked(git.QueueResult("scope_rejected", files=tuple(region_feedback)), answer, session_id,
                            causes, details)
        if case_moves:
            details["finding_case_moves"] = case_moves
        if selection is not None and finding_tests.get("final_revision"):
            details["superseded_tests"] = [item["finding_id"] for item in finding_tests["findings"]
                                           if item.get("dispute_decision") in {"repair_test", "invalid_finding"}]
            details["revised_case_files"] = sorted(authorized)
        if replaying:
            details["replays_scope_check"] = last_check["version"]
        if test_first:
            details["test_first_turn"] = test_first["turn_version"]
        if ids is not None:
            details["rejections"] = parse_rejected_findings(answer, ids)
        if actor.id == "integration" and route_id is None and (
            started.get("integration_pass") is not None or (started.get("step") or "").startswith("pipeline-repair-")
        ):
            details["product_fixes"] = parse_product_fixes(answer, self.unit_owners.keys())
        before = editable_head if actor.number is None and not finding_tests else None
        check = git.check_merge_resolution if parent else git.check_turn
        unit_files = frozenset(row["path"] for row in (selection or ()) if row["level"] == "unit")
        typecheck_only = (actor.id == "integration" and not finding_tests and not route_id
                          and not self._on_main(self._allowed_red_unit_files))

        def gate(path):
            if typecheck_only:
                return self.ctx.gate_factory(typecheck_only=True)(path)
            if actor.id == "base" and "base_commit" not in self.record:
                if failed := self._base_barrel_gate(path):
                    return failed
            return self._gate(path, before, finding_unit_files=unit_files, required_green_unit_files=required_tests)

        lock_keys = {os.path.normcase(path) for path in locked}
        edits = self._on_main(self._test_first_edits, root, parent, None, required_tests) if self.ctx.test_first else {}
        reviewable = {path: edit for path, edit in edits.items()
                      if os.path.normcase(path) not in lock_keys and not is_protected_path(path, self.protected_paths)
                      and not self._qa_reserved(path) and (not finding_tests or is_test(path))}
        reviewed, dispute_causes = self._review_test_disputes(actor, tasks, root, answer, reviewable)
        dispute_causes += tuple(self._test_first_rejection(path, "Another scope rule protects the locked test")
                                for path in edits.keys() - reviewable.keys())
        if dispute_causes:
            return _Checked(git.QueueResult("scope_rejected", files=tuple(row["file"] for row in dispute_causes)),
                            answer, session_id, dispute_causes, details)
        if actor.id == "integration":
            whole_file_edits = {path for path, lines in authorized.items() if None in lines}
            verdicts = self._review_existing_integration_checks(actor, root, answer, excluded=locked - whole_file_edits)
            if verdicts:
                details["existing_check_review"] = verdicts
            rejected = tuple({"file": path, "cause": "review_rejected", "detail": (
                f"{row['evidence']} Restore the existing checks. During integration or a pipeline repair, report a product "
                "defect in Product fixes if the restored check fails.")}
                for path, row in verdicts.items() if row["verdict"] == "weakened")
            if rejected:
                return _Checked(git.QueueResult("scope_rejected", files=tuple(row["file"] for row in rejected)),
                                answer, session_id, rejected, details)

        def checked(repair_files=()):
            for path, edit in regions.items():
                file = root / path
                if file.resolve() != file or not file.is_file() or sha256(file.read_bytes()).hexdigest() != edit["sha256"]:
                    raise _Stopped(f"Shared test changed after scope review: {path}")
            if self._head(root) != editable_head or self._merge_head(root) != parent:
                raise _Stopped("A worker changed the Harness-owned Git state")
            allowed, _ = self._on_main(self._scope, actor, scope_tasks)
            allowed = {path for path in allowed.union(unit_files, reviewed, repair_files, authorized)
                       if (os.path.normcase(path) not in lock_keys or path in authorized)
                       and not is_protected_path(path, self.protected_paths) and not self._qa_reserved(path)
                       and (not finding_tests or is_test(path))}
            if not self.ctx.test_first:
                return check(root, scope=allowed, barrels=(), gate=gate, message=message), ()
            result, causes = self._on_main(self._check_test_first_commit, actor, root, parent, editable_head,
                                           reviewed, check, allowed, message, required_tests)
            if result.sha:
                outcome = gate(root)
                result = git.QueueResult("queued" if outcome.ok else "own_gate_failed", gate=outcome, sha=result.sha)
            return result, causes

        result, causes = checked()
        if result.result == "scope_rejected":
            causes += tuple({"file": path, "cause": "finding_test_locked", "detail": "Reproduced a final-review finding"}
                           for path in result.files if os.path.normcase(path) in lock_keys)
            causes += tuple({"file": path, "cause": "protected_path", "detail": "Protected by the run's project profile"}
                            for path in result.files if is_protected_path(path, self.protected_paths))
            causes += tuple({"file": path, "cause": "qa_journey_scope", "detail": "Reserved for the SQ QA role"}
                            for path in result.files if self._qa_reserved(path))
            if finding_tests:
                causes += tuple({"file": path, "cause": "finding_test_only_tests", "detail": "Finding turns may change only tests"}
                                for path in result.files if not is_test(path))
        if result.result == "scope_rejected" and not result.conflict_markers and not causes:
            if any(path.casefold().split("/")[:2] == ["docs", "sdlc-local"] for path in result.files):
                raise _Stopped("A read-only local snapshot would enter Git")
            options = {"region_files": regions.keys(), "finding_writer": True} if finding_tests else {}
            causes, repair_review = self._review_scope(actor, tasks, root, result.files, answer, scope, parent,
                                                       repair_requests, **options)
            if repair_review:
                details["repair_scope_review"] = repair_review
            if not causes:
                result, causes = checked(repair_review)
        if result.result == "git_error":
            raise _Stopped(result.error)
        if result.result == "no_changes" and actor.number is None:
            result = git.QueueResult("no_changes", gate=gate(root))
        if result.result == "no_changes" and ids is not None:
            previous = self._on_main(self._route_rejections, actor, route_id)
            if ids != set(previous) | details["rejections"].keys():
                raise _Stopped("A finding must have a repair commit or a rejection with evidence")
            details["fulfilled"] = True
        return _Checked(result, answer, session_id, causes, details)

    def _record_check(self, actor, started, checked, *, queued: str | None = None, seq: int | None = None):
        result = checked.result
        fields = {"groups": started["groups"], "turn_kind": started["turn_kind"], "result": queued or result.result,
                  "checked_result": result.result, "files": result.files, "session_id": checked.session_id,
                  "causes": checked.causes, "conflict_markers": result.conflict_markers,
                  "fixes": started.get("fixes"), "received_at": _now(), "step": started.get("step"),
                  "route_id": started.get("route_id"), "turn_version": started["version"], **checked.details}
        if result.gate:
            fields["gate"] = asdict(result.gate)
        if result.sha:
            fields.update(sha=result.sha, seq=seq)
        if started.get("step") == "base-review" or (started.get("fix_packet") or {}).get("kind") == "reviewer":
            fields["review_answer"] = checked.answer
        self._append(actor, "TurnChecked", **fields)
        self._snapshot(actor, local=True)

    def _direct_turn(self, actor, tasks, *, kind, fix=None, step=None, route_id=None,
                     integration_pass=None, count_fix=True, finding_tests=None):
        started = self._unfinished(actor)
        interrupted = started is not None
        if started:
            if (started.get("step") != step and not (kind == "base" and started["turn_kind"] == "test_first")
                    or started.get("route_id") != route_id):
                raise _Stopped("Interrupted turn does not match the requested H task")
            inbox = self._resume_inbox(actor, started)
        elif kind == "base":
            started, inbox = self._start_code(actor, tasks, kind)
        else:
            started, inbox = self._start(actor, tasks, kind, fix=fix, step=step, route_id=route_id,
                                        integration_pass=integration_pass, count_fix=count_fix, finding_tests=finding_tests)
        checked = self._turn_job(actor, started, inbox, interrupted)
        if isinstance(checked, _TestFirstChecked):
            self._record_test_first(actor, started, checked)
            return checked
        seq = len(self._actor_events(actor, "TurnChecked")) + 1
        self._record_check(actor, started, checked, seq=seq)
        result = checked.result
        if result.result == "queued":
            self._finish_direct_commit(actor, result.sha, asdict(result.gate))
        return checked

    def _finish_direct_commit(self, actor, sha, gate):
        failures = [commit["sha"] for commit in self._state(actor)["commits"] if commit["result"] == "own_gate_failed"]
        self._append(actor, "MergeFinished", sha=sha, result="merged", integration_head=sha,
                     carried=failures, gate=gate, merged_at=_now())
        self._snapshot(actor, local=True)
