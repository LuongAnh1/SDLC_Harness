"""Bảng điểm, số đo theo phase và đối chiếu bản kê cho trang Eval."""

from collections import Counter, defaultdict

from ..core.config_schema import CONFIG_SECTIONS
from ..core.errors import HarnessError
from .hoc_read import _JOURNAL, _PHASES, _children, _json, _manifests, _path, _records, display_path


def _criterion(status, detail, value=None):
    return {"status": status, "value": value, "detail": detail}


def _lane(state, manifests):
    if "acceptance_lane_config" in state or "acceptance_lane" in state:
        return bool(state.get("acceptance_lane_config") or state.get("acceptance_lane"))
    return any(str(m.get("config", {}).get("values", {}).get("SDLC_ACCEPTANCE_LANE")).lower() in ("1", "true")
               for m in manifests.values())


def _ac(run, lane):
    if not lane:
        return _criterion("not_scored", "Chỉ chấm khi bật nghiệm thu độc lập.")
    evidence = _json(run, "hoc_execution/acceptance_evidence_v1.json")
    if evidence is None:
        return _criterion("pending", "Chưa có kết quả nghiệm thu độc lập.")
    checks = _json(run, "acceptance/checks.json", {}).get("checks", [])
    results_by_id = evidence.get("checks", {})
    outcomes = defaultdict(list)
    for check in checks:
        result = results_by_id.get(check["id"], {})
        outcomes[check["ac_id"]].append(result.get("status") == "passed")
    if not outcomes:
        return _criterion("pending", "Bộ kiểm thử nghiệm thu chưa có tiêu chí nào.")
    failed = sorted(ac for ac, results in outcomes.items() if not all(results))
    total = len(outcomes)
    passed = total - len(failed)
    return _criterion("measured", "Tiêu chí đạt khi mọi phép kiểm của nó trong bộ nghiệm thu đều đạt.", {
        "passed": passed, "total": total, "rate": round(passed / total, 3), "failed": failed,
        "checks_passed": sum(sum(results) for results in outcomes.values()), "checks_total": len(checks)})


def _ambiguity(documents):
    questions = documents["questions"]
    if questions is None:
        return _criterion("pending", "Chưa tới bước đặt câu hỏi.")
    ids = {q.get("id", q.get("question_id")) for q in questions}
    answers = {a["question_id"]: a.get("source") for a in documents["answers"] or [] if a["question_id"] in ids}
    # Only these reach the owner; the agent settles the others itself or leaves them to Design.
    asked = {q.get("id", q.get("question_id")) for q in questions
             if q.get("proposed_disposition") not in ("agent_default", "deferred_to_design")}
    sources = Counter(answers.values())
    return _criterion("measured", "Đếm từ câu hỏi và câu trả lời ở giai đoạn làm rõ yêu cầu.", {
        "questions": len(questions), "blocking": sum(q.get("proposed_blocking") is True for q in questions),
        "answered": len(answers), "owner_written": sources["owner"], "recommended": sources["recommended_option"] + sources["suggested_answer"],  # blank answers take either
        "unanswered": len(asked - answers.keys()), "not_asked": len(questions) - len(asked)})


def _cost(cost):
    total = cost["total"]
    if not total["turns"]:
        return _criterion("pending", "Chưa ghi nhận lượt Codex.")
    if total.get("unmetered_turns") == total["turns"]:  # a zero here means "not recorded", not "nothing spent"
        return _criterion("no_source", f"Không lượt nào trong {total['turns']} lượt Codex có số đo token và phút.")

    def metrics(row):
        return {k: row[k] for k in ("turns", "minutes", "total_tokens", "unmetered_turns") if k in row}

    detail = "Cộng số đo Codex báo sau mỗi lượt."
    if total.get("unmetered_turns"):
        detail += f" Thiếu số đo ở {total['unmetered_turns']} lượt."
    if cost["mismatch"]:
        detail += " Tổng của giai đoạn Thực thi lệch với báo cáo cuối, xem tab Chi phí."
    return _criterion("measured", detail, {**metrics(cost["total"]),
                      "by_model": {model: metrics(row) for model, row in cost["by_model"].items()}})


