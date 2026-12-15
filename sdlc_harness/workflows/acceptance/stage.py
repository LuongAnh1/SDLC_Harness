"""Chạy bộ test đã khóa trên bản tích hợp và điều phối sửa lỗi ở SA.

Workflow đối chiếu các file đã khóa trước khi chạy. Khi có lỗi, việc sửa test
hoặc adapter đi qua luồng nghiệm thu, còn sửa sản phẩm quay về agent sở hữu code.

    `run_acceptance` → `_adapter` → `_evidence` → `_review`
        → nếu cần sửa: `_triage` → `_repair_lane` hoặc `_product` → chạy lại
        → `_finish` ghi bằng chứng và mốc hoàn thành

Reviewer chấm theo các check và bước đã chạy. Lỗi khóa, bằng chứng thiếu hoặc
vượt ngân sách ngăn workflow ghi nhận hoàn tất."""

from collections import Counter
from contextlib import nullcontext
from datetime import datetime
from functools import partial
import json
import os
from pathlib import Path

from ...agents.execution.qa import acceptance_review_packet, acceptance_steps, parse_acceptance_review
from ..execution.engine import merge_queue as git
from ...core.errors import HarnessError
from ...storage import RuntimeActionLock
from ...storage.runtime import utc_now_iso
from .checks import ADDENDUM_APPEND_ERROR, append_only, check_appended_decisions
from .lane import _Lane, _lane_file, _latest, lane_root
from .runtime import API_FILE, API_ORIGIN, BASELINE_ROOT, WEB_FILE, cleanup_staged_sources, run_full, typecheck
from .self_check import check_adapter, check_tests, output_paths

EVIDENCE_JSON = "acceptance_evidence_v1.json"
EVIDENCE_MD = "acceptance_evidence_v1.md"
_REVIEW_DATA = "review-evidence.json"
_WEB_OBSERVATIONS = (
    "Use actual page controls for web actions and report only what the page displays: visible text, controls and "
    "their state, the displayed rows and the current URL. Leave invisible fields absent. Do not call API or "
    "database helpers, send requests directly (including page.request or fetch in page.evaluate), use network "
    "response bodies as page evidence, or synthesize notices or navigation after a click. For actor-dependent "
    "actions, confirm the requested user is signed in before acting. If needed, open the sign-in page through "
    "the app's sign-in control, wait for the form, fill and submit it, then verify the signed-in user's visible "
    "identity before going to the target page. Use a guest session for visitor actions. If a control is absent "
    "or disabled, report its observed state instead of attempting the operation through another layer."
)


def check_text(row):
    text = f"{row['id']} [{row['layer']}] Given {row['given']}; When {row['when']}; Then {row['then']}"
    return text + ("; Allowed: " + " | ".join(row["allowed"]) if row["allowed"] else "")


def read_checks(root):
    return json.loads(_lane_file(root, "checks.json").read_bytes())["checks"]


def stage_evidence(flow, step, *, directory, extra_env=None):
    ctx = flow.ctx
    root = lane_root(ctx.store, ctx.run_id)
    runner = ctx.acceptance_runner or run_full
    head = git._clean_head(flow.h)
    result = runner(flow.h, root, read_checks(root), head=head, directory=directory, store=ctx.store,
                    run_id=ctx.run_id, verification_policy=ctx.verification_policy, extra_env=extra_env)
    if git._clean_head(flow.h) != head or result["head"] != head:
        raise ValueError(f"H changed during acceptance evidence {step}")
    return result


def run_acceptance(flow):
    ctx = flow.ctx
    lock = ctx.store.runtime_root / "locks" / f"acceptance-{ctx.run_id}.lock"
    with RuntimeActionLock(lock, run_id=ctx.run_id, error_code="acceptance_lane_locked"):
        stage = _AcceptanceStage(flow)
        if not _latest(stage.lane.rows, "AcceptanceStageStarted", action=stage.prefix):
            stage.lane._append("AcceptanceStageStarted", action=stage.prefix)
        stage.lane._set_status("running", pid=os.getpid())
        try:
            cleanup_staged_sources(flow.h)
            stage.run()
        except Exception as exc:
            stage.lane._set_status("blocked", last_error={"error_code": "acceptance_sa_blocked", "message": str(exc)})
            raise
        stage.lane._set_status("completed")


