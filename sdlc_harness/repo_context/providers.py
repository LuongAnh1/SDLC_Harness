"""Lần theo import TypeScript và các lần xuất lại tên để tìm file trong worktree.

Plan cần biết file nào thực sự định nghĩa một tên được nhập qua package hoặc module trung gian.
Khi khóa test, Harness chỉ lần theo các import tương đối có đường dẫn viết trực tiếp.

    `_resolve_specifier` → `_package_entry` hoặc `_resolve_file` để tìm module
    `_defining_file` → lần theo các lần xuất lại tên → file định nghĩa
    `relative_import_closure` → tập file phụ thuộc có mặt trong bản chụp"""

from __future__ import annotations

import json
from pathlib import Path
import posixpath
import re
from collections.abc import Callable

from .manifests import package_workspaces

_SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_IMPORT = re.compile(r"""\bimport\s+(?!\()([^;"']*?)\s*from\s*["']([^"']+)["']""")
_REEXPORT = re.compile(r"""\bexport\s+(?:type\s+)?(\*(?:\s+as\s+\w+)?|\{[^}]*\})\s*from\s*["']([^"']+)["']""")
_LITERAL_IMPORT = re.compile(r"""\b(?:import(?:\s*\(\s*|\s+(?=["']))|require\s*\(\s*)["']([^"'\r\n]+)["']""")
_IMPORT_TOKENS = {"from_import": _IMPORT, "reexport": _REEXPORT, "literal_import": _LITERAL_IMPORT}
_MODULE_TOKEN = re.compile(
    "|".join(f"(?P<{kind}>{pattern.pattern})" for kind, pattern in _IMPORT_TOKENS.items())
    + r"""|//[^\r\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|\x60(?:\\[\s\S]|[^\x60\\])*\x60"""
)
_MAX_BARREL_DEPTH = 4


def _imported_names(clause: str) -> list[str]:
    """Names an import clause takes from its module: `default`, named originals, or `*` for a namespace."""

    clause = re.sub(r"^type\s+", "", clause.strip())
    names: list[str] = []
    braces = re.search(r"\{([^}]*)\}", clause)
    if braces:
        for item in braces.group(1).split(","):
            original = re.sub(r"^type\s+", "", item.strip()).split(" as ")[0].strip()
            if original:
                names.append(original)
        clause = clause.replace(braces.group(0), "")
    for part in (piece.strip() for piece in clause.split(",")):
        if part.startswith("*"):
            names.append("*")
        elif re.fullmatch(r"[A-Za-z_$][\w$]*", part):
            names.append("default")
    return names


def _workspace_packages(root: Path) -> dict[str, str]:
    """Workspace package name -> manifest directory (repo-relative)."""

    return {
        str(item["name"]): posixpath.dirname(str(item["manifest"]))
        for item in package_workspaces(root)
        if item.get("name") and posixpath.dirname(str(item["manifest"]))
    }


def relative_import_closure(
    root: Path, source: str, *, read_text: Callable[[str], str], is_file: Callable[[str], bool],
) -> set[str]:
    """Follow literal local imports in the caller's snapshot, without traversing package imports."""
    pending, seen = [source], set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        if not path.endswith(_SOURCE_SUFFIXES):
            continue
        for token in _MODULE_TOKEN.finditer(read_text(path)):
            pattern = _IMPORT_TOKENS.get(token.lastgroup)
            if pattern is None:
                continue
            specifier = pattern.match(token[0]).groups()[-1]
            if not specifier.startswith(("./", "../")):
                continue
            module = _resolve_specifier(root, path, specifier, {}, is_file=is_file)
            if not module:
                raise ValueError(f"Unresolvable relative import in {path}: {specifier}")
            pending.append(module)
    return seen


def _resolve_specifier(
    root: Path, importer: str, specifier: str, packages: dict[str, str], *,
    is_file: Callable[[str], bool] | None = None,
) -> str:
    if specifier.startswith(("./", "../")):
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(importer), specifier))
        return _resolve_file(root, joined, is_file=is_file)
    name, subpath = _split_package(specifier)
    directory = packages.get(name)
    if directory is None:
        return ""
    return _package_entry(root, directory, subpath)


