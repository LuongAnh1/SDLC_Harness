"""Contract tests cho Verification Runner dùng project profile."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.parse

from sdlc_harness.core.errors import HarnessError
from sdlc_harness.profiles import (
    VerificationStagePolicy,
    build_verification_stage_policy,
    get_project_profile,
)
from sdlc_harness.profiles import (
    BROWSER_STAGE_POLICY_VERSION,
    RUNTIME_CLOSURE_STAGE_POLICY_VERSION,
    build_verification_stage_policy_version,
)
from sdlc_harness.verification import (
    VerificationRunner,
    resolve_verification_preparation_specs,
    resolve_verification_stage_specs,
)
from sdlc_harness.verification.runner import (
    _run_bounded,
)


class RunBoundedTest(unittest.TestCase):
    """Real processes: a stage timeout must end the grandchild that holds the output pipes."""

    def test_returns_output_and_exit_code_without_a_shell(self) -> None:
        with patch("sdlc_harness.verification.runner.subprocess.Popen", wraps=subprocess.Popen) as popen:
            completed = _run_bounded(
                [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"],
                cwd=os.getcwd(),
                env=dict(os.environ),
                timeout=30,
            )
        self.assertIs(popen.call_args.kwargs["shell"], False)
        self.assertEqual((completed.returncode, completed.stdout.strip(), completed.stderr.strip()), (3, "out", "err"))

    def test_timeout_kills_the_grandchild_that_holds_the_pipes(self) -> None:
        # The parent prints, starts a grandchild that inherits stdout, then sleeps; plain
        # subprocess.run would block ~60s on the grandchild's pipe after killing the parent.
        script = (
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print('started', flush=True)\n"
            "time.sleep(60)\n"
        )
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            _run_bounded([sys.executable, "-c", script], cwd=os.getcwd(), env=dict(os.environ), timeout=2)
        self.assertLess(time.monotonic() - started, 20)
        self.assertIn("started", caught.exception.output or "")


# Package scripts of the Harness-owned v2 stages (database, build, health, e2e, cleanup).
V2_HARNESS_SCRIPTS = ("db:up", "db:migrate", "db:seed", "db:smoke", "build:web", "verify:bootstrap", "test:e2e", "db:down")


class ProfiledVerificationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.target = Path(self.temp_dir.name)
        (self.target / "package.json").write_text(
            json.dumps(
                {
                    "scripts": {
                        "typecheck": "tsc --noEmit",
                        "test:unit": "vitest run",
                        **{script: "node -e 0" for script in V2_HARNESS_SCRIPTS},
                    }
                }
            ),
            encoding="utf-8",
        )
        self.policy = build_verification_stage_policy(
            project=get_project_profile("typescript_fullstack_v1")
        )
    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _stage_calls(self) -> int:
        return sum(1 + len(spec.additional_argv) for spec in resolve_verification_stage_specs(self.policy))

    def test_registry_resolves_exact_order_and_rejects_drift(self) -> None:
        preparations = resolve_verification_preparation_specs(self.policy)
        self.assertEqual(preparations[0].argv, ("npm", "ci"))
        self.assertEqual(
            [item.preparation_id for item in preparations],
            ["dependency_setup", "generated_source_setup"],
        )
        self.assertEqual(preparations[1].argv, ("npm", "run", "db:generate"))
        specs = resolve_verification_stage_specs(self.policy)
        self.assertEqual([item.stage_id for item in specs], list(self.policy.stage_ids))
        by_id = {item.stage_id: item for item in specs}
        self.assertEqual(by_id["typecheck"].argv, ("npm", "run", "typecheck"))
        self.assertEqual(by_id["unit"].argv, ("npm", "run", "test:unit"))
        self.assertEqual(by_id["unit"].required_test_framework, "vitest")
        self.assertEqual(
            by_id["unit"].machine_reporter_args,
            ("--reporter=json", "--outputFile={report_path}"),
        )

        drifted = VerificationStagePolicy(
            project_profile_id=self.policy.project_profile_id,
            policy_version=self.policy.policy_version,
            stage_ids=("unit", "typecheck"),
        )
        with self.assertRaises(HarnessError) as caught:
            resolve_verification_stage_specs(drifted)
        self.assertEqual(caught.exception.error_code, "verification_stage_policy_invalid")

        unsupported = VerificationStagePolicy(
            project_profile_id="unknown_profile_v1",
            policy_version=self.policy.policy_version,
            stage_ids=("typecheck", "unit"),
        )
        with self.assertRaises(HarnessError):
            resolve_verification_stage_specs(unsupported)

        wrong_version = VerificationStagePolicy(
            project_profile_id=self.policy.project_profile_id,
            policy_version="verification_stage_policy_v999",
            stage_ids=self.policy.stage_ids,
        )
        with self.assertRaises(HarnessError):
            resolve_verification_stage_specs(wrong_version)


    def test_runner_prepares_dependencies_once_per_lockfile(self) -> None:
        (self.target / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="passed", stderr="")
        runner = VerificationRunner()
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", return_value=completed) as run,
        ):
            first = runner.run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )
            second = runner.run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(first.status, "passed")
        self.assertEqual(first.preparation_results[0].reason, "Verification preparation completed successfully.")
        self.assertIn("current inputs", second.preparation_results[0].reason)
        self.assertEqual(run.call_count, 1 + 2 * self._stage_calls())
        self.assertEqual(run.call_args_list[0].args[0], ["npm", "ci"])
        self.assertEqual(run.call_args_list[1].args[0], ["npm", "run", "db:up"])
        marker = self.target / "node_modules" / ".sdlc-harness-dependency-setup.json"
        self.assertTrue(marker.is_file())

    def test_runner_refreshes_generated_source_when_schema_changes(self) -> None:
        (self.target / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        (self.target / "packages/db/prisma").mkdir(parents=True)
        (self.target / "packages/db/package.json").write_text("{}\n", encoding="utf-8")
        (self.target / "packages/db/prisma7.config.ts").write_text("export default {};\n", encoding="utf-8")
        schema = self.target / "packages/db/prisma/schema.prisma"
        schema.write_text("model First { id String @id }\n", encoding="utf-8")
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="passed", stderr="")

        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", return_value=completed) as run,
        ):
            first = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )
            second = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )
            schema.write_text("model Second { id String @id }\n", encoding="utf-8")
            third = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(first.status, "passed")
        self.assertEqual(second.status, "passed")
        self.assertEqual(third.status, "passed")
        self.assertEqual(
            [item.stage_id for item in first.preparation_results],
            ["dependency_setup", "generated_source_setup"],
        )
        stage_calls = self._stage_calls()
        # first: ci + generate + stages; second: stages; third: generate (schema changed) + stages
        self.assertEqual(run.call_count, 3 + 3 * stage_calls)
        self.assertEqual(run.call_args_list[0].args[0], ["npm", "ci"])
        self.assertEqual(run.call_args_list[1].args[0], ["npm", "run", "db:generate"])
        self.assertEqual(run.call_args_list[2 + 2 * stage_calls].args[0], ["npm", "run", "db:generate"])
        marker = self.target / "node_modules" / ".sdlc-harness-generated-source-setup.json"
        self.assertTrue(marker.is_file())

    def test_runner_reports_generated_source_failure_as_implementation(self) -> None:
        (self.target / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        (self.target / "packages/db/prisma").mkdir(parents=True)
        (self.target / "packages/db/package.json").write_text("{}\n", encoding="utf-8")
        (self.target / "packages/db/prisma7.config.ts").write_text("export default {};\n", encoding="utf-8")
        (self.target / "packages/db/prisma/schema.prisma").write_text(
            'datasource db { provider = "postgresql" url = env("DATABASE_URL") }\n',
            encoding="utf-8",
        )
        installed = subprocess.CompletedProcess(args=[], returncode=0, stdout="installed", stderr="")
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="Prisma schema validation failed at schema.prisma:1",
            stderr="npm error Lifecycle script failed",
        )

        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch(
                "sdlc_harness.verification.runner._run_bounded",
                side_effect=[installed, failed],
            ) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.failure_kind, "implementation")
        self.assertEqual(result.executed_stage_ids, ())
        self.assertEqual(
            [item.stage_id for item in result.preparation_results],
            ["dependency_setup", "generated_source_setup"],
        )
        self.assertEqual(run.call_count, 2)
        self.assertIn("Prisma schema", result.stdout)

    def test_runner_classifies_dependency_network_failure_as_environment(self) -> None:
        (self.target / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="npm error ENOTFOUND registry.npmjs.org",
        )
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", return_value=failed) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.failure_kind, "environment")
        self.assertEqual(result.executed_stage_ids, ())
        self.assertEqual(result.preparation_results[0].stage_id, "dependency_setup")
        self.assertEqual(run.call_count, 1)

    def test_runner_keeps_source_lifecycle_failure_repairable(self) -> None:
        (self.target / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="Prisma schema validation failed at schema.prisma:8",
            stderr="npm error Lifecycle script failed",
        )
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", return_value=failed),
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(result.failure_kind, "implementation")
        self.assertIn("Prisma schema", result.stdout)

    def test_runner_classifies_missing_nested_tool_as_environment(self) -> None:
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="'tsc' is not recognized as an internal or external command",
        )
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", return_value=failed),
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(result.failure_kind, "environment")

    def test_runner_executes_fixed_stages_in_order_with_restricted_environment(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="passed", stderr="")
        with (
            patch.dict(
                os.environ,
                {
                    "Path": "safe-path",
                    "SystemRoot": "C:/Windows",
                    "NODE_OPTIONS": "--require malicious.js",
                    "SDLC_SECRET": "private",
                },
                clear=True,
            ),
            patch(
                "sdlc_harness.verification.runner.shutil.which",
                return_value="C:/npm.cmd",
            ) as which,
            patch("sdlc_harness.verification.runner._run_bounded", return_value=completed) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(result.status, "passed")
        specs = resolve_verification_stage_specs(self.policy)
        self.assertEqual(result.planned_stage_ids, self.policy.stage_ids)
        self.assertEqual(result.executed_stage_ids, self.policy.stage_ids)
        self.assertEqual([item.stage_id for item in result.stage_results], list(self.policy.stage_ids))
        self.assertEqual(run.call_count, self._stage_calls())
        self.assertEqual(which.call_args_list[0].kwargs["path"], "safe-path")
        argvs = [call.args[0] for call in run.call_args_list]
        self.assertEqual(argvs[0], ["C:/npm.cmd", "run", "db:up"])
        self.assertIn(["C:/npm.cmd", "run", "typecheck"], argvs)
        self.assertIn(["C:/npm.cmd", "run", "test:unit"], argvs)
        self.assertEqual(
            [call.kwargs["timeout"] for call in run.call_args_list],
            [spec.timeout_seconds for spec in specs for _ in range(1 + len(spec.additional_argv))],
        )
        for call in run.call_args_list:
            # shell=False is fixed inside _run_bounded (see RunBoundedTest).
            self.assertEqual(call.kwargs["cwd"], str(self.target.resolve()))
            self.assertEqual(call.kwargs["env"]["CI"], "1")
            self.assertNotIn("NODE_OPTIONS", call.kwargs["env"])
            self.assertNotIn("SDLC_SECRET", call.kwargs["env"])

    def test_harness_runner_executes_only_requested_approved_stage(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="passed", stderr="")
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", return_value=completed) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=("typecheck",),
                verification_policy=self.policy,
            )

        self.assertEqual(result.status, "passed")
        self.assertEqual(result.planned_stage_ids, ("typecheck",))
        self.assertEqual(result.executed_stage_ids, ("typecheck",))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["npm", "run", "typecheck"])

    def test_runner_stops_after_first_failed_stage(self) -> None:
        failed = subprocess.CompletedProcess(args=[], returncode=2, stdout="", stderr="type error")
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", return_value=failed) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.executed_stage_ids, ("database_ready", "cleanup"))
        self.assertEqual(result.stderr, "type error")
        self.assertEqual(run.call_count, 2)

    def test_runner_records_timeout_and_stops(self) -> None:
        timeout = subprocess.TimeoutExpired(cmd=["npm"], timeout=120, output="partial", stderr="slow")
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", side_effect=timeout) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertTrue(result.timed_out)
        self.assertEqual(result.executed_stage_ids, ("database_ready", "cleanup"))
        self.assertIn("partial", result.stdout)
        self.assertEqual(run.call_count, 2)

    def test_runner_records_process_start_failure(self) -> None:
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch(
                "sdlc_harness.verification.runner._run_bounded",
                side_effect=OSError("executable disappeared"),
            ) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.executed_stage_ids, ("database_ready", "cleanup"))
        self.assertIn("executable disappeared", result.stderr)
        self.assertEqual(run.call_count, 2)

    def test_runner_fails_preflight_when_script_or_npm_is_missing(self) -> None:
        (self.target / "package.json").write_text(
            json.dumps({"scripts": {"typecheck": "tsc --noEmit"}}),
            encoding="utf-8",
        )
        with patch("sdlc_harness.verification.runner._run_bounded") as run:
            missing_script = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )
        self.assertIn("db:up", missing_script.reason)
        run.assert_not_called()

        (self.target / "package.json").write_text(
            json.dumps(
                {"scripts": {"typecheck": "tsc", "test:unit": "vitest run", **{name: "node -e 0" for name in V2_HARNESS_SCRIPTS}}}
            ),
            encoding="utf-8",
        )
        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value=None),
            patch("sdlc_harness.verification.runner._run_bounded") as run,
        ):
            missing_npm = VerificationRunner().run_harness_stages(
                target_path=self.target,
                run_id="run_profiled_verification",
                stage_ids=self.policy.stage_ids,
                verification_policy=self.policy,
            )
        self.assertIn("npm", missing_npm.reason)
        run.assert_not_called()

    def run_pipeline(self, fail_stage="", fail_stderr=""):
        def fake_run(argv, **kwargs):
            failed = bool(fail_stage and fail_stage in argv)
            return subprocess.CompletedProcess(argv, int(failed), "", fail_stderr if failed else "")

        with (
            patch("sdlc_harness.verification.runner.shutil.which", return_value="npm"),
            patch("sdlc_harness.verification.runner._run_bounded", side_effect=fake_run) as run,
        ):
            result = VerificationRunner().run_harness_stages(
                target_path=self.target, run_id="run_profiled_verification", verification_policy=self.policy,
                stage_ids=self.policy.stage_ids,
            )
        return result, run

    def test_run_scoped_database_env_names_the_database_compose_creates(self) -> None:
        _, run = self.run_pipeline()

        scoped = [call.kwargs["env"] for call in run.call_args_list if "DATABASE_URL" in call.kwargs["env"]]
        self.assertTrue(scoped)
        for env in scoped:
            url = urllib.parse.urlsplit(env["DATABASE_URL"])
            self.assertEqual(url.username, env["POSTGRES_USER"])
            self.assertEqual(url.password, env["POSTGRES_PASSWORD"])
            self.assertEqual(url.path.lstrip("/"), env["POSTGRES_DB"])
            self.assertEqual(str(url.port), env["SDLC_POSTGRES_PORT"])

    def test_database_authentication_failure_is_environment(self) -> None:
        result, run = self.run_pipeline(
            fail_stage="db:migrate",
            fail_stderr="Error: P1000: Authentication failed against database server, the provided database "
            "credentials for `postgres` are not valid.",
        )
        self.assertEqual((result.status, result.failure_kind), ("failed", "environment"))
        self.assertEqual(run.call_args_list[-1].args[0], ["npm", "run", "db:down"])

    def test_stage_results_record_env_names_by_source_without_secret_values(self) -> None:
        result, run = self.run_pipeline()
        by_stage = {stage.stage_id: stage.env_keys for stage in result.stage_results}
        self.assertEqual(result.status, "passed", result.reason)
        self.assertIn("DATABASE_URL", by_stage["migrate_and_seed"]["run_scoped"])
        self.assertEqual(by_stage["typecheck"]["harness"], [])
        self.assertEqual(by_stage["typecheck"]["run_scoped"], [])
        self.assertEqual(by_stage["typecheck"]["fixed"], {"CI": "1", "NO_COLOR": "1", "FORCE_COLOR": "0"})
        encoded = json.dumps(by_stage)
        scoped = next(call.kwargs["env"] for call in run.call_args_list if "DATABASE_URL" in call.kwargs["env"])
        for key in ("DATABASE_URL", "POSTGRES_PASSWORD"):
            self.assertNotIn(scoped[key], encoded)


class LegacyPolicyRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.project = get_project_profile("typescript_fullstack_v1")

    def test_closure_policy_order_ownership_and_registry(self) -> None:
        self.policy = build_verification_stage_policy_version(project=self.project, policy_version=RUNTIME_CLOSURE_STAGE_POLICY_VERSION)
        self.assertEqual(self.policy.policy_version, RUNTIME_CLOSURE_STAGE_POLICY_VERSION)
        self.assertEqual(
            self.policy.stage_ids,
            (
                "database_ready",
                "migrate_and_seed",
                "typecheck",
                "unit",
                "api_database_integration",
                "frontend_build",
                "service_health",
                "runtime_probe",
                "cleanup",
            ),
        )
        ownership = self.policy.metadata()["stage_ownership"]
        self.assertEqual(ownership["runtime_probe"], "harness_global")
        self.assertEqual(
            tuple(stage for stage, owner in ownership.items() if owner == "developer_intent"),
            ("typecheck", "unit"),
        )
        self.assertNotIn("runtime_probe", self.project.verification_stage_ids)  # catalog untouched
        specs = {spec.stage_id: spec for spec in resolve_verification_stage_specs(self.policy)}
        self.assertEqual(specs["runtime_probe"].argv, ("npm", "run", "test:e2e"))
        self.assertFalse(specs["runtime_probe"].developer_selectable)
        self.assertTrue(specs["cleanup"].always_run)
        self.assertIn("runtime_probe", self.policy.prompt_context()["stage_capabilities"])
        # The implementation verification suite keeps browser_e2e where the closure suite has runtime_probe.
        self.assertIn("browser_e2e", build_verification_stage_policy(project=self.project).stage_ids)

    def test_browser_policy_order_ownership_and_registry(self) -> None:
        self.policy = build_verification_stage_policy_version(project=self.project, policy_version=BROWSER_STAGE_POLICY_VERSION)
        self.assertEqual(self.policy.policy_version, BROWSER_STAGE_POLICY_VERSION)
        closure = build_verification_stage_policy_version(project=self.project, policy_version=RUNTIME_CLOSURE_STAGE_POLICY_VERSION).stage_ids
        self.assertEqual(
            self.policy.stage_ids, (*closure[:-2], "repository_e2e", "runtime_probe", "browser_capture", "cleanup")
        )
        self.assertEqual(self.policy.owner_for_stage("repository_e2e"), "harness_global")
        self.assertEqual(self.policy.owner_for_stage("browser_capture"), "harness_global")
        self.assertNotIn("browser_capture", self.project.verification_stage_ids)  # catalog untouched
        specs = {spec.stage_id: spec for spec in resolve_verification_stage_specs(self.policy)}
        self.assertEqual(specs["browser_capture"].argv, ("npm", "run", "test:e2e"))
        self.assertFalse(specs["browser_capture"].developer_selectable)
        self.assertEqual(specs["browser_capture"].report_kind, "playwright")
        self.assertIn("browser_capture", self.policy.prompt_context()["stage_capabilities"])

    def test_verification_prompt_context_states_active_stage_capabilities(self) -> None:
        context = build_verification_stage_policy(project=self.project).prompt_context()
        self.assertEqual(set(context["stage_capabilities"]), set(context["stage_ids"]))
        self.assertIn("no DOM", context["stage_capabilities"]["unit"])