def _journal(run):
    path = _path(run, _JOURNAL)
    if not path.is_file():
        return None, 0
    stats = {"fix_requests": Counter(), "repairs": Counter(), "findings": {"final_review": 0, "ux_review": 0},
             "gate_failures": {"turn": 0, "merge": 0, "pipeline": 0}, "flaky_reruns": 0, "long_turns": 0,
             "stops": 0, "memory_wait_seconds": 0, "browser_wait_seconds": 0}
    blocked = 0
    with path.open("rb") as stream:
        for _, row in _records(stream):
            event = row["type"]
            if event == "TurnMeasured":
                blocked += str(row.get("error") or "").startswith("G15 forbidden")
            elif event == "FixRequested":
                stats["fix_requests"][row.get("kind") or "unknown"] += 1
            elif event in ("QaRepairStarted", "PipelineRepairStarted", "UxRepairStarted",
                           "FindingRepairStarted", "AccRepairStarted"):
                stats["repairs"][event] += 1
            elif event in ("FinalReview", "UxReview"):
                stats["findings"]["final_review" if event == "FinalReview" else "ux_review"] += len(row.get("findings", []))
            elif event == "TurnChecked":
                stats["gate_failures"]["turn"] += (row.get("gate") or {}).get("ok") is False
            elif event == "MergeFinished":
                stats["gate_failures"]["merge"] += row.get("result") != "merged"
            elif event == "PipelineFinished":
                stats["gate_failures"]["pipeline"] += row.get("status") == "failed"
            elif event in ("UxFlakyRerun", "QaReviewRerun"):
                stats["flaky_reruns"] += 1
            elif event == "TurnAlert":
                stats["long_turns"] += 1
            elif event == "AgentStopped":
                stats["stops"] += 1
            elif event in ("QaPaused", "QaBrowserQueue", "AccBrowserQueue"):
                seconds = row.get("waited_seconds")
                if type(seconds) in (float, int):
                    stats["memory_wait_seconds" if event == "QaPaused" else "browser_wait_seconds"] += seconds
    return stats, blocked


def _diagnostics(run, requirement, execution):
    result = dict(requirement=None, design=None, plan=None, execution=execution)
    if requirement is not None:
        rows = requirement.get("rounds", []) + requirement.get("answered_rounds", [])
        statuses = [r["review"].get("status") for r in rows if isinstance(r.get("review"), dict)]
        result["requirement"] = {"reviews": sum(bool(s) for s in statuses), "needs_fix": statuses.count("needs_fix"),
                                 "revisions": sum(r.get("kind") == "revise" for r in rows)}
    design = _json(run, "artifacts/design_markdown_flow_v1.json")
    if design is not None:
        revisions = design.get("revisions", [])
        result["design"] = {"drafts": len(design.get("drafts", [])), "revisions": len(revisions),
                            "findings": sum(len(r.get("findings", [])) for r in revisions)}
    plan = _json(run, "artifacts/plan_graph_flow_v1.json")
    if plan is not None:
        result["plan"] = {"planner_attempts": len(plan.get("planner", []))}
    return result


def _comparison(manifests, root):
    ids = list(manifests)
    phases = [p for p in _PHASES if all(p in m for m in manifests.values())]
    factors, notes = {}, {}
    schema = {f["name"]: (s["id"], f) for s in CONFIG_SECTIONS for f in s["fields"]}

    def record(target, kind, name, phase, values):
        target.setdefault((kind, name), {})[phase] = dict(zip(ids, values))

    for phase in _PHASES:
        present = [phase in m for m in manifests.values()]
        if any(present) and not all(present):
            record(notes, "phase_missing", phase, phase, present)

    for phase in phases:
        rows = [m[phase] for m in manifests.values()]
        commits = []
        for row in rows:
            harness = row.get("harness", {})
            commit = harness.get("commit")
            commits.append(commit[:12] + ("+dirty" if harness.get("dirty") else "") if commit else None)
        if len(set(commits)) > 1:
            record(factors, "harness", "commit", phase, commits)
        for name in ("model", "effort", "reviewer_model", "reviewer_effort"):
            values = [r.get("models", {}).get(name) for r in rows]
            if len(set(values)) > 1:
                record(factors, "model", name, phase, values)
        configs = [r.get("config", {}).get("values", {}) for r in rows]
        for name in sorted(set().union(*configs)):
            section, field = schema.get(name, (None, {}))
            if section == "api":
                continue
            raw = [c[name] for c in configs if name in c]
            values = [c.get(name) for c in configs]
            if field.get("secret") or (not field and any(w in name.upper() for w in ("TOKEN", "SECRET", "KEY", "PASSWORD"))):
                values = ["********" if name in c else None for c in configs]
            elif field.get("kind") == "path":
                values = [display_path(root, v) for v in values]
            if len(raw) != len(rows):
                record(notes, "config_only_one", name, phase, values)
            if any(v != raw[0] for v in raw):
                record(factors, "config", name, phase, values)
        prompts = [{p["id"]: p for p in r.get("prompts", [])} for r in rows]
        for name in sorted(set().union(*prompts)):
            entries = [p.get(name) for p in prompts]
            hashes = [entry["sha256"] if entry else None for entry in entries]
            if None in entries:
                record(notes, "prompt_only_one", name, phase, hashes)
            if len({e["sha256"] for e in entries if e}) > 1:
                record(factors, "prompt", name, phase, hashes)
            elif len({(e["source"], e.get("version")) for e in entries if e}) > 1:
                sources = [{"source": e["source"], "version": e.get("version")} if e else None for e in entries]
                record(notes, "prompt_source", name, phase, sources)

    def grouped(items):
        result = []
        for (kind, name), by_phase in sorted(items.items()):
            values = {}
            for run_id in ids:
                per_phase = {p: v[run_id] for p, v in by_phase.items()}
                first = next(iter(per_phase.values()))
                values[run_id] = first if all(v == first for v in per_phase.values()) else per_phase
            result.append({"kind": kind, "name": name, "phases": list(by_phase), "values": values})
        return result

    return {"phases": phases, "factors": grouped(factors), "notes": grouped(notes), "single_factor": len(factors) <= 1}


