"""Chạy các nhóm task và ghép commit đã qua gate ở S3.

Mỗi agent làm việc trên worktree riêng. Hàng đợi ghép lần lượt vào worktree
tích hợp để gate kiểm đúng phiên bản có cả thay đổi của nhóm trước.

    _wave → _replay_queue → _recover_h
        → _next → _receive_turn → _integrate → _receive_merge

Journal giữ thứ tự để tiếp tục sau gián đoạn. Lượt sửa dùng phạm vi và
ngân sách của agent. Lỗi chặn được ghi trước khi dừng."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict
from queue import Empty

from ...agents.execution import agent_state as states
from ...agents.execution import merge_queue as git
from .engine.journal import _counts, _set_aside
from .engine.shared import _Actor, _Checked, _FIX_BUDGET, _S5_SCOPE_REVIEW_LIMIT, _Stopped, _TestFirstChecked, _now

_FAILURES = {"own_gate_failed", "merge_conflict", "integration_gate_failed"}


class _WaveStage:
    """Điều phối các lượt agent và hàng đợi ghép commit."""

    def _next(self, actor: _Actor) -> tuple[dict, list, bool] | None:
        started = self._unfinished(actor)
        if started:
            return started, self._resume_inbox(actor, started), True
        pending = self._pending_test_first(actor) if self.ctx.test_first else None
        if pending:
            return (*self._start_code(actor, pending["groups"], "group"), False)
        state = self._state(actor)
        if state["status"] == "stopped":
            raise _Stopped("Agent fix budget exhausted")
        if states.needs_fix(state):
            checked = self._actor_events(actor, "TurnChecked")
            last = checked[-1]
            if last["result"] == "scope_rejected":
                return (*self._start(actor, last["groups"], "fix", fix=self._fix_packet(last), fixes=last.get("fixes"),
                                     route_id=last.get("route_id"), count_fix=not states.repair_scope_rejected(last)),
                        False)
            groups = {group["group_id"] for group in state["groups"] if group["status"] == "fix_requested"}
            failures = [item for item in state["commits"] if item["result"] in _FAILURES]
            selected = next((item for item in failures if groups.intersection(item["groups"])), None)
            if selected is None:
                pending = next((row for row in reversed(self._actor_events(actor, "FixRequested"))
                                if row.get("route_id") and groups.intersection(row["groups"])), None)
                if pending is None:
                    raise _Stopped("No failed commit or routed request is recorded for the fix")
                return (*self._start(actor, pending["groups"], "fix", fix=self._route_packet(pending), sync_head=self.green,
                                     route_id=pending["route_id"], count_fix=False), False)
            related = [item for item in failures if set(item["groups"]) == set(selected["groups"])]
            latest = related[-1]
            outcome = next(event for event in reversed(self.events) if event["version"] == latest["result_version"])
            checked_for_fix = next(row for row in checked if row.get("sha") == latest["sha"])
            sync = self.green if latest["result"] in {"merge_conflict", "integration_gate_failed"} else None
            fix = self._fix_packet(outcome)
            proof = fix.get("preexisting_gate")
            if proof and any(
                row.get("fixes") == selected["sha"] and (row.get("fix_packet") or {}).get("preexisting_gate") == proof
                for row in self._actor_events(actor, "TurnStarted")
            ):
                raise _Stopped(f"Pre-existing G11 still blocks the merge on H {proof['head']}: {', '.join(proof['files'])}")
            return (*self._start(actor, selected["groups"], "fix", fix=fix, fixes=selected["sha"], sync_head=sync,
                                 route_id=checked_for_fix.get("route_id"), count_fix=proof is None), False)
        opened = {tuple(event["groups"]) for event in self._actor_events(actor, "TurnStarted")
                  if event["turn_kind"] == "group"}
        next_turn = next((turn for turn in actor.turns if turn not in opened), None)
        if next_turn:
            return (*self._start_code(actor, list(next_turn), "group"), False)
        return None

    def _receive_turn(self, actor, started, result: _Checked | _TestFirstChecked | None) -> None:
        if result is None:
            if self.stopped_by is not None:
                self._append(actor, "TurnStopped", turn_kind=started["turn_kind"], ended_at=_now())
            self._snapshot(actor, local=True)
            return
        if isinstance(result, _TestFirstChecked):
            self._record_test_first(actor, started, result)
            return
        checked = result.result
        if checked.sha:
            self.seq += 1
            commit = git.Commit(self.seq, actor.id, checked.sha, started.get("fixes"))
            effective = self.queue.submit(commit, checked)
            self._record_check(actor, started, result, queued=effective, seq=self.seq)
        else:
            self._record_check(actor, started, result)
            if checked.result == "no_changes" and not result.details.get("fulfilled"):
                self._fail(actor, "The group turn produced no changes")

    def _replay_queue(self) -> None:
        self.green = self.record["base_commit"]
        self.queue = git.MergeQueue()
        self.seq = 0
        cuts = _set_aside(self.events)  # journey commits of a set-aside review round are no longer in H
        for event in self.events:
            role, kind = event["agent_id"], event["type"]
            if kind == "QaTurnChecked" and event.get("sha") and _counts(event, cuts):
                self.green = event["sha"]
            if self.actors[role].number is None:
                if kind == "MergeFinished" and event["result"] == "merged":
                    self.green = event["integration_head"]
                continue
            if kind == "TurnChecked" and event.get("sha"):
                self.seq = event["seq"]
                item = git.Commit(self.seq, role, event["sha"], event.get("fixes"))
                status = self.queue.submit(item, git.QueueResult(event["checked_result"]))
                if status != event["result"]:
                    raise _Stopped("The recorded turn does not match the replayed merge queue")
            elif kind == "MergeFinished":
                ticket = self.queue.take()
                if ticket is None or ticket[0].sha != event["sha"]:
                    raise _Stopped("The recorded merge does not match the replayed merge queue")
                changes = self.queue.finish(ticket[0], git.QueueResult(event["result"]))
                if any(tuple(event[key]) != getattr(changes, key) for key in ("held", "released", "carried")):
                    raise _Stopped("The recorded merge transitions do not match the replayed queue")
                if event["result"] == "merged":
                    self.green = event["integration_head"]

    def _recover_h(self) -> None:
        if self._merge_head(self.h):
            git._git(self.h, "merge", "--abort")
        if self._head(self.h) != self.green:
            git._git(self.h, "reset", "--hard", git._commit_sha(self.h, self.green))

    def _integrate(self, commit, carried, previous):
        if self.stop.is_set():
            return None
        locks = self._on_main(self._test_first_locks)
        incoming = {}
        expected = {}
        if locks:
            expected = self._on_main(self._merge_test_first_expectations, (commit.sha, *carried))
            fork = git._git(self.h, "merge-base", previous, commit.sha).stdout.decode("ascii").strip()
            paths = git._changed(self.h, fork, commit.sha) & locks.keys()
            if paths:
                blobs = self._repo_blobs(commit.sha)
                incoming = {path: blobs.get(path) for path in paths}

        def gate(root):
            checked = self._gate(root, previous)
            if incoming or expected:
                blobs = self._repo_blobs(self._head(root))
                changed = {path for path, blob in incoming.items() if blobs.get(path) != blob}
                changed.update(self._mismatched_test_blobs(blobs, expected))
                if changed:
                    return git.GateResult(False, "unit", "Merge changed locked test blobs: " + ", ".join(sorted(changed)),
                                          checked.log_ref)
            return checked

        result = git.merge_commit(
            self.h, commit.sha, attributes_file=self.attributes, barrels=self.barrels,
            gate=gate, carried=carried,
        )
        if result.result == "git_error":
            raise _Stopped(result.error)
        return result

    def _receive_merge(self, item: git.Commit, result: git.QueueResult | None) -> None:
        actor = self.actors[item.agent_id]
        if result is None:
            self._append(actor, "MergeAborted", sha=item.sha, ended_at=_now())
            return
        changes = self.queue.finish(item, result)
        finished_at = _now()
        proof = result.preexisting_gate
        attribution = {"preexisting_gate": {"head": proof.head, "files": list(proof.files)}} if proof else {}
        self._append(actor, "MergeFinished", sha=item.sha, result=result.result,
                     integration_head=result.integration_head, gate=asdict(result.gate) if result.gate else None,
                     files=result.files, suspects=result.suspects, finished_at=finished_at,
                     merged_at=finished_at if result.result == "merged" else None, **asdict(changes), **attribution)
        if result.result == "merged":
            self.green = result.integration_head

    def _submit(self, pool, actor, job, *args):
        future = pool.submit(copy_context().run, self._guard, actor, job, *args)
        future.add_done_callback(lambda _: self.requests.put(None))
        return future

    def _wave(self) -> None:
        self._replay_queue()
        self._recover_h()
        agents = [actor for actor in self.actors.values() if actor.number is not None]
        for actor in agents:
            self._snapshot(actor, local=True)
        jobs = {}
        merge = None
        with ThreadPoolExecutor(max_workers=max(1, len(agents))) as workers, ThreadPoolExecutor(max_workers=1) as merger:
            while True:
                while True:
                    try:
                        self._serve(self.requests.get_nowait())
                    except Empty:
                        break
                if merge is not None and merge[1].done():
                    item, future = merge
                    self._guard(self.actors[item.agent_id], self._receive_merge, item, future.result())
                    if item.agent_id not in jobs:
                        self._guard(self.actors[item.agent_id],
                                    lambda actor: self._snapshot(actor, local=True), self.actors[item.agent_id])
                    merge = None
                for agent_id in sorted(jobs):
                    started, future = jobs[agent_id]
                    if future.done():
                        self._guard(self.actors[agent_id], self._receive_turn, self.actors[agent_id], started, future.result())
                        del jobs[agent_id]
                for actor in agents:
                    if self.stop.is_set():
                        break
                    if actor.id not in jobs:
                        work = self._guard(actor, self._next, actor)
                        if work:
                            jobs[actor.id] = (work[0], self._submit(workers, actor, self._turn_job, actor, *work))
                if merge is None and not self.stop.is_set():
                    ticket = self.queue.take()
                    if ticket:
                        item, carried = ticket
                        actor = self.actors[item.agent_id]
                        self._append(actor, "MergeStarted", sha=item.sha, integration_head=self.green, started_at=_now())
                        merge = (item, self._submit(merger, actor, self._integrate, item, carried, self.green))
                if not jobs and merge is None:
                    break
                self._serve(self.requests.get())
        if not self.stop.is_set():
            if any(self._state(actor)["status"] != "done" for actor in agents):
                raise _Stopped("The wave is idle with unmerged work")
            self._audit_test_first_head()

    def _routed_request(self, actor, route_id):
        return next(row for row in self._actor_events(actor, "FixRequested") if row.get("route_id") == route_id)

    def _route_rejections(self, actor, route_id):
        return {
            finding: evidence for row in self._actor_events(actor, "TurnChecked") if row.get("route_id") == route_id
            for finding, evidence in row.get("rejections", {}).items()
        }

    def _route_packet(self, request):
        if request["kind"] == "reviewer":
            return {"kind": "reviewer", "findings": request["findings"], "final": True}
        return {"kind": "integration", "requests": request["requests"]}

    def _drive_direct(self, actor, tasks, step, *, kind, fix=None, route_id=None, integration_pass=None,
                      repair_scope=True, finding_tests=None):
        """Run one H task and its scope or own-gate repairs, reusing journaled checks."""

        while True:
            checks = [row for row in self._actor_events(actor, "TurnChecked") if row.get("step") == step]
            latest = checks[-1] if checks else None
            unfinished = self._unfinished(actor)
            if latest and (not unfinished or unfinished.get("step") != step):
                if latest["result"] in {"queued", "no_changes"} and latest["gate"]["ok"]:
                    if latest["result"] == "queued" and latest["sha"] not in {
                        row["sha"] for row in self._actor_events(actor, "MergeFinished")
                    }:
                        self._finish_direct_commit(actor, latest["sha"], latest["gate"])
                    return latest
                if latest["result"] == "no_changes" or (latest["result"] == "scope_rejected" and not repair_scope):
                    raise _Stopped(f"{actor.id} failed its gate or scope check")
                if self._state(actor)["status"] == "stopped":
                    raise _Stopped(f"{actor.id} fix budget exhausted")
            region_repair = bool(latest and latest.get("finding_region_repair"))
            if region_repair:
                reviewed = bool(latest.get("finding_region_review"))
                failures = sum(1 for row in checks if row.get("finding_region_repair")
                               and bool(row.get("finding_region_review")) == reviewed)
                # A missing explanation does not spend a reviewer refusal. Allow the usual two writer repairs.
                if (reviewed and failures >= _S5_SCOPE_REVIEW_LIMIT) or (not reviewed and failures > _FIX_BUDGET):
                    raise _Stopped("Shared test edits still unresolved: " + "; ".join(
                        cause["detail"].splitlines()[0] for cause in latest["causes"]))
            file_repair = bool(latest and states.finding_file_scope_rejected(latest))
            if file_repair and sum(states.finding_file_scope_rejected(row) for row in checks) >= _S5_SCOPE_REVIEW_LIMIT:
                raise _Stopped(f"Scope reviewer rejected finding-test files {_S5_SCOPE_REVIEW_LIMIT} times: "
                               + "; ".join(f"{c['file']}: {c['detail']}" for c in latest["causes"]))
            count_fix = bool(latest) and not (region_repair or file_repair or states.repair_scope_rejected(latest))
            self._direct_turn(actor, tasks, kind="fix" if latest else kind,
                              fix=self._fix_packet(latest) if latest else fix, step=step, route_id=route_id,
                              integration_pass=integration_pass, count_fix=count_fix,
                              finding_tests=finding_tests)
