"""Đọc trạng thái, lượt Codex, chi phí và file của run cho trang ops."""

from collections import defaultdict
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat

from ..agents.design.trace import units
from ..agents.requirement.trace import defined_ids
from ..core.config import load_settings
from ..core.config_schema import CONFIG_SECTIONS, config_field_index, typed_config_value
from ..core.errors import HarnessError
from ..core.files import retry_sharing
from ..sources.fixtures import list_use_cases, source_ref_for
from ..storage.locks import BUSY_ERRNOS, RuntimeActionLock
from ..storage.runtime import TERMINAL_STATUSES
from ..workspaces.agent_worktrees import AgentWorktrees
from ..workflows.execution.workflow import HocExecutionWorkflow
from ..workflows.retirement import retired_contract_pins
from .read_service import DEFAULT_RUN_LIMIT, _sanitize_value, _validated_identifier, _validated_limit


MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TEXT = 4000
_PHASES = ("requirement", "design", "plan", "execution")
_DIRS = {"artifacts", "hoc_execution", "hoc_execution_inputs", "requirement_execution",
         "design_execution", "plan_execution", "acceptance", "prompts"}
_TOP_FILES = {"state.json", "events.jsonl"}
_MIME = {".json": "application/json", ".jsonl": "application/x-ndjson", ".md": "text/markdown",
         ".txt": "text/plain", ".mmd": "text/plain", ".diff": "text/plain", ".log": "text/plain", ".html": "text/html", ".png": "image/png"}
_TURN = re.compile(r"codex_(?P<role>[a-zA-Z0-9_-]+)_(?P<uid>[a-zA-Z0-9-]+)_(?P<file>prompt\.txt|answer\.txt|commands\.jsonl|mcp[\w-]*\.jsonl|stderr\.(?:txt|log))")
_TOKENS = ("prompt_tokens", "cached_input_tokens", "completion_tokens", "reasoning_output_tokens", "total_tokens")
_JOURNAL = "hoc_execution/agent_events.jsonl"


_STAGE_DOCS = {
    "S0-S2": ("hoc_execution/base_report_v1.json",),
    "S3": (), "S4": (), "S5": (),
    "SQ": ("hoc_execution/qa_evidence_v1.md", "hoc_execution/qa_evidence_v1.json"),
    "SA": ("hoc_execution/acceptance_evidence_v1.md", "hoc_execution/acceptance_evidence_v1.json",
           "acceptance/checks.md", "acceptance/journal.jsonl"),
    "SU": ("hoc_execution/ux_evidence_v1.html", "hoc_execution/ux_evidence_v1.json"),
    "S6": ("hoc_execution/hoc_execution_report_v1.md", "hoc_execution/hoc_execution_report_v1.json",
           "hoc_execution/hoc_execution_metrics_v1.json"),
}
_STAGE_GROUP = {**{s: s for s in _STAGE_DOCS if s != "S0-S2"}, **dict.fromkeys(("S0", "S1", "S2"), "S0-S2")}
_NESTED_FIELDS = {
    "TurnStarted": ("groups",), "TurnMeasured": ("usage",), "TurnChecked": ("groups", "files", "causes", "gate"),
    "ScopeExtended": ("groups", "files"), "TestFirstChecked": ("groups", "files"),
    "TestFirstSkipped": ("groups",), "TestDispute": ("groups",),
    "MergeFinished": ("gate", "held", "released", "suspects"), "FixRequested": ("groups", "requests", "findings"),
    "PipelineFinished": ("stages",), "FinalReview": ("findings",), "FindingDisposition": ("units",),
    "FindingRepairStarted": ("finding_ids", "reasons"), "QaTurnStarted": ("group",), "QaRepairStarted": ("group",),
    "QaTurnChecked": ("group", "issues"), "QaEvidenceRun": ("failed_specs",), "QaReview": ("group", "verdicts"),
    "QaFlakyRerun": ("specs",), "UxFlakyRerun": ("specs",), "UxReview": ("findings", "outside_web"),
    "UxFixAnswer": ("rows",), "UxTurnChecked": ("rows", "files", "gate"), "UxCommit": ("rows", "files"),
    "AccAdapterReview": ("findings",), "AccAdapterAcceptedWithFindings": ("findings",),
    "AccTriage": ("verdicts",), "AccRepairStarted": ("verdicts",),
}


def _linked(path):
    return path.is_symlink() or os.path.isjunction(path)


def _path(base, relative):
    path = base
    for part in relative.split("/"):
        if (not part or part in {".", ".."} or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                or re.search(r'[\\:*?"<>|\x00-\x1f]', part)):
            raise HarnessError("invalid_path_parameter", "Invalid run file path.")
        path = path / part
        if _linked(path):
            raise HarnessError("invalid_path_parameter", "Linked paths are unavailable.")
    if not path.resolve().is_relative_to(base):
        raise HarnessError("invalid_path_parameter", "Path outside the run.")
    return path


def _children(path):
    if path.is_dir():
        yield from (child for child in path.iterdir() if not _linked(child))


