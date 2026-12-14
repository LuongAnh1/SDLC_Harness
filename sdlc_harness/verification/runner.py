"""Execute the verification stages and preparations pinned for an H-OC run."""

from __future__ import annotations

from collections.abc import Collection
from contextlib import nullcontext
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any, Callable

from ..core.errors import HarnessError
from ..profiles import VerificationStagePolicy
from .registry import (
    VerificationPreparationSpec,
    VerificationStageSpec,
    resolve_verification_preparation_specs,
    resolve_verification_stage_specs,
)

MAX_OUTPUT_CHARS = 20000
# Run-scoped database identity; Compose creates it and DATABASE_URL points at it.
_RUN_DATABASE_USER = "postgres"
_RUN_DATABASE_PASSWORD = "postgres"
_RUN_DATABASE_NAME = "sdlc_app"
_RUN_SCOPED_STAGE_IDS = {
    "database_ready",
    "migrate_and_seed",
    "api_database_integration",
    "service_health",
    "browser_e2e",
    "cleanup",
}
HARNESS_LANE_STAGES = frozenset({"runtime_probe", "browser_capture", "repository_e2e"})


@dataclass(frozen=True)
class VerificationStageResult:
    """Bằng chứng thực thi của một stage profile-owned."""

    stage_id: str
    status: str
    argv: tuple[str, ...]
    cwd: str
    timeout_seconds: int
    exit_code: int | None
    duration_seconds: float
    stdout: str
    stderr: str
    reason: str
    failure_kind: str = ""
    timed_out: bool = False
    selected_test_files: tuple[str, ...] = ()
    verified_test_files: tuple[str, ...] = ()
    # Env the stage ran with, by source; names only except reviewed constants (L5.5.1, Documentation Closure).
    env_keys: dict[str, object] | None = None
    unit_tests: dict[str, list[tuple[str, str]]] | None = None
    unit_load_error: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "stage_id": self.stage_id,
            "status": self.status,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "timeout_seconds": self.timeout_seconds,
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 3),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "reason": self.reason,
            "failure_kind": self.failure_kind,
            "timed_out": self.timed_out,
            "selected_test_files": list(self.selected_test_files),
            "verified_test_files": list(self.verified_test_files),
        }
        if self.unit_tests is not None:
            payload["unit_tests"] = self.unit_tests
        if self.unit_load_error is not None:
            payload["unit_load_error"] = self.unit_load_error
        if self.env_keys is not None:
            payload["env_keys"] = dict(self.env_keys)
        return payload


@dataclass(frozen=True)
class VerificationResult:
    """Kết quả chạy compile/unit test command của target repo."""

    status: str
    command: str
    cwd: str
    exit_code: int | None
    duration_seconds: float
    stdout: str
    stderr: str
    reason: str
    failure_kind: str = ""
    timed_out: bool = False
    discovered_test_entrypoints: tuple[str, ...] = ()
    executed_test_entrypoints: tuple[str, ...] = ()
    planned_stage_ids: tuple[str, ...] = ()
    executed_stage_ids: tuple[str, ...] = ()
    stage_results: tuple[VerificationStageResult, ...] = ()
    preparation_results: tuple[VerificationStageResult, ...] = ()
    selected_test_files: tuple[str, ...] = ()
    verified_test_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "command": self.command,
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 3),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "reason": self.reason,
            "failure_kind": self.failure_kind,
            "timed_out": self.timed_out,
            "discovered_test_entrypoints": list(self.discovered_test_entrypoints),
            "executed_test_entrypoints": list(self.executed_test_entrypoints),
            "planned_stage_ids": list(self.planned_stage_ids),
            "executed_stage_ids": list(self.executed_stage_ids),
            "stage_results": [item.to_dict() for item in self.stage_results],
            "preparation_results": [item.to_dict() for item in self.preparation_results],
            "selected_test_files": list(self.selected_test_files),
            "verified_test_files": list(self.verified_test_files),
        }


