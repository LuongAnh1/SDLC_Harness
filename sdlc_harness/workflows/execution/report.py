"""Tổng hợp số đo thực thi từ journal để đưa vào báo cáo checkpoint.

`execution_metrics` ghép các mốc công đoạn, lượt agent, lần ghép commit và sửa lỗi.
`test_first_report` nối lượt viết test với lần đầu test qua cùng code. Hàm
`is_finding_repair_round` nhận diện lượt sửa liên quan tới finding.

Báo cáo dùng sự kiện đã ghi. Việc chạy gate và quyết định checkpoint thuộc workflow."""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime

_RESULTS = ("merged", "scope_rejected", "own_gate_failed", "merge_conflict", "integration_gate_failed", "held", "no_changes")


def _seconds(start: str, end: str) -> float:
    return max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())

def test_first_report(events: Sequence[dict[str, object]]) -> dict[str, object]:
    """Project test-first turns, tracking when each checked file first passed with code."""
    counts = ("red", "already_holds", "load_error_red", "corrections", "minutes", "tokens",
              "lock_rejections", "disputes_accepted", "disputes_rejected")
    turns, active, owners, skipped = {}, {}, {}, []
    for row in events:
        kind, actor = row["type"], row["agent_id"]
        if kind == "TurnStarted" and row["turn_kind"] == "test_first":
            active[actor] = row["version"]
            turns[row["version"]] = {**dict.fromkeys(counts, 0), "agent_id": actor, "groups": row["groups"],
                                     "step": row["step"], "files": [], "green_log_ref": None, "disputes": []}
        elif kind == "TurnMeasured" and row["turn_kind"] == "test_first":
            turn = turns[active[actor]]
            turn["minutes"] += _seconds(row["started_at"], row["ended_at"]) / 60
            turn["tokens"] += (row["usage"] or {}).get("total_tokens", 0) or 0
        elif kind == "TestFirstCorrection":
            turns[row["turn_version"]]["corrections"] += 1
        elif kind == "TestFirstChecked":
            turn = turns[row["turn_version"]]
            turn["files"] = row["files"]
            active.pop(actor)
            for file in row["files"]:
                owners.setdefault(os.path.normcase(file["path"]), row["turn_version"])
                outcome = "load_error_red" if file["status"] == "load_error" else file["expect"]
                turn[outcome] += 1
        elif kind == "TestFirstSkipped":
            skipped.append({key: row[key] for key in ("agent_id", "groups", "step", "reason")})
        elif kind in {"TurnChecked", "UxTurnChecked"}:
            turn = turns.get(row.get("test_first_turn"))
            gate = row.get("gate", {})
            if turn and gate.get("ok") and turn["green_log_ref"] is None:
                turn.update(green_log_ref=gate["log_ref"], green_commit=row.get("sha"))
            for cause in row.get("causes", ()):
                if cause["cause"] == "test_first_locked":
                    turns[owners[os.path.normcase(cause["file"])]]["lock_rejections"] += 1
        elif kind in {"TestDispute", "TestDisputeRejected"}:
            turn = turns[row["test_first_turn"]]
            turn["disputes_accepted" if kind == "TestDispute" else "disputes_rejected"] += 1
            if kind == "TestDispute":
                turn["disputes"].append({key: row[key] for key in
                                         ("file", "old_blob", "new_blob", "why", "reason", "sha", "agent_id")})
    totals = {key: sum(row[key] for row in turns.values()) for key in counts}
    totals.update(turns=len(turns), skipped=len(skipped), minutes=round(totals["minutes"], 3))
    for row in turns.values():
        row["minutes"] = round(row["minutes"], 3)
    return {"turns": list(turns.values()), "skipped": skipped, "totals": totals}



def is_finding_repair_round(event: Mapping[str, object]) -> bool:
    return event["type"] == "FindingRepairStarted" and bool(
        event.get("final_revision") or {"green_failed", "recheck_not_ok"}.intersection(event["reasons"])
    )


