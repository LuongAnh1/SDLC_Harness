"""Ghép bằng chứng giao diện theo trang để reviewer UX so sánh trước và sau khi sửa.

Từ journey, ảnh và kết quả axe, workflow cần biết trang nào có vấn đề, bước nào
đã quan sát nó và các unit web nào nằm trong phạm vi sửa.

    `ui_scope` xác định phạm vi → `dossier` gom lần quan sát theo trang
        → `dossier_markdown` và `ux_view` trình bày bằng chứng
    `pair_view` đặt hai lần quan sát cạnh nhau cho lượt kiểm lại

Harness nối ID, đường dẫn và số đo. Reviewer xác định vấn đề thị giác hoặc tương tác
và kết luận từ bằng chứng mới."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from posixpath import dirname
import re
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ....agents.execution.merge_queue import _commit_sha, _git, _paths, _preview_index
from ....agents.execution.qa_packets import QA_LOCAL
from ....agents.execution.ux_packets import in_web_package
from ....core.errors import HarnessError
from ....repo_context.plan_facts import clean_path, package_of
from ..qa import evidence as hoc_qa

AXE_VERSION = "4.14.0"
CHROME_DEVTOOLS_MCP_VERSION = "1.13.0"
REACT_DEVTOOLS_CDT_MCP_VERSION = "0.1.0"
# The CLI behind the owner's modern-web-guidance skill, pinned so a turn never runs `npx -y ...@latest` (owner 2026-12-01).
MODERN_WEB_GUIDANCE_VERSION = "1.0.0"
_IMPACTS = {"minor": 1, "moderate": 2, "serious": 3, "critical": 4}
_SIZES = {"desktop": ("", "1280x720"), "phone": ("-phone", "390x844")}


def axe_script(runtime_root: Path) -> Path:
    return _tool_script(runtime_root, "axe-core", AXE_VERSION, "axe.min.js")


def mcp_tools(runtime_root: Path) -> dict[str, Path]:
    return {
        "entry": _tool_script(runtime_root, "chrome-devtools-mcp", CHROME_DEVTOOLS_MCP_VERSION,
                              "out/Default/gen/src/bin/chrome-devtools-mcp.js"),
        "register": _tool_script(runtime_root, "react-devtools-cdt-mcp", REACT_DEVTOOLS_CDT_MCP_VERSION,
                                 "dist/register.js"),
        "guidance": _tool_script(runtime_root, "modern-web-guidance", MODERN_WEB_GUIDANCE_VERSION,
                                 "skills/modern-web-guidance/modern-web.mjs"),
    }


def _tool_script(runtime_root: Path, name: str, version: str, entry: str) -> Path:
    tools = runtime_root / "qa-tools"
    package = tools / "node_modules" / name
    script = package / entry
    try:
        manifest = json.loads((package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    if isinstance(manifest, dict) and manifest.get("version") == version and script.is_file():
        return script
    raise HarnessError("hoc_ux_tools_missing", f"In {tools}, run `npm install --save-exact --ignore-scripts "
                       f"{name}@{version}`.")


def page_key(url: str) -> str:
    parsed = urlsplit(url)
    route = parsed.fragment.partition("?")[0] if parsed.fragment.startswith("/") else parsed.path
    return route.lstrip("/").partition("/")[0] or "home"


def _web_steps(evidence):
    for sc, scenario in evidence["scenarios"].items():
        for test in scenario["tests"]:
            for step in test["steps"]:
                if step["layer"] == "web":
                    yield sc, step


def _selector(target, separator=" "):
    return separator.join(part if isinstance(part, str) else _selector(part, " >> ") for part in target)


def axe_items(evidence) -> tuple[list[dict], list[dict]]:
    groups = {}
    for sc, step in _web_steps(evidence):
        page = page_key(step.get("url", ""))
        for size in _SIZES:
            for violation in step.get("axe", {}).get(size, []):
                rule, impact = violation["id"], violation["impact"]
                for node in violation["nodes"]:
                    selector = _selector(node["target"])
                    key = (page, rule, selector)
                    if key not in groups:
                        groups[key] = {"rule": rule, "impact": impact, "help": violation["help"],
                                       "help_url": violation["helpUrl"], "page": page, "selector": selector,
                                       "sizes": set(), "steps": set(), "scenarios": set(),
                                       "html": node["html"], "summary": node["failureSummary"]}
                    item = groups[key]
                    if _IMPACTS.get(impact, 0) > _IMPACTS.get(item["impact"], 0):
                        item["impact"] = impact
                    item["sizes"].add(size)
                    item["steps"].add(step["id"])
                    item["scenarios"].add(sc)

    ax, notes = [], []
    for key in sorted(groups):
        item = groups[key]
        item["sizes"] = [size for size in _SIZES if size in item["sizes"]]
        item["steps"] = sorted(item["steps"])
        item["scenarios"] = sorted(item["scenarios"])
        if item["impact"] in {"serious", "critical"}:
            ax.append({"id": f"AX-{len(ax) + 1}", **item})
        else:
            notes.append(item)
    return ax, notes


def web_package(package_dirs, web_roots) -> str | None:
    directories, roots = tuple(package_dirs), tuple(web_roots)
    matched = max((package_of(root, directories) for root in roots), key=len, default="")
    if matched:
        return matched
    return next((directory for directory in directories if roots and directory in {"", "."}), None)


def ui_scope(design_trace, web_package, repo_files) -> dict:
    if web_package is None:
        return {"units": {}, "files": []}
    prefix = "" if web_package in {"", "."} else web_package + "/"
    units = {}
    for unit in design_trace.get("units", []):
        if unit.get("status") in {"new", "modify"}:
            files = sorted({file for file in unit.get("files", []) if file.startswith(prefix)})
            if files:
                units[unit["id"]] = files
    files = {file for unit_files in units.values() for file in unit_files}
    directories = {dirname(file) for file in files}
    files.update(file for file in repo_files if file.endswith((".css", ".scss")) and dirname(file) in directories)
    return {"units": units, "files": sorted(files)}


def style_files(repo_files, web_package) -> list[str]:
    return sorted({file for file in repo_files if file.endswith((".css", ".scss")) and in_web_package(file, web_package)})


def working_changes(root: Path, base: str) -> set[str]:
    """Net changes of a UX round, including uncommitted changes in a verification repair."""
    base = _commit_sha(root, base)
    with _preview_index(root) as env:
        return _paths(_git(root, "diff", "--cached", "--name-only", "-z", "--no-renames", base, "--", env=env).stdout)


def _step_list(scenario) -> list[tuple]:
    return [(item["id"], tuple(item["refs"]), item["layer"], item["title"])
            for test in scenario["tests"] for item in test["steps"]]


def journey_step_changes(before, after) -> list[dict]:
    """UX5: a journey ux adapted keeps its qaStep list (id, AC refs, layer, title, order) (owner 2026-12-01).
    Only green journeys are compared: a red one stops early and goes back to ux anyway."""

    issues = []
    for sc, scenario in after["scenarios"].items():
        if sc not in before["scenarios"] or any(test.get("status") != "passed" for test in scenario["tests"]):
            continue
        old, new = _step_list(before["scenarios"][sc]), _step_list(scenario)
        if old != new:
            gone = [step[0] for step in old if step not in new]
            added = [step[0] for step in new if step not in old]
            issues.append({"code": "UX5", "sc": sc, "detail": f"{sc} journey changed its step list (id, AC refs, "
                           f"layer, title or order); steps no longer there: {', '.join(gone) or 'none'}; new or "
                           f"changed steps: {', '.join(added) or 'none'}"})
    return issues


def affected_scenarios(changed, design_trace, scenarios) -> list[str]:
    changed = set(changed)
    units = {unit["id"]: {clean_path(file) for file in unit["files"]} & changed for unit in design_trace["units"]}
    if changed - set().union(*units.values()):
        return list(scenarios)
    affected = {row["scenario"] for row in design_trace["scenario_paths"] if any(units.get(unit) for unit in row["units"])}
    return [sc for sc in scenarios if sc in affected]


def dossier(evidence, ax, notes, scope, ac_web, components=None) -> dict:
    pages = {}
    for sc, step in _web_steps(evidence):
        url = step.get("url", "")
        page = pages.setdefault(page_key(url), {"visits": [], "ax": [], "notes": [], "ac_web": {}})
        attachments = {kind: ref for kind, ref in step["attachments"].items()
                       if kind in {"screenshot", "screenshot-phone", "aria", "aria-phone", "axe", "axe-phone"}}
        page["visits"].append({"sc": sc, "step": step["id"], "url": url, "attachments": attachments,
                               "title": step.get("title", ""), "refs": step.get("refs", [])})
        if sc in ac_web:
            page["ac_web"][sc] = ac_web[sc]
    for item in ax:
        pages[item["page"]]["ax"].append(item["id"])
    for item in notes:
        pages[item["page"]]["notes"].append(item)

    result = {"schema": "ux_dossier_v1", "ax": ax, "pages": dict(sorted(pages.items()))}
    if components is None:
        result["units"] = scope["units"]
    else:
        for key, page in pages.items():
            page["components"] = components.get(key, {})
            sources = set(page["components"].values())
            page["units"] = {unit: files for unit, files in scope["units"].items() if sources.intersection(files)}
    return result


def _step_text(item):
    # The journey's step title states the page state it reached; test data text alone can read otherwise.
    refs = item.get("refs") or []
    return " ".join(filter(None, [f"({', '.join(refs)})" if refs else "", item.get("title") or ""]))


def _unit_lines(units):
    return [f"- {unit} " + ", ".join(f"`{file}`" for file in files) for unit, files in sorted(units.items())]


def _axe_line(item):
    ident = f"{item['id']} " if "id" in item else ""
    sizes = ", ".join(item["sizes"])
    steps = ", ".join(item["steps"])
    return (f"- {ident}{item['impact']} {item['rule']} `{item['selector']}` "
            f"({sizes}; steps {steps}): {item['help']} {item['help_url']}")


def dossier_markdown(dossier, *, ref_directory: str | None = None) -> str:
    ax_by_id = {item["id"]: item for item in dossier["ax"]}
    lines = ["# UX dossier"]
    if ref_directory is not None:
        lines += ["", f"Attachment paths are relative to `{ref_directory}`."]
    if "units" in dossier:
        lines += ["", "## UI units in scope", "", *_unit_lines(dossier["units"])]
    for key, page in dossier["pages"].items():
        lines += ["", f"## {key}", ""]
        for visit in page["visits"]:
            lines.append(" ".join(filter(None, [f"- {visit['sc']} {visit['step']}", _step_text(visit),
                                                f"`{visit['url']}`"])))
            refs = visit["attachments"]
            for size, (suffix, _) in _SIZES.items():
                attachments = [f"{kind} `{refs[kind + suffix]}`" for kind in ("screenshot", "aria", "axe")
                               if kind + suffix in refs]
                if attachments:
                    lines.append(f"  - {size} " + ", ".join(attachments))
        if page["ax"] or page["notes"]:
            lines += ["", "### Accessibility", ""]
            lines += [_axe_line(ax_by_id[ident]) for ident in page["ax"]]
            lines += [_axe_line(item) for item in page["notes"]]
        if page["ac_web"]:
            lines += ["", "### Web acceptance criteria", ""]
            lines += [f"- {sc} {ac} {text}" for sc, criteria in page["ac_web"].items()
                      for ac, text in criteria.items()]
        if page.get("components"):
            lines += ["", "### Components", ""]
            lines += [f"- {component} `{file}`" for component, file in sorted(page["components"].items())]
        if page.get("units"):
            lines += ["", "### UI units in scope", "", *_unit_lines(page["units"])]
    return "\n".join(lines).rstrip() + "\n"


def _view_directory(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        raise ValueError(f"UX view name must be one directory inside H: {name!r}")
    return Path(QA_LOCAL) / "ux" / name


def _view_attachment(files, source_root, ref, *, prefix="") -> str:
    source = (source_root / ref).resolve()
    if not source.is_relative_to(source_root) or not source.is_file():
        raise ValueError(f"UX attachment is missing or outside its source root: {ref}")
    name = prefix + Path(ref).name
    key = name.casefold()
    if key in files and files[key] != (name, source):
        raise ValueError(f"UX view has more than one attachment named {name}")
    files[key] = (name, source)
    return name


def _write_view(h, directory, files, document, markdown) -> str:
    h = h.resolve(strict=True)
    target = h / directory
    if target.resolve() != target or target.is_symlink() or (target.exists() and not target.is_dir()):
        raise ValueError(f"UX view path must remain inside H as a regular directory: {target}")
    if document.casefold() in files:
        raise ValueError(f"UX view attachment collides with {document}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ux-view-", dir=target.parent) as temporary:
        staged = Path(temporary) / "view"
        staged.mkdir()
        for name, source in files.values():
            shutil.copyfile(source, staged / name)
        (staged / document).write_text(markdown, encoding="utf-8", newline="\n")
        if target.exists():
            shutil.rmtree(target)
        staged.rename(target)
    return (directory / document).as_posix()


def ux_view(dossier, *, source_root: Path, h: Path, name: str) -> str:
    """Stage a dossier and its already labeled evidence under the QA local directory in H."""
    directory, files = _view_directory(name), {}
    source_root = source_root.resolve()
    view = deepcopy(dossier)
    for page in view["pages"].values():
        for visit in page["visits"]:
            visit["attachments"] = {kind: _view_attachment(files, source_root, ref)
                                    for kind, ref in visit["attachments"].items()}
    return _write_view(h, directory, files, "dossier.md", dossier_markdown(view, ref_directory=directory.as_posix()))


def pair_view(before, after, steps, *, source_root: Path, h: Path, name: str, available_only=False) -> str:
    """Stage screenshot pairs from two QA evidence bundles whose images were labeled before staging."""
    directory, files = _view_directory(name), {}
    source_root = source_root.resolve()
    shots = {phase: {step["id"]: step["attachments"] for _, step in _web_steps(evidence)}
             for phase, evidence in (("before", before), ("after", after))}
    titles = {step["id"]: _step_text(step) for _, step in _web_steps(before)}
    lines = ["# UX before and after", "", f"Image paths are relative to `{directory.as_posix()}`."]
    for ident in dict.fromkeys(steps):
        lines += ["", f"## {ident}", ""]
        if titles.get(ident):
            lines += [titles[ident], ""]
        for size, (suffix, _) in _SIZES.items():
            if available_only and any(not visits.get(ident, {}).get("screenshot" + suffix) for visits in shots.values()):
                continue
            for phase, visits in shots.items():
                ref = visits.get(ident, {}).get("screenshot" + suffix)
                if not ref:
                    raise ValueError(f"UX view needs the {phase} {size} screenshot for {ident}")
                image = _view_attachment(files, source_root, ref, prefix=phase + "-")
                lines.append(f"- {phase} {size} `{image}`")
    return _write_view(h, directory, files, "pairs.md", "\n".join(lines) + "\n")


def label_shots(evidence, root: Path, tag: str) -> int:
    labeled = 0
    for _, step in _web_steps(evidence):
        for size, (suffix, dimensions) in _SIZES.items():
            ref = step["attachments"].get("screenshot" + suffix)
            if ref:
                labeled += hoc_qa.label_image(root / ref, f"{step['id']} | {tag} | {size} {dimensions}")
    return labeled
