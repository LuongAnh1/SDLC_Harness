"""Đọc thông tin pull request trên GitHub để kiểm tra workspace khi dọn run."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Callable

from ..core.errors import HarnessError

GhRunner = Callable[[list[str], Path], str]


class GitHubPullRequestReader:
    """Đọc identity và lifecycle của pull request mà không thay đổi GitHub."""

    def __init__(self, gh_runner: GhRunner | None = None):
        self._gh_runner = gh_runner or _run_gh

    def read(
        self,
        *,
        target_path: Path,
        repository: str,
        pr_number: int,
        run_id: str,
        error_code: str = "workspace_adoption_failed",
    ) -> dict[str, object]:
        """Trả thông tin branch, base và merge cần để kiểm tra workspace."""

        try:
            return _json_object(
                self._gh_runner(
                    [
                        "pr",
                        "view",
                        str(pr_number),
                        "--repo",
                        repository,
                        "--json",
                        (
                            "number,url,state,isDraft,headRefName,headRefOid,"
                            "baseRefName,baseRefOid,mergedAt,mergeCommit"
                        ),
                    ],
                    target_path,
                ),
                run_id=run_id,
            )
        except HarnessError as exc:
            raise HarnessError(
                error_code,
                f"Cannot read GitHub pull request identity: {exc.message}",
                run_id=run_id,
            ) from exc


class GitHubPublishError(HarnessError):
    """Lỗi GitHub kèm kết quả từng phần nếu có."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        run_id: str,
        partial_result: dict[str, object] | None = None,
    ):
        super().__init__(error_code, message, run_id=run_id)
        self.partial_result = dict(partial_result or {})


def github_repository_from_remote(remote: str) -> str:
    """Đổi HTTPS/SSH GitHub remote thành `owner/repo`."""

    value = remote.strip().rstrip("/")
    patterns = (
        r"^https://github\.com/(?P<slug>[^/]+/[^/]+?)(?:\.git)?$",
        r"^git@github\.com:(?P<slug>[^/]+/[^/]+?)(?:\.git)?$",
        r"^ssh://git@github\.com/(?P<slug>[^/]+/[^/]+?)(?:\.git)?$",
    )
    for pattern in patterns:
        match = re.match(pattern, value, flags=re.IGNORECASE)
        if match:
            return match.group("slug")
    raise HarnessError("github_repository_invalid", f"Unsupported GitHub remote: {remote}")


def _run_gh(args: list[str], cwd: Path) -> str:
    try:
        completed = subprocess.run(
            ["gh", *args],
            cwd=str(cwd),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        stderr = getattr(exc, "stderr", "") or ""
        raise HarnessError("github_cli_failed", _trim_error(str(stderr) or str(exc))) from exc
    return completed.stdout.strip()


def _json_object(raw: str, *, run_id: str) -> dict[str, object]:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise GitHubPublishError("github_cli_invalid_json", "GitHub CLI returned invalid JSON.", run_id=run_id) from exc
    if not isinstance(value, dict):
        raise GitHubPublishError("github_cli_invalid_json", "GitHub CLI did not return a JSON object.", run_id=run_id)
    return value


def _trim_error(message: str) -> str:
    return " ".join(message.split())[:500]