def _split_package(specifier: str) -> tuple[str, str]:
    parts = specifier.split("/")
    count = 2 if specifier.startswith("@") else 1
    return "/".join(parts[:count]), "/".join(parts[count:])


def _package_entry(root: Path, directory: str, subpath: str) -> str:
    try:
        manifest = json.loads((root / directory / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        manifest = {}
    exports = manifest.get("exports")
    key = f"./{subpath}" if subpath else "."
    entry = exports if isinstance(exports, str) and not subpath else None
    if isinstance(exports, dict):
        entry = exports.get(key)
        if isinstance(entry, dict):
            entry = next(
                (entry[condition] for condition in ("types", "import", "default", "require") if isinstance(entry.get(condition), str)),
                None,
            )
    if not isinstance(entry, str) and not subpath:
        entry = next((manifest[field] for field in ("types", "main") if isinstance(manifest.get(field), str)), "src/index")
    if not isinstance(entry, str):
        entry = subpath
    return _resolve_file(root, posixpath.normpath(posixpath.join(directory, entry)))


def _resolve_file(root: Path, joined: str, *, is_file: Callable[[str], bool] | None = None) -> str:
    """The worktree file a module path names (TypeScript may import `./x.js` for `./x.ts`)."""

    if joined.startswith("../") or joined == "..":
        return ""
    stem = next((joined[: -len(suffix)] for suffix in _SOURCE_SUFFIXES if joined.endswith(suffix)), joined)
    for candidate in (
        joined,
        *(f"{stem}{suffix}" for suffix in _SOURCE_SUFFIXES),
        *(f"{joined}/index{suffix}" for suffix in _SOURCE_SUFFIXES),
    ):
        exists = is_file(candidate) if is_file is not None else (root / candidate).is_file()
        if exists:
            return candidate
    return ""


def _defining_file(root: Path, module: str, name: str, *, depth: int) -> str:
    """The file that defines `name`, following the module's re-exports; ``""`` when none is found."""

    if name == "*" or depth > _MAX_BARREL_DEPTH:
        return module if name == "*" else ""
    text = (root / module).read_text(encoding="utf-8", errors="replace")
    if _defines(text, name):
        return module
    for exported, specifier in _REEXPORT.findall(text):
        if not specifier.startswith(("./", "../")):
            continue
        if exported.startswith("*"):
            if " as " in exported:
                continue
            wanted = name
        else:
            wanted = ""
            for item in exported.strip("{}").split(","):
                original, _, alias = re.sub(r"^type\s+", "", item.strip()).partition(" as ")
                if (alias.strip() or original.strip()) == name:
                    wanted = original.strip()
                    break
            if not wanted:
                continue
        target = _resolve_file(root, posixpath.normpath(posixpath.join(posixpath.dirname(module), specifier)))
        if target:
            found = _defining_file(root, target, wanted, depth=depth + 1)
            # A named re-export names its source even when the definition itself is not recognised there.
            if found or not exported.startswith("*"):
                return found or target
    return ""


def _defines(text: str, name: str) -> bool:
    if name == "default":
        return re.search(r"\bexport\s+default\b", text) is not None
    declared = re.search(
        rf"\bexport\s+(?:declare\s+)?(?:default\s+)?(?:async\s+)?"
        rf"(?:function\*?|const|let|var|class|interface|type|enum|abstract\s+class)\s+{re.escape(name)}\b",
        text,
    )
    if declared:
        return True
    # A local `export { name }` list (no `from`) exports a name declared in this file.
    for match in re.finditer(r"\bexport\s+(?:type\s+)?\{([^}]*)\}(?!\s*from)", text):
        for item in match.group(1).split(","):
            original, _, alias = re.sub(r"^type\s+", "", item.strip()).partition(" as ")
            if (alias.strip() or original.strip()) == name:
                return True
    return False