class VerificationRunner:
    """Chạy ordered profile stages và phân loại kết quả."""

    def run_harness_stages(
        self,
        *,
        target_path: Path,
        run_id: str,
        verification_policy: VerificationStagePolicy,
        stage_ids: tuple[str, ...],
        report_unit_tests: bool = False,
        unit_file: str | None = None,
        seed_test_env: dict[str, str] | None = None,
    ) -> VerificationResult:
        """Run an ordered selection of pinned stages with optional Harness-owned unit evidence."""

        selected = set(stage_ids)
        if (not selected or selected & HARNESS_LANE_STAGES
                or tuple(stage for stage in verification_policy.stage_ids if stage in selected) != stage_ids
                or (report_unit_tests and "unit" not in selected)
                or (unit_file is not None and (not report_unit_tests or stage_ids != ("unit",)))):
            raise HarnessError(
                "verification_stage_policy_invalid", "Invalid Harness stage selection for the run policy.", run_id=run_id,
            )
        return self._run_profiled_stages(
            target_path=target_path,
            verification_policy=verification_policy,
            selected_stage_ids=stage_ids,
            run_id=run_id,
            report_unit_tests=report_unit_tests,
            unit_file=unit_file,
            seed_test_env=seed_test_env,
        )

    def prepare_worktree(
        self,
        *,
        target_path: Path,
        run_id: str,
        verification_policy: VerificationStagePolicy,
        preparation_ids: tuple[str, ...] | None = None,
    ) -> tuple[VerificationStageResult, ...]:
        """Run the pinned fingerprinted preparations, optionally selecting a subset."""

        target_root = target_path.resolve()
        if not target_root.is_dir():
            raise HarnessError("verification_preparation_failed", "Preparation target is not a directory.", run_id=run_id)
        resolve_verification_stage_specs(verification_policy, run_id=run_id)
        specs = resolve_verification_preparation_specs(verification_policy, run_id=run_id)
        if preparation_ids is not None:
            requested = set(preparation_ids)
            specs = tuple(spec for spec in specs if spec.preparation_id in requested)
            if len(specs) != len(preparation_ids):
                raise HarnessError(
                    "verification_stage_policy_invalid", "Invalid worktree preparation selection.", run_id=run_id,
                )
        return tuple(_run_preparations(target_root, specs))

    def _run_profiled_stages(
        self,
        *,
        target_path: Path,
        verification_policy: VerificationStagePolicy,
        selected_stage_ids: tuple[str, ...],
        run_id: str,
        report_unit_tests: bool = False,
        unit_file: str | None = None,
        seed_test_env: dict[str, str] | None = None,
    ) -> VerificationResult:
        """Chạy ordered smoke suite bằng registry, không đọc executable data từ packet."""

        specs = resolve_verification_stage_specs(verification_policy, run_id=run_id)
        # Harness-owned env reaches exactly one stage each; no other stage sees these keys.
        stage_extra_env = {
            "browser_e2e": {k: seed_test_env[k] for k in ("SDLC_SEED_TOOL", "SDLC_SEED_URL", "SDLC_SEED_TOKEN")}
                           if seed_test_env else {},
        }
        selected = set(selected_stage_ids)
        specs = tuple(spec for spec in specs if spec.stage_id in selected)
        if tuple(spec.stage_id for spec in specs) != selected_stage_ids:
            raise HarnessError(
                "verification_stage_policy_invalid",
                "Developer unit stage selection does not match the immutable verification policy.",
                run_id=run_id,
            )
        preparation_specs = resolve_verification_preparation_specs(verification_policy, run_id=run_id)
        planned_stage_ids = tuple(spec.stage_id for spec in specs)
        target_root = target_path.resolve()
        if not target_root.is_dir():
            return _profiled_preflight_failure(
                target_path=target_root,
                planned_stage_ids=planned_stage_ids,
                reason="Verification target repository does not exist or is not a directory.",
            )
        selected_test_files = ()
        if unit_file is not None:
            file = Path(unit_file)
            if (not unit_file or file.anchor or ".." in file.parts or file.as_posix() != unit_file
                    or not (target_root / file).resolve().is_relative_to(target_root)
                    or not (target_root / file).is_file()):
                raise HarnessError("qa_test_unsafe_path", f"Invalid Harness unit test path: {unit_file}", run_id=run_id)
            selected_test_files = (unit_file,)
        scripts, manifest_error = _package_scripts(target_root)
        if manifest_error:
            return _profiled_preflight_failure(
                target_path=target_root,
                planned_stage_ids=planned_stage_ids,
                reason=manifest_error,
                selected_test_files=selected_test_files,
                failure_kind="policy",
            )

        preparation_results = _run_preparations(target_root, preparation_specs)
        if preparation_results and preparation_results[-1].status != "passed":
            return _profiled_result(
                target_path=target_root,
                planned_stage_ids=planned_stage_ids,
                stage_results=[],
                preparation_results=preparation_results,
                terminal=preparation_results[-1],
                selected_test_files=selected_test_files,
            )

        prepared: list[tuple[VerificationStageSpec, Path, str, dict[str, str]]] = []
        for spec in specs:
            required_scripts = {
                value
                for value in (spec.required_package_script, *spec.required_package_scripts)
                if value
            }
            missing_scripts = sorted(required_scripts - scripts)
            if missing_scripts:
                return _profiled_preflight_failure(
                    target_path=target_root,
                    planned_stage_ids=planned_stage_ids,
                    reason=f"package.json is missing required scripts: {missing_scripts}",
                    selected_test_files=selected_test_files,
                    failure_kind="policy",
                )
            stage_cwd = (target_root / spec.cwd).resolve()
            try:
                stage_cwd.relative_to(target_root)
            except ValueError as exc:
                raise HarnessError(
                    "verification_stage_policy_invalid",
                    f"Verification stage cwd escapes target repository: {spec.cwd}",
                    run_id=run_id,
                ) from exc
            if not stage_cwd.is_dir():
                return _profiled_preflight_failure(
                    target_path=target_root,
                    planned_stage_ids=planned_stage_ids,
                    reason=f"Verification stage cwd does not exist: {spec.cwd}",
                    selected_test_files=selected_test_files,
                    failure_kind="policy",
                )
            env = _profiled_verification_env(
                spec,
                run_id=run_id,
                extra_env=stage_extra_env.get(spec.stage_id) or None,
            )
            executable = shutil.which(spec.argv[0], path=_environment_value(env, "PATH") or "")
            if not executable:
                return _profiled_preflight_failure(
                    target_path=target_root,
                    planned_stage_ids=planned_stage_ids,
                    reason=f"Verification executable was not found: {spec.argv[0]}",
                    selected_test_files=selected_test_files,
                    failure_kind="environment",
                )
            prepared.append((spec, stage_cwd, executable, env))
        env_keys_by_stage = {
            spec.stage_id: _stage_env_keys(
                spec,
                run_id=run_id,
                extra_env=stage_extra_env.get(spec.stage_id) or {},
            )
            for spec, _, _, _ in prepared
        }

        stage_results: list[VerificationStageResult] = []
        first_failure: VerificationStageResult | None = None
        for spec, stage_cwd, executable, env in prepared:
            if first_failure is not None and not spec.always_run:
                continue
            stage_selected_files = selected_test_files if spec.stage_id == "unit" else ()
            logical_argv = spec.argv
            executable_argv = [executable, *spec.argv[1:]]
            report_directory: tempfile.TemporaryDirectory[str] | None = None
            report_path: Path | None = None
            unit_evidence = spec.stage_id == "unit" and report_unit_tests
            if unit_evidence:
                if not spec.result_report or spec.result_report[0] != "vitest_json":
                    raise HarnessError(
                        "verification_stage_policy_invalid", "The unit stage has no supported result report.", run_id=run_id,
                    )
                reporter_args = spec.result_report[1]
                if not reporter_args:
                    raise HarnessError(
                        "verification_stage_policy_invalid",
                        "The profiled unit stage has no machine-readable reporter contract.",
                        run_id=run_id,
                    )
                local = target_root / "docs" / "sdlc-local"
                if local.resolve() != local:
                    raise HarnessError("qa_test_unsafe_path", "Unit report directory escapes the target.", run_id=run_id)
                local.mkdir(parents=True, exist_ok=True)
                report_directory = tempfile.TemporaryDirectory(prefix="sdlc-harness-vitest-", dir=local)
                report_path = Path(report_directory.name) / "report.json"
                logical_reporter_args = tuple(
                    item.replace("{report_path}", "<temporary-vitest-json-report>")
                    for item in reporter_args
                )
                executable_reporter_args = tuple(
                    item.replace("{report_path}", str(report_path))
                    for item in reporter_args
                )
                logical_argv = (
                    *spec.argv,
                    "--",
                    *logical_reporter_args,
                    *stage_selected_files,
                )
                executable_argv = [
                    executable,
                    *spec.argv[1:],
                    "--",
                    *executable_reporter_args,
                    *stage_selected_files,
                ]
            start = time.monotonic()
            try:
                command_steps = [
                    (logical_argv, executable_argv),
                    *[
                        (argv, [executable, *argv[1:]])
                        for argv in spec.additional_argv
                    ],
                ]
                completed_steps: list[subprocess.CompletedProcess[str]] = []
                for _, step_argv in command_steps:
                    portable = (spec.stage_id == "browser_e2e" and seed_test_env
                                and any((target_root / "tests/e2e").rglob("*.seed.spec.ts")))
                    from ..workflows.execution.agent_tools.seed_spec import seed_spec_environment
                    with (seed_spec_environment(seed_test_env) if portable else nullcontext({})) as case:
                        completed_step = _run_bounded(
                            step_argv, cwd=str(stage_cwd), env={**env, **case}, timeout=spec.timeout_seconds,
                        )
                    completed_steps.append(completed_step)
                    if completed_step.returncode != 0:
                        break
                completed = completed_steps[-1]
                logical_parts: list[str] = []
                for index, (step, _) in enumerate(command_steps[: len(completed_steps)]):
                    if index:
                        logical_parts.append("&&")
                    logical_parts.extend(step)
                logical_argv = tuple(logical_parts)
            except subprocess.TimeoutExpired as exc:
                stage_result = VerificationStageResult(
                    stage_id=spec.stage_id,
                    status="failed",
                    argv=logical_argv,
                    cwd=spec.cwd,
                    timeout_seconds=spec.timeout_seconds,
                    exit_code=None,
                    duration_seconds=time.monotonic() - start,
                    stdout=_truncate_output(_decode_timeout_output(exc.stdout)),
                    stderr=_truncate_output(_decode_timeout_output(exc.stderr)),
                    reason=f"Verification stage timed out after {spec.timeout_seconds}s: {spec.stage_id}",
                    failure_kind="environment",
                    timed_out=True,
                    selected_test_files=stage_selected_files,
                )
            except OSError as exc:
                stage_result = VerificationStageResult(
                    stage_id=spec.stage_id,
                    status="failed",
                    argv=logical_argv,
                    cwd=spec.cwd,
                    timeout_seconds=spec.timeout_seconds,
                    exit_code=None,
                    duration_seconds=time.monotonic() - start,
                    stdout="",
                    stderr=_truncate_output(str(exc)),
                    reason=f"Verification stage could not start: {spec.stage_id}",
                    failure_kind="environment",
                    selected_test_files=stage_selected_files,
                )
            else:
                combined_stdout = "\n".join(
                    item.stdout for item in completed_steps if item.stdout
                )
                combined_stderr = "\n".join(
                    item.stderr for item in completed_steps if item.stderr
                )
                verified_test_files: tuple[str, ...] = ()
                unit_tests = None
                unit_load_error = None
                report_error = ""
                report_failure_kind = ""
                if unit_evidence:
                    try:
                        unit_report = _vitest_unit_results(
                            report_path, target_root, completed.returncode, unit_file=unit_file,
                        )
                        if isinstance(unit_report, str):
                            unit_load_error = report_error = unit_report
                        else:
                            unit_tests = unit_report
                            verified_test_files = tuple(unit_tests)
                    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
                        unit_tests = None
                        report_error, report_failure_kind = f"Invalid Vitest unit report: {exc}", "policy"
                stage_passed = completed.returncode == 0 and not report_error
                failure_kind = ""
                if not stage_passed:
                    failure_kind = (
                        report_failure_kind
                        if report_error and report_failure_kind
                        else _command_failure_kind(stdout=combined_stdout, stderr=combined_stderr)
                    )
                stage_result = VerificationStageResult(
                    stage_id=spec.stage_id,
                    status="passed" if stage_passed else "failed",
                    argv=logical_argv,
                    cwd=spec.cwd,
                    timeout_seconds=spec.timeout_seconds,
                    exit_code=completed.returncode,
                    duration_seconds=time.monotonic() - start,
                    stdout=_truncate_output(combined_stdout),
                    stderr=_truncate_output(combined_stderr),
                    reason=(
                        f"Verification stage completed successfully: {spec.stage_id}"
                        if stage_passed
                        else report_error
                        or f"Verification stage exited with code {completed.returncode}: {spec.stage_id}"
                    ),
                    failure_kind=failure_kind,
                    selected_test_files=stage_selected_files,
                    verified_test_files=verified_test_files,
                    unit_tests=unit_tests,
                    unit_load_error=unit_load_error,
                )
            finally:
                if report_directory is not None:
                    report_directory.cleanup()
            stage_result = replace(stage_result, env_keys=env_keys_by_stage[spec.stage_id])
            stage_results.append(stage_result)
            if stage_result.status != "passed":
                first_failure = first_failure or stage_result

        terminal = first_failure or stage_results[-1]
        return _profiled_result(
            target_path=target_root,
            planned_stage_ids=planned_stage_ids,
            stage_results=stage_results,
            preparation_results=preparation_results,
            terminal=terminal,
            reason=(
                first_failure.reason
                if first_failure is not None
                else "All profile-owned verification stages completed successfully."
            ),
            selected_test_files=selected_test_files,
        )