def repair_su_checks(flow, step, evidence):
    if done := flow._ux_step("AccSuTriageCompleted", step):
        return done
    ctx = flow.ctx
    lock = ctx.store.runtime_root / "locks" / f"acceptance-{ctx.run_id}.lock"
    with RuntimeActionLock(lock, run_id=ctx.run_id, error_code="acceptance_lane_locked"):
        stage = _AcceptanceStage(flow, ux=True)
        if git._clean_head(flow.h) != evidence["head"]:
            raise ValueError("H changed before acceptance triage in SU")
        open_checks = {check: result for check, result in evidence["checks"].items() if result["status"] != "passed"}
        if not open_checks:
            raise ValueError("Failed SU acceptance evidence must identify a failed or error check")
        stage._stage_review_evidence(evidence)
        verdicts = stage._triage(step, open_checks)
        stage._repair_lane(step, verdicts)
        product = [{"failing_check": item["failing_check"], "evidence": item["evidence"]}
                   for item in stage._product_requests(verdicts, evidence)]
        return flow._ux_event("AccSuTriageCompleted", step=step, product=product,
                              rerun=any(row["verdict"] != "product" for row in verdicts))


class _AcceptanceStage:
    def __init__(self, flow, *, ux=False):
        self.flow, self.ctx = flow, flow.ctx
        self.ux = ux
        ctx = self.ctx
        state = ctx.store.read_state(ctx.run_id)
        self.lane = lane = _Lane(ctx.settings, ctx.store, ctx.run_id, state["acceptance_lane_config"])
        lane.step = 3
        lane._load()
        if not _latest(lane.rows, "StepFinished", step=2) or not _latest(lane.rows, "AcceptanceLocked"):
            raise ValueError("SA needs finished step 2 and locked acceptance tests")
        lane._initialize()
        lane._stage_adapter_inputs(state)
        self.checks = read_checks(lane.root)
        self.by_id = {row["id"]: row for row in self.checks}
        lane.checks, lane.tests, lane.outputs = self.checks, output_paths(self.checks), {API_FILE, WEB_FILE}
        self.paths = lane.tests - {"adapter.d.ts"}
        self.integration = flow.actors["integration"]
        self.epoch = flow.record.get("qa_epoch", 0)
        generation = sum(row["code"] == "restart_execution" for row in state.get("recoveries", ()))
        self.prefix = f"sa-{self.epoch}" if not generation else f"sa-{generation}-{self.epoch}"
        self._launcher("review_check.py", "execution.qa.self_check", "acceptance_review_main(root)")
        self._launcher("adapter_check.py", "acceptance.runtime",
                       "adapter_self_check(root, sys.argv[1] if len(sys.argv) > 1 else 'web', full=True)")
        self.strict_steps = (_latest(lane.rows, "DraftChecked", step=1) or {}).get("strict_steps", False)
        self.lane._stage_self_check(extra_writes=(API_FILE, WEB_FILE), strict_steps=self.strict_steps)

    def _launcher(self, name, module, invocation):
        source = str(Path(__file__).resolve().parents[3])
        _lane_file(self.lane.root, name).write_text(
            f"from pathlib import Path\nimport sys\nsys.path.insert(0, {source!r})\n"
            f"from sdlc_harness.workflows.{module} import {invocation.split('(', 1)[0]}\n"
            f"root = Path(__file__).resolve().parent\nraise SystemExit({invocation})\n", encoding="utf-8",
        )

    def _event(self, kind, step, **value):
        return self.flow._qa_event(kind, step=step, **value)

    def _previous(self, kind, step):
        return next((row for row in self.flow._qa_events(kind) if row["step"] == step), None)

    def _turn(self, role, prompt, *, step, writable=None, env=None, mcp=None, format_only=False):
        start, reply, problem = utc_now_iso(), None, None
        try:
            reply, bad = self.lane._turn(role, prompt, writable=writable, read_only=writable is None, env=env, mcp=mcp,
                                         turn_name=step)
            return reply, bad
        except Exception as exc:
            problem = str(exc)
            raise
        finally:
            self.flow._append(self.integration, "TurnMeasured", role=role, turn_kind=step, stage="SU" if self.ux else "SA",
                              qa_epoch=self.epoch,
                              started_at=start, ended_at=utc_now_iso(), error=problem, format_only=format_only,
                              transport_failed=False, session_id=reply.session_id if reply else None,
                              usage=reply.completion.usage if reply else {})

    def _review_table(self, step, mode, prompt, *expected_ids):
        return self.lane._review_table(mode, prompt, *expected_ids, turn=partial(self._turn, "acceptance-reviewer", step=step))

    def _blob(self, path, *, committed=False):
        args = ("rev-parse", f"HEAD:{path}") if committed else ("hash-object", f"--path={path}", "--", path)
        return git._git(self.lane.root, *args).stdout.decode().strip()

    def _locked(self):
        locked = dict(_latest(self.lane.rows, "AcceptanceLocked")["blobs"])
        for row in self.lane.rows:
            if row["type"] == "AcceptanceStageCommit":
                locked.update({path: change["new"] for path, change in row["locks"].items()})
        return locked

    def _audit_lane_head(self):
        lane = self.lane
        approved = _latest(lane.rows, "AcceptanceStageCommit") or _latest(lane.rows, "StepFinished", step=2)
        if lane._head() != approved["sha"]:
            raise ValueError("The acceptance repository head changed outside a reviewed action")

    def _commit(self, step, paths, repair, draft=None):
        lane = self.lane
        if draft is None:
            changes = {row[3:] for row in git._paths(git._status(lane.root))}
            if not changes or not changes <= set(paths):
                raise ValueError(f"{step} must change only its authorized files")
            blobs = {path: self._blob(path) for path in sorted(changes)}
            locked = self._locked()
            locks = {path: {"old": locked[path], "new": blob, "reason": repair} for path, blob in blobs.items()
                     if path in locked}
            lane._append("AcceptanceStageDraft", action=step, parent=lane._head(), blobs=blobs, locks=locks)
            draft = lane.rows[-1]
        message = f"Acceptance SA: {step}"
        if lane._head() == draft["parent"]:
            if any(self._blob(path) != blob for path, blob in draft["blobs"].items()):
                raise ValueError(f"The checked files changed before {step} could commit")
            lane._commit_files(draft["blobs"], message)
        history = git._git(lane.root, "log", "-1", "--format=%P%n%s").stdout.decode().splitlines()
        if history != [draft["parent"], message] or git._status(lane.root) or any(
            self._blob(path, committed=True) != blob for path, blob in draft["blobs"].items()
        ):
            raise ValueError(f"Unexpected acceptance Git snapshot for {step}")
        lane._append("AcceptanceStageCommit", action=step, sha=lane._head(), locks=draft["locks"])

    def _action(self, step, paths, repair, fn):
        if self._previous("AccAction", step):
            return
        lane = self.lane
        if not _latest(lane.rows, "AcceptanceStageCommit", action=step):
            draft = _latest(lane.rows, "AcceptanceStageDraft", action=step)
            if not draft:
                self._audit_lane_head()
                if any(self._blob(path, committed=True) != blob for path, blob in self._locked().items()):
                    raise ValueError("A locked test changed outside a reviewed acceptance action")
                fn()
            self._commit(step, paths, repair, draft)
        self._event("AccAction", step, lane_head=lane._head(), repair=repair)

    def _adapter(self, step, feedback=()):
        layers = ("api", "web") if feedback and not self.ux else ("web",)
        paths = {f"adapter/{layer}.ts" for layer in layers}

        def edit():
            needed = check_tests(self.lane.root, self.checks, check_scope=False, web=True)
            if not needed and not feedback:
                _lane_file(self.lane.root, WEB_FILE).write_text("export const web = {};\n", encoding="utf-8")
                (self.ctx.acceptance_typecheck or typecheck)(self.flow.h, self.lane.root, self.checks, full=True)
                return
            prompt = (
                f"Read adapter.d.ts and approved-design.md. Work only in {', '.join(sorted(paths))}. "
                "Export an object literal named web with all web actions. "
                + ("Repair the web mapping to fit the current UI and preserve the approved outcomes. " if self.ux else "")
                + "In adapter/web.ts, use browserPage() from '../web-transport' inside web actions. "
                "It returns a Playwright Page. reseed() from the same module reloads the seed. "
                "Observe the running UI with the browser MCP when available. "
                + _WEB_OBSERVATIONS + " "
                + ("For adapter/api.ts only, export api with all API/data actions and use '../transport'. "
                   "To inspect the API for this file, use python adapter_probe.py METHOD /path. " if "api" in layers else "")
                + "Return observations, never fill missing fields from a request, a hint or a default. "
                "No assertions or test edits. Run python adapter_check.py web. "
                + ("Run python adapter_check.py api too. " if "api" in layers else "")
                + f"Answer DONE.\nRequired web actions: {', '.join(sorted(needed))}\n{json.dumps(list(feedback))}"
            )
            if self._previous("AccAdapterAcceptedWithFindings", step):
                # r5 P43: a replay keeps the adapter the last revision wrote; only the mechanical checks run again.
                for layer in layers:
                    check_adapter(self.lane.root, self.checks, layer, full=True)
                (self.ctx.acceptance_typecheck or typecheck)(self.flow.h, self.lane.root, self.checks, full=True)
                return
            issues = []
            for revision in range(3):
                actions = self._adapter_draft(step, prompt, paths, layers)
                if revision == 2:
                    # Owner 2026-12-03 (r5), as Design: the second revision gets the mechanical adapter checks only;
                    # the earlier honesty findings are recorded for the owner and SA triage, not blocking.
                    self._event("AccAdapterAcceptedWithFindings", step, revision=revision, findings=issues,
                                not_rereviewed=True)
                    return
                issues = []
                for layer, names in actions.items():
                    if names:
                        prompt_review = ("## Review again\n" if feedback or revision else "") + (
                            f"Check adapter/{layer}.ts against adapter.d.ts and approved-design.md. "
                            + (_WEB_OBSERVATIONS if layer == "web" else
                               "Judge each API/data outcome against the real request, response or data observation.")
                            + " Return | Action | Verdict | Problem | with honest, invents or wrong_mapping."
                        )
                        findings = self._review_table(step, "adapter-honesty", prompt_review, names)
                        issues.extend({"layer": layer, **row} for row in findings)
                if not issues:
                    return
                self._event("AccAdapterReview", step, revision=revision, findings=issues)
                prompt += "\n\n## Review again\nFix these adapter findings:\n" + json.dumps(issues)

        self._action(step, paths, list(feedback) or "web adapter", edit)

    def _adapter_draft(self, step, prompt, paths, layers):
        correction = ""
        for attempt in range(2):
            with self.flow._qa_guard(step), self.flow._qa_services(step, force_copies=True), \
                    self.flow._qa_copy("acceptance-adapter") as app:
                app = app or {}
                web = app.get("SDLC_QA_WEB_URL") or app.get("SDLC_UX_WEB_URL")
                api = app.get("SDLC_QA_API_URL") or app.get("SDLC_UX_API_URL", "")
                open_browser = self.ctx.acceptance_browser
                browser = open_browser(self.flow.h, web_url=web, api_url=api) if open_browser and web else nullcontext()
                queue = self.flow._browsers
                lease = queue.acquire("acceptance-adapter") if queue and web else None
                try:
                    with browser as mcp:
                        _, bad = self._turn("acceptance-adapter", prompt + correction, step=step, writable=paths,
                                            env={BASELINE_ROOT: str(self.flow.h), API_ORIGIN: api}, mcp=mcp)
                finally:
                    if lease:
                        queue.release(lease)
            try:
                if bad:
                    raise ValueError("Adapter scope violation: " + ", ".join(sorted(bad)))
                actions = {layer: check_adapter(self.lane.root, self.checks, layer, full=True) for layer in layers}
                (self.ctx.acceptance_typecheck or typecheck)(self.flow.h, self.lane.root, self.checks, full=True)
                return actions
            except (OSError, ValueError, HarnessError, git._GitError) as exc:
                if attempt:
                    raise
                correction = f"\n\n## Format retry\n{exc}"
                self._event("AccFormatRetry", step, problem=str(exc))

    def _repair_tests(self, step, rows):
        paths = {f"tests/{self.by_id[row['check']]['ac_id'].lower()}.acc.ts" for row in rows}

        def edit():
            _, bad = self._turn("acceptance", "Revise only the affected tests against checks.md and addendum.md. "
                                "Remove assertions beyond the checks. Keep the approved outcomes and adapter contract. "
                                "Run python self_check.py. Answer DONE.\n" + json.dumps(rows), step=step, writable=paths)
            if bad:
                raise ValueError(f"Acceptance test repair exceeded scope: {sorted(bad)}")
            check_tests(self.lane.root, self.checks, extra_writes=self.lane.outputs, strict_steps=self.strict_steps)
            (self.ctx.acceptance_typecheck or typecheck)(self.flow.h, self.lane.root, self.checks, full=True)
            if self._review_table(step, "tests-review", "## Review again\nCompare the acceptance tests with checks.md "
                                  "and addendum.md. Check each Allowed outcome and each timing action. Return "
                                  "| Check | Verdict | Problem | with tested, weak, over_specified or missing for every check.",
                                  self.by_id):
                raise ValueError("Acceptance test repair did not preserve the approved checks")

        self._action(step, paths, rows, edit)

    def _ambiguity(self, step, rows):
        def edit():
            before = git._git(self.lane.root, "show", "HEAD:addendum.md").stdout
            expected = {row["check"] for row in rows}
            self.lane._stage_check_input("addendum", previous=before.decode("utf-8"),
                                         arguments=[sorted(self.by_id), sorted(expected)])
            _, bad = self._turn("acceptance", "Append one Q-n (agent decision, acceptance) row per listed check to "
                                "addendum.md. Preserve its existing bytes. Prefer every reading the approved text allows. "
                                "Accept the current behavior whenever it fits that text. Write no other files. "
                                "Run python self_check.py addendum and answer DONE only when it prints OK.\n" +
                                json.dumps(rows), step=step, writable={"addendum.md"})
            after = self.lane._read("addendum.md")
            if bad or not append_only(after, before):
                _lane_file(self.lane.root, "addendum.md").write_bytes(before)
                raise ValueError(ADDENDUM_APPEND_ERROR)
            check_appended_decisions(after, before, self.by_id, expected)
            if self._review_table(step, "decision-review", "Review the newly appended decisions in addendum.md against "
                                  "the approved Requirement and review-evidence.json. A decision taken now must accept "
                                  "the implementation's outcome when the approved text allows it. Return "
                                  "| Check | Verdict | Problem | with faithful or wrong for: " + ", ".join(sorted(expected)),
                                  expected):
                raise ValueError("Acceptance decision excludes an approved reading")

        self._action(step, {"addendum.md"}, rows, edit)

    def _product_requests(self, rows, evidence):
        requests = []
        for row in rows:
            if row["verdict"] != "product":
                continue
            result = evidence["checks"][row["check"]]
            desktop, phone = result["attempts"], result.get("phone_attempts", [])
            evidence_paths = [(self.ctx.store.repo_root / ref).as_posix() for trial in (*desktop, *phone)
                              for ref in trial["evidence"]]
            observed = [f"trial {trial['trial']}: {trial['status']}" for trial in desktop]
            observed += [f"phone trial {trial['trial']}: {trial['status']}" for trial in phone]
            requests.append({"unit": row["unit"], "failing_check": check_text(self.by_id[row["check"]]),
                             "evidence": ", ".join([*observed, *evidence_paths])})
        return requests

    def _product(self, step, rows, evidence):
        self.flow._route_fixes(step, "integration", self._product_requests(rows, evidence))
        if self.flow.stop.is_set():
            raise ValueError("Acceptance product owner repair stopped")
        self.flow._repair_pipeline(self.flow._pipeline(step))
        if self.flow.stop.is_set():
            raise ValueError("Pipeline stopped after the acceptance product repair")

    def _evidence(self, step):
        ref = self._previous("AccEvidenceRun", step)
        if ref:
            return json.loads((self.ctx.store.repo_root / ref["ref"]).read_bytes())
        self._audit_lane_head()
        if git._status(self.lane.root) or any(self._blob(path) != blob for path, blob in self._locked().items()):
            raise ValueError("Acceptance sources must match the current test locks and committed adapters")
        directory = self.flow.dir / "sa" / step
        evidence = stage_evidence(self.flow, step, directory=directory)
        if set(evidence["checks"]) != set(self.by_id):
            raise ValueError("Evidence must account for every acceptance check")
        ref = directory / "evidence.json"
        self.ctx.store._write_json(ref, evidence)
        self._event("AccEvidenceRun", step, head=evidence["head"], status=evidence["status"],
                    ref=self.ctx.store.relative(ref))
        return evidence

    def _review(self, step, evidence):
        if previous := self._previous("AccReview", step):
            return previous["verdicts"]
        steps = acceptance_steps(evidence)
        self.ctx.store._write_json(_lane_file(self.lane.root, "review-checks.json"), steps)
        again = any(row["type"] == "AccReview" for row in self.flow.events)
        prompt = acceptance_review_packet(steps, again=again)
        reply, _ = self._turn("reviewer-qa", prompt, step=step)
        try:
            verdicts = parse_acceptance_review(reply.completion.content, steps)
        except ValueError as exc:
            self._event("AccFormatRetry", step, problem=str(exc), role="reviewer-qa")
            retry, _ = self._turn("reviewer-qa", f"{prompt}\n\nFormat-only retry. {exc}", step=step, format_only=True)
            if retry.session_id != reply.session_id:
                raise ValueError("The acceptance QA reviewer did not reuse its session for the format retry")
            verdicts = parse_acceptance_review(retry.completion.content, steps)
        self._event("AccReview", step, verdicts=verdicts)
        return verdicts

    def _stage_review_evidence(self, evidence):
        staged = {**evidence, "evidence_root": self.ctx.store.repo_root.as_posix()}
        self.ctx.store._write_json(_lane_file(self.lane.root, _REVIEW_DATA), staged)

    def _triage(self, step, open_checks):
        if prior := self._previous("AccTriage", step):
            return prior["verdicts"]
        units = self.flow.unit_owners
        prompt = ("Triage every listed check using checks.md, tests, adapters "
                               "and review-evidence.json. Use adapter for mapping/setup, test for an assertion "
                               "beyond the check, product for an approved outcome missing in the app, or ambiguous "
                               "for unclear approved text. Resolve evidence paths from evidence_root. For ambiguous, "
                               "summarize what the app did in Problem. Return | Check | Verdict | Problem | Unit |. "
                               "Use a valid unit only for product. Units: " + ", ".join(sorted(units)) +
                               ("\nThis is SU. Use adapter for a locator broken by the UI change. "
                                "A product verdict returns to the UX agent." if self.ux else "") +
                               "\nOpen checks: " + json.dumps(open_checks))
        triage = self._review_table(step, "triage", prompt, open_checks, units)
        self._event("AccTriage", step, verdicts=triage)
        return triage

    def _repair_lane(self, step, verdicts):
        repairs = {kind: [row for row in verdicts if row["verdict"] == kind]
                   for kind in ("adapter", "test", "ambiguous")}
        if self.ux and any(repairs.values()) and not self._previous("AccRepairStarted", step):
            spent = len(self.flow._qa_events("AccRepairStarted"))
            if spent >= self.flow._budget_limit("qa_repairs"):
                raise ValueError("QA repair budget exhausted at SU acceptance triage")
            self._event("AccRepairStarted", step, round=spent + 1, verdicts=verdicts)
        for kind, handler in (("adapter", self._adapter), ("test", self._repair_tests), ("ambiguous", self._ambiguity)):
            if repairs[kind]:
                handler(f"{step}-{kind}", repairs[kind])

    def run(self):
        if completed := self._previous("AccCompleted", self.prefix):
            self.flow._save(acceptance_head=completed["head"])
            return
        if not _lane_file(self.lane.root, WEB_FILE).exists() or _latest(self.lane.rows, "AcceptanceStageDraft",
                                                                      action=self.prefix + "-web"):
            self._adapter(self.prefix + "-web")
        elif not any(row["type"] == "AcceptanceStageCommit" for row in self.lane.rows):
            self._adapter(self.prefix + "-web")
        number = 0
        while True:
            step = f"{self.prefix}-{number}"
            evidence = self._evidence(step)
            self._stage_review_evidence(evidence)
            open_checks = {check: result for check, result in evidence["checks"].items() if result["status"] != "passed"}
            if not open_checks:
                open_checks = {row["check"]: row for row in self._review(step, evidence) if row["verdict"] != "satisfied"}
            if not open_checks:
                self._finish(evidence)
                return
            repair = self._previous("AccRepairStarted", step)
            if repair is None:
                if len(self.flow._qa_events("AccRepairStarted")) >= self.flow._budget_limit("qa_repairs"):
                    raise ValueError("QA repair budget exhausted at SA")
                triage = self._triage(step, open_checks)
                repair = self._event("AccRepairStarted", step, round=number + 1, verdicts=triage)
            self._repair_lane(step, repair["verdicts"])
            rows = [row for row in repair["verdicts"] if row["verdict"] == "product"]
            if rows and not self._previous("AccAction", step + "-product"):
                self._product(step + "-product", rows, evidence)
                self._event("AccAction", step + "-product", checks=[row["check"] for row in rows])
            number += 1

    def _finish(self, evidence):
        lane, flow = self.lane, self.flow
        head = git._clean_head(flow.h)
        if evidence["head"] != head:
            raise ValueError("The passing acceptance evidence refers to a different H")
        rows = [row for row in flow.events if row.get("qa_epoch", 0) == self.epoch and row.get("stage") == "SA"
                and row["type"] == "TurnMeasured"]
        start = next(row["started_at"] for row in reversed(flow.events) if row["type"] == "StageStarted" and row["stage"] == "SA")
        seconds = lambda a, b: (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
        baseline = _latest(lane.rows, "AcceptanceBaseline")
        if baseline:
            baseline = _latest(lane.rows, "AcceptanceBaselineDiagnosed", control_version=baseline["version"]) or baseline
        evidence["metrics"] = {"wall_seconds": round(seconds(start, utc_now_iso()), 3),
                               "llm_minutes": round(sum(seconds(row["started_at"], row["ended_at"]) for row in rows) / 60, 3),
                               "tokens": sum((row.get("usage") or {}).get("total_tokens", 0) or 0 for row in rows),
                               "rounds": len(flow._qa_events("AccRepairStarted")), "checks_satisfied": len(evidence["checks"]),
                               "triage": dict(Counter(item["verdict"] for row in flow._qa_events("AccTriage")
                                                      for item in row["verdicts"])),
                               "red_before": baseline["outcomes"] if baseline else {}}
        evidence["verdicts"] = flow._qa_events("AccReview")[-1]["verdicts"]
        self.ctx.store._write_json(flow.dir / EVIDENCE_JSON, evidence)
        lines = ["# Acceptance evidence", "", f"Acceptance head `{head}`", "", "| Check | Review | Trials |",
                 "| --- | --- | --- |"]
        for check, result in evidence["checks"].items():
            trials = ", ".join(f"{row['trial']} {row['status']}" for row in result["attempts"])
            links = [Path(os.path.relpath(self.ctx.store.repo_root / ref, flow.dir)).as_posix()
                     for row in result["attempts"] for ref in row["evidence"]]
            lines.append(f"| {check} | satisfied | {trials} " + " ".join(f"[evidence]({ref})" for ref in links) + " |")
        (flow.dir / EVIDENCE_MD).write_text("\n".join(lines) + "\n", encoding="utf-8")
        if not _latest(lane.rows, "StepFinished", step=3, action=self.prefix):
            lane._append("StepFinished", epoch=self.epoch, action=self.prefix, sha=lane._head(), acceptance_head=head)
        self._event("AccCompleted", self.prefix, head=head, metrics=evidence["metrics"])
        flow._save(acceptance_head=head)