def _bytes(path):
    if not path.is_file():
        raise HarnessError("artifact_not_found", "Run file not found.")
    if path.stat().st_size <= MAX_FILE_BYTES:
        def read():
            with path.open("rb") as stream:
                return stream.read(MAX_FILE_BYTES + 1)
        data = retry_sharing(read)  # a run process may be replacing the file right now
        if len(data) <= MAX_FILE_BYTES:
            return data
    raise HarnessError("artifact_too_large", "Run file exceeds the 5 MiB limit.")


def _json(run, name, default=None):
    path = _path(run, name)
    return json.loads(_bytes(path)) if path.is_file() else default


def _records(lines, cursor=0):
    for number, line in enumerate(lines, 1):
        if number <= cursor:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            if not line.endswith(b"\n"):  # A worker may still be appending this row.
                break
            raise HarnessError("invalid_json", "Invalid row in run log.") from None
        yield number, row


def _rows(run, name, cursor=0):
    path = _path(run, name)
    if path.is_file():
        with path.open("rb") as stream:
            yield from _records(stream, cursor)


def _stage(run):
    active = {}
    for _, row in _rows(run, _JOURNAL):
        stage = row.get("stage")
        if row["type"] == "StageStarted":
            active.pop(stage, None)
            active[stage] = None
        elif row["type"] == "StageFinished":
            active.pop(stage, None)
    return next(reversed(active), None)


def _typed_value(field, value):
    if value is None:
        return None
    try:
        return typed_config_value(field, value)
    except HarnessError:
        return value


def _manifests(run):
    result = {}
    for phase in _PHASES:
        data = _json(run, f"artifacts/harness_manifest_{phase}_v1.json")
        if data is not None:
            result[phase] = data
    return result


def _calls(run):
    return (row for _, row in _rows(run, "events.jsonl") if row.get("type") == "codex_call_completed")


def _total():
    return {"turns": 0, "minutes": 0.0, **dict.fromkeys(_TOKENS, 0)}


def _add(total, data):
    total["turns"] += 1
    total["minutes"] += (data.get("duration_seconds") or 0) / 60
    if data.get("total_tokens") is None or data.get("duration_seconds") is None:
        total["unmetered_turns"] = total.get("unmetered_turns", 0) + 1
    for key in _TOKENS:
        total[key] += data.get(key) or 0


def _phase(name):
    if name.startswith(("hoc_", "execution")):
        return "execution"
    if name.startswith("implementation_plan"):
        return "plan"
    return next((phase for phase in _PHASES if phase in name), None)


_PHASE_RECORDS = {
    "requirement": ("requirement_markdown", "approved_at", ("requirement_markdown", "requirement_trace")),
    "design": ("design_markdown", "design_approved_at", ("design_markdown", "design_trace")),
    "plan": ("plan_graph", "plan_approved_at", ("plan_graph", "plan_graph_report", "plan_repo_facts")),
}


def _phase_status(state, phase):
    current = _phase(state.get("current_phase") or "")
    if state.get("status") == "hoc_execution_approved" or (current and _PHASES.index(phase) < _PHASES.index(current)):
        return "done"
    return "current" if phase == current else "not_started"


def _lock_held(path):
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return False
    with handle:
        try:
            RuntimeActionLock._acquire(handle)
        except OSError as exc:
            if exc.errno not in BUSY_ERRNOS:
                raise
            return True
        RuntimeActionLock._release(handle)  # now, not whenever Windows gets to it after close
    return False


def _run_locked(run):
    locks = _path(run.parent.parent, "locks")
    if _lock_held(_path(locks, f"run-{run.name}.lock")):
        return True
    # The command that creates a run holds the lock of its source, not of the run.
    state = _json(run, "state.json", {})
    if state.get("status") != "requirement_drafting" or not state.get("source_ref"):
        return False
    return _lock_held(_path(locks, f"source-{hashlib.sha256(state['source_ref'].encode('utf-8')).hexdigest()}.lock"))


# First heading of the prompt a turn was sent -> the step it does. Edited prompts may lose it: the page then names the role.
_STEPS = {
    "Write the requirements": "requirement_draft", "Review the requirements": "requirement_review",
    "Revise the requirements": "requirement_revise", "Write the open questions file": "requirement_questions",
    "Apply the answers": "requirement_answers", "Review the answered requirements": "requirement_answer_review",
    "Revise the answered requirements": "requirement_answer_revise",
    "Convert the requirements to the trace JSON": "requirement_json",
    "Design the change": "design_draft", "Convert the design to the trace JSON": "design_json",
}
_PROGRESS_EVENTS = {"workflow_created", "workflow_state_changed", "checkpoint_opened", "checkpoint_approved",
                    "hoc_execution_stopped"}
_PROGRESS_LIMIT = 80


def _sent_turns(run):
    """Turns whose prompt was stored, oldest first; one role never runs two turns at once."""
    turns = []
    for row in _turns(run).values():
        if prompt := row["files"].get("prompt.txt"):
            path = _path(run, prompt)
            heading = re.search(r"^# (.+?)\s*$", _bytes(path)[:4096].decode("utf-8", errors="ignore"), re.MULTILINE)
            turns.append({"id": row["id"], "role": row["role"], "files": row["files"], "started": path.stat().st_mtime,
                          "step": _STEPS.get(heading[1]) if heading else None})
    return sorted(turns, key=lambda turn: turn["started"])


