"""Xác định đường dẫn route cho Design và thứ tự đăng ký middleware cho Plan.

Design ghép tiền tố nơi gắn router với đường dẫn viết trực tiếp trong mã nguồn.
Plan lần ngược nơi gắn module để tìm middleware đăng ký sau nó mà không chỉ định đường dẫn.

    `_literal_route_anchors` → `_mount_prefixes` → `_join_route` → `_anchor`
    `after_mount_middleware` → `_relative_import_targets` → `_declaring_module`"""

from __future__ import annotations

import hashlib
from pathlib import Path
import posixpath
import re



# Any receiver (app, router, plugin instance) registering a literal "/..." path is an HTTP route.
_LITERAL_ROUTE = re.compile(
    r"\b[A-Za-z_$][A-Za-z0-9_$]*\.(get|post|put|patch|delete|options|head)"
    r"\s*\(\s*([\"'`])(/[^\"'`\n]*)\2"
)
# A router module mounted under a prefix: `x.use("/p", router)`, `x.route("/p", router)`
# or `x.register(plugin, { prefix: "/p" })`.
_MOUNT_PATH_FIRST = re.compile(
    r"\.(?:use|route)\s*\(\s*([\"'`])(/[^\"'`\n]*)\1\s*,\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*[,)]"
)
_MOUNT_PREFIX_OPTION = re.compile(
    r"\.register\s*\(\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*,\s*\{[^}]*?\bprefix\s*:\s*([\"'`])(/[^\"'`\n]*)\2"
)
# The clause excludes quotes so a side-effect import (`import "./x"`) never swallows the next statement.
_RELATIVE_IMPORT = re.compile(r"import\s+(?:type\s+)?([^;\"'`]*?)\s*from\s*[\"'](\.{1,2}/[^\"']+)[\"']")
_MAX_MOUNT_DEPTH = 8
# Middleware registered without a path (`app.use(handler)`), e.g. Express error handlers.
_PATHLESS_USE = re.compile(r"\.use\s*\(\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*\)")
_RELATIVE_REEXPORT = re.compile(r"export\s*\{([^}]*)\}\s*from\s*[\"'](\.{1,2}/[^\"']+)[\"']")
def _anchor(kind: str, component_id: str, path: str, *, symbol: str = "") -> dict[str, object]:
    canonical = f"{kind}\0{component_id}\0{path}\0{symbol}".encode("utf-8")
    return {
        "anchor_id": "RLA-" + hashlib.sha256(canonical).hexdigest()[:16],
        "kind": kind,
        "component_id": component_id,
        "path": path,
        "symbol": symbol,
        "evidence_source": "bounded_profile_scan",
    }


def _literal_route_anchors(sources: dict[str, str], *, component_id: str) -> list[dict[str, object]]:
    """Route anchors for literal paths, prefixed by every mount of the module that registers them."""

    edges: list[tuple[str, str, str]] = []
    for path, text in sources.items():
        imports = _relative_import_targets(path, text, sources)
        mounts = [(prefix, name) for _, prefix, name in _MOUNT_PATH_FIRST.findall(text)]
        mounts += [(prefix, name) for name, _, prefix in _MOUNT_PREFIX_OPTION.findall(text)]
        for prefix, name in mounts:
            child = imports.get(name)
            if child and child != path:
                edges.append((path, child, prefix))
    prefixes = _mount_prefixes(sources, edges)
    anchors: list[dict[str, object]] = []
    for path, text in sources.items():
        for method, quote, route in _LITERAL_ROUTE.findall(text):
            for prefix in prefixes[path]:
                full = _join_route(prefix, route)[:160]
                anchors.append(_anchor("api_route", component_id, path, symbol=f"{method.upper()} {quote}{full}{quote}"))
    return anchors


def _relative_import_targets(path: str, text: str, sources: dict[str, str]) -> dict[str, str]:
    """Local binding name -> repo path of the relative module it comes from (only modules in ``sources``)."""

    targets: dict[str, str] = {}
    for clause, spec in _RELATIVE_IMPORT.findall(text):
        target = _resolve_relative(path, spec, sources)
        if not target:
            continue
        default, _, named = clause.partition("{")
        names = [default.strip().strip(",").strip()]
        names += [item.strip().partition(" as ")[2].strip() or item.strip() for item in named.rstrip("}").split(",")]
        for name in names:
            name = name.removeprefix("type ").removeprefix("* as ").strip()
            if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", name):
                targets[name] = target
    return targets