def _package_scripts(target_root: Path) -> tuple[set[str], str]:
    manifest_path = target_root / "package.json"
    if not manifest_path.is_file():
        return set(), "Verification target is missing package.json."
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return set(), "Verification target package.json is not valid UTF-8 JSON."
    scripts = payload.get("scripts") if isinstance(payload, dict) else None
    if not isinstance(scripts, dict):
        return set(), "Verification target package.json has no scripts object."
    return {str(key) for key, value in scripts.items() if isinstance(value, str) and value.strip()}, ""


def _vitest_unit_results(
    report_path: Path, target_root: Path, exit_code: int, *, unit_file: str | None = None,
) -> dict[str, list[tuple[str, str]]] | str:
    """Return assertion results, or Vitest's load error message for one selected file."""
    report = json.loads(report_path.read_text(encoding="utf-8"))
    items = report["testResults"]
    if not isinstance(items, list):
        raise ValueError("Expected a testResults array.")
    tests = {}
    failed = 0
    for item in items:
        raw_name = item["name"]
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("Missing unit test file path.")
        path = (target_root / raw_name).resolve().relative_to(target_root).as_posix()
        if unit_file is not None and len(items) == 1 and path == unit_file and (
            "assertionResults" not in item or item["assertionResults"] == []
        ):
            message = item.get("message")
            if (isinstance(message, str) and message.strip() and item["status"] == "failed"
                    and report["numFailedTests"] == 0 and report["success"] is False and exit_code == 1):
                return message
        assertions = item["assertionResults"]
        if path in tests or not isinstance(assertions, list) or not assertions:
            raise ValueError(f"Missing or duplicate unit test results for {path}.")
        rows = []
        for assertion in assertions:
            name, status = assertion["fullName"], assertion["status"]
            if not isinstance(name, str) or not name.strip() or status not in {
                "passed", "failed", "skipped", "pending", "todo", "disabled",
            }:
                raise ValueError(f"Invalid unit assertion result for {path}.")
            rows.append((name, status))
        failures = sum(status == "failed" for _, status in rows)
        if item["status"] != ("failed" if failures else "passed"):
            raise ValueError(f"Unit suite result is inconsistent or has a non-assertion failure in {path}.")
        tests[path] = rows
        failed += failures
    # Vitest counts nested describe blocks as suites, independently of testResults files.
    if (not tests or report["numFailedTests"] != failed
            or report["success"] is not (failed == 0) or exit_code != int(failed > 0)):
        raise ValueError("Vitest report does not account for the exit status and all failing tests.")
    if unit_file is not None and tests.keys() != {unit_file}:
        raise ValueError("Vitest report does not match the selected unit file.")
    return tests


