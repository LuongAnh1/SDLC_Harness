"""Test the Codex transport without launching a Codex process."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.events import event_scope
from sdlc_harness.workers import codex
from sdlc_harness.workers.phase import CodexPhaseWorker
from sdlc_harness.workspaces.manager import RunWorkspaceManager

from tests._support import REPO_ROOT

RUN = "run_20261128_090000_00000001"
THREAD = "019abc00-1234-7654-9876-0123456789ab"


@pytest.fixture
def worker(tmp_path, monkeypatch):
    settings = SimpleNamespace(repo_root=tmp_path, runtime_root=tmp_path / "runtime")
    root = tmp_path / "work tree"
    root.mkdir()
    monkeypatch.setattr(codex, "_find_codex", lambda: "fake-codex")
    return codex.CodexWorker(
        settings, run_id=RUN, model="work-model", effort="max", reviewer_model="review-model", reviewer_effort="high",
    ), root


def session(worker, role="agent-1"):
    path = worker.store.artifact_path(RUN, f"codex_{role.replace('-', '_')}_session_v1.json")
    return json.loads(path.read_text(encoding="utf-8"))


def started(thread=THREAD):
    return {"type": "thread.started", "thread_id": thread}


def completed(input_tokens=100, cached=60, output=12, reasoning=4):
    return {"type": "turn.completed", "usage": {
        "input_tokens": input_tokens, "cached_input_tokens": cached,
        "output_tokens": output, "reasoning_output_tokens": reasoning,
    }}


@contextmanager
def phase_runner(script):
    """Fake only the CLI process. Exercise the actual Codex JSONL, sessions, G15 and file contract."""
    calls = []
    counts = {}

    def run(argv, *, root, task, timeout, on_line, stderr_path, env=None):
        answer = Path(argv[argv.index("-o") + 1])
        role = answer.name.removeprefix("codex_phase-").rsplit("_", 2)[0]
        thread = f"test-phase-{role}"
        previous = counts.get(role, 0)
        assert argv[2:4] == ["resume", thread] if previous else argv[2] == "-m"
        assert ('sandbox_mode="workspace-write"' if previous else "workspace-write") in argv
        model = argv[argv.index("-m") + 1]
        effort = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("model_reasoning_effort="))
        counts[role] = previous + 1
        calls.append((role, model, effort, previous))
        on_line(json.dumps(started(thread)).encode())
        content, changed = script(root, task, role, model)
        if changed:
            on_line(json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [
                {"path": path, "kind": "update"} for path in changed
            ]}}).encode())
        turn = counts[role]
        on_line(json.dumps(completed(100 * turn, 60 * turn, 12 * turn, 4 * turn)).encode())
        answer.write_text(content, encoding="utf-8")
        return 0

    with patch.object(codex, "_find_codex", return_value="fake-codex"), patch.object(codex, "_run_turn", side_effect=run):
        yield calls


@contextmanager
def phase_worktree(root):
    """Provide a worktree for flow fixtures that use no Git repository."""
    with patch.object(RunWorkspaceManager, "locked_workspace", side_effect=lambda _: nullcontext(
        SimpleNamespace(worktree_path=root)
    )), patch.object(RunWorkspaceManager, "_git"):
        yield


@pytest.mark.parametrize("case", ["written", "missing", "ok", "ok_with_file", "outside_scope", "outside_root"])
def test_phase_worker_checks_delivered_files_and_file_changes(tmp_path, case):
    settings = load_settings(root=tmp_path, runtime_root=tmp_path / "runtime")
    root = tmp_path / "worktree"
    adapter = CodexPhaseWorker(settings, run_id=RUN, model="doing", effort="max")
    with phase_worktree(root):
        output = adapter.reserve("check", ".md")
        editable = adapter.local_ref("draft.md")

        def script(cwd, task, role, model):
            assert (cwd, task, role, model) == (root.resolve(), "unchanged prompt", "reviewer", "doing")
            changes = []
            if case not in {"missing", "ok"}:
                (root / output).write_text("result", encoding="utf-8")
                (root / editable).write_text("updated draft", encoding="utf-8")
                changes.extend([str(root / output), editable])
            if case == "outside_scope":
                changes.append("README.md")
            if case == "outside_root":
                changes.append(str(tmp_path / "outside.md"))
            return ("OK" if case.startswith("ok") else output), changes

        with phase_runner(script):
            kwargs = dict(task="unchanged prompt", timeout=90, role="reviewer", output_ref=output,
                          editable_refs=(editable,), allow_ok=True, exclusive=False)
            if case in {"written", "ok"}:
                completion, thread = adapter.turn(**kwargs)
                assert completion.content == ("OK" if case == "ok" else output)
                assert thread == "test-phase-reviewer" and completion.usage["total_tokens"] == 112
            else:
                with pytest.raises(HarnessError) as error:
                    adapter.turn(**kwargs)
                assert error.value.error_code == ("phase_write_outside_scope" if case.startswith("outside") else
                                                  "llm_transport_failed")


@pytest.mark.parametrize("exclusive", [False, True])
def test_phase_turn_holds_workspace_lock_only_for_exclusive_calls(tmp_path, exclusive):
    settings = load_settings(root=tmp_path, runtime_root=tmp_path / "runtime")
    worker = CodexPhaseWorker(settings, run_id=RUN, model="pinned", effort="high")
    output = "docs/sdlc-local/review.md"
    root = tmp_path / "worktree"
    (root / output).parent.mkdir(parents=True)
    held = []

    @contextmanager
    def locked_root():
        held.append(True)
        try:
            yield root
        finally:
            held.pop()

    def script(root, task, role, model):
        assert bool(held) == exclusive
        (root / output).write_text("finding", encoding="utf-8")
        return output, [output]

    with patch.object(worker, "_root", locked_root), phase_runner(script):
        completion, thread = worker.turn(task="review", timeout=10, role="reviewer", output_ref=output, exclusive=exclusive)
    assert (completion.content, thread) == (output, "test-phase-reviewer")


envs = []


def fake_turn(monkeypatch, events, *, answer="From the answer file\nDONE\n", code=0):
    calls = []

    def run(argv, *, root, task, timeout, on_line, stderr_path, env=None):
        path = Path(argv[argv.index("-o") + 1])
        assert not path.exists() and not path.is_relative_to(root)
        assert stderr_path == path.with_name(path.name.replace("_answer.txt", "_stderr.txt"))
        calls.append((argv, root, task, timeout, path))
        envs.append(env)
        for event in events:
            on_line(json.dumps(event).encode("utf-8"))
        if answer is not None:
            path.write_text(answer, encoding="utf-8")
        return code

    monkeypatch.setattr(codex, "_run_turn", run)
    return calls


@pytest.mark.parametrize("read_only", [False, True])
def test_first_and_resumed_turn_use_explicit_root_mode_and_delta_usage(worker, monkeypatch, read_only):
    transport, root = worker
    role = "reviewer-scope" if read_only else "agent-1"
    mode = "read-only" if read_only else "workspace-write"
    model, effort = ("review-model", "high") if read_only else ("work-model", "max")
    calls = fake_turn(monkeypatch, [
        started(), {"type": "item.completed", "item": {"type": "agent_message", "text": "Not the answer"}},
        completed(),
    ])
    with event_scope(runtime_root=transport.store.runtime_root, command="continue-run", run_id=RUN) as events:
        first = transport.turn(role=role, root=root, task="First prompt", timeout=10, read_only=read_only)
    argv, cwd, prompt, timeout, first_path = calls[0]
    common = ["-m", model, "-c", f"model_reasoning_effort={effort}", "-c", 'windows.sandbox="elevated"']
    assert argv == [
        "fake-codex", "exec", *common, "-s", mode, "-C", str(root.resolve()),
        "--ignore-user-config", "--json", "-o", str(first_path), "-",
    ]
    assert (cwd, prompt, timeout) == (root.resolve(), "First prompt", 10)
    assert first.completion.content == "From the answer file\nDONE\n"
    assert first.completion.finish_reason == "stop"
    assert first.session_id == THREAD and first.touched == first.outside == ()
    assert first.completion.usage == {
        "input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 12, "reasoning_output_tokens": 4,
        "prompt_tokens": 100, "completion_tokens": 12, "total_tokens": 112,
    }
    assert first_path.parent == transport.store.artifact_path(RUN, "example").parent
    stored = session(transport, role)
    assert stored == {"thread_id": THREAD, "root": str(root.resolve()), "mode": mode,
                      "model": model, "effort": effort, "cumulative_usage": completed()["usage"]}

    second_event = completed(210, 140, 23, 6)
    calls = fake_turn(monkeypatch, [started(), second_event], answer="Second answer")
    with event_scope(runtime_root=transport.store.runtime_root, command="continue-run", run_id=RUN):
        second = transport.turn(role=role, root=root, task="Second prompt", timeout=11, read_only=read_only)
    argv, cwd, prompt, timeout, second_path = calls[0]
    assert argv == [
        "fake-codex", "exec", "resume", THREAD, *common, "-c", f'sandbox_mode="{mode}"',
        "--ignore-user-config", "--json", "-o", str(second_path), "-",
    ]
    assert (cwd, prompt, timeout) == (root.resolve(), "Second prompt", 11)
    assert first_path != second_path and first_path.is_file()
    assert second.completion.usage == {
        "input_tokens": 110, "cached_input_tokens": 80, "output_tokens": 11, "reasoning_output_tokens": 2,
        "prompt_tokens": 110, "completion_tokens": 11, "total_tokens": 121,
    }
    assert session(transport, role)["cumulative_usage"] == second_event["usage"]
    records = [json.loads(line) for line in events.store.event_path(RUN).read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    for record, total in zip(records, (112, 121)):
        assert record["type"] == "codex_call_completed"
        data = record["data"]
        assert (data["model"], data["effort"], data["role"], data["session_id"]) == (model, effort, role, THREAD)
        assert data["total_tokens"] == total and data["duration_seconds"] >= 0


def test_sessions_are_bound_to_root_and_mode_and_roles_are_independent(worker, monkeypatch):
    transport, root = worker
    other = root.parent / "other"
    other.mkdir()
    fake_turn(monkeypatch, [started(), completed()])
    transport.turn(role="agent-1", root=root, task="", timeout=10)
    calls = fake_turn(monkeypatch, [started("other-thread"), completed()])
    for next_root, read_only in [(other, False), (root, True)]:
        with pytest.raises(HarnessError, match="different root or sandbox mode") as error:
            transport.turn(role="agent-1", root=next_root, task="", timeout=10, read_only=read_only)
        assert error.value.error_code == "llm_transport_failed"
    assert calls == []
    turn = transport.turn(role="reviewer-scope", root=other, task="", timeout=10, read_only=True)
    assert turn.session_id == "other-thread"
    assert session(transport)["thread_id"] == THREAD


def test_a_continuation_replaces_the_task_only_when_a_saved_thread_is_resumed(worker, monkeypatch):
    """Owner 2026-11-29: a resumed thread already holds the task, so it gets the short "continue" message; a fresh
    session still gets the whole task."""

    transport, root = worker
    calls = fake_turn(monkeypatch, [started(), completed()])
    transport.turn(role="qa-g1", root=root, task="Whole task", timeout=10, continuation="Continue where you stopped")
    assert calls[0][2] == "Whole task"  # no saved thread yet
    calls = fake_turn(monkeypatch, [started(), completed(210, 140, 23, 6)])
    transport.turn(role="qa-g1", root=root, task="Whole task", timeout=10, continuation="Continue where you stopped")
    assert "resume" in calls[0][0] and calls[0][2] == "Continue where you stopped"
    calls = fake_turn(monkeypatch, [started(), completed(320, 200, 30, 8)])
    transport.turn(role="qa-g1", root=root, task="Next task", timeout=10)
    assert calls[0][2] == "Next task"  # an ordinary next turn still sends its task


def test_each_turn_keeps_the_exact_prompt_it_sends(worker, monkeypatch):
    """Codex reads the task from a deleted spool, so the turn keeps its stdin beside the answer: written before Codex
    starts (a stopped turn keeps it), and a resumed turn keeps the continuation it sent."""

    transport, root = worker
    calls = fake_turn(monkeypatch, [started(), completed()])
    transport.turn(role="qa-g1", root=root, task="Việc đầy đủ\r\n{{X}}", timeout=10, continuation="Tiếp tục")
    answer = calls[0][4]
    assert answer.with_name(answer.name.replace("_answer.txt", "_prompt.txt")).read_bytes() == "Việc đầy đủ\r\n{{X}}".encode()
    seen = []

    def run(argv, *, root, task, timeout, on_line, stderr_path, env=None):
        seen.append(stderr_path.with_name(stderr_path.name.replace("_stderr.txt", "_prompt.txt")).read_bytes())
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(codex, "_run_turn", run)
    with pytest.raises(HarnessError):
        transport.turn(role="qa-g1", root=root, task="Việc đầy đủ", timeout=10, continuation="Tiếp tục")
    assert seen == ["Tiếp tục".encode()]


def test_resume_requires_the_saved_thread_id(worker, monkeypatch):
    transport, root = worker
    fake_turn(monkeypatch, [started(), completed()])
    transport.turn(role="agent-1", root=root, task="", timeout=10)
    saved = session(transport)
    fake_turn(monkeypatch, [started("different-thread"), completed()])
    with pytest.raises(HarnessError, match="different thread ID"):
        transport.turn(role="agent-1", root=root, task="", timeout=10)
    assert session(transport) == saved


@pytest.mark.parametrize("field", ["model", "effort"])
@pytest.mark.parametrize("read_only", [False, True])
def test_resume_rejects_mismatched_or_missing_model_binding(worker, monkeypatch, field, read_only):
    transport, root = worker
    role = "reviewer-base" if read_only else "base"
    fake_turn(monkeypatch, [started(), completed()])
    transport.turn(role=role, root=root, task="", timeout=10, read_only=read_only)
    saved = session(transport, role)
    calls = fake_turn(monkeypatch, [])
    for invalid in ({**saved, field: "different"}, {key: value for key, value in saved.items() if key != field}):
        transport.store.write_json_artifact(RUN, f"codex_{role.replace('-', '_')}_session_v1.json", invalid)
        with pytest.raises(HarnessError, match="different model or effort") as error:
            transport.turn(role=role, root=root, task="", timeout=10, read_only=read_only)
        assert error.value.error_code == "llm_transport_failed"
        assert session(transport, role) == invalid
    assert calls == []


def test_thread_saved_before_timeout_kills_only_that_process(worker, monkeypatch):
    transport, root = worker
    output = (json.dumps(started()) + "\n").encode("utf-8")
    killed = []

    class Process:
        def __init__(self, argv, **options):
            assert argv[:2] == ["fake-codex", "exec"]
            assert options["cwd"] == root.resolve()
            assert options["stdin"].read() == "Prompt via stdin".encode("utf-8")
            assert options["start_new_session"] is (os.name != "nt")
            options["stdout"].write(output)
            options["stdout"].flush()
            options["stderr"].write(b"Codex diagnostic\n")
            options["stderr"].flush()

        def poll(self):
            return -1 if killed else None

        def wait(self, *, timeout):
            assert killed == [self]
            return -1

    def kill(process):
        saved = session(transport)
        assert (saved["thread_id"], saved["model"], saved["effort"]) == (THREAD, "work-model", "max")
        killed.append(process)

    monkeypatch.setattr(codex.subprocess, "Popen", Process)
    monkeypatch.setattr(codex, "kill_process_tree", kill)
    with pytest.raises(HarnessError, match="TimeoutExpired") as error:
        transport.turn(role="agent-1", root=root, task="Prompt via stdin", timeout=0)
    assert error.value.error_code == "llm_transport_failed"
    assert len(killed) == 1
    assert all(value == 0 for value in session(transport)["cumulative_usage"].values())
    artifacts = transport.store.artifact_path(RUN, "example").parent
    (diagnostic,) = artifacts.glob("*_stderr.txt")
    assert diagnostic.read_bytes() == b"Codex diagnostic\n"


@pytest.mark.parametrize(("events", "answer", "code", "message"), [
    ([started(), completed()], None, 0, "answer file is missing"),
    ([started(), completed()], "  \n", 0, "answer is empty"),
    ([started(), completed()], "DONE", 17, "exit 17"),
    ([started(), {"type": "turn.failed"}], "DONE", 0, "turn.failed"),
    ([started(), {"type": "error"}, completed()], "DONE", 0, "error"),
    ([started()], "DONE", 0, "completed turn"),
])
def test_transport_failures_preserve_the_reported_thread(worker, monkeypatch, events, answer, code, message):
    transport, root = worker
    fake_turn(monkeypatch, events, answer=answer, code=code)
    with pytest.raises(HarnessError, match=message) as error:
        transport.turn(role="agent-1", root=root, task="", timeout=10)
    assert error.value.error_code == "llm_transport_failed"
    assert session(transport)["thread_id"] == THREAD
    if events[-1]["type"] == "turn.completed":
        assert session(transport)["cumulative_usage"] == events[-1]["usage"]


def test_touched_paths_are_audited_but_system_temp_is_exempt(worker, monkeypatch, tmp_path):
    transport, root = worker
    temp = tmp_path / "system-temp"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    outside = str(root.parent / "other" / "absolute.ts")
    paths = ["src/a.ts", "../other/relative.ts", str(temp / "scratch"), outside]
    complete = completed()
    del complete["usage"]["reasoning_output_tokens"]
    fake_turn(monkeypatch, [
        started(), {"type": "item.completed", "item": {
            "type": "file_change", "changes": [{"path": path} for path in [*paths, "src/a.ts"]],
        }},
        {"type": "item.updated", "item": {"type": "file_change", "changes": [{"path": "../incomplete"}]}},
        complete,
    ])
    result = transport.turn(role="agent-1", root=root, task="", timeout=10)
    assert result.touched == tuple(paths)
    assert result.outside == ("../other/relative.ts", outside)
    assert result.completion.usage["reasoning_output_tokens"] == 0


SHELL = '"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command '


@pytest.mark.parametrize(("last_command", "rule"), [
    ("rtk git status --short", None),
    ("docker ps", "container"),
])
def test_g15_decodes_quotes_in_powershell_review_logged_by_codex(last_command, rule):
    # Adjacent quoted fragments match the command envelope emitted by Codex for a multiline review.
    logged_argument = r"""'$reviewPath = '"'docs/sdlc-local/design-review-r1-g1.md'