def _turn_of_call(turns, event):
    """The stored turn a finished call measured: the last one of its role that started before the call ended."""
    ended = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
    return next((t for t in reversed(turns) if t["role"] == event["data"].get("role") and t["started"] <= ended), None)


def _verdict(run, turn):
    if turn["step"] not in ("requirement_review", "requirement_answer_review") or "answer.txt" not in turn["files"]:
        return None
    answer = _bytes(_path(run, turn["files"]["answer.txt"])).decode("utf-8", errors="replace").strip()
    return "ok" if answer == "OK" else "needs_fix" if answer else None


def _turn_output(run, turn, turns):
    """The stored document a Phase 1 turn produced; its answer only names a file of the worktree."""
    if "answer.txt" not in turn["files"]:
        return None
    path = _path(run, turn["files"]["answer.txt"])
    answer, ended = _bytes(path).decode("utf-8", errors="replace").strip(), path.stat().st_mtime
    flow = _json(run, "artifacts/requirement_markdown_flow_v1.json", {})
    rounds = [*flow.get("rounds", []), *flow.get("answered_rounds", [])]
    named = {(r.get("review") or {}).get("feedback_ref"): r["review"].get("feedback_artifact") for r in rounds if r.get("review")}
    for record in (flow.get("questions"), flow.get("conversion")):
        named.update((a.get("json_ref"), a.get("artifact")) for a in (record or {}).get("attempts", []))
    found = named.get(answer) if answer else None
    if not found and turn["role"] == "phase-refiner" and answer.endswith(".md"):
        # Every draft has the same worktree name: its copy is stored after this turn and before the next one.
        until = min((t["started"] for t in turns if t["started"] > ended), default=float("inf"))
        for r in rounds:
            copy = _path(run, "artifacts/" + PureWindowsPath(r["markdown_artifact"]).name)
            if copy.is_file() and ended <= copy.stat().st_mtime <= until:
                found = r["markdown_artifact"]
                break
    return "artifacts/" + PureWindowsPath(found).name if found else None


def _phase_facts(run, phase):
    if phase == "requirement":
        flow = _json(run, "artifacts/requirement_markdown_flow_v1.json", {})
        rounds = [*flow.get("rounds", []), *flow.get("answered_rounds", [])]
        if not rounds:
            return {}
        name = PureWindowsPath(rounds[-1]["markdown_artifact"]).name
        ids = defined_ids(_bytes(_path(run, "artifacts/" + name)).decode("utf-8"))
        documents = _phase_documents(run, phase)
        asked = [q for q in documents["questions"] or [] if q.get("proposed_disposition") == "human_required"]
        return {"criteria": sum(i.startswith("AC-") for i in ids), "questions": len(asked) if documents["questions"] else None,
                "answered": bool(documents["answers"]), "reviews": sum(bool(r.get("review")) for r in rounds)}
    if phase == "design":
        flow = _json(run, "artifacts/design_markdown_flow_v1.json", {})
        if not flow.get("current_design"):
            return {}
        text = _bytes(_path(run, "artifacts/" + PureWindowsPath(flow["current_design"]).name)).decode("utf-8")
        return {"units": len(units(text)), "revisions": len(flow.get("revisions", []))}
    if phase == "plan":
        graph = _phase_documents(run, phase)["graph"]
        return {"agents": graph["k"], "groups": len(graph["groups"])} if graph else {}
    return {}


def _file_path(run, path):
    if re.fullmatch(r"ops_processes/op_[a-zA-Z0-9_]+/output\.log", path):
        return _path(run, path)
    if path not in _TOP_FILES and path.split("/")[0] not in _DIRS:
        raise HarnessError("invalid_path_parameter", "File outside allowlist.")
    target = _path(run, path)
    if target.suffix.lower() not in _MIME:
        raise HarnessError("invalid_path_parameter", "Unsupported file type.")
    return target


def _readable_file(run, relative):
    try:
        path = _file_path(run, relative)
        return path.is_file() and path.stat().st_size <= MAX_FILE_BYTES
    except (HarnessError, OSError):
        return False


def _run_refs(value, run, prefixes):
    if isinstance(value, list):
        return [_run_refs(item, run, prefixes) for item in value]
    if isinstance(value, dict):
        return {k: _run_refs(v, run, prefixes) for k, v in value.items()}
    if isinstance(value, str):
        normalized = value.replace("\\", "/")
        for prefix in prefixes:
            if os.path.normcase(normalized).startswith(os.path.normcase(prefix)):
                relative = normalized[len(prefix):]
                if _readable_file(run, relative):
                    return relative
                break
    return value