def execution_metrics(events: Sequence[dict[str, object]], *, ux_epoch: int | None = None) -> dict[str, object]:
    """Summarize stage, turn, commit and repair evidence without reading the worktrees."""

    starts, stages, turns, commits = {}, {}, [], {}
    active, busy = {}, Counter()
    outcomes = dict.fromkeys(_RESULTS, 0)
    scope, routes, dispositions = Counter(), [], {}
    disposition_counts = dict.fromkeys(("fixed", "fixed_reviewed", "rejected", "coverage_added"), 0)
    tests = dict.fromkeys(("red", "green", "not_reproduced"), 0)
    flaky_reruns = {"passed": 0, "failed": 0}
    flaky_specs = []
    finding_repairs = 0
    qa_counts, qa_verdicts = Counter(), Counter()
    qa_epoch = max((row.get("qa_epoch", 0) for row in events), default=0)
    ux_turns, ux_tokens, ux_counts = Counter(), Counter(), Counter()
    if ux_epoch is None:
        ux_epoch = max((row.get("ux_epoch", 0) for row in events), default=0)
    for event in events:
        kind, agent = event["type"], event["agent_id"]
        sha = event.get("sha")
        if event.get("qa_epoch", 0) == qa_epoch:
            if kind == "TurnMeasured" and re.fullmatch(r"(reviewer-)?qa(-g[1-9][0-9]*)?", str(event.get("role"))):
                qa_counts["reviewer-qa" if event["role"].startswith("reviewer-") else "qa"] += 1
            elif kind in {"QaEvidenceRun", "QaFlakyRerun"}:
                qa_counts[kind] += 1
            elif kind == "QaRepairStarted":  # only "round" repairs spend hoc_qa_repairs; "turn" ones are own-gate fixes
                qa_counts["QaRepairStarted" if event.get("scope", "round") == "round" else "QaTurnFix"] += 1
            elif kind == "QaReview":
                qa_verdicts.update(row["verdict"] for row in event["verdicts"])
            elif kind in {"QaMemoryWait", "QaPaused", "TurnAlert"}:
                qa_counts[kind] += 1
            elif kind == "QaResources" and event.get("min_free_mb") is not None:
                low = qa_counts.get("min_free_mb")
                qa_counts["min_free_mb"] = event["min_free_mb"] if low is None else min(low, event["min_free_mb"])
        if event.get("stage") == "SU" and event.get("ux_epoch") != ux_epoch:
            continue
        if event.get("ux_epoch") == ux_epoch:
            role = event.get("role")
            if kind == "TurnMeasured" and role in {"ux", "reviewer-ux"}:
                ux_turns[role] += 1
                ux_tokens[role] += (event.get("usage") or {}).get("total_tokens", 0) or 0
            elif kind in {"UxRoundStarted", "UxRepairStarted"}:
                ux_counts[kind] += 1
                ux_counts["repairs"] += event["cost"]
                if kind == "UxRoundStarted" and event["cost"]:
                    ux_counts["repair_rounds"] += 1
            elif kind == "UxTurnChecked" and event["status"] == "rejected":
                ux_counts["turn_fixes"] += 1
        if kind == "StageStarted":
            starts[event["stage"]] = event
        elif kind == "StageFinished":
            start = starts[event["stage"]]["started_at"]
            end = event["ended_at"]
            stages[event["stage"]] = {"started_at": start, "ended_at": end,
                                      "duration_seconds": _seconds(start, end), "status": event["status"]}
        elif kind == "TurnMeasured":
            turns.append({
                **{key: event[key] for key in ("agent_id", "role", "turn_kind", "started_at", "ended_at", "usage")},
                "duration_seconds": _seconds(event["started_at"], event["ended_at"]),
            })
        elif kind == "TurnStarted":
            active[agent] = event["started_at"]
        elif kind in {"TurnChecked", "TurnStopped", "TestFirstChecked"}:
            start = active.pop(agent, None)
            s3 = starts.get("S3")
            if start and s3 and "S3" not in stages and agent in s3.get("agents", ()):
                busy[agent] += _seconds(max(start, s3["started_at"]), event.get("received_at") or event["ended_at"])
            if kind == "TurnChecked":
                result = event["result"]
                if result in outcomes:
                    outcomes[result] += 1
                for cause in event.get("causes", ()):
                    scope[cause["cause"]] += 1
                if sha:
                    commits[sha] = {"agent_id": agent, "received_at": event["received_at"], "merge_started_at": None,
                                    "merged_at": None, "queue_wait_seconds": None, "merge_attempts": []}
        elif kind == "MergeStarted":
            commit = commits[sha]
            started = event["started_at"]
            commit["merge_attempts"].append(started)
            if commit["merge_started_at"] is None:
                commit["merge_started_at"] = started
                commit["queue_wait_seconds"] = _seconds(commit["received_at"], started)
        elif kind == "MergeFinished":
            outcomes[event["result"]] += 1
            outcomes["held"] += len(event.get("held", ()))
            if event["result"] == "merged":
                outcomes["merged"] += len(event.get("carried", ()))
                for merged in (sha, *event.get("carried", ())):
                    commits[merged]["merged_at"] = event["merged_at"]
        elif kind == "ScopeExtended":
            scope["extensions"] += 1
            scope["extended_files"] += len(event["files"])
        elif kind == "FixRequested" and event["kind"] == "integration":
            routes.append({"agent_id": agent, "groups": event["groups"], "requests": event["requests"]})
        elif kind == "FindingDisposition":
            dispositions.setdefault(event["finding_id"], set()).add(event["result"])
            result = event["result"]
            disposition_counts[result] = disposition_counts.get(result, 0) + 1
        elif kind == "FindingTest":
            if event["phase"] == "red" and event["status"] == "failed":
                tests["red"] += 1
            elif event["phase"] == "green" and event["status"] == "passed":
                tests["green"] += 1
            elif event["step"] == "finding-tests-retry" and event["phase"] == "red" and event["status"] == "passed":
                tests["not_reproduced"] += 1
        elif is_finding_repair_round(event):
            finding_repairs += 1
        elif kind == "FlakyRerun":
            flaky_reruns[event["rerun_status"]] += 1
            if event["rerun_status"] == "passed":
                flaky_specs.extend(event["failing_tests"])

    wave_time = stages.get("S3", {}).get("duration_seconds", 0.0)
    acceptance = next((row for row in reversed(events) if row["type"] == "AccCompleted"
                       and row.get("qa_epoch", 0) == qa_epoch), None)
    return {
        "schema": "hoc_execution_metrics_v1", "stages": stages, "turns": turns, "commits": commits,
        "idle_seconds_s3": {agent: max(0.0, wave_time - busy[agent]) for agent in starts.get("S3", {}).get("agents", ())},
        "commit_results": outcomes, "interaction_failures": outcomes["integration_gate_failed"],
        "scope": {"extensions": scope["extensions"], "extended_files": scope["extended_files"],
                  "parallel_blocks": scope["parallel"], "reviewer_scope_rejections": scope["review_rejected"],
                  "finding_test_locked": scope["finding_test_locked"]},
        "integration_routes": routes, "flaky_specs": flaky_specs,
        "findings": {kind: sum(kind in results for results in dispositions.values()) for kind in disposition_counts},
        "finding_dispositions": disposition_counts, "finding_tests": tests,
        "flaky_reruns": {**flaky_reruns, "total": sum(flaky_reruns.values())},
        "finding_repair_rounds": finding_repairs,
        **({"acceptance": {"epoch": qa_epoch, "acceptance_head": acceptance["head"], **acceptance["metrics"]}}
           if acceptance else {}),
        **({"ux": {"epoch": ux_epoch, "stage_seconds": stages["SU"]["duration_seconds"],
                   "turns": {role: ux_turns[role] for role in ("ux", "reviewer-ux")},
                   "tokens": {role: ux_tokens[role] for role in ("ux", "reviewer-ux")},
                   "rounds": ux_counts["UxRoundStarted"], "repairs": ux_counts["repairs"],
                   "repair_rounds": ux_counts["repair_rounds"], "verification_repairs": ux_counts["UxRepairStarted"],
                   "turn_fixes": ux_counts["turn_fixes"]}} if "SU" in stages else {}),
        **({"qa": {"epoch": qa_epoch, "stage_seconds": stages["SQ"]["duration_seconds"],
                   "turns": {role: qa_counts[role] for role in ("qa", "reviewer-qa")},
                   "evidence_runs": qa_counts["QaEvidenceRun"], "flaky_reruns": qa_counts["QaFlakyRerun"],
                   "repair_rounds": qa_counts["QaRepairStarted"], "turn_fixes": qa_counts["QaTurnFix"],
                   "verdicts": dict(qa_verdicts),
                   # owner 2026-11-29: parallel width depends on the machine; long turns point at a Harness defect
                   "memory": {"min_free_mb": qa_counts.get("min_free_mb"), "waits": qa_counts["QaMemoryWait"],
                              "pauses": qa_counts["QaPaused"]},
                   "turn_alerts": qa_counts["TurnAlert"]}} if "SQ" in stages else {}),
    }