def missing_new_module(message: str, test_path: str, new_files: Collection[str]) -> bool:
    """Recognize Vitest's missing relative import of a file declared new in Design."""
    clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", message).strip()
    match = re.fullmatch(r"Cannot find module '(\.\.?/[^'\\:\x00-\x1f]*)'(?: imported from [^\r\n]+)?", clean)
    if not match:
        return False
    specifier = match[1]
    path = posixpath.normpath(posixpath.join(posixpath.dirname(test_path), specifier))
    if path in {"..", "/"} or path.startswith(("../", "/")):
        return False
    extensions = (".ts", ".tsx", ".js", ".jsx")
    if not specifier.endswith("/"):
        if path in new_files:
            return True
        stem, suffix = posixpath.splitext(path)
        if suffix == ".js":
            return any(stem + ext in new_files for ext in (".ts", ".tsx"))
        if suffix == ".jsx":
            return stem + ".tsx" in new_files
        if path.endswith(extensions):
            return False
        if any(path + ext in new_files for ext in extensions):
            return True
    index = posixpath.normpath(posixpath.join(path, "index"))
    return any(index + ext in new_files for ext in extensions)


def _profiled_verification_env(
    spec: VerificationStageSpec | VerificationPreparationSpec,
    *,
    run_id: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    allowed = {key.casefold() for key in spec.inherited_env_keys}
    env = {key: value for key, value in os.environ.items() if key.casefold() in allowed}
    env.update(dict(spec.fixed_env))
    env.update(extra_env or {})
    if run_id and getattr(spec, "stage_id", "") in _RUN_SCOPED_STAGE_IDS:
        env.update(_run_scoped_env(run_id))
    return env


def _run_scoped_env(run_id: str) -> dict[str, str]:
    """Per-run database isolation for the run-scoped stages."""

    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    port = 50000 + (int(digest[:8], 16) % 10000)
    return {
        "COMPOSE_PROJECT_NAME": f"sdlc_{digest[:10]}",
        "SDLC_POSTGRES_PORT": str(port),
        # Compose reads these to create the database DATABASE_URL names; without them it
        # falls back to the target's own defaults and authentication fails.
        "POSTGRES_USER": _RUN_DATABASE_USER,
        "POSTGRES_PASSWORD": _RUN_DATABASE_PASSWORD,
        "POSTGRES_DB": _RUN_DATABASE_NAME,
        "DATABASE_URL": (
            f"postgresql://{_RUN_DATABASE_USER}:{_RUN_DATABASE_PASSWORD}"
            f"@127.0.0.1:{port}/{_RUN_DATABASE_NAME}"
        ),
    }


def _stage_env_keys(
    spec: VerificationStageSpec,
    *,
    run_id: str | None,
    extra_env: dict[str, str],
) -> dict[str, object]:
    """Record fixed environment values and the names of inherited, run-scoped and seed keys."""

    allowed = {key.casefold() for key in spec.inherited_env_keys}
    return {
        "inherited": sorted(key for key in os.environ if key.casefold() in allowed),
        "fixed": dict(spec.fixed_env),
        "run_scoped": (
            sorted(_run_scoped_env(run_id)) if run_id and spec.stage_id in _RUN_SCOPED_STAGE_IDS else []
        ),
        "harness": sorted(extra_env),
        "harness_constants": {},
    }


def _environment_value(env: dict[str, str], key: str) -> str:
    expected = key.casefold()
    return next((value for name, value in env.items() if name.casefold() == expected), "")


def _profiled_preflight_failure(
    *,
    target_path: Path,
    planned_stage_ids: tuple[str, ...],
    reason: str,
    selected_test_files: tuple[str, ...] = (),
    failure_kind: str = "environment",
) -> VerificationResult:
    return VerificationResult(
        status="failed",
        command="",
        cwd=str(target_path),
        exit_code=None,
        duration_seconds=0.0,
        stdout="",
        stderr="",
        reason=reason,
        failure_kind=failure_kind,
        planned_stage_ids=planned_stage_ids,
        selected_test_files=selected_test_files,
    )


def _profiled_result(
    *,
    target_path: Path,
    planned_stage_ids: tuple[str, ...],
    stage_results: list[VerificationStageResult],
    preparation_results: list[VerificationStageResult] | None = None,
    terminal: VerificationStageResult,
    reason: str | None = None,
    selected_test_files: tuple[str, ...] = (),
) -> VerificationResult:
    return VerificationResult(
        status=terminal.status,
        command="",
        cwd=str(target_path),
        exit_code=terminal.exit_code,
        duration_seconds=sum(
            item.duration_seconds for item in [*(preparation_results or []), *stage_results]
        ),
        stdout=terminal.stdout,
        stderr=terminal.stderr,
        reason=reason or terminal.reason,
        failure_kind=terminal.failure_kind,
        timed_out=terminal.timed_out,
        planned_stage_ids=planned_stage_ids,
        executed_stage_ids=tuple(item.stage_id for item in stage_results),
        stage_results=tuple(stage_results),
        preparation_results=tuple(preparation_results or []),
        selected_test_files=selected_test_files,
        verified_test_files=tuple(
            path
            for item in stage_results
            for path in item.verified_test_files
        ),
    )


def _run_preparations(
    target_root: Path, specs: tuple[VerificationPreparationSpec, ...]
) -> list[VerificationStageResult]:
    results = []
    for spec in specs:
        result = _run_profiled_preparation(target_root=target_root, spec=spec)
        if result is not None:
            results.append(result)
            if result.status != "passed":
                break
    return results


def _run_profiled_preparation(
    *,
    target_root: Path,
    spec: VerificationPreparationSpec | None,
) -> VerificationStageResult | None:
    """Chạy một preparation theo fingerprint và trả evidence tách biệt."""

    if spec is None:
        return None
    trigger_path = (target_root / spec.trigger_path).resolve()
    try:
        trigger_path.relative_to(target_root)
    except ValueError:
        return _preparation_failure(spec, reason="Verification preparation trigger escapes target repository.")
    if not trigger_path.is_file():
        return None

    fingerprint = _preparation_fingerprint(target_root=target_root, spec=spec)
    if not fingerprint:
        return _preparation_failure(spec, reason="Verification preparation fingerprint could not be computed.")
    marker_path = (target_root / spec.success_marker_path).resolve()
    try:
        marker_path.relative_to(target_root)
    except ValueError:
        return _preparation_failure(spec, reason="Verification preparation marker escapes target repository.")
    if _preparation_marker_matches(marker_path, fingerprint=fingerprint):
        return VerificationStageResult(
            stage_id=spec.preparation_id,
            status="passed",
            argv=spec.argv,
            cwd=spec.cwd,
            timeout_seconds=spec.timeout_seconds,
            exit_code=0,
            duration_seconds=0.0,
            stdout="",
            stderr="",
            reason="Verification preparation already completed for the current inputs.",
        )

    stage_cwd = (target_root / spec.cwd).resolve()
    try:
        stage_cwd.relative_to(target_root)
    except ValueError:
        return _preparation_failure(spec, reason="Verification preparation cwd escapes target repository.")
    if not stage_cwd.is_dir():
        return _preparation_failure(spec, reason=f"Verification preparation cwd does not exist: {spec.cwd}")
    env = _profiled_verification_env(spec)
    executable = shutil.which(spec.argv[0], path=_environment_value(env, "PATH") or "")
    if not executable:
        return _preparation_failure(
            spec,
            reason=f"Verification preparation executable was not found: {spec.argv[0]}",
        )

    started = time.monotonic()
    try:
        completed = _run_bounded(
            [executable, *spec.argv[1:]],
            cwd=str(stage_cwd),
            env=env,
            timeout=spec.timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        return VerificationStageResult(
            stage_id=spec.preparation_id,
            status="failed",
            argv=spec.argv,
            cwd=spec.cwd,
            timeout_seconds=spec.timeout_seconds,
            exit_code=None,
            duration_seconds=time.monotonic() - started,
            stdout=_truncate_output(_decode_timeout_output(exc.stdout)),
            stderr=_truncate_output(_decode_timeout_output(exc.stderr)),
            reason=f"Verification preparation timed out after {spec.timeout_seconds}s.",
            failure_kind="environment",
            timed_out=True,
        )
    except OSError as exc:
        return VerificationStageResult(
            stage_id=spec.preparation_id,
            status="failed",
            argv=spec.argv,
            cwd=spec.cwd,
            timeout_seconds=spec.timeout_seconds,
            exit_code=None,
            duration_seconds=time.monotonic() - started,
            stdout="",
            stderr=_truncate_output(str(exc)),
            reason="Verification preparation could not start.",
            failure_kind="environment",
        )

    stdout = _truncate_output(completed.stdout)
    stderr = _truncate_output(completed.stderr)
    if completed.returncode != 0:
        return VerificationStageResult(
            stage_id=spec.preparation_id,
            status="failed",
            argv=spec.argv,
            cwd=spec.cwd,
            timeout_seconds=spec.timeout_seconds,
            exit_code=completed.returncode,
            duration_seconds=time.monotonic() - started,
            stdout=stdout,
            stderr=stderr,
            reason=f"Verification preparation exited with code {completed.returncode}.",
            failure_kind=_dependency_setup_failure_kind(stdout=stdout, stderr=stderr),
        )
    try:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            json.dumps({"fingerprint": fingerprint}, ensure_ascii=True, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        return _preparation_failure(
            spec,
            reason="Verification preparation succeeded but its success marker could not be written.",
            stderr=str(exc),
        )
    return VerificationStageResult(
        stage_id=spec.preparation_id,
        status="passed",
        argv=spec.argv,
        cwd=spec.cwd,
        timeout_seconds=spec.timeout_seconds,
        exit_code=0,
        duration_seconds=time.monotonic() - started,
        stdout=stdout,
        stderr=stderr,
        reason="Verification preparation completed successfully.",
    )


def _preparation_failure(
    spec: VerificationPreparationSpec,
    *,
    reason: str,
    stderr: str = "",
) -> VerificationStageResult:
    return VerificationStageResult(
        stage_id=spec.preparation_id,
        status="failed",
        argv=spec.argv,
        cwd=spec.cwd,
        timeout_seconds=spec.timeout_seconds,
        exit_code=None,
        duration_seconds=0.0,
        stdout="",
        stderr=_truncate_output(stderr),
        reason=reason,
        failure_kind="environment",
    )


def _preparation_fingerprint(*, target_root: Path, spec: VerificationPreparationSpec) -> str:
    digest = hashlib.sha256()
    for relative_path in spec.fingerprint_paths:
        path = (target_root / relative_path).resolve()
        try:
            path.relative_to(target_root)
            payload = path.read_bytes()
        except (OSError, ValueError):
            return ""
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def _preparation_marker_matches(path: Path, *, fingerprint: str) -> bool:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("fingerprint") == fingerprint


def _command_failure_kind(*, stdout: str, stderr: str) -> str:
    combined = f"{stdout}\n{stderr}".casefold()
    environment_markers = (
        "is not recognized as an internal or external command",
        "command not found",
        "could not determine executable to run",
        # Busy ports and an unreachable database are machine state, not code defects.
        "eaddrinuse",
        "address already in use",
        "port is already allocated",
        "is already used, make sure that nothing is running on the port",
        "can't reach database server",
        # Database credentials come from the run-scoped env, never from target code.
        "authentication failed against database server",
    )
    return "environment" if any(marker in combined for marker in environment_markers) else "implementation"


def _dependency_setup_failure_kind(*, stdout: str, stderr: str) -> str:
    combined = f"{stdout}\n{stderr}".casefold()
    environment_markers = (
        "enotfound",
        "eai_again",
        "econnreset",
        "etimedout",
        "unable to get local issuer certificate",
        "network request to",
        "proxy",
    )
    if any(marker in combined for marker in environment_markers):
        return "environment"
    return _command_failure_kind(stdout=stdout, stderr=stderr)


def _truncate_output(value: str) -> str:
    if len(value) <= MAX_OUTPUT_CHARS:
        return value
    return value[:MAX_OUTPUT_CHARS].rstrip() + "\n... truncated ..."


_KILL_GRACE_SECONDS = 10


def _run_bounded(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: int,
    on_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` whose timeout also ends the command's descendants.

    npm starts the real tool (Playwright, its webServers, Prisma) as a grandchild. Killing only
    npm leaves that grandchild holding the output pipes, and ``subprocess.run`` then waits for
    them forever after its own kill. Raises ``TimeoutExpired`` with the output read so far.
    """

    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        # POSIX: own process group so the whole tree can be signalled at once.
        start_new_session=os.name != "nt",
    )
    try:
        if on_start is not None:
            on_start(process.pid)
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            # A descendant outlived the tree kill and still holds the pipes; give up on the output
            # rather than wait: the stage is already over.
            stdout, stderr = "", ""
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr) from None
    except BaseException:
        _kill_process_tree(process)
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _kill_process_tree(process: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        # shortcut: taskkill /T follows parent PIDs, so a descendant whose parent already exited
        # escapes it; use a Job Object if verification ever leaks such processes.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=_KILL_GRACE_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        process.kill()
    except OSError:
        pass


def _decode_timeout_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)