def _phase_documents(run, phase):
    if phase == "requirement":
        candidates = [(int(m[1]), p.name) for p in _children(_path(run, "artifacts"))
                      if (m := re.fullmatch(r"requirement_markdown_questions_a(\d+)\.json", p.name)) and p.is_file()]
        questions = _json(run, "artifacts/" + max(candidates)[1]) if candidates else {}
        answers = _json(run, "artifacts/requirement_markdown_answers_v1.json", {})
        return {"questions": questions.get("questions"), "answers": answers.get("answers")}
    if phase == "design":
        return {}
    graph = _json(run, "artifacts/plan_graph_v1.json")
    if graph is None:
        return {"graph": None}

    def pick(row, keys):
        return {k: row.get(k) for k in keys}

    fields = ("units", "files", "tests", "new_tests", "weight")
    agents = graph.get("schedule", {}).get("mode_b", {}).get("agents", [])
    return {"graph": {"k": graph.get("k"), **{k: len(graph.get(k, [])) for k in ("units", "edges", "conflicts")},
                      **{k: pick(graph.get(k, {}), fields) for k in ("base", "integration")},
                      "groups": [pick(g, ("group_id", *fields)) for g in graph.get("groups", [])],
                      "agents": [pick(a, ("agent_id", "groups", "load")) for a in agents]}}


def _artifact_phase(name):
    name = name.replace("codex_phase_", "codex_phase-")
    if name.startswith(("codex_phase-refiner", "opencode_refiner", "use_case_", "source_")):
        return "requirement"
    if name.startswith(("codex_phase-designer", "opencode_designer")):
        return "design"
    if name.startswith(("codex_phase-planner", "opencode_planner")):
        return "plan"
    if name.startswith("codex_phase-reviewer"):
        return "design" if re.match(r"codex_phase-reviewer[-_](g\d+|global|final)[-_]", name) else "requirement"
    return _phase(name) or ("execution" if name.startswith(("codex_", "acceptance_")) else None)


def _summary(run, state):
    cp = state.get("pending_checkpoint") if state.get("status") != "cancelled" else None  # a closed run waits for nobody
    return {
        "run_id": run.name, **{key: state.get(key) for key in
                               ("dataset", "use_case", "status", "current_phase", "created_at", "updated_at")},
        "stage": _stage(run),
        "pending_checkpoint": {"id": cp.get("checkpoint_id") or cp.get("id"),
                               "kind": cp.get("type") or cp.get("checkpoint")} if cp else None,
        "owner_interventions": len(state.get("recoveries") or []),
        "acceptance_enabled": bool(state.get("acceptance_lane_config") or state.get("acceptance_lane")),
    }


def _turns(run):
    turns = {}
    for path in _children(_path(run, "artifacts")):
        match = _TURN.fullmatch(path.name)
        if not match or not path.is_file():
            continue
        role, uid, file = match.groups()
        turn_id = f"{role}_{uid}"
        row = turns.setdefault(turn_id, {"id": turn_id, "role": role, "mtime": 0, "files": {}})
        row["mtime"] = max(row["mtime"], path.stat().st_mtime)
        row["files"][file] = "artifacts/" + path.name
    return turns


def display_path(root, value):
    if not value:
        return value
    try:
        relative = Path(os.path.relpath(root / value, root))
    except ValueError:  # Different drives on Windows.
        return "<local-path>"
    return "<local-path>" if relative.parts[:2] == ("..", "..") else relative.as_posix()