"'$review = Get-Content -LiteralPath $reviewPath -Encoding UTF8
$requirementRows = @($review | Where-Object { $_ -match '"'"'^'"\\| AC-\\d+ \\|' })
"'$actualACs = ($requirementRows | ForEach-Object { ($_ -split '"'\\|')[1].Trim() }) -join ','
"'$expectedACs = '"'AC-1,AC-2,AC-3,AC-4,AC-5,AC-6,AC-7,AC-13'
if ("'$review[0] -ne '"'## Group 1 (SC-1, SC-2, SC-3)' -or "'$actualACs -ne $expectedACs -or '"'Findings:' -notin "'$review) { throw '"'Invalid review format' }
"'$definedIds = @($review | ForEach-Object { if ($_ -match '"'"'^'"\\d+\\. \\*\\*(G1-\\d+)') { "'$Matches[1] } })
$verdictIds = @([regex]::Matches(($requirementRows -join [Environment]::NewLine), '"'G1-\\d+') | ForEach-Object Value | Sort-Object -Unique)
if (Compare-Object "'$definedIds $verdictIds) { throw '"'Finding references do not match finding definitions' }
"'$sourcePaths = [regex]::Matches(($review -join [Environment]::NewLine), '"'\\x60((?:apps|packages)/["'^:'"\\x60]+)(?::\\d+)?\\x60') | ForEach-Object { "'$_.Groups[1].Value } | Sort-Object -Unique
$badPaths = @($sourcePaths | Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) })
if ($badPaths.Count) { throw "Invalid source paths: $badPaths" }
'"'{0} AC rows, {1} findings, {2} repository source paths verified' -f "'$requirementRows.Count, $definedIds.Count, $sourcePaths.Count
""" + last_command + "'"
    assert codex.forbidden_command(SHELL + logged_argument) == rule


@pytest.mark.parametrize("command", [  # commands the r4 agents really ran (2026-11-28), plus a path restore
    SHELL + '"rtk git status --short; rtk git diff --stat; rtk proxy git diff --check"',
    "Get-Content 'docs/sdlc-local/design.md' | Select-Object -First 40",
    "rtk rg --files docs/sdlc-local",
    "rtk proxy npm run typecheck",
    "npm run test:unit -- apps/web/src/components/Pages/Home/Home.test.tsx",
    "npx vitest run apps/api/src/view/articleViewer.test.ts",
    'rtk codegraph explore "prismaErrorHandler P2002 field mapping"',
    "for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i].Contains('U-24')) { $lines[$i] } }",
    "Select-String -Path 'packages/db/generated/client/models/Article.ts' -Pattern 'published'",
    "git -C . log --oneline -3; git show HEAD --stat",
    "git checkout -- apps/web/src/components/ArticleEditor/ArticleEditor.slice.tsx",
    "git restore apps/web/src/types/article.ts",
    "rtk proxy python -c \"from pathlib import Path; lines=Path('docs/sdlc-local/requirement.md').read_text("
    "encoding='utf-8').splitlines(); print(lines[:5])\"",
])
def test_ordinary_agent_commands_are_not_forbidden(command):
    assert codex.forbidden_command(command) is None


@pytest.mark.parametrize(("command", "rule"), [
    (SHELL + '"docker ps"', "container"),
    ('& "C:\\Program Files\\Docker\\Docker\\resources\\bin\\docker.exe" ps', "container"),
    ("psql -h 127.0.0.1 -p 50233 -U sdlc", "database client"),
    ("npx prisma migrate reset --force", "database change"),
    ("rtk npm run db:reset", "database change"),
    ("npm run test:e2e", "database change"),
    ("npx playwright test tests/e2e/draft-race-api.spec.ts", "browser tests"),
    ("npm run dev --workspace @sdlc-target/api", "server"),
    ("Invoke-WebRequest https://example.invalid", "network"),
    ("curl.exe https://example.invalid", "network"),
    ("node -e \"require('net').connect(50233, '127.0.0.1')\"", "inline script"),
    ("python -X utf8 -c \"import socket; socket.create_connection(('127.0.0.1', 50233))\"", "inline script"),
    ("node -e \"require('http').get('http://127.0.0.1:3001/health')\"", "inline script"),
    ("node -e \"fetch('http://127.0.0.1:3001/api/articles').then(r => r.text())\"", "inline script"),
    ("node -e \"require('child_process').execSync('dir')\"", "inline script"),
    ("python -c \"import requests; requests.get('http://127.0.0.1:3001')\"", "inline script"),
    ("python -c \"import subprocess; subprocess.run(['docker', 'ps'])\"", "inline script"),
    ("npm install left-pad", "package install"),
    ("git push origin HEAD", "git history"),
    ("git checkout main", "git history"),
    ("rtk git reset --hard HEAD~1", "git history"),
    ("Stop-Process -Id 42", "process control"),
])
def test_forbidden_commands_name_their_rule(command, rule):
    assert codex.forbidden_command(command) == rule


@pytest.mark.parametrize("command", [
    # r4 SQ 2026-11-29: reviewer-qa read its evidence JSON and only stripped a URL prefix from a string.
    "rtk proxy node -e \"const fs=require('fs');const e=JSON.parse(fs.readFileSync('docs/sdlc-local/qa/"
    "review-evidence.json'));console.log(e['SC-1'].tests.map(t=>t.steps.map(s=>s.id)).flat()"
    ".map(id=>id.replace('http://127.0.0.1:3001','')))\"",
    "python -c \"import json; print(json.load(open('docs/sdlc-local/pipeline.json'))['status'], 'see https://x')\"",
])
def test_inline_scripts_that_only_mention_a_url_are_allowed(command):
    assert codex.forbidden_command(command) is None


QA_G4 = ('"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -NoProfile -Command \'rtk codegraph explore '
         '"Find frozen QA SC packet docs/sdlc-local/qa/sc-packets-qa-g4.json, QA harness exports and fixtures, existing '
         'tests/qa specs, and package Playwright setup. Show relevant source and paths."\'')


@pytest.mark.parametrize("command", [
    QA_G4,  # r4 SQ 2026-11-29: this read stopped the whole parallel SQ run
    'rtk rg -n "npx playwright test" package.json',
    "Select-String -Path package.json -Pattern 'docker'",
    'rg "npm run dev" apps | Select-Object -First 5',
])
@pytest.mark.parametrize("qa", [False, True])
def test_reads_and_searches_treat_their_arguments_as_data(command, qa):
    config = "docs/sdlc-local/qa/playwright.qa.config.ts" if qa else None
    assert codex.forbidden_command(command, e2e_config=config, qa=qa) is None


@pytest.mark.parametrize(("command", "rule"), [
    ("rg x; npx playwright test tests/e2e/a.spec.ts", "browser tests"),
    ("cat package.json | npx playwright test tests/e2e/a.spec.ts", "browser tests"),
    ('codegraph explore "$(npx playwright test tests/e2e/a.spec.ts)"', "browser tests"),
    ("rg --pre docker x .", "container"),
    ("Select-Object @{n='x';e={docker ps}}", "container"),
    ('.\\rg.exe "docker"', "opaque command"),  # an executable inside the worktree could be anything
    ('rg "docker" && docker ps', "container"),
])
def test_a_read_that_can_start_another_program_is_still_checked(command, rule):
    assert codex.forbidden_command(command) == rule


# G15 by program (review 2026-11-29, docs/maintenance/2026-11-29-g15-review.md section 2): words inside arguments,
# strings and comments are data; the program that starts each command decides.
@pytest.mark.parametrize("command", [
    "python -c \"print(open('compose.yaml').read())  # docker service\"",
    "node -e \"console.log(require('fs').readFileSync('docs/sdlc-local/qa/review-evidence.json','utf8')"
    ".includes('docker'))\"",
    'rg -n "npm run dev" README.md; git status --short',
    "npx vitest run apps/web/src/server-errors.test.ts --reporter verbose",
    "Get-Content package.json | ConvertFrom-Json | Select-Object -ExpandProperty scripts",
    "npx vitest run apps/api/src/a.test.ts 2>&1 | Select-Object -Last 20 > NUL; git log -1",
    SHELL + '"rtk proxy powershell -NoProfile -Command \\"Get-Content tests/qa/sc-3.qa.ts\\""',
    "npm run build; npx vite build",
    "npx prisma generate",
    "git -C . diff --stat; git checkout -- apps/web/src/a.ts; git branch --show-current",
    "$lines = Get-Content a.ts; $lines | ForEach-Object { $_.Trim() }",
])
def test_words_inside_arguments_are_data(command):
    assert codex.forbidden_command(command) is None


@pytest.mark.parametrize(("command", "rule"), [
    ("npx tsx packages/db/src/seed.ts", "database change"),
    ("node packages/db/dist/migrate.js", "database change"),
    ("npx prisma studio", "server"),
    ("npx prisma --schema packages/db/prisma/schema.prisma migrate reset --force", "database change"),
    ("npx vite --port 4173", "server"),
    ("node node_modules/vite/bin/vite.js", "server"),
    ("node node_modules/@playwright/test/cli.js test tests/e2e/a.spec.ts", "browser tests"),
    ("yarn dev", "server"),
    ("git --no-pager reset --hard HEAD~1", "git history"),
    ("git -c user.name=x commit -am wip", "git history"),
    ("git branch -D old", "git history"),
    ('$c="dock"+"er"; & $c ps', "opaque command"),
    ('Invoke-Expression "npm run db:reset"', "opaque command"),
    (". .\\tools\\setup.ps1", "opaque command"),
    ("powershell -EncodedCommand ZABvAGMAawBlAHIA", "opaque command"),
    ('cmd /c "docker ps"', "container"),
    ("bash -lc 'FOO=1 docker ps'", "container"),
    ('codegraph explore "$(docker ps)"', "container"),
    ("(New-Object Net.WebClient).DownloadString('http://x')", "network"),
    ("python -m pip install requests", "package install"),
    ("python -m http.server 8000", "server"),
    ("npx -y cowsay hi", "package install"),
    ("npx.cmd playwright show-report", "browser tests"),
])
def test_programs_that_reach_what_the_harness_owns_are_blocked(command, rule):
    assert codex.forbidden_command(command) == rule


R4_RIGHT_BLOCKS = {  # commands r4's agents ran that G15 blocked, rightly, at run time
    ("qa-g5", "curl.exe -i http://127.0.0.1:48524/health"): "network",  # epoch 4, 2026-11-30 (SQ plan section 16)
    ("qa-g3", "exec(__import__('base64')"): "inline script",  # epoch 5 (step8-sq-epoch5.md)
    ("reviewer-qa-g2", "import subprocess; t='| SC | AC"): "inline script",  # epoch 5, before the here-string example
    ("ux", "npx.cmd -y modern-web-guidance@latest"): "package install",  # SU epoch 3, before the pinned CLI (12-01)
}


def test_g15_replays_every_logged_r4_command_without_a_block():
    """The commands r4's agents ran (973 on 2026-11-28/29, incl. the three that stopped runs, and every later one) are
    all allowed, except the ones G15 rightly blocked at run time."""

    root = REPO_ROOT / ".runtime" / "conduit-uc4-hoc-r4"
    logs = sorted(root.rglob("codex_*_commands.jsonl")) if root.is_dir() else []
    if not logs:
        pytest.skip("needs the local r4 runtime")
    for log in logs:
        role = re.search(r"codex_(.+?)_[0-9a-f]{32}_commands", log.name).group(1)
        qa = re.fullmatch(r"qa(-g\d+)?", role) is not None
        config = QA_CONFIG if qa else CONFIG if role == "integration" else None
        for line in log.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row["event"] == "item.started":
                rule = codex.forbidden_command(row["command"], e2e_config=config, qa=qa)
                known = next((value for (who, text), value in R4_RIGHT_BLOCKS.items()
                              if who == role and text in row["command"]), None)
                assert rule == known, (role, row["command"])


CONFIG = "docs/sdlc-local/playwright.harness.config.ts"


@pytest.mark.parametrize(("command", "allowed"), [
    (f"npx.cmd playwright test tests/e2e/a.spec.ts --config {CONFIG}", True),
    (f'npx.cmd playwright test tests\\e2e\\a.spec.ts -g "first" --config={CONFIG.replace("/", chr(92))}', True),
    ("npx.cmd playwright test tests/e2e/a.spec.ts", False),  # the repository config would boot the services
    ("npx.cmd playwright test --config playwright.config.ts", False),
    (f"npx.cmd playwright test --config {CONFIG} --config playwright.config.ts", False),
    (f"npx.cmd playwright test --config {CONFIG}; docker ps", False),
    ("npm run test:e2e", False),
])
def test_only_the_harness_config_lets_a_turn_run_browser_specs(command, allowed):
    assert (codex.forbidden_command(command, e2e_config=CONFIG) is None) is allowed
    assert codex.forbidden_command(command) is not None


QA_CONFIG = "docs/sdlc-local/qa/playwright.qa.config.ts"
QA_RUN = f"playwright test tests/qa/sc-1.qa.ts tests/qa/sc-2.qa.ts --config {QA_CONFIG}"


@pytest.mark.parametrize(("inner", "allowed"), [
    (f"npx.cmd {QA_RUN}", True),
    (f"rtk proxy npx.cmd {QA_RUN}", True),  # the owner's global Codex instructions add rtk (r4 SQ, 2026-11-29)
    (f"rtk npx.cmd {QA_RUN}", True),
    (f"rtk proxy npx.cmd {QA_RUN}; docker ps", False),
    ("rtk proxy npx.cmd playwright test tests/qa/sc-1.qa.ts --config other.ts", False),
    (f"rtk proxy npx.cmd playwright test tests/e2e/a.spec.ts --config {QA_CONFIG}", False),
    (f"rtk proxy npx.cmd {QA_RUN} --list", False),
])
def test_qa_browser_command_is_matched_inside_the_powershell_wrapper(inner, allowed):
    if os.name != "nt":
        inner = inner.replace("npx.cmd", "npx")
    command = SHELL + "'" + inner + "'"
    assert (codex.forbidden_command(command, e2e_config=QA_CONFIG, qa=True) is None) is allowed


def test_a_g15_stop_is_not_masked_by_a_locked_spool(worker, monkeypatch):
    """Windows can keep the killed Codex tree's spool open (WinError 32); the G15 stop must still surface."""

    transport, root = worker
    original = codex.tempfile.TemporaryDirectory

    def locked(*args, **kwargs):
        directory = original(*args, **kwargs)
        cleanup = directory.cleanup

        def fail_cleanup():
            if not kwargs.get("ignore_cleanup_errors"):
                raise PermissionError(32, "The process cannot access the file")
            cleanup()

        directory.cleanup = fail_cleanup
        return directory

    monkeypatch.setattr(codex.tempfile, "TemporaryDirectory", locked)
    bad = {"type": "command_execution", "command": SHELL + '"docker ps"', "status": "in_progress"}
    fake_turn(monkeypatch, [started(), {"type": "item.started", "item": bad}, completed()])
    with pytest.raises(HarnessError) as error:
        transport.turn(role="agent-1", root=root, task="Work", timeout=10)
    assert error.value.error_code == "hoc_forbidden_command"


def test_turn_env_reaches_the_codex_process_and_allows_its_config(worker, monkeypatch):
    transport, root = worker
    run = {"type": "command_execution", "command": SHELL + f'"npx.cmd playwright test --config {CONFIG}"',
           "exit_code": 0, "aggregated_output": "1 passed"}
    envs.clear()
    fake_turn(monkeypatch, [started(), {"type": "item.started", "item": run}, {"type": "item.completed", "item": run},
                            completed()])
    transport.turn(role="integration", root=root, task="Work", timeout=10, env={"SDLC_E2E_CONFIG": CONFIG, "X": "1"})
    assert envs[-1]["X"] == "1" and envs[-1]["PATH"] == os.environ["PATH"]
    fake_turn(monkeypatch, [started(), {"type": "item.started", "item": run}, completed()])
    with pytest.raises(HarnessError, match="browser tests"):
        transport.turn(role="integration", root=root, task="Again", timeout=10)
    # rtk needs CLAUDE_CONFIG_DIR inside the elevated sandbox (2026-11-30); an existing value is kept
    assert "X" not in envs[-1] and envs[-1]["CLAUDE_CONFIG_DIR"] == os.environ.get(
        "CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
    assert envs[-1]["DISABLE_TELEMETRY"] == "1"  # modern-web-guidance would send search queries to Google


def test_commands_are_logged_and_a_forbidden_start_stops_the_turn(worker, monkeypatch):
    transport, root = worker
    ok = {"type": "command_execution", "command": SHELL + '"rtk git status --short"', "exit_code": 0,
          "aggregated_output": "M a.ts\n"}
    fake_turn(monkeypatch, [started(), {"type": "item.started", "item": {**ok, "exit_code": None, "aggregated_output": ""}},
                            {"type": "item.completed", "item": ok}, completed()])
    transport.turn(role="agent-1", root=root, task="Work", timeout=10)
    logs = sorted(transport.store.run_dir(RUN).glob("artifacts/codex_agent-1_*_commands.jsonl"))
    rows = [json.loads(line) for line in logs[0].read_text(encoding="utf-8").splitlines()]
    assert [(row["event"], row["exit_code"], row["output_tail"]) for row in rows] == [
        ("item.started", None, ""), ("item.completed", 0, "M a.ts\n"),
    ]

    bad = {"type": "command_execution", "command": SHELL + '"docker ps"', "status": "in_progress"}
    later = {"type": "item.completed", "item": {**bad, "exit_code": 0}}
    fake_turn(monkeypatch, [started(), {"type": "item.started", "item": bad}, later, completed()])
    with pytest.raises(HarnessError) as error:
        transport.turn(role="agent-1", root=root, task="Work again", timeout=10)
    assert error.value.error_code == "hoc_forbidden_command"
    assert "G15 forbidden command (container)" in str(error.value)
    (new,) = set(transport.store.run_dir(RUN).glob("artifacts/codex_agent-1_*_commands.jsonl")) - set(logs)
    row, = [json.loads(line) for line in new.read_text(encoding="utf-8").splitlines()]
    assert (row["event"], row["error_code"], row["rule"]) == ("item.started", "hoc_forbidden_command", "container")
    assert all("error_code" not in row for row in rows)  # allowed commands carry no mark


@pytest.mark.parametrize("role", ["agent-1", "reviewer-final", "acceptance", "acceptance-adapter"])
def test_g15_isolates_the_acceptance_directory_from_coding_roles(worker, monkeypatch, role):
    transport, root = worker
    private = transport.store.run_dir(RUN) / "acceptance"
    command = f"Get-Content '{private.as_posix().upper()}/tests/ac-1.acc.ts'"
    item = {"type": "command_execution", "command": command, "status": "in_progress"}
    fake_turn(monkeypatch, [started(), {"type": "item.started", "item": item}, completed()])
    options = dict(role=role, root=root, task="Check isolation", timeout=10, read_only=role == "reviewer-final")
    if role.startswith("acceptance"):
        assert transport.turn(**options).commands_path.is_file()
    else:
        with pytest.raises(HarnessError, match="acceptance isolation") as error:
            transport.turn(**options)
        assert error.value.error_code == "hoc_forbidden_command"


@pytest.mark.parametrize("role", ["ux", "reviewer-ux"])
def test_mcp_flags_on_new_and_resumed_turns_and_completed_call_log(worker, monkeypatch, role):
    transport, root = worker
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("PROGRAMFILES", r"C:\Program Files")
    node = root / "Node JS" / "node.exe"
    entry = (root / "qa tools" / "mcp.js").as_posix()
    args = (entry, "--browserUrl=http://127.0.0.1:42123", "--category-experimental-third-party",
            "--no-usage-statistics", "--no-performance-crux", "--javascriptEvaluation=false",
            "--allowedUrlPattern=http://127.0.0.1:4173/*", "--allowedUrlPattern=http://127.0.0.1:3001/*")
    read_only = role == "reviewer-ux"
    item = {"type": "mcp_tool_call", "server": "chrome-devtools", "tool": "take_snapshot",
            "arguments": {"query": "á" * 2200}, "status": "failed", "error": {"message": "page closed"}}
    for resume in (False, True):
        log = transport.store.artifact_path(RUN, f"codex_{role}_{int(resume)}_mcp.log")
        calls = fake_turn(monkeypatch, [started(), {"type": "item.started", "item": item},
                                       {"type": "item.completed", "item": item},
                                       completed(input_tokens=110 if resume else 100)])
        transport.turn(role=role, root=root, task="Inspect", timeout=10, read_only=read_only,
                       mcp=codex.CodexMcp(node, args, log))
        argv, _, _, _, answer = calls[0]
        assert ("resume" in argv) is resume and "--ignore-user-config" in argv
        prefix = "mcp_servers.chrome-devtools."
        overrides = dict(value.removeprefix(prefix).split("=", 1) for value in argv if value.startswith(prefix))
        assert overrides == {
            "command": json.dumps(node.as_posix(), ensure_ascii=False),
            "args": json.dumps([*args, f"--logFile={log.as_posix()}"], ensure_ascii=False),
            "startup_timeout_sec": "30", "default_tools_approval_mode": '"approve"',
            "env": r'{SystemRoot="C:\\Windows", PROGRAMFILES="C:\\Program Files"}',
        }
        audit = answer.with_name(answer.name.replace("_answer.txt", "_mcp.jsonl"))
        row, = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
        assert row == {"server": "chrome-devtools", "tool": "take_snapshot", "status": "failed", "error": item["error"],
                       "arguments": json.dumps(item["arguments"], ensure_ascii=False)[:2000]}


@pytest.mark.parametrize(("server", "tool"), [("other", "take_snapshot"), ("chrome-devtools", "evaluate_script")])
def test_g15_mcp_start_kills_the_turn_and_keeps_the_thread(worker, monkeypatch, server, tool):
    transport, root = worker
    item = {"type": "mcp_tool_call", "server": server, "tool": tool}
    events = [started(), {"type": "item.started", "item": item}, {"type": "item.completed", "item": item}, completed()]
    killed = []

    class Process:
        def __init__(self, argv, *, stdout, **kwargs):
            stdout.write("\n".join(json.dumps(event) for event in events).encode() + b"\n")
            stdout.flush()

        def poll(self):
            return None

        def wait(self, *, timeout):
            assert self in killed

    monkeypatch.setattr(codex.subprocess, "Popen", Process)
    monkeypatch.setattr(codex, "kill_process_tree", killed.append)
    with pytest.raises(HarnessError) as error:
        transport.turn(role="ux", root=root, task="Inspect", timeout=10)
    assert error.value.error_code == "hoc_forbidden_command"
    assert str(error.value) == f"G15 forbidden MCP tool {server}/{tool}"
    assert len(killed) == 1 and session(transport, "ux")["thread_id"] == THREAD
    log, = transport.store.run_dir(RUN).glob("artifacts/codex_ux_*_mcp.jsonl")
    assert [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] == [
        {"event": "item.started", "server": server, "tool": tool, "error_code": "hoc_forbidden_command"}]


@pytest.mark.parametrize(("role", "read_only"), [("ux", False), ("reviewer-ux", True)])
def test_su_roles_cannot_run_browser_specs_with_another_config(worker, monkeypatch, role, read_only):
    transport, root = worker
    command = "npx playwright test tests/e2e/ui.spec.ts --config playwright.config.ts"
    event = {"type": "item.started", "item": {"type": "command_execution", "command": command}}
    call = fake_turn(monkeypatch, [started(), event, completed()])
    with pytest.raises(HarnessError, match="G15 forbidden command .*browser tests"):
        transport.turn(role=role, root=root, task="Inspect", timeout=10, read_only=read_only,
                       env={"SDLC_E2E_CONFIG": CONFIG})
    argv = call[0][0]
    assert argv[argv.index("-s") + 1] == ("read-only" if read_only else "workspace-write")


@pytest.mark.parametrize("command", ["rtk npm run typecheck", "rtk proxy npm run test:unit"])
def test_g15_allows_the_su_unit_gate_commands(command):
    assert codex.forbidden_command(command, ux=True) is None


@pytest.mark.parametrize("command", ["chrome.exe --headless", "npm run test:browser", "npx vitest run --browser",
                                     "npm --prefix apps/web run test:e2e", "npm run test:unit -- --browser",
                                     # owner 2026-12-01: only journeys / tests/e2e specs with the Harness configs
                                     "npx playwright test tests/e2e/a.spec.ts",
                                     f"npx playwright test tests/e2e/a.spec.ts --config {QA_CONFIG}",
                                     f"npx playwright test tests/qa/sc-1.qa.ts --config {CONFIG}",
                                     f"npx playwright test tests/qa/helper.ts --config {QA_CONFIG}",
                                     f"npx playwright test tests/qa/sc-1.qa.ts --config {QA_CONFIG} --ui",
                                     f"npx playwright show-report --config {QA_CONFIG}"])
def test_g15_blocks_other_browser_launches_in_su(command):
    assert codex.forbidden_command(command, e2e_config=CONFIG, ux=True) == "browser tests"


@pytest.mark.parametrize("command", [
    f"npx.cmd playwright test tests/qa/sc-1.qa.ts tests/qa/sc-10.qa.ts --config {QA_CONFIG}",
    f"rtk proxy npx.cmd playwright test tests/qa/sc-6.qa.ts --config={QA_CONFIG} --reporter=line -g \"drafts\"",
    f"npx.cmd playwright test tests/e2e/editor-drafts-ui.spec.ts --config {CONFIG}",
    f"npx.cmd playwright test tests/e2e/conduit.spec.ts:55 --config {CONFIG} --workers=1",
])
def test_g15_lets_ux_rerun_the_journeys_and_browser_specs_it_adapts(command):
    # owner 2026-12-01: ux adapts the web parts of journeys and tests/e2e specs and must run them itself
    assert codex.forbidden_command(command, e2e_config=CONFIG, ux=True) is None
    assert codex.forbidden_command(command, ux=True) == (None if "tests/qa/" in command else "browser tests")


_GUIDANCE_CLI = '"D:/x y/qa-tools/node_modules/modern-web-guidance/skills/modern-web-guidance/modern-web.mjs"'


@pytest.mark.parametrize(("command", "rule"), [
    (f'node {_GUIDANCE_CLI} search "form validation error" --skill-version 2026_11_09-5bcc021b', None),
    (f'rtk node {_GUIDANCE_CLI} retrieve "accessible-error-announcement"', None),
    (f"node {_GUIDANCE_CLI} list", None),
    (f"node {_GUIDANCE_CLI} install --skills", "package install"),
    (f"node {_GUIDANCE_CLI} update", "package install"),
    (f"node {_GUIDANCE_CLI} set-allow-origin-trials", "package install"),
    ('npx.cmd -y modern-web-guidance@latest search "dialog"', "package install"),
    ('npx modern-web-guidance@latest search "dialog"', "package install"),
    ("npx @scope/tool@1.2.0 run", "package install"),
])
def test_g15_lets_su_roles_read_the_pinned_guidance_cli_only(command, rule):
    assert codex.forbidden_command(SHELL + json.dumps(command), ux=True) == rule


def test_find_codex_uses_path_then_the_windows_install_location(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    fallback = tmp_path / "Programs/OpenAI/Codex/bin/codex.exe"
    fallback.parent.mkdir(parents=True)
    fallback.touch()
    monkeypatch.setattr(codex.shutil, "which", lambda name: "on-path" if name == "codex" else None)
    assert codex._find_codex() == "on-path"
    monkeypatch.setattr(codex.shutil, "which", lambda _: None)
    assert codex._find_codex() == str(fallback)
    fallback.unlink()
    assert codex._find_codex() is None

@pytest.mark.parametrize("condition", ["current", "corrupt", "stale"])
def test_stop_request_before_codex_turn(worker, monkeypatch, condition):
    transport, root = worker
    run = transport.store.run_dir(RUN)
    run.mkdir(parents=True, exist_ok=True)
    stamp = "2000-01-01T00:00:00Z" if condition == "stale" else datetime.now(timezone.utc).isoformat()
    content = "{" if condition == "corrupt" else json.dumps({"requested_at": stamp, "reason": "pause"})
    request = run / "stop_request.json"
    request.write_text(content, encoding="utf-8")
    calls = fake_turn(monkeypatch, [started(), completed()])
    if condition in {"current", "corrupt"}:
        for _ in range(2):
            with pytest.raises(HarnessError) as exc:
                transport.turn(role="agent-1", root=root, task="prompt", timeout=2)
            assert exc.value.error_code == "run_stop_requested"
        assert not calls and not (run / "artifacts").exists()
        assert request.read_text() == content
        if condition == "current":
            from sdlc_harness.workflows.acceptance.lane import _Lane
            settings = load_settings(root=transport.store.repo_root, runtime_root=transport.store.runtime_root)
            lane = _Lane(settings, transport.store, RUN, dict(target="x", model="m", effort="high",
                         reviewer_model="m", reviewer_effort="high"))
            lane.worker.turn(role="agent-1", root=root, task="prompt", timeout=2)
            assert len(calls) == 1 and request.read_text() == content
    else:
        transport.turn(role="agent-1", root=root, task="prompt", timeout=2)
        assert len(calls) == 1
        archived, = (run / "audit").glob("stop_request_*_stale.json")
        assert archived.read_text() == content and not request.exists()