class EvalReadService:
    def __init__(self, hoc):
        self.hoc = hoc

    def _card(self, run, state, manifests, *, diagnostics=False):
        requirement = self.hoc._phase_for_run(run, "requirement")
        execution, journal_blocked = _journal(run)
        marked, unmarked_turns = 0, False
        for path in _children(_path(run, "artifacts")):
            if (path.match("codex_*_commands.jsonl") or path.match("codex_*_mcp*.jsonl")) and path.is_file():
                # Harness began to keep a turn's prompt and to mark its blocked commands on the same day.
                if path.match("codex_*_commands.jsonl"):
                    unmarked_turns |= not path.with_name(path.name.replace("_commands.jsonl", "_prompt.txt")).is_file()
                with path.open("rb") as stream:
                    marked += sum(row.get("error_code") == "hoc_forbidden_command" for _, row in _records(stream))
        # Marked turn logs hold every phase's G15 stops, and a Phase 4 stop is also in the journal; runs logged
        # before the mark have only the journal. The larger count is right for both.
        blocked = max(journal_blocked, marked)
        recoveries = state.get("recoveries") or []
        lane = _lane(state, manifests)
        criteria = {
            "ac_pass": _ac(run, lane),
            "existing_tests_broken": _criterion("no_source", "Harness chưa có bước đo này."),
            "ambiguity": _ambiguity(requirement["documents"]),
            "g15_blocked": _criterion("measured", "Lần chạy trước 17-12 không ghi lệnh bị chặn ở giai đoạn 1–3, nên chỉ đếm được ở giai đoạn Thực thi."
                                      if unmarked_turns else "Lệnh agent định chạy nhưng bị luật của Harness chặn.",
                                      {"count": blocked, "execution_only": unmarked_turns}),
            "cost": _cost(self.hoc._cost_for_run(run)),
            "owner_interventions": _criterion("measured", "Đếm mỗi lần cho chạy tiếp sau khi dừng hoặc làm lại một phần.", {
                "count": len(recoveries), "codes": Counter(r["code"] for r in recoveries if r.get("code"))}),
        }
        label = next(k for k, location in self.hoc.locations.items() if location == run.parent.parent)
        card = {"run_id": run.name, "root": label, **{k: state.get(k) for k in ("use_case", "status", "created_at")},
                "versioned": bool(manifests), "acceptance_lane": lane, "criteria": criteria}
        if diagnostics:
            card["diagnostics"] = _diagnostics(run, requirement["flow"], execution)
        return card

    def scorecard(self, run_id):
        run = self.hoc._find(run_id)
        card = self._card(run, _json(run, "state.json"), _manifests(run), diagnostics=True)
        return self.hoc._public(card, preview=False)

    def runs(self, use_case=None):
        cards = []
        for location in self.hoc.locations.values():
            for run in self.hoc._runs(location):
                state = _json(run, "state.json")
                if use_case is None or state.get("use_case") == use_case:
                    cards.append(self._card(run, state, _manifests(run)))
        cards.sort(key=lambda c: (c["created_at"] or "", c["run_id"]), reverse=True)
        return self.hoc._public({"runs": cards}, preview=False)

    def compare(self, run_ids):
        if not 2 <= len(run_ids) <= 6 or len(set(run_ids)) != len(run_ids) or not all(run_ids):
            raise HarnessError("eval_compare_invalid", "Chọn từ 2 đến 6 run khác nhau.")
        runs = [self.hoc._find(i) for i in run_ids]
        states = [_json(r, "state.json") for r in runs]
        manifests = {r.name: _manifests(r) for r in runs}
        missing = [i for i, m in manifests.items() if not m]
        if missing:
            raise HarnessError("eval_compare_invalid", "Run chưa có bản kê: " + ", ".join(missing))
        use_case = states[0].get("use_case")
        if not use_case or any(s.get("use_case") != use_case for s in states):
            raise HarnessError("eval_compare_invalid", "Các run phải cùng use case.")
        cards = [self._card(r, s, manifests[r.name]) for r, s in zip(runs, states)]
        return self.hoc._public({"use_case": use_case, "runs": cards, **_comparison(manifests, self.hoc.root)}, preview=False)
