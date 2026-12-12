"""Khóa JSON contract của lệnh nhận nuôi workspace legacy."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sdlc_harness.cli import main as cli_main
from sdlc_harness.profiles import build_profile_snapshot
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.profiles import CURRENT_CONTRACT_PINS


class WorkspaceAdoptionCliTests(unittest.TestCase):
    def test_cli_refuses_h_api_workspace_adoption_as_json(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        runtime_root = Path(temp_dir.name) / ".runtime"
        run_id = "run_20261013_160421_f661babf"
        RuntimeStore(repo_root=repo_root, runtime_root=runtime_root).write_state(
            {
                "run_id": run_id,
                **CURRENT_CONTRACT_PINS,
                "profile_snapshot": build_profile_snapshot(
                    project_profile_id="typescript_fullstack_v1",
                    target_remote="https://github.com/example/target.git",
                    target_base_branch="main",
                ).to_dict(),
            }
        )
        stdout = io.StringIO()
        with patch("sdlc_harness.application.service.WorkspaceAdoptionWorkflow") as workflow_type:
            with contextlib.redirect_stdout(stdout):
                exit_code = cli_main(
                    [
                        "adopt-run-workspace",
                        "--run-id",
                        run_id,
                        "--runtime-root",
                        str(runtime_root),
                    ]
                )

        self.assertEqual(exit_code, 1)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["run_id"], run_id)
        self.assertEqual(payload["error_code"], "h_api_run_retired")
        workflow_type.assert_not_called()


if __name__ == "__main__":
    unittest.main()
