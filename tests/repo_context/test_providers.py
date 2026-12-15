import json
from pathlib import Path

from sdlc_harness.repo_context.providers import _defining_file, _resolve_specifier, _workspace_packages


def _write(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text, encoding="utf-8")


def _workspace_repo(root: Path) -> None:
    _write(root, "package.json", json.dumps({"name": "repo", "workspaces": ["apps/*", "packages/*"]}))
    _write(root, "packages/db/package.json", json.dumps({"name": "@t/db", "exports": {".": "./src/index.ts"}}))
    _write(
        root,
        "packages/db/src/index.ts",
        'export { default as articleUpdate } from "./article/articleUpdate";\nexport * from "./user";\n',
    )
    _write(root, "packages/db/src/article/articleUpdate.ts", "export default async function articleUpdate() {}\n")
    _write(root, "packages/db/src/user.ts", "export const userGet = () => null;\n")
    _write(root, "apps/api/package.json", json.dumps({"name": "@t/api"}))
    _write(root, "apps/api/src/view/viewer.ts", "export default function viewer() {}\n")
    _write(
        root,
        "apps/api/src/update.ts",
        'import { Request } from "express";\n'
        "import {\n  articleUpdate,\n  type userGet,\n} from \"@t/db\";\n"
        'import viewer from "./view/viewer.js";\n'
        'import "./side-effect";\n',
    )


def test_follows_relative_imports_workspace_entries_and_barrels(tmp_path: Path) -> None:
    _workspace_repo(tmp_path)

    packages = _workspace_packages(tmp_path)
    viewer = _resolve_specifier(tmp_path, "apps/api/src/update.ts", "./view/viewer.js", packages)
    assert _defining_file(tmp_path, viewer, "default", depth=0) == "apps/api/src/view/viewer.ts"
    entry = _resolve_specifier(tmp_path, "apps/api/src/update.ts", "@t/db", packages)
    assert _defining_file(tmp_path, entry, "articleUpdate", depth=0) == "packages/db/src/article/articleUpdate.ts"
    assert _defining_file(tmp_path, entry, "userGet", depth=0) == "packages/db/src/user.ts"


def test_missing_reexport_has_no_defining_file(tmp_path: Path) -> None:
    _write(tmp_path, "src/index.ts", 'export * from "./missing";\n')
    _write(tmp_path, "src/app.ts", 'import { thing } from "./index";\n')

    assert _defining_file(tmp_path, "src/index.ts", "thing", depth=0) == ""