class HocReadService:
    def __init__(self, root, runtime_roots, *, runtime_root=None, secrets=()):
        self.root = Path(root).resolve()
        self.runtime_root = runtime_root or self.root / ".runtime"
        self.locations = {}
        self.server_secrets = secrets
        for item in runtime_roots:
            location = Path(os.path.abspath(self.root / item))
            try:
                label = Path(os.path.relpath(location, self.root)).as_posix()
            except ValueError:  # A Windows root on another drive has no repo-relative path.
                label = f"runtime-{len(self.locations) + 1}"
            self.locations[label] = location

    def _public(self, value, *, preview=True):
        # Runtime credentials and worktree settings may change while the server is running.
        paths = {str(self.root), *(str(p) for p in self.locations.values())}
        tokens = set(self.server_secrets)
        for location in self.locations.values():
            if self._available(location):
                settings = load_settings(root=self.root, runtime_root=location)
                paths.update(map(str, (settings.target_repo_path, settings.target_worktree_root)))
                tokens.update((settings.api_token, settings.atlassian_api_token))
        roots = tuple(paths)
        secrets = tuple(sorted(filter(None, tokens), key=len, reverse=True))
        truncated = False

        def clean(item):
            nonlocal truncated
            if isinstance(item, dict):
                result = {}
                for key, val in item.items():
                    public_key = _sanitize_value(key, secrets=secrets, roots=roots)
                    if key.lower() in {"sdlc_api_token", "atlassian_api_token"}:
                        result[public_key] = "********"
                    else:
                        result[public_key] = clean(val)
                return result
            if isinstance(item, list):
                return [clean(val) for val in item]
            if isinstance(item, str) and preview and len(item) > MAX_TEXT:
                truncated = True
                return item[:MAX_TEXT]
            return item

        sanitized = _sanitize_value(value, secrets=secrets, roots=roots)
        result = clean(sanitized)
        if truncated:
            result["truncated"] = True
        return result

    @staticmethod
    def _available(location):
        return not any(_linked(p) for p in (location, *location.parents)) and location.is_dir()

    def _runs(self, location):
        if self._available(location):
            for run in _children(_path(location, "runs")):
                if (re.fullmatch(r"[A-Za-z0-9_-]+", run.name) and run.is_dir()
                        and not _linked(run / "state.json") and (run / "state.json").is_file()):
                    yield run

    def _find(self, run_id):
        run_id = _validated_identifier(run_id, kind="run id")
        matches = []
        for location in self.locations.values():
            if self._available(location):
                run = _path(location, "runs/" + run_id)
                if _path(run, "state.json").is_file():
                    matches.append(run)
        if not matches:
            raise HarnessError("run_not_found", "Run not found.")
        if len(matches) != 1:
            raise HarnessError("run_ambiguous", "Run ID occurs in multiple runtime roots.")
        return matches[0]

    def roots(self):
        return self._public({"roots": [{"root": label, "exists": self._available(location),
                                        "run_count": sum(1 for _ in self._runs(location))}
                                       for label, location in self.locations.items()]})

    def use_cases(self, dataset):
        """What can be started, and the open run that starting would return instead (same rule as `find_active_run`)."""
        root = Path(self.runtime_root).resolve()
        index = _json(root, "index/active_runs.json", {})
        cases = list_use_cases(dataset=dataset, repo_root=self.root)
        for case in cases:
            run_id = index.get(source_ref_for(dataset, case["use_case"]))
            state = _json(root / "runs" / run_id, "state.json") if run_id else None
            case["open_run"] = run_id if state and state.get("status") not in TERMINAL_STATUSES and not retired_contract_pins(state) else None
        return self._public({"dataset": dataset, "use_cases": cases}, preview=False)

    def list_runs(self, root=None, limit=DEFAULT_RUN_LIMIT):
        _validated_limit(limit)
        if root is not None and root not in self.locations:
            raise HarnessError("invalid_query", "Unknown runtime root.")
        rows = []
        for label, location in self.locations.items():
            if root is not None and root != label:
                continue
            for run in self._runs(location):
                state = _json(run, "state.json")
                rows.append((state.get("updated_at") or state.get("created_at") or "", label, run, state))
        runs = []
        for _, label, run, state in sorted(rows, key=lambda row: (row[0], row[2].name), reverse=True)[:limit]:
            manifests = _manifests(run)
            custom = any(p["source"] == "custom" for m in manifests.values() for p in m["prompts"])
            total = _total()
            for call in _calls(run):
                _add(total, call["data"])
            runs.append({**_summary(run, state), "root": label, "run_locked": _run_locked(run),
                         "writable": self._writable(run), "minutes": total["minutes"],
                         "total_tokens": total["total_tokens"],
                         **({"unmetered_turns": total["unmetered_turns"]} if "unmetered_turns" in total else {}),
                         "prompt_source": "custom" if custom else "default" if manifests else "unknown"})
        return self._public({"runs": runs})

    def _writable(self, run):
        return run.parent.parent.resolve() == Path(self.runtime_root).resolve()

    def pending(self, run_id):
        run = self._find(run_id)
        state = _json(run, "state.json")
        return self._public({"run_id": run.name, "status": state.get("status"), "writable": self._writable(run),
                             "allowed_next_actions": state.get("allowed_next_actions") or [],
                             "pending_checkpoint": state.get("pending_checkpoint")}, preview=False)

    def rerun_commits(self, run_id, kind):
        if kind not in ("qa", "ux"):
            raise HarnessError("invalid_query", "kind must be qa or ux.")
        run = self._find(run_id)
        state = _json(run, "state.json")
        available = self._writable(run) and "rerun_" + kind in (state.get("allowed_next_actions") or [])
        rows = []
        if available:
            settings = load_settings(root=self.root, runtime_root=self.runtime_root)
            worktrees = AgentWorktrees(settings, run_id=run_id)
            h = worktrees.root(None)
            execution = _path(run, "hoc_execution")
            flow = _json(run, "hoc_execution/flow_v1.json", {})
            context_error = None
            try:
                head, sq = HocExecutionWorkflow._rerun_heads(worktrees, h, execution, run_id, kind, state, flow)
            except HarnessError as exc:
                context_error = exc.message
                head, sq = "HEAD", None
            commits = worktrees._git(h, "log", "--first-parent", "-30", "--format=%H%x00%h%x00%cI%x00%s", head)
            for line in commits.stdout.decode("utf-8", errors="replace").splitlines():
                sha, short, at, subject = line.split("\0", 3)
                reason = context_error
                if reason is None:
                    try:
                        if kind == "ux":
                            HocExecutionWorkflow._ux_rerun_target(worktrees, h, head, sq, sha, run_id)
                        else:
                            HocExecutionWorkflow._qa_rerun_target(worktrees, h, sq or head, sha, run_id)
                    except HarnessError as exc:
                        reason = exc.message
                rows.append(dict(sha=sha, short=short, committed_at=at, subject=subject, valid=reason is None, reason=reason))
        return self._public({"kind": kind, "available": available, "commits": rows}, preview=False)

    def run_header(self, run_id):
        run = self._find(run_id)
        state = _json(run, "state.json")
        phases = {p: {"status": _phase_status(state, p), "artifacts": []} for p in _PHASES}

        def add_files(directory, phase=None):
            for path in sorted(_children(directory)):
                owner = phase or _artifact_phase(path.name)
                if owner and path.is_file() and path.suffix.lower() in _MIME:
                    phases[owner]["artifacts"].append({"name": path.name, "size": path.stat().st_size,
                                                       "path": path.relative_to(run).as_posix()})

        add_files(_path(run, "artifacts"))
        for phase in _PHASES[:3]:
            add_files(_path(run, f"prompts/{phase}"), phase)
            for step in _children(_path(run, f"{phase}_execution")):
                if step.is_dir():
                    add_files(step, phase)
        for dirname in ("hoc_execution", "hoc_execution_inputs"):
            add_files(_path(run, dirname), "execution")
        return self._public({**_summary(run, state), "run_locked": _run_locked(run),
                             "stop_request": _json(run, "stop_request.json"), "writable": self._writable(run),
                             **{key: state.get(key) for key in ("allowed_next_actions", "last_error", "recoveries", "hoc_call_active")},
                             "phases": phases, "flow": _json(run, "hoc_execution/flow_v1.json")})

    def progress(self, run_id):
        """What the run is doing now, what each phase produced and the dated story of the run."""
        run = self._find(run_id)
        state = _json(run, "state.json")
        sent, by_role = _sent_turns(run), {}
        for turn in sent:
            by_role.setdefault(turn["role"], []).append(turn)
        phases = {p: {"status": _phase_status(state, p), "facts": _phase_facts(run, p), **_total()} for p in _PHASES}
        story, counts = [], {}
        for _, event in _rows(run, "events.jsonl"):
            data, at = event.get("data") or {}, event.get("timestamp")
            if event.get("type") in _PROGRESS_EVENTS:
                story.append({"at": at, "type": event["type"], "status": event.get("status"),
                              "previous_status": data.get("previous_status"), "checkpoint_type": data.get("checkpoint_type")})
            elif event.get("type") == "codex_call_completed" and at:
                phase, role = _phase(event.get("phase") or ""), data.get("role")
                if phase:
                    _add(phases[phase], data)
                turn = _turn_of_call(sent, event) or {}
                step = turn.get("step")
                row = {"at": at, "type": "turn", "role": role, "step": step, "turn_id": turn.get("id"), "phase": phase,
                       "seconds": data.get("duration_seconds")}
                if step in ("requirement_review", "requirement_answer_review"):
                    row["verdict"] = _verdict(run, turn)
                    row["number"] = counts[step] = counts.get(step, 0) + 1
                story.append(row)
        active = []
        locks = _path(run.parent.parent, "locks")
        for role, turns in by_role.items():
            if _lock_held(_path(locks, f"codex-{run.name}-{role}.lock")):
                turn = turns[-1]
                commands = turn["files"].get("commands.jsonl")
                done = sum(row.get("event") == "item.completed" for _, row in _rows(run, commands)) if commands else 0
                active.append({"role": role, "step": turn["step"], "turn_id": turn["id"], "commands": done,
                               "started_at": datetime.fromtimestamp(turn["started"], timezone.utc).isoformat()})
        return self._public({"active": active, "phases": phases, "story": story[-_PROGRESS_LIMIT:],
                             "earlier": max(0, len(story) - _PROGRESS_LIMIT)})

    def _run_prefixes(self, run):
        prefixes = [run.as_posix() + "/"]
        try:
            prefixes.append(Path(os.path.relpath(run, self.root)).as_posix() + "/")
        except ValueError:  # Different Windows drives have no relative path.
            pass
        return prefixes

    def stages(self, run_id):
        run = self._find(run_id)
        stages = {key: {"status": "not_started", "spans": [], "rows": [],
                        "documents": [p for p in paths if _readable_file(run, p)]}
                  for key, paths in _STAGE_DOCS.items()}
        unassigned = []
        latest = {}
        current = None
        for line, row in _rows(run, _JOURNAL):
            kind, stage = row["type"], row.get("stage")
            group = _STAGE_GROUP.get(stage)
            if kind == "StageStarted":
                current = group
                if group:
                    previous = latest.get(stage)
                    if previous and previous["status"] == "started":
                        previous["status"] = "abandoned"
                    epoch = row.get("qa_epoch") if stage in ("SQ", "SA") else None
                    span = {"stage": stage, "epoch": row.get("ux_epoch") if stage == "SU" else epoch,
                            "started_at": row.get("started_at"), "ended_at": None, "status": "started", "stops": 0}
                    latest[stage] = span
                    stages[group]["spans"].append(span)
            elif kind == "StageFinished":
                if stage in latest:
                    span = latest[stage]
                    span.update(status=row["status"], ended_at=row.get("ended_at"))
                    span["stops"] += row["status"] == "stopped"
            else:
                nested = _NESTED_FIELDS.get(kind, ())
                fields = {k: v for k, v in row.items() if k not in ("review_answer", "fix_packet", "finding_tests")
                          and (not isinstance(v, (dict, list)) or k in nested)}
                key = group or current
                rows = stages[key]["rows"] if key else unassigned
                rows.append({**fields, "line": line})
        for stage, span in latest.items():
            if stage not in ("S1", "S2"):
                stages[_STAGE_GROUP[stage]]["status"] = span["status"]
        return self._public(_run_refs({"stages": stages, "unassigned": unassigned}, run, self._run_prefixes(run)),
                            preview=False)

    def phase(self, run_id, phase):
        return self._public(self._phase_for_run(self._find(run_id), phase))

    def _phase_for_run(self, run, phase):
        if phase not in _PHASE_RECORDS:
            raise HarnessError("invalid_phase", "Unknown phase.")
        stem, time_key, keys = _PHASE_RECORDS[phase]
        state = _json(run, "state.json")
        artifacts = state.get("approved_artifacts") or {}
        paths = [artifacts[k] for k in keys if artifacts.get(k)]
        flow = _json(run, f"artifacts/{stem}_flow_v1.json")
        prefixes = self._run_prefixes(run)
        return {"phase": phase, "status": _phase_status(state, phase), "flow": _run_refs(flow, run, prefixes),
                "approved": {"at": artifacts.get(time_key), "paths": _run_refs(paths, run, prefixes)} if paths else None,
                "documents": _phase_documents(run, phase)}

    def diff(self, run_id, a, b):
        for path in (a, b):
            if Path(path).suffix.lower() not in {".md", ".json", ".jsonl", ".txt", ".mmd", ".diff"}:
                raise HarnessError("invalid_path_parameter", "Diff requires two text files.")
        before, after = (self.read_file(run_id, path)[0].decode("utf-8") for path in (a, b))
        lines = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), a, b, n=3)
        # Both sides are already masked by read_file; a whole-document diff must not be cut at the preview limit.
        text = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
        result = {"a": a, "b": b, "diff": text[:MAX_FILE_BYTES], "identical": before == after}
        if len(text) > MAX_FILE_BYTES:
            result["truncated"] = True
        return self._public(result, preview=False)

    def journal(self, run_id, cursor=0, type=None, stage=None, limit=DEFAULT_RUN_LIMIT):
        _validated_limit(limit)
        if not isinstance(cursor, int) or cursor < 0:
            raise HarnessError("invalid_query", "Cursor must be a nonnegative integer.")
        for value in (type, stage):
            if value is not None:
                _validated_identifier(value, kind="journal filter")
        rows = []
        for cursor, row in _rows(self._find(run_id), _JOURNAL, cursor):
            if (type is None or type == row.get("type")) and (stage is None or stage == row.get("stage")):
                rows.append(row)
                if len(rows) == limit:
                    break
        return self._public({"rows": rows, "next_cursor": cursor})

    def turns(self, run_id):
        rows = sorted(_turns(self._find(run_id)).values(), key=lambda row: (row["mtime"], row["id"]), reverse=True)
        return self._public({"turns": rows})

    def turn(self, run_id, turn_id):
        run = self._find(run_id)
        row = _turns(run).get(_validated_identifier(turn_id, kind="turn ID"))
        if row is None:
            raise HarnessError("artifact_not_found", "Turn not found.")
        result = dict(row)
        for name, relative in row["files"].items():
            data = _bytes(_path(run, relative))
            if name.endswith(".jsonl"):
                records = [record for _, record in _records(data.splitlines(keepends=True))]
                if name == "commands.jsonl":
                    result["commands"] = records
                else:
                    result.setdefault("mcp", []).extend(records)
            else:
                result[name.split(".")[0]] = data.decode("utf-8", errors="replace")
        logged = result.get("commands", []) + result.get("mcp", [])
        # Logs written before the G15 mark cannot tell "none blocked" from "not recorded".
        result["g15_blocked"] = sum(row.get("error_code") == "hoc_forbidden_command" for row in logged) or None
        measurements = [e["data"] for e in _calls(run) if e["data"].get("turn_id") == turn_id]
        if len(measurements) == 1:
            result["measurement"] = measurements[0]
        sent = _sent_turns(run)
        if turn := next((t for t in sent if t["id"] == turn_id), None):
            result.update(step=turn["step"], started_at=datetime.fromtimestamp(turn["started"], timezone.utc).isoformat(),
                          verdict=_verdict(run, turn), output=_turn_output(run, turn, sent),
                          active=turn is [t for t in sent if t["role"] == turn["role"]][-1]
                          and _lock_held(_path(run.parent.parent, f"locks/codex-{run.name}-{turn['role']}.lock")))
            # Phase 1-3 calls carry no turn id: match them by role and time.
            calls = [e["data"] for e in _calls(run) if e.get("timestamp") and _turn_of_call(sent, e) is turn]
            if len(calls) == 1:
                result.setdefault("measurement", calls[0])
        return self._public(result)

    def cost(self, run_id):
        return self._public(self._cost_for_run(self._find(run_id)))

    def _cost_for_run(self, run):
        total = _total()
        groups = {name: defaultdict(_total) for name in ("model", "model_effort", "role", "phase")}
        for event in _calls(run):
            data = event["data"]
            model, effort = data.get("model"), data.get("effort")
            _add(total, data)
            for key, value in (("model", model), ("model_effort", (model, effort)), ("role", data.get("role")),
                               ("phase", event.get("phase"))):
                _add(groups[key][value], data)
        metrics = _json(run, "hoc_execution/hoc_execution_metrics_v1.json")
        mismatch = None
        if metrics is not None and "turns" in metrics:
            reported = _total()
            for row in metrics["turns"]:
                _add(reported, {**(row.get("usage") or {}), "duration_seconds": row["duration_seconds"]})
            measured = groups["phase"].get("hoc_execution", _total())
            if any(round(reported[k], 8) != round(measured[k], 8) for k in ("turns", "minutes", *_TOKENS)):
                mismatch = {"events": measured, "metrics": reported}
        pairs = groups.pop("model_effort")
        return {"total": total, **{"by_" + key: {value or "unknown": v for value, v in rows.items()}
                                   for key, rows in groups.items()},
                "by_model_effort": [{"model": m, "effort": e, **v} for (m, e), v in pairs.items()], "mismatch": mismatch}

    def prompt_usage(self):
        rows = []
        for label, location in self.locations.items():
            for run in self._runs(location):
                for phase, manifest in _manifests(run).items():
                    for prompt in manifest.get("prompts", []):
                        rows.append({"run_id": run.name, "root": label, "phase": phase,
                                     **{k: prompt.get(k) for k in ("id", "source", "version", "sha256")}})
        return self._public(rows, preview=False)

    def run_config(self, run_id):
        manifests = _manifests(self._find(run_id))
        if not manifests:
            return {"known": False}
        configs = {phase: m.get("config", {}) for phase, m in manifests.items()}
        settings = load_settings(root=self.root, runtime_root=self.runtime_root)
        fields = []
        for section in CONFIG_SECTIONS:
            for field in section["fields"]:
                if field.get("secret"):
                    continue
                name = field["name"]
                pinned = {phase: _typed_value(field, cfg.get("values", {}).get(name)) for phase, cfg in configs.items()}
                current = _typed_value(field, settings.config_values.get(name))
                if field["kind"] == "path":
                    def comparable(value):
                        return os.path.normcase(os.path.abspath(self.root / value)) if value else value

                    differs = any(comparable(v) != comparable(current) for v in pinned.values() if v is not None)
                    current = display_path(self.root, current)
                    pinned = {phase: display_path(self.root, v) for phase, v in pinned.items()}
                else:
                    differs = any(v != current for v in pinned.values() if v is not None)
                fields.append({"name": name, "section": section["id"], "pinned": pinned, "current": current,
                               "pinned_sources": {p: cfg.get("sources", {}).get(name) for p, cfg in configs.items()},
                               "current_source": settings.config_sources.get(name), "differs": differs})

        schema = config_field_index()
        retired = {}
        for phase, cfg in configs.items():
            for name, value in cfg.get("values", {}).items():
                if name not in schema:
                    masked = any(word in name.upper() for word in ("TOKEN", "KEY", "SECRET", "PASSWORD"))
                    retired.setdefault(name, {})[phase] = "********" if masked else value
        return self._public({"known": True, "phases": list(configs), "fields": fields,
                             "retired": [{"name": name, "pinned": values} for name, values in retired.items()]})

    def manifest(self, run_id):
        phases = _manifests(self._find(run_id))
        schema = config_field_index()
        for manifest in phases.values():
            values = manifest.get("config", {}).get("values", {})
            for name in values:
                if schema.get(name, {}).get("kind") == "path":
                    values[name] = display_path(self.root, values[name])
        return self._public({"known": True, "phases": phases}) if phases else {"known": False}

    def list_files(self, run_id, dir=""):
        run = self._find(run_id)
        process_dir = re.fullmatch(r"ops_processes(?:/op_[a-zA-Z0-9_]+)?", dir)
        if dir and dir.split("/")[0] not in _DIRS and not process_dir:
            raise HarnessError("invalid_path_parameter", "Directory outside allowlist.")
        directory = _path(run, dir.rstrip("/")) if dir else run
        if not directory.is_dir():
            raise HarnessError("artifact_not_found", "Directory not found.")
        files = []
        for path in sorted(_children(directory)):
            if dir == "ops_processes" and not (path.is_dir() and re.fullmatch(r"op_[a-zA-Z0-9_]+", path.name)):
                continue
            if process_dir and dir != "ops_processes" and not (path.is_file() and path.name == "output.log"):
                continue
            if not dir and path.name not in _DIRS | _TOP_FILES | {"ops_processes"}:
                continue
            info = path.stat()
            if stat.S_ISDIR(info.st_mode):
                kind = "directory"
            elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in _MIME:
                kind = "file"
            else:
                continue
            files.append({"name": path.name, "type": kind, "size": info.st_size})
        return self._public({"files": files})

    def read_file(self, run_id, path):
        run = self._find(run_id)
        target = _file_path(run, path)
        mime = _MIME[target.suffix.lower()]
        data = _bytes(target)
        if mime == "image/png":
            return data, mime
        text = data.decode("utf-8-sig", errors="replace")
        if target.suffix.lower() in {".json", ".jsonl"}:
            try:
                if target.suffix.lower() == ".json":
                    text = json.dumps(self._public(json.loads(text), preview=False), ensure_ascii=False)
                else:
                    records = [json.loads(line) for line in text.splitlines() if line.strip()]
                    text = "".join(json.dumps(row, ensure_ascii=False) + "\n"
                                   for row in self._public(records, preview=False))
            except ValueError as exc:
                raise HarnessError("invalid_json", "Invalid JSON in run file.") from exc
        else:
            text = self._public(text, preview=False)
        return text.encode("utf-8"), mime + "; charset=utf-8"
