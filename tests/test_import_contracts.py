"""Kiểm thử public package imports trong Python process sạch."""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path
import subprocess
import sys
import unittest


_LAYERS = (
    ("core",),
    ("profiles",),
    ("storage", "events"),  # Trạng thái phát sự kiện, kho sự kiện dùng khóa của storage.
    ("sources",),
    ("verification",),
    ("workspaces",),
    ("repo_context",),
    ("workers",),
    ("agents",),
    ("workflows",),
    ("application",),
    ("cli",),
    ("sdlc_sync",),
    ("sdlc_server",),
)
_ALLOWED_UPWARD = {
    ("sdlc_harness/core/config.py", "profiles"),
    ("sdlc_harness/core/config_schema.py", "profiles"),
    ("sdlc_harness/core/runtime_config.py", "profiles"),
}


def _imported_modules(tree: ast.Module, package: str):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            if module == "sdlc_harness":
                for alias in node.names:
                    if alias.name != "__version__":
                        yield f"{module}.{alias.name}"
            else:
                yield module


def _is_h_api_module(name: str) -> bool:
    if name in {"llm.opencode", "llm.client", "llm.fake", "workflows.approval", "workflows.phase1", "workflows.phase2",
                "workflows.phase3", "workflows.phase4"} or name.startswith("workflows.phase4_"):
        return True
    package, _, child = name.partition(".")
    if package != "agents":
        return False
    return child.split(".", 1)[0] in {"designer", "developer", "requirements", "validator", "tester"}


class ImportContractTests(unittest.TestCase):
    def test_packages_import_only_lower_layers(self) -> None:
        root = Path(__file__).resolve().parents[1]
        levels = {name: level for level, names in enumerate(_LAYERS) for name in names}
        levels["sdlc_harness"] = -1  # File __init__.py ở gốc engine.
        violations = set()

        for top in ("sdlc_harness", "sdlc_sync", "sdlc_server"):
            for path in (root / top).rglob("*.py"):
                relative = path.relative_to(root)
                parts = relative.with_suffix("").parts
                source = top if top != "sdlc_harness" or parts[1] == "__init__" else parts[1]
                if source not in levels:
                    violations.add(f"{relative.as_posix()} → {source} (chưa xếp tầng)")
                package = ".".join(parts[:-1])
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
                for module in _imported_modules(tree, package):
                    base, _, child = module.partition(".")
                    if base not in {"sdlc_harness", "sdlc_sync", "sdlc_server"}:
                        continue
                    target = child.split(".")[0] if base == "sdlc_harness" and child else base
                    if (relative.as_posix(), target) in _ALLOWED_UPWARD:
                        continue
                    if source not in levels or target not in levels or levels[target] > levels[source]:
                        violations.add(f"{relative.as_posix()} → {target}")

        self.assertFalse(violations, "\n" + "\n".join(sorted(violations)))

    def test_profiles_and_core_public_exports_import_without_order_dependency(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        script = (
            "from sdlc_harness.profiles import get_project_profile; "
            "from sdlc_harness.core import HarnessError; "
            "from sdlc_harness.core.config import Settings, load_settings, repo_root; "
            "assert get_project_profile('typescript_fullstack_v1').profile_id == 'typescript_fullstack_v1'; "
            "assert Settings and HarnessError and load_settings and repo_root"
        )

        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_hoc_entries_do_not_load_h_api(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        probe = (
            "import importlib, sys; importlib.import_module(sys.argv[1]); "
            "print(*sorted(name for name in sys.modules if name.startswith('sdlc_harness.')), sep=chr(10))"
        )
        for module in (
            "requirement.flow", "design.flow", "plan.flow",
            "requirement.workflow", "design.workflow", "plan.workflow", "execution.workflow", "execution.flow", "acceptance.lane",
        ):
            entry = f"sdlc_harness.workflows.{module}"
            with self.subTest(entry=entry):
                result = subprocess.run(
                    [sys.executable, "-c", probe, entry], cwd=repo_root, capture_output=True,
                    text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(result.returncode, 0, f"{entry}: {result.stderr}")
                forbidden = [name for name in result.stdout.splitlines()
                             if _is_h_api_module(name.removeprefix("sdlc_harness."))]
                self.assertFalse(forbidden, f"{entry} loaded H-API: {', '.join(forbidden)}")


if __name__ == "__main__":
    unittest.main()
