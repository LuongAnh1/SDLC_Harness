"""Kiểm GitHub PR reader, publication và điểm nối sang Code Review."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import pytest

from sdlc_harness.core.errors import HarnessError
from sdlc_harness.sync.github import (
    GitHubCodeReviewApprover,
    GitHubCodeReviewPublisher,
    GitHubPullRequestReader,
    GitHubPublishError,
)
from sdlc_harness.workspaces import RunWorkspaceManager
from tests._support import GitRepositoryTemplate


pytestmark = pytest.mark.integration


def _populate_publisher_target(target: Path) -> None:
    source = target / "src" / "main" / "java" / "example"
    source.mkdir(parents=True)
    (source / "Feature.java").write_text("final class InitialFeature {}\n", encoding="utf-8")


class FakeGh:
    """Giả lập `gh pr` nhưng giữ state để kiểm create/update idempotent."""

    def __init__(self) -> None:
        self.pull_request: dict[str, object] | None = None
        self.created = 0
        self.updated = 0

    def __call__(self, args: list[str], cwd: Path) -> str:
        del cwd
        if args[:2] == ["pr", "list"]:
            state = args[args.index("--state") + 1]
            if state == "open" and self.pull_request:
                return json.dumps([self.pull_request])
            return "[]"
        if args[:2] == ["pr", "create"]:
            self.created += 1
            self.pull_request = {
                "number": 1,
                "url": "https://github.com/example/target/pull/1",
                "title": args[args.index("--title") + 1],
                "isDraft": True,
                "headRefName": args[args.index("--head") + 1],
                "baseRefName": args[args.index("--base") + 1],
            }
            return str(self.pull_request["url"])
        if args[:2] == ["pr", "edit"]:
            self.updated += 1
            assert self.pull_request is not None
            self.pull_request["title"] = args[args.index("--title") + 1]
            return ""
        if args[:2] == ["pr", "view"]:
            assert self.pull_request is not None
            return json.dumps(self.pull_request)
        raise AssertionError(f"Unexpected gh command: {args}")


class FakeReadyGh:
    """Giả lập read/ready PR nhưng chặn mọi thao tác merge ngoài contract."""

    def __init__(self) -> None:
        self.pull_request = {
            "number": 7,
            "url": "https://github.com/example/target/pull/7",
            "state": "OPEN",
            "isDraft": True,
            "headRefName": "feature/sdlc-1-implementation",
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "baseRefOid": "b" * 40,
            "mergedAt": None,
            "mergeCommit": None,
        }
        self.ready_calls = 0
        self.commands: list[list[str]] = []

    def __call__(self, args: list[str], cwd: Path) -> str:
        del cwd
        self.commands.append(args)
        if args[:2] == ["pr", "view"]:
            return json.dumps(self.pull_request)
        if args[:2] == ["pr", "ready"]:
            self.ready_calls += 1
            self.pull_request["isDraft"] = False
            return ""
        raise AssertionError(f"Unexpected gh command: {args}")


class GitHubSyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.publisher_template = GitRepositoryTemplate(_populate_publisher_target)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.publisher_template.close()

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        validation_patch = patch.object(RunWorkspaceManager, "_validate_git", autospec=True, return_value=None)
        validation_patch.start()
        self.addCleanup(validation_patch.stop)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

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

        result = GitHubPullRequestReader(gh_runner=fake_gh).read(
            target_path=self.root,
            repository="example/target",
            pr_number=7,
            run_id="run_20261015_120000_a1b2c3d4",
        )

        self.assertEqual(result, expected)
        self.assertEqual(calls[0][0][:3], ["pr", "view", "7"])
        self.assertIn("headRefOid", calls[0][0][-1])
        self.assertIn("mergedAt", calls[0][0][-1])
        self.assertIn("mergeCommit", calls[0][0][-1])
        self.assertEqual(calls[0][1], self.root)

    def test_approver_marks_draft_ready_idempotently_without_merge(self) -> None:
        fake_gh = FakeReadyGh()
        approver = GitHubCodeReviewApprover(gh_runner=fake_gh)
        kwargs = {
            "target_path": self.root,
            "repository": "example/target",
            "pr_number": 7,
            "expected_branch": "feature/sdlc-1-implementation",
            "expected_head_sha": "a" * 40,
            "expected_base_branch": "main",
            "run_id": "run_20261015_120000_a1b2c3d4",
        }

        first = approver.approve(**kwargs)
        second = approver.approve(**kwargs)

        self.assertEqual(first["operation"], "marked_ready")
        self.assertEqual(second["operation"], "already_ready")
        self.assertFalse(first["pull_request"]["isDraft"])
        self.assertEqual(fake_gh.ready_calls, 1)
        self.assertTrue(all(command[:2] in (["pr", "view"], ["pr", "ready"]) for command in fake_gh.commands))
        self.assertFalse(any("merge" in command or "auto-merge" in command for command in fake_gh.commands))

    def test_approver_rejects_pr_identity_or_lifecycle_mismatch_before_ready(self) -> None:
        cases = (
            ("number", 8, "github_pr_identity_mismatch"),
            ("headRefName", "feature/other", "github_pr_identity_mismatch"),
            ("headRefOid", "c" * 40, "github_pr_identity_mismatch"),
            ("baseRefName", "develop", "github_pr_identity_mismatch"),
            ("state", "CLOSED", "github_pr_not_open"),
            ("mergedAt", "2026-10-15T12:00:00Z", "github_pr_not_open"),
        )

        for field, value, error_code in cases:
            with self.subTest(field=field):
                fake_gh = FakeReadyGh()
                fake_gh.pull_request[field] = value
                approver = GitHubCodeReviewApprover(gh_runner=fake_gh)

                with self.assertRaises(HarnessError) as context:
                    approver.approve(
                        target_path=self.root,
                        repository="example/target",
                        pr_number=7,
                        expected_branch="feature/sdlc-1-implementation",
                        expected_head_sha="a" * 40,
                        expected_base_branch="main",
                        run_id="run_20261015_120000_a1b2c3d4",
                    )

                self.assertEqual(context.exception.error_code, error_code)
                self.assertEqual(fake_gh.ready_calls, 0)

    def test_publisher_commits_pushes_and_updates_same_draft_pr(self) -> None:
        target, remote = self._target_with_bare_remote()
        source_path = "src/main/java/example/Feature.java"
        qa_path = "src/test/java/example/FeatureAcceptanceTest.java"
        (target / source_path).write_text("final class Feature {}\n", encoding="utf-8")
        qa_file = target / qa_path
        qa_file.parent.mkdir(parents=True, exist_ok=True)
        qa_file.write_text("final class FeatureAcceptanceTest {}\n", encoding="utf-8")
        body_path = self.root / "pr-body.md"
        body_path.write_text("# Review\n", encoding="utf-8")
        fake_gh = FakeGh()
        publisher = GitHubCodeReviewPublisher(gh_runner=fake_gh)

        first = publisher.publish(
            target_path=target,
            expected_remote=str(remote),
            repository="example/target",
            branch="feature/sdlc-1-implementation",
            base_branch="main",
            issue_key="SDLC-1",
            run_id="run_test_github",
            publication_paths=[source_path, qa_path],
            pr_title="[SDLC-1] Implement approved use case",
            pr_body_path=body_path,
        ).to_dict()
        second = publisher.publish(
            target_path=target,
            expected_remote=str(remote),
            repository="example/target",
            branch="feature/sdlc-1-implementation",
            base_branch="main",
            issue_key="SDLC-1",
            run_id="run_test_github",
            publication_paths=[source_path, qa_path],
            pr_title="[SDLC-1] Implement approved use case",
            pr_body_path=body_path,
        ).to_dict()

        self.assertEqual(first["status"], "published")
        self.assertEqual(first["commit"]["operation"], "created")
        self.assertEqual(second["commit"]["operation"], "reused")
        self.assertEqual(first["commit"]["sha"], second["commit"]["sha"])
        self.assertEqual(fake_gh.created, 1)
        self.assertEqual(fake_gh.updated, 1)
        self.assertEqual(self._git_output(target, "rev-list", "--count", "HEAD"), "2")
        self.assertTrue(self._git_output(remote, "show-ref", "--verify", "refs/heads/feature/sdlc-1-implementation"))

    def test_publisher_blocks_changed_file_outside_manifest(self) -> None:
        target, remote = self._target_with_bare_remote()
        unexpected = target / "notes.txt"
        unexpected.write_text("not owned by the run\n", encoding="utf-8")
        body_path = self.root / "pr-body.md"
        body_path.write_text("# Review\n", encoding="utf-8")

        with self.assertRaises(GitHubPublishError) as context:
            GitHubCodeReviewPublisher(gh_runner=FakeGh()).publish(
                target_path=target,
                expected_remote=str(remote),
                repository="example/target",
                branch="feature/sdlc-1-implementation",
                base_branch="main",
                issue_key="SDLC-1",
                run_id="run_unexpected",
                publication_paths=["src/main/java/example/Feature.java"],
                pr_title="[SDLC-1] Implement approved use case",
                pr_body_path=body_path,
            )

        self.assertEqual(context.exception.error_code, "github_publish_unexpected_changes")
        self.assertEqual(self._git_output(target, "rev-list", "--count", "HEAD"), "1")

    def test_publisher_leaves_evidence_only_paths_uncommitted_and_still_blocks_others(self) -> None:
        target, remote = self._target_with_bare_remote()
        source_path = "src/main/java/example/Feature.java"
        evidence_path = "tests/e2e/sdlc-browser-capture.spec.ts"
        (target / source_path).write_text("final class Feature {}\n", encoding="utf-8")
        (target / evidence_path).parent.mkdir(parents=True, exist_ok=True)
        (target / evidence_path).write_text("// Harness-rendered\n", encoding="utf-8")
        body_path = self.root / "pr-body.md"
        body_path.write_text("# Review\n", encoding="utf-8")
        arguments = {
            "target_path": target,
            "expected_remote": str(remote),
            "repository": "example/target",
            "branch": "feature/sdlc-1-implementation",
            "base_branch": "main",
            "issue_key": "SDLC-1",
            "run_id": "run_evidence_only",
            "publication_paths": [source_path],
            "pr_title": "[SDLC-1] Implement approved use case",
            "pr_body_path": body_path,
        }
        (target / "notes.txt").write_text("not owned by the run\n", encoding="utf-8")

        with self.assertRaises(GitHubPublishError) as context:
            GitHubCodeReviewPublisher(gh_runner=FakeGh()).publish(**arguments, evidence_only_paths=[evidence_path])
        self.assertIn("notes.txt", context.exception.message)
        self.assertNotIn(evidence_path, context.exception.message)

        (target / "notes.txt").unlink()
        result = GitHubCodeReviewPublisher(gh_runner=FakeGh()).publish(
            **arguments, evidence_only_paths=[evidence_path]
        ).to_dict()

        self.assertEqual(result["commit"]["staged_paths"], [source_path])
        self.assertEqual(result["evidence_only_paths"], [evidence_path])
        self.assertEqual(self._git_output(target, "ls-files", "--others", "--exclude-standard"), evidence_path)


    def _target_with_bare_remote(self) -> tuple[Path, Path]:
        topology = self.publisher_template.materialize(self.root, canonical_name="target")
        self._git(topology.canonical, "checkout", "-b", "feature/sdlc-1-implementation")
        return topology.canonical, topology.remote


    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, encoding="utf-8")

    def _git_output(self, cwd: Path, *args: str) -> str:
        completed = subprocess.run(
            ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, encoding="utf-8"
        )
        return completed.stdout.strip()


if __name__ == "__main__":
    unittest.main()
