"""Giữ mặc định unit test độc lập với cấu hình SDLC thật trên máy."""

from __future__ import annotations

import pytest

from tests._support import REPO_ROOT


INTEGRATION_MODULES = {
    "server/test_config_api.py",
    "events/test_events.py",
    "server/test_operations.py",
    "workflows/test_intake.py",
    "server/test_read_api.py",
    "server/test_write_api.py",
}

JOURNEY_MODULES = {
    "sync/test_design_sync.py",
}


@pytest.fixture(autouse=True)
def isolate_live_workflow_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cố định test mặc định ở TypeScript profile, tách khỏi cấu hình máy thật."""

    monkeypatch.setenv("SDLC_PROJECT_PROFILE", "typescript_fullstack_v1")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Phân tầng theo module để fast suite không chạy local infrastructure."""

    tests_root = REPO_ROOT / "tests"
    for item in items:
        if not item.path.is_relative_to(tests_root):
            continue
        module_path = item.path.relative_to(tests_root).as_posix()
        if module_path in INTEGRATION_MODULES:
            item.add_marker(pytest.mark.integration)
        if module_path in JOURNEY_MODULES:
            item.add_marker(pytest.mark.journey)