def _resolve_relative(path: str, spec: str, sources: dict[str, str]) -> str:
    stem = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
    stem = re.sub(r"\.(?:m?js|cjs)$", "", stem)  # ESM TypeScript imports "./x.js" for "./x.ts"
    return next(
        (
            candidate
            for candidate in (stem, f"{stem}.ts", f"{stem}.tsx", f"{stem}.mts", f"{stem}/index.ts")
            if candidate in sources
        ),
        "",
    )


def after_mount_middleware(
    target_path: Path, *, files: list[str], source_files: list[str]
) -> dict[str, list[dict[str, object]]]:
    """Middleware that the modules mounting each file (up the mount chain) register without a path
    after that mount, such as Express error handlers: they answer what the mounted code passes on."""

    root = target_path.resolve()
    sources = {
        path: (root / path).read_text(encoding="utf-8", errors="replace")
        for path in source_files
        if path.endswith((".ts", ".tsx", ".mts")) and (root / path).is_file()
    }
    imports = {path: _relative_import_targets(path, text, sources) for path, text in sources.items()}
    mounted_by: dict[str, list[tuple[str, int]]] = {}
    for path, text in sources.items():
        for match in _MOUNT_PATH_FIRST.finditer(text):
            child = imports[path].get(match.group(3), "")
            if child and child != path:
                mounted_by.setdefault(child, []).append((path, match.end()))
    result: dict[str, list[dict[str, object]]] = {}
    for start in files:
        found: list[dict[str, object]] = []
        frontier, seen = [start], {start}
        for _ in range(_MAX_MOUNT_DEPTH):
            parents = [item for child in frontier for item in mounted_by.get(child, [])]
            for parent, offset in parents:
                text = sources[parent]
                for use in _PATHLESS_USE.finditer(text, offset):
                    module = imports[parent].get(use.group(1), "")
                    if not module:
                        continue
                    entry = {
                        "registered_by": parent,
                        "line": text.count("\n", 0, use.start()) + 1,
                        "name": use.group(1),
                        "path": _declaring_module(module, use.group(1), sources),
                    }
                    if entry not in found:
                        found.append(entry)
            frontier = [parent for parent, _ in parents if parent not in seen]
            seen.update(frontier)
            if not frontier:
                break
        if found:
            result[start] = found
    return result


def _declaring_module(module: str, name: str, sources: dict[str, str]) -> str:
    """The module behind a barrel's `export { x as name } from "./y"` (one level), else `module`."""

    for clause, spec in _RELATIVE_REEXPORT.findall(sources.get(module, "")):
        for item in clause.split(","):
            local, _, alias = item.strip().partition(" as ")
            if (alias.strip() or local.strip()) == name:
                return _resolve_relative(module, spec, sources) or module
    return module


def _mount_prefixes(files: dict[str, str], edges: list[tuple[str, str, str]]) -> dict[str, tuple[str, ...]]:
    incoming: dict[str, list[tuple[str, str]]] = {}
    for parent, child, prefix in edges:
        incoming.setdefault(child, []).append((parent, prefix))
    resolved: dict[str, tuple[str, ...]] = {}

    def resolve(path: str, seen: frozenset[str]) -> tuple[str, ...]:
        if path in resolved:
            return resolved[path]
        if path not in incoming or path in seen or len(seen) >= _MAX_MOUNT_DEPTH:
            return ("",)
        result = tuple(
            sorted(
                {
                    _join_route(parent_prefix, prefix)
                    for parent, prefix in incoming[path]
                    for parent_prefix in resolve(parent, seen | {path})
                }
            )
        )
        resolved[path] = result
        return result

    return {path: resolve(path, frozenset()) for path in files}


def _join_route(prefix: str, route: str) -> str:
    if prefix in {"", "/"}:
        return route or "/"
    if route in {"", "/"}:
        return prefix.rstrip("/") or "/"
    return f"{prefix.rstrip('/')}/{route.lstrip('/')}"
