"""Kiểm dữ liệu pull request dùng để xác minh workspace."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import pytest

from sdlc_harness.workspaces.github import GitHubPullRequestReader


pytestmark = pytest.mark.integration


class GitHubSyncTest(unittest.TestCase):
    def test_pull_request_reader_requests_full_workspace_identity(self) -> None:
        calls: list[tuple[list[str], Path]] = []
        expected = {
            "number": 7,
            "url": "https://github.com/example/target/pull/7",
            "state": "OPEN",
            "isDraft": True,
            "headRefName": "feature/example",
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "baseRefOid": "b" * 40,
            "mergedAt": None,
            "mergeCommit": None,
        }

        def fake_gh(args: list[str], cwd: Path) -> str:
            calls.append((args, cwd))
            return json.dumps(expected)

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        result = GitHubPullRequestReader(gh_runner=fake_gh).read(
            target_path=root,
            repository="example/target",
            pr_number=7,
            run_id="run_20261015_120000_a1b2c3d4",
        )

        self.assertEqual(result, expected)
        self.assertEqual(calls[0][0][:3], ["pr", "view", "7"])
        self.assertIn("headRefOid", calls[0][0][-1])
        self.assertIn("mergedAt", calls[0][0][-1])
        self.assertIn("mergeCommit", calls[0][0][-1])
        self.assertEqual(calls[0][1], root)


if __name__ == "__main__":
    unittest.main()
