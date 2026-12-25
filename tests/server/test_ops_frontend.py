"""Kiểm module giao diện ops bằng Node và kiểm allowlist asset của server."""

import shutil
import subprocess

import pytest

from sdlc_server.dashboard.frontend import read_dashboard_asset
from tests._support import REPO_ROOT


def test_ops_javascript_view_models():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable.")
    result = subprocess.run([node, "--test", "tests/server/frontend/ops.test.mjs"], cwd=REPO_ROOT,
                            capture_output=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ops_assets_are_explicit_and_have_the_right_mime():
    body, mime = read_dashboard_asset("/ops")
    assert mime == "text/html; charset=utf-8" and b'type="module"' in body
    for name in ("ops.css", "app.js", "format.js", "labels.js", "overview.js", "runs.js", "run.js", "cost.js", "journal.js", "turns.js", "files.js",
                 "markdown.js", "phases.js", "execution.js", "config.js", "prompts.js", "eval.js", "actions.js", "review.js", "artifact.js"):
        body, mime = read_dashboard_asset("/assets/ops/" + name)
        assert body and mime == ("text/css" if name.endswith(".css") else "text/javascript") + "; charset=utf-8"
    for path in ("/assets/ops/missing.js", "/assets/ops/../dashboard.js", "/assets/ops/index.html"):
        assert read_dashboard_asset(path) is None
