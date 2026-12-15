"""Điều phối nhóm QA viết journey và chấm từng kịch bản ở SQ.

Mỗi nhóm nhận các kịch bản và AC liên quan. Harness phân chỗ chạy theo tài nguyên,
thu bằng chứng trên cùng phiên bản sản phẩm rồi giao reviewer chấm.

    _qa → _qa_batch → _qa_write
        → _qa_evidence → _qa_review
        → _qa_round khi cần sửa và thu lại bằng chứng

Bộ theo dõi RAM có thể tạm dừng lượt. Khi hết thời gian chờ hoặc ngân sách
sửa, journal ghi lý do để owner xem và xử lý."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from datetime import datetime
import json
import os
from queue import Empty
from threading import Event, Thread

from ..engine import merge_queue as git
from ....agents.execution.answers import is_repo_path
from ....agents.execution.scope import is_protected_path
from ....agents.execution.qa import (
    QA_CONFIG,
    QA_LOCAL,
    QaProtocolError,
    answer_draft,
    parse_qa_answer,
    parse_qa_review,
    qa_output,
    qa_packet,
    review_check_name,
    review_packet,
    spec_for,
)
from ..engine.e2e import e2e_command
from . import resources as hoc_resources
from . import evidence as hoc_qa
from .runtime import OUTPUT as QA_OUTPUT, staged_qa_files
from ..engine.journal import _counts, _set_aside
from ..engine.shared import (
    _FIX_BUDGET, _Interrupted, _MEMORY_WAIT_SAMPLES, _QA_BUDGET, _QA_BUDGET_EXHAUSTED, _Stopped, _now,
    _qa_writer,
)

_GROW_SAMPLES = 6  # free RAM must hold one more group above the reserve this long (30 s) before a copy is added
# The one RAM part not measured per run: a Codex CLI agent and one of its shells (2026-11-30: two codex processes
# took ~90 MB). Copies are measured as they start and the browser part by a calibration visit.
_AGENT_MB = 150
_MIN_COPY_MB = 100  # floor for a measured copy cost (free RAM is noisy; a delta near 0 would mean unlimited copies)
_DEFAULT_SHARE = 0.08  # share of time a QA agent runs Playwright before a run measured its own (r4 epoch 4: 4-9 %)
_QUEUE_RISK = 0.05  # chance that a browser run waits in the queue that the start sizing accepts


class _QaStage:
    """Chạy các nhóm QA, thu bằng chứng và xử lý kết quả review."""

    def _pause_youngest(self) -> None:
        """Hard memory limit: pause the QA turn that started last, also when it is the only one (owner 2026-11-30:
        the last turn waits for stable RAM too)."""

        with self._qa_live_lock:
            if self._qa_live:
                _, cancel = max(self._qa_live.values(), key=lambda item: item[0])
                cancel.set()

    def _wait_after_pause(self, guard):
        """Wait until free RAM stays at the resume level for `hold` samples; one paused turn resumes per window.
        Level: the reserve while other QA turns run; alone, room above the floor for its agent and one browser run
        (its copy keeps its services while the turn is paused, so the reserve may stay out of reach). (seconds or None,
        level)."""

        def level():
            if self._qa_live or not self._qa_turn_mb:
                return guard.reserve_mb
            return min(guard.reserve_mb, guard.floor_mb + self._qa_turn_mb)

        with self._qa_live_lock:
            self._qa_paused += 1
        try:
            return guard.wait_steady(level, limit=_MEMORY_WAIT_SAMPLES * guard.interval), level()
        finally:
            with self._qa_live_lock:
                self._qa_paused -= 1

    @contextmanager
    def _qa_guard(self, step: str):
        """Watch free RAM in real time over one QA batch, sequential ones too (owner 2026-11-29: reserve 15 %, floor
        4 %; 2026-11-30: the only running group needs it most)."""

        total = self.ctx.memory_total() if self.ctx.memory_total else None
        if not self.ctx.ram_reserve_percent or not total or self._memory is not None:
            yield
            return
        guard = hoc_resources.MemoryGuard(
            reserve_mb=total * self.ctx.ram_reserve_percent // 100, floor_mb=total * self.ctx.ram_floor_percent // 100,
            on_hard=self._pause_youngest, **({"probe": self.ctx.memory_probe} if self.ctx.memory_probe else {}),
            **({"interval": self.ctx.memory_interval} if self.ctx.memory_interval else {}),
        )
        self._memory = guard
        try:
            with guard:
                yield
        finally:
            self._memory = None
            if not any(row["step"] == step for row in self._qa_events("QaResources")):
                self._qa_event("QaResources", step=step, total_mb=total, reserve_mb=guard.reserve_mb,
                               floor_mb=guard.floor_mb, min_free_mb=guard.min_free_mb, samples=guard.samples,
                               soft_samples=guard.soft_samples, pauses=guard.hard_calls)

    def _qa_events(self, kind):
        """This epoch's QA rows of `kind`, without those an owner `rerun-qa-review` set aside."""

        if self._uses_sa and (self._in_sa or self._in_su) and kind in {"QaCalibration", "QaSlots", "QaResources", "QaBrowserQueue"}:
            kind = "Acc" + kind[2:]
        cuts = _set_aside(self.events)
        return [row for row in self._actor_events(self.actors["integration"], kind)
                if row.get("qa_epoch", 0) == self.record.get("qa_epoch", 0) and _counts(row, cuts)]

    def _qa_event(self, kind, **fields):
        if self._uses_sa and (self._in_sa or self._in_su) and kind in {"QaCalibration", "QaSlots", "QaResources", "QaBrowserQueue"}:
            kind = "Acc" + kind[2:]
        epoch = self.record.get("qa_epoch", 0)
        return self._on_main(lambda: self._append(self.actors["integration"], kind, qa_epoch=epoch, **fields))

    def _qa_prefix(self):
        return f"qa-{self.record.get('qa_epoch', 0)}"

    def _qa_local(self, name):
        path = self.h / QA_LOCAL / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # Strict resolve of the existing directory: a non-strict resolve of a path whose directory a parallel QA turn
        # is creating could come back in another form on Windows and stop the run (2026-11-29, a flaky parallel test).
        actual, expected = path.parent.resolve(strict=True), self.h.resolve(strict=True) / QA_LOCAL
        if actual != expected and expected not in actual.parents or path.is_symlink():
            raise _Stopped(f"QA snapshot path must remain inside H ({actual} is not {expected})")
        git._git(self.h, "check-ignore", "-q", "--", path.relative_to(self.h).as_posix())
        return path

    def _qa_snapshot(self, name, value):
        path = self._qa_local(name)
        self.ctx.store._write_json(path, value)
        return path.relative_to(self.h).as_posix()

    def _qa_sources(self, scenarios, only=None):
        """Committed and new journey files; `only` limits the static check to these SCs' files (a parallel batch
        must not judge another group's half-written journey)."""

        files = git._paths(git._git(
            self.h, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "tests/qa/",
        ).stdout)
        expected = {spec_for(sc): sc for sc in scenarios}
        failures = []
        present = {}
        for file in sorted(files):
            path = self.h / file
            if not path.exists() and not path.is_symlink():
                continue
            if file not in expected or path.resolve() != path or not path.is_file():
                failures.append({"code": "QA3", "file": file, "detail": "Expected a regular approved SC journey file"})
                continue
            if only is None or expected[file] in only:
                present[file] = expected[file]
        checked = self.ctx.qa_source_checker(self.h, list(present))
        if set(checked) != set(present):
            raise _Stopped("The QA source checker omitted journey files")
        for file, issues in checked.items():
            if not isinstance(issues, list) or any(
                not isinstance(issue, dict) or issue.get("code") not in {"QA2", "QA3"}
                or not isinstance(issue.get("detail"), str) for issue in issues
            ):
                raise _Stopped("Invalid result from the QA source checker")
            failures.extend({**issue, "file": file, "sc": present[file]} for issue in issues)
        return present, failures

    def _qa_moved_only_by_qa(self, start):
        """H may only have moved by Harness QA journey commits since `start` (other groups of a parallel batch)."""

        head = self._head(self.h)
        if head == start:
            return True
        if git._git(self.h, "merge-base", "--is-ancestor", start, head, check=False).returncode:
            return False
        subjects = git._git(self.h, "log", "--format=%s", f"{start}..{head}").stdout.decode("utf-8", "replace")
        return all(line.startswith("H-OC qa-") and line.endswith(" journeys") for line in subjects.splitlines())

    def _qa_commit(self, files, message):
        """Commit exactly the given paths on H (main thread only, so parallel QA groups never mix commits)."""

        if not files:
            return None
        if self._merge_head(self.h):
            raise _Stopped("A merge is in progress on H")
        git._git(self.h, "add", "--all", "--", *files)
        staged = git._git(self.h, "diff", "--cached", "--name-only", "-z", "HEAD", "--", *files).stdout
        if not staged:
            return None
        git._git(self.h, "commit", "-m", message, "--", *files)
        return self._head(self.h)

    def _qa_cap(self, groups):
        """At most min(groups, SDLC_HOC_QA_PARALLEL) QA groups of a batch run at once."""

        return max(1, min(groups, int(self.ctx.qa_parallel or 1)))

    def _qa_size(self, step, groups, cap, envs, free_before):
        """How many app copies a batch starts with, from what this machine measures (owner 2026-11-30, model in
        docs/evaluation/UC4/H-OC-r4/step5c-qa-parallel-sizing-model.md). S = copy + agent: the copy costs what qa-c1
        took to start, the agent is `_AGENT_MB`; P = one browser run, from a calibration visit of qa-c1 per QA epoch
        (repair rounds reuse it); d = the share of time an agent holds a browser slot (`_qa_share`). The browser runs
        to budget are B(n), the least k with P(X > k) <= `_QUEUE_RISK` for X ~ Binomial(n, d); rarer overlaps wait in
        the browser queue. Start = the largest n <= cap with n * S + B(n) * P <= free RAM - L, where the line L is the
        reserve (`safe`) or the floor plus one browser run (`risky`, SDLC_HOC_QA_RAM_MODE). A failed calibration
        starts one group and adds none."""

        probe = self.ctx.memory_probe or hoc_resources.free_ram_mb
        total = self.ctx.memory_total()
        reserve, floor = total * self.ctx.ram_reserve_percent // 100, total * self.ctx.ram_floor_percent // 100
        after = probe()
        copy_mb = max(_MIN_COPY_MB, free_before - after) if after is not None else _MIN_COPY_MB
        calibration = next((row for row in reversed(self._qa_events("QaCalibration")) if row["exit_code"] == 0), None)
        reused = calibration is not None
        if not reused:
            measured = self.ctx.qa_calibrate(
                self.h, next(iter(envs.values())), **({"probe": self.ctx.memory_probe} if self.ctx.memory_probe else {}))
            calibration = self._qa_event("QaCalibration", step=step, browser_mb=measured.get("browser_mb"),
                                         exit_code=measured.get("exit_code"), free_before_mb=measured.get("free_before_mb"),
                                         samples=measured.get("samples"))
        browser = calibration["browser_mb"]
        ok = calibration["exit_code"] == 0 and isinstance(browser, int)
        steady, share = copy_mb + _AGENT_MB, self._qa_share()
        line, slots = reserve, 1
        if ok:
            line = reserve if self.ctx.qa_ram_mode == "safe" else min(reserve, floor + browser)
            slots = next((n for n in range(cap, 0, -1)
                          if n * steady + hoc_resources.browser_slots(n, share, risk=_QUEUE_RISK) * browser
                          <= free_before - line), 1)
            self._qa_group_mb, self._qa_turn_mb = steady + browser, _AGENT_MB + browser
            self._memory.reserve_mb = line  # the guard's soft line (new groups, resumes) follows the chosen mode
            self._browsers.configure(browser_mb=browser, line_mb=line)
        self._qa_event("QaSlots", step=step, reason="start", groups=groups, parallel=self.ctx.qa_parallel, cap=cap,
                       mode=self.ctx.qa_ram_mode, free_mb=free_before, reserve_mb=reserve, floor_mb=floor, line_mb=line,
                       copy_mb=copy_mb, agent_mb=_AGENT_MB, browser_mb=browser, share=share,
                       browser_slots=hoc_resources.browser_slots(slots, share, risk=_QUEUE_RISK),
                       calibration="reused" if reused else "measured" if ok else "failed", slots=slots)
        return slots

    def _qa_share(self):
        """The share of their time this run's QA agents held a browser slot (QaBrowserQueue rows of earlier batches),
        or `_DEFAULT_SHARE` before any."""

        kind = "AccBrowserQueue" if self._uses_sa else "QaBrowserQueue"
        rows = [row for row in self.events if row["type"] == kind]
        held, turns = sum(row["held_seconds"] for row in rows), sum(row["turn_seconds"] for row in rows)
        return round(held / turns, 3) if held > 0 and turns > 0 else _DEFAULT_SHARE

    def _qa_queue_report(self, step, since):
        """One QaBrowserQueue row for the batch: its browser runs and the time its QA writer turns took."""

        runs = self._browsers.runs
        turns = sum((datetime.fromisoformat(row["ended_at"]) - datetime.fromisoformat(row["started_at"])).total_seconds()
                    for row in self.events[since:] if row["type"] == "TurnMeasured"
                    and (_qa_writer(str(row["role"])) or self._uses_sa and row["role"] == "acceptance-adapter"))
        self._qa_event("QaBrowserQueue", step=step, runs=len(runs),
                       held_seconds=round(sum(run["held_seconds"] for run in runs), 1),
                       waited_seconds=round(sum(run["waited_seconds"] for run in runs), 1),
                       max_waited_seconds=max((run["waited_seconds"] for run in runs), default=0),
                       turn_seconds=round(turns, 1))

    @contextmanager
    def _qa_services(self, step="", cap=1, groups=1, *, force_copies=False):
        """The services for every QA writer of a batch: when up to `cap` > 1 groups may run at once and the profile
        knows how, app copies: as many as the measured RAM allows (`_qa_size`), more while groups wait and RAM frees
        up, and one browser queue for their Playwright runs (owner 2026-11-29: groups must not share what they write;
        2026-11-30: even one slot gets a copy, since a copy is made from the main database only while nothing is
        connected to it). Else one shared run."""

        if self._qa_env is not None or self._qa_envs is not None:
            yield
            return
        if self.ctx.qa_group_session is not None and (cap > 1 or force_copies):
            total = self.ctx.memory_total() if self.ctx.memory_total else None
            sized = bool(total and self.ctx.ram_reserve_percent and self.ctx.qa_calibrate and self._memory)
            probe = self.ctx.memory_probe or hoc_resources.free_ram_mb
            free = probe() if sized else None
            names = ["qa-c1"] if free is not None else [f"qa-c{n}" for n in range(1, cap + 1)]
            self._browsers = hoc_resources.BrowserQueue(probe=probe, interval=min(1.0, self.ctx.memory_interval or 1.0)) \
                if free is not None else None
            since = len(self.events)
            with self.ctx.qa_group_session(self.h, names, **({"browser_gate": self._browsers} if self._browsers else {})) \
                    as envs:
                slots = self._qa_size(step, groups, cap, envs, free) if free is not None else cap
                for n in range(len(envs) + 1, slots + 1):
                    envs.add(f"qa-c{n}")
                self._qa_envs, self._qa_pool, self._qa_queue = {}, list(envs.values())[::-1], []
                done, grown = Event(), []
                grower = Thread(target=self._qa_grow, args=(envs, cap, done, grown), daemon=True) \
                    if slots < cap and self._qa_group_mb and callable(getattr(envs, "add", None)) else None
                if grower:
                    grower.start()
                try:
                    yield
                finally:
                    done.set()
                    if grower:
                        grower.join()  # an add in progress finishes inside the session that will drop it
                    if self._browsers is not None:
                        self._browsers.close()
                    self._qa_envs, self._qa_pool = None, []
                    self._qa_group_mb = self._qa_turn_mb = None
                    for row in grown:
                        self._qa_event("QaSlots", step=step, **row)
                    if self._browsers is not None:
                        self._qa_queue_report(step, since)
                    self._browsers = None
            return
        if self.ctx.qa_session is None:
            yield
            return
        with self.ctx.qa_session(self.h) as env:
            self._qa_env = env
            try:
                yield
            finally:
                self._qa_env = None

    def _run_jobs(self, jobs, width):
        """Run (fn, args) jobs on up to `width` threads while the main thread serves journal writes; results in job
        order. The first failure is raised after every job has finished."""

        if width <= 1 or len(jobs) <= 1:
            return [fn(*args) for fn, args in jobs]
        futures = []
        with ThreadPoolExecutor(max_workers=width) as pool:
            for fn, args in jobs:
                future = pool.submit(copy_context().run, fn, *args)
                future.add_done_callback(lambda _: self.requests.put(None))
                futures.append(future)
            while not all(future.done() for future in futures):
                self._serve(self.requests.get())
            while True:
                try:
                    self._serve(self.requests.get_nowait())
                except Empty:
                    break
        results, failure = [], None
        for future in futures:
            try:
                results.append(future.result())
            except BaseException as exc:  # noqa: BLE001 - re-raised below after every job finished
                failure = failure or exc
                results.append(None)
        if failure is not None:
            raise failure
        return results

    def _qa_clean_after_batch(self):
        if self.stop.is_set():
            return
        left = sorted(row[3:] for row in git._paths(git._status(self.h)))
        if left:
            raise _Stopped("QA turns left uncommitted changes on H: " + ", ".join(left[:10]))

    def _qa_turn(self, step, group, all_packets, *, feedback=None, role="qa"):
        prior = next((row for row in self._qa_events("QaTurnChecked") if row["step"] == step), None)
        if prior:
            return prior
        head = self._head(self.h)
        started = next((row for row in self._qa_events("QaTurnStarted") if row["step"] == step), None)
        if started and not self._qa_moved_only_by_qa(started["head"]):
            raise _Stopped("An interrupted QA turn left an unrecorded H commit")
        if not started:
            self._qa_event("QaTurnStarted", step=step, head=head, group=group, role=role)
        facts = self._qa_snapshot(f"sc-packets-{role}.json", {
            "scenarios": {sc: all_packets[sc] for sc in group}, "seed_facts": self.ctx.integration_facts,
            "design": hoc_qa.design_excerpt(
                self.ctx.design_markdown, [unit["id"] for sc in group for unit in all_packets[sc]["units"]],
            ),
            "unit_ids": sorted(self.unit_owners),  # the self-check reads Product fixes rows like the gate
        })
        command = f"{e2e_command(QA_CONFIG)} --output={qa_output(role)}"
        task = qa_packet(group, facts, command, role=role, feedback=feedback)
        kind = "qa_fix" if feedback else "qa"
        reply = self._call(self.actors["integration"], role, self.h, kind, task)
        if self._merge_head(self.h) or not self._qa_moved_only_by_qa(head):
            raise _Stopped("A QA worker changed the Harness-owned Git state")
        own = {spec_for(sc) for sc in group}
        status = {row[3:] for row in git._paths(git._status(self.h))}
        touched = set()
        for raw in reply.touched:
            path = (self.h / raw).resolve()
            touched.add(path.relative_to(self.h).as_posix() if path.is_relative_to(self.h) else raw)
        # Sequential runs see only this turn's changes in H; a parallel batch attributes by the turn's own edits and
        # checks the rest of H once the batch is over (`_qa_clean_after_batch`).
        mine = (touched | (status if self.ctx.qa_parallel <= 1 else set())) - {answer_draft(role)}
        locks = {os.path.normcase(path) for path in self._locked_tests()}
        issues = [
            {"code": "QA1", "file": path, "detail": "Outside this group's journeys, protected or finding-test locked"}
            for path in sorted(mine)
            if path not in own or not is_repo_path(path)
            or is_protected_path(path, self.protected_paths) or os.path.normcase(path) in locks]
        result = {"results": {}, "product_fixes": []}

        def parse(text):
            try:
                return parse_qa_answer(text, group, self.unit_owners.keys()), None
            except ValueError as exc:
                return None, {"code": exc.code if isinstance(exc, QaProtocolError) else "QA8",
                              "detail": str(exc)}

        if not issues:
            parsed, issue = parse(reply.completion.content)
            if issue and issue["code"] == "QA8":
                # An unreadable answer gets one format-only retry inside the same turn, outside every repair budget,
                # like every other H-OC role (`_formatted`); only a second unreadable answer becomes a gate issue.
                retry = self._call(
                    self.actors["integration"], role, self.h, kind,
                    f"Format-only retry. Do not change any file.\nThe Harness could not read your answer: "
                    f"{issue['detail']}\n\n{task}", format_only=True,
                )
                parsed, issue = parse(retry.completion.content)
            if issue:
                issues = [issue]
            else:
                result = parsed
        if not issues:
            present, issues = self._qa_sources(all_packets, only=set(group))
            for sc, row in result["results"].items():
                if row["spec"] and row["spec"] not in present:
                    issues.append({"code": "QA3", "sc": sc, "detail": f"Missing {row['spec']}"})
                if row["status"] == "product_defect" and not result["product_fixes"]:
                    issues.append({"code": "QA8", "sc": sc, "detail": "product_defect needs a Product fixes row"})
        sha = None
        if not issues:
            files = sorted((status | touched) & own)
            sha = self._on_main(self._qa_commit, files, f"H-OC {step} journeys")
        return self._qa_event("QaTurnChecked", step=step, group=group, sha=sha, issues=issues, role=role,
                              status="rejected" if issues else "accepted", **result)

    def _qa_repair(self, trigger, group, feedback, *, scope="round", origin=None):
        """Open one QA repair turn.

        scope "round": evidence failures, product fixes and reviewer verdicts; counted against `hoc_qa_repairs`.
        scope "turn": a QA turn's own gate issues (QA1, QA3, QA7, a second unreadable answer); each chain that starts
        at one QA turn gets `_FIX_BUDGET` such turns, like an agent's own-gate fixes in S3 (owner 2026-11-29: r4 SQ
        spent the whole shared budget on two answer-format rejections of one group).
        """

        started = next((row for row in self._qa_events("QaRepairStarted") if row["trigger"] == trigger), None)
        if started:
            return started
        repairs = self._qa_events("QaRepairStarted")
        if scope == "round":
            rounds = [row for row in repairs if row.get("scope", "round") == "round"]
            if len(rounds) + 1 > self._budget_limit(_QA_BUDGET):
                raise _Stopped(f"{_QA_BUDGET_EXHAUSTED} for {', '.join(group)}")
            number = len(rounds) + 1
        else:
            # An owner resume follows a fixed Harness defect, so fixes spent before it do not count (r4 SQ 2026-11-29:
            # qa-g1 spent its chain on a QA2 message that named no identifier; resume would have stopped at once).
            resumed = next((row["version"] for row in reversed(self.events) if row["type"] == "ExecutionResumed"), 0)
            chain = [row for row in repairs if row.get("scope") == "turn" and row.get("origin") == origin
                     and row["version"] > resumed]
            if len(chain) >= _FIX_BUDGET:
                raise _Stopped(f"QA turn fix budget exhausted for {', '.join(group)} ({origin})")
            number = len(chain) + 1
        return self._qa_event("QaRepairStarted", step=f"{self._qa_prefix()}-repair-{len(repairs) + 1}",
                              round=number, scope=scope, origin=origin, trigger=trigger, group=group,
                              feedback=feedback)

    def _qa_fix_turn(self, trigger, group, packets_by_sc, feedback, *, scope="round", origin=None, role="qa"):
        while True:
            repair = self._on_main(
                lambda: self._qa_repair(trigger, group, feedback, scope=scope, origin=origin))
            checked = self._qa_turn(repair["step"], group, packets_by_sc, feedback=repair["feedback"], role=role)
            if not checked["issues"]:
                return checked
            trigger = checked["version"]
            feedback = {"issues": checked["issues"]}
            scope, origin = "turn", origin or repair["step"]

    @contextmanager
    def _qa_copy(self, role):
        """Lend `role` an app copy for its whole turn chain, first come first served: a waiting group takes over a
        finished group's copy or one `_qa_grow` added (owner 2026-11-30)."""

        if self._qa_envs is None:
            yield self._qa_env
            return
        # shortcut: the copy keeps the earlier group's rows (as the main DB keeps earlier runs'); re-copy it from the
        # template on hand-over if a journey ever depends on a pristine copy.
        with self._qa_copies:
            self._qa_queue.append(role)
            try:
                while not (self._qa_pool and self._qa_queue[0] == role):
                    if self.stop.is_set():
                        raise _Interrupted("Execution is stopping")
                    self._qa_copies.wait(1)
            finally:
                self._qa_queue.remove(role)
            self._qa_envs[role] = self._qa_pool.pop()
            self._qa_copies.notify_all()
        try:
            yield self._qa_envs[role]
        finally:
            with self._qa_copies:
                self._qa_pool.append(self._qa_envs.pop(role))
                self._qa_copies.notify_all()

    def _qa_grow(self, envs, cap, done, grown):
        """Add one app copy at a time while groups wait for one, no paused turn waits, and free RAM has held one more
        group above the reserve for `_GROW_SAMPLES` samples (owner 2026-11-30). A copy that fails to start ends the
        growth, never the run: the batch goes on with the copies it has."""

        while not done.wait(self.ctx.memory_interval or 5.0):
            guard = self._memory
            with self._qa_copies:
                wanted = bool(self._qa_queue) and not self._qa_paused and len(envs) < cap
            if not wanted or guard is None or not guard.claim(guard.reserve_mb + self._qa_group_mb, _GROW_SAMPLES):
                continue
            name, free = f"qa-c{len(envs) + 1}", guard.free_mb
            try:
                env = envs.add(name)
            except Exception as exc:  # noqa: BLE001 - recorded; the batch keeps its copies
                grown.append({"reason": "grow_failed", "copy": name, "free_mb": free, "at": _now(),
                              "detail": str(exc)[:300]})
                return
            with self._qa_copies:
                self._qa_pool.append(env)
                self._qa_copies.notify_all()
            grown.append({"reason": "grow", "copy": name, "slots": len(envs), "cap": cap, "free_mb": free, "at": _now()})
            if len(envs) >= cap:
                return

    def _qa_written(self, step):
        """Whether the group turn at `step` and its own-gate fix chain already ended in the journal, the way
        `_qa_write_on_copy` and `_qa_fix_turn` would replay them."""

        checked = {row["step"]: row for row in self._qa_events("QaTurnChecked")}
        repairs = {row["trigger"]: row for row in self._qa_events("QaRepairStarted")}
        turn = checked.get(step)
        while turn is not None and turn["issues"]:
            repair = repairs.get(turn["version"])
            turn = checked.get(repair["step"]) if repair else None
        return turn is not None

    @contextmanager
    def _qa_batch(self, step, cap, groups, steps):
        """The memory guard and services of a QA batch, none when every turn of it is already in the journal (owner
        2026-11-30: each resume rebuilt the database, app copies and web builds of finished batches, ~10 min)."""

        if all(self._qa_written(item) for item in steps):
            yield
            return
        with self._qa_guard(step), self._qa_services(step, cap, groups):
            yield

    def _qa_write(self, step, index, group, all_packets, feedback=None):
        """One group's QA turn and its own-gate fix chain, in that group's Codex session."""

        with self._qa_copy(f"qa-g{index + 1}"):
            return self._qa_write_on_copy(step, index, group, all_packets, feedback)

    def _qa_write_on_copy(self, step, index, group, all_packets, feedback):
        role = f"qa-g{index + 1}"
        guard = self._memory
        if guard is not None and not any(row["step"] == step for row in self._qa_events("QaTurnStarted")):
            # no new group while the reserve is broken or a paused turn still waits for memory (it resumes first)
            waited = guard.wait_until_ok(lambda: not self._qa_live, held=lambda: self._qa_paused > 0)
            if waited:
                self._qa_event("QaMemoryWait", step=step, role=role, free_mb=guard.free_mb,
                               reserve_mb=guard.reserve_mb, waited_seconds=waited, detail="before the group started")
        turn = self._qa_turn(step, group, all_packets, feedback=feedback, role=role)
        if turn["issues"]:
            turn = self._qa_fix_turn(turn["version"], group, all_packets, {"issues": turn["issues"]},
                                     scope="turn", origin=turn["step"], role=role)
        return turn

    def _qa_round(self, trigger, feedback, groups, all_packets):
        """One repair round over every group that needs it (one hoc_qa_repairs round per batch, owner 2026-11-29)."""

        indexes = sorted(feedback)
        scs = [sc for index in indexes for sc in groups[index]]
        round_event = self._qa_repair(trigger, scs, {"groups": [index + 1 for index in indexes]}, scope="round")
        step = round_event["step"]
        cap = self._qa_cap(len(indexes))
        with self._qa_batch(step, cap, len(indexes), [f"{step}-g{index + 1}" for index in indexes]):
            turns = self._run_jobs(
                [(self._qa_write, (f"{step}-g{index + 1}", index, groups[index], all_packets, feedback[index]))
                 for index in indexes],
                cap,  # groups beyond the copies queue for one (`_qa_copy`)
            )
        self._qa_clean_after_batch()
        return step, dict(zip(indexes, turns))

    def _qa_evidence_attempt(self, step, all_packets, choices):
        event = next((row for row in self._qa_events("QaEvidenceRun") if row["step"] == step), None)
        if event:
            return event, json.loads((self.ctx.store.repo_root / event["ref"]).read_text(encoding="utf-8"))
        head = git._clean_head(self.h)
        self._audit_finding_locks(head, self._red_findings().values())
        _, issues = self._qa_sources(all_packets)
        directory = self.dir / "qa" / step
        if issues:
            evidence = {"schema": "qa_evidence_v1", "head": head, "status": "failed", "scenarios": {},
                        "issues": issues, "failed_specs": []}
        else:
            raw, exit_code = self.ctx.qa_runner(
                self.h, store=self.ctx.store, run_id=self.ctx.run_id, verification_policy=self.ctx.verification_policy,
            )
            if git._clean_head(self.h) != head:
                raise _Stopped("H changed during SQ verification")
            try:
                evidence = hoc_qa.build_evidence(
                    raw, exit_code=exit_code, head=head, packets=all_packets, choices=choices,
                    root=self.h, output=self.h / QA_OUTPUT, directory=directory, relative=self.ctx.store.relative,
                )
            except (ValueError, KeyError, TypeError) as exc:
                raise _Stopped(f"QA evidence report is invalid: {exc}") from exc
        path = directory / "evidence.json"
        self.ctx.store._write_json(path, evidence)
        event = self._qa_event("QaEvidenceRun", step=step, head=head, status=evidence["status"],
                               failed_specs=evidence["failed_specs"], ref=self.ctx.store.relative(path))
        return event, evidence

    def _qa_evidence(self, step, all_packets, choices):
        first, evidence = self._qa_evidence_attempt(step, all_packets, choices)
        cuts = _set_aside(self.events)
        baseline = next((row for row in reversed(self.events) if row["type"] == "QaEvidenceRun"
                         and row["version"] < first["version"] and row["status"] == "passed" and _counts(row, cuts)),
                        None)
        if not baseline or not first["failed_specs"] or any(not issue.get("sc") for issue in evidence["issues"]) or any(
            git._git(self.h, "diff", "--quiet", "--no-ext-diff", baseline["head"], first["head"], "--",
                     f":(literal){file}", check=False).returncode != 0 for file in first["failed_specs"]
        ):
            return first, evidence
        second, rerun = self._qa_evidence_attempt(step + "-flaky", all_packets, choices)
        if first["head"] != second["head"]:
            raise _Stopped("H changed during a flaky QA rerun")
        if not any(row["step"] == step for row in self._qa_events("QaFlakyRerun")):
            self._qa_event("QaFlakyRerun", step=step, specs=first["failed_specs"], first_ref=first["ref"],
                           rerun_ref=second["ref"], status=second["status"])
        return second, rerun

    def _qa_view(self, evidence, group, tag=""):
        view = json.loads(json.dumps({sc: evidence["scenarios"][sc] for sc in group if sc in evidence["scenarios"]}))
        folder = f"view{tag}"
        # SQ evidence lives under qa/, SU's under ux/ (reviewer-qa judges ux-adapted journeys, owner 2026-12-01)
        roots = ((self.dir / "qa").resolve(), (self.dir / "ux").resolve())
        stale = self.h / QA_LOCAL / folder
        if stale.is_dir() and not stale.is_symlink():
            for old in stale.iterdir():
                old.unlink()
        for item in view.values():
            for test in item["tests"]:
                for entry in [test, *test["steps"]]:
                    frames = []
                    for number, ref in enumerate(entry.get("frames", ()), 1):
                        source = (self.ctx.store.repo_root / ref).resolve()
                        if not any(source.is_relative_to(root) for root in roots) or not source.is_file():
                            raise _Stopped("Missing QA evidence frame")
                        dest = self._qa_local(f"{folder}/{source.parent.name}-{source.name}")
                        dest.write_bytes(source.read_bytes())
                        # every image carries its step (owner 2026-11-30): the copy is labeled, the evidence is not
                        hoc_qa.label_image(dest, f"{entry['id']} | frame {number} of {len(entry['frames'])} "
                                                 "during the step")
                        frames.append(dest.relative_to(self.h).as_posix())
                    if frames:
                        entry["frames"] = frames
                    for kind, ref in entry["attachments"].items():
                        source = (self.ctx.store.repo_root / ref).resolve()
                        if not any(source.is_relative_to(root) for root in roots) or not source.is_file():
                            raise _Stopped("Missing QA evidence attachment")
                        dest = self._qa_local(f"{folder}/{source.parent.name}-{source.name}")
                        dest.write_bytes(source.read_bytes())
                        if kind == "screenshot":
                            hoc_qa.label_image(dest, f"{entry['id']} | " + (
                                "screenshot at the end of the step" if entry is not test else "failure screenshot"))
                        entry["attachments"][kind] = dest.relative_to(self.h).as_posix()
        return view

    def _qa_review(self, step, group, all_packets, evidence, number=None):
        previous = next((row for row in self._qa_events("QaReview") if row["step"] == step and row["group"] == group), None)
        if previous:
            return previous
        pairs = {(sc, ac) for sc in group for ac in all_packets[sc]["required"]}
        verdicts = []
        if pairs:
            tag = f"-g{number}" if number else ""
            view = self._qa_view(evidence, group, tag)
            reading = self._qa_snapshot(f"review-evidence{tag}.json", view)
            readable = self._qa_local(f"review-evidence{tag}.md")
            readable.write_text(hoc_qa.evidence_text(view, self.h), encoding="utf-8")
            facts = self._qa_snapshot(f"review-scenarios{tag}.json", {sc: all_packets[sc] for sc in group})
            units = {unit["id"] for sc in group for unit in all_packets[sc]["units"]}
            findings = self._actor_events(self.actors["integration"], "FinalReview")[-1]["findings"]
            relevant = {item["finding_id"] for item in findings if units.intersection(item["units"])}
            tests = sorted({row["test"] for row in self._actor_events(self.actors["integration"], "FindingTest")
                            if row["finding_id"] in relevant})
            exemptions = {
                (sc, ac) for sc, ac in pairs
                if evidence["scenarios"][sc]["choice"]["status"] == "not_observable"
                and set(all_packets[sc]["required"][ac]) <= set(evidence["scenarios"][sc]["choice"]["exempt"])
            }
            role, steps = f"reviewer-qa-g{number}" if number else "reviewer-qa", hoc_qa.review_steps(evidence, group)
            # what the reviewer's self-check reads its table against: exactly what the parse below uses
            self._qa_snapshot(review_check_name(role),
                              {"pairs": sorted(pairs), "steps": steps, "exemptions": sorted(exemptions)})
            head = git._clean_head(self.h)
            # the same session reviews the group again after a repair: say so (owner 2026-11-30, r4 epoch 5)
            earlier = [row for row in self._qa_events("QaReview") if row["group"] == group and row["step"] != step]
            # in SU the session last reviewed this group in SQ (owner 2026-12-01): always a new header
            again = None if not earlier and not self._in_su else {"step": step, "head": head, "problems": [
                row for row in (earlier[-1]["verdicts"] if earlier else []) if row["verdict"] != "satisfied"]}
            packet = review_packet(group, reading, facts,
                                              [evidence["scenarios"][sc]["choice"]["spec"] for sc in group
                                               if evidence["scenarios"][sc]["choice"]["spec"]], tests, role=role,
                                              again=again)
            _, verdicts = self._formatted(
                self.actors["integration"], role, self.h, "qa_review", packet,
                lambda answer: parse_qa_review(answer, pairs, steps, exemptions), read_only=True,
            )
            if git._clean_head(self.h) != head:
                raise _Stopped("The read-only QA reviewer changed H")
        return self._qa_event("QaReview", step=step, group=group, verdicts=verdicts)

    def _qa(self):
        all_packets, groups = hoc_qa.build_scenarios(
            self.ctx.requirement_trace, self.ctx.design_trace, self.ctx.design_markdown,
        )
        width = max(1, int(self.ctx.qa_parallel or 1))
        index_of = {sc: index for index, group in enumerate(groups) for sc in group}
        prefix = self._qa_prefix()
        step = f"{prefix}-write"
        cap = self._qa_cap(len(groups))
        with self._qa_batch(step, cap, len(groups), [f"{prefix}-group-{index + 1}" for index in range(len(groups))]):
            turns = self._run_jobs(
                [(self._qa_write, (f"{prefix}-group-{index + 1}", index, group, all_packets))
                 for index, group in enumerate(groups)],
                cap,  # groups beyond the copies queue for one (`_qa_copy`)
            )
        self._qa_clean_after_batch()
        choices, product, reviews = {}, [], {}
        asked = {index for index, turn in enumerate(turns) if turn["product_fixes"]}  # groups that asked for fixes
        for turn in turns:
            choices.update(turn["results"])
            product.extend(turn["product_fixes"])
        step = f"{prefix}-initial"
        while not self.stop.is_set():
            observed, evidence = self._qa_evidence(step, all_packets, choices)
            feedback, trigger = {}, observed["version"]
            if evidence["issues"] or product:
                # Only groups with an issue or a Product fixes row repair; the fixes are routed after the round and the
                # next evidence run covers every SC (owner 2026-11-30: r4 epoch 4 would have rerun four green groups).
                affected = {row["sc"] for row in evidence["issues"] if row.get("sc")}
                affected.update(sc for sc, row in choices.items() if row["status"] == "product_defect")
                affected.update(sc for index in (asked if product else ()) for sc in groups[index])
                if any(not row.get("sc") for row in evidence["issues"]):
                    affected.update(all_packets)
                for index in sorted({index_of[sc] for sc in affected}):
                    group = groups[index]
                    feedback[index] = {
                        "issues": [row for row in evidence["issues"] if not row.get("sc") or row["sc"] in group],
                        "evidence": self._qa_view(evidence, group, f"-g{index + 1}"), "product_fixes": product,
                    }
            else:
                # Review every group not yet satisfied at once, then repair all of them in one round (r4 SQ:
                # reviewing and repairing one group at a time cost about 30 minutes per group and round).
                pending = [index for index in range(len(groups)) if index not in reviews]
                with staged_qa_files(self.h, tool_only=True):  # the reviewers' self-check (owner 2026-11-30)
                    rows = self._run_jobs(
                        [(self._qa_review, (step, groups[index], all_packets, evidence, index + 1))
                         for index in pending],
                        len(pending) if width > 1 else 1,
                    )
                for index, row in zip(pending, rows):
                    bad = [verdict for verdict in row["verdicts"] if verdict["verdict"] != "satisfied"]
                    if bad:
                        feedback[index] = {"verdicts": bad, "evidence": self._qa_view(evidence, groups[index],
                                                                                      f"-g{index + 1}")}
                        trigger = max(trigger, row["version"])
                    else:
                        reviews[index] = row["verdicts"]
            if not feedback:
                latest = self._actor_events(self.actors["integration"], "PipelineFinished")[-1]
                if latest["status"] != "passed" or latest["head"] != self._head(self.h):
                    pipeline = self._pipeline(step + "-final")
                    if pipeline["status"] != "passed":
                        trigger = pipeline["version"]
                        feedback = {index: {"pipeline": self._pipeline_fix(pipeline)} for index in range(len(groups))}
                if not feedback:
                    verdicts = [row for index in range(len(groups)) for row in reviews[index]]
                    flaky = self._qa_events("QaFlakyRerun")
                    evidence.update(verdicts=verdicts, flaky_reruns=flaky)
                    self.ctx.store._write_json(self.dir / "qa_evidence_v1.json", evidence)
                    (self.dir / "qa_evidence_v1.md").write_text(
                        hoc_qa.evidence_markdown(evidence, verdicts, flaky), encoding="utf-8",
                    )
                    return
            while True:
                step, fixed = self._qa_round(trigger, feedback, groups, all_packets)
                product = []
                for index, turn in fixed.items():
                    choices.update(turn["results"])
                    product.extend(turn["product_fixes"])
                    reviews.pop(index, None)
                if not product:
                    break
                self._route_fixes(step, "integration", product)
                if self.stop.is_set():
                    return
                pipeline = self._pipeline(step + "-product")
                if pipeline["status"] == "passed":
                    product = []
                    break
                trigger = pipeline["version"]
                feedback = {index: {"pipeline": self._pipeline_fix(pipeline)} for index in range(len(groups))}
