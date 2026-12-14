"""Ghép kịch bản với AC và chuyển kết quả Playwright thành bằng chứng cho QA.

Các nhóm QA cần biết hành vi phải quan sát. Reviewer cần truy ngược từ mỗi bước
về spec, ảnh hoặc trace tương ứng để chấm từng AC.

    `build_scenarios` → nhóm kịch bản và phạm vi cần kiểm
    Báo cáo Playwright → `build_evidence` → `review_steps` và `evidence_markdown`

Bằng chứng giữ thông tin của lần chạy và các attachment đọc được. Reviewer quyết
định hành vi đã đạt, cần sửa hay còn thiếu bằng chứng."""

from __future__ import annotations

import base64
import functools
import json
import logging
from collections.abc import Mapping
from pathlib import Path
import re
import shutil
import zipfile

from ....agents.design.trace import groups, scenarios, units as design_units
from ....agents.execution.qa_packets import JOURNEY

def evidence_text(view, root):
    """A readable listing of a reviewer's evidence view: one line per step with its API calls and attachments.

    `view` is the reviewer's slice ({SC: {"tests": [{"steps": [...]}, ...]}}) whose attachment paths are relative
    to `root` (H). The JSON stays the authority; this text only spares the reviewer from scripting the JSON.
    """

    lines = ["# QA evidence (readable view of the review evidence JSON)", ""]
    for sc, item in view.items():
        lines += [f"## {sc}", ""]
        for test in item.get("tests", []):
            lines.append(f"### {test.get('id', '')} {test.get('title', '')}".rstrip())
            for step in test.get("steps", []):
                refs = ",".join(step.get("refs", [])) or "-"
                lines.append(f"- {step.get('id')} [{refs}] {step.get('layer')} {step.get('status')}: "
                             f"{step.get('title', '')}")
                if step.get("frames"):
                    lines.append(f"  - frames during the step ({len(step['frames'])}): " + ", ".join(step["frames"]))
                attachments = step.get("attachments", {})
                for kind, ref in sorted(attachments.items()):
                    if kind == "response":
                        try:
                            calls = json.loads((root / ref).read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            calls = None
                        for call in calls if isinstance(calls, list) else [calls] if isinstance(calls, dict) else []:
                            lines.append(f"  - API {call.get('method')} {call.get('url')} -> {call.get('status')}")
                    lines.append(f"  - {kind}: {ref}")
            lines.append("")
    return "\n".join(lines) + "\n"


# Database kinds in the Designer Kind vocabulary.
DATABASE_KINDS = frozenset({"data", "query", "migration", "seed"})

_STEP = re.compile(r"^\[([^\]]*)\] (web|api|data) · (\S.*)$")
_ATTACHMENTS = {
    "web": {"screenshot": ("image/png", ".png"), "aria": ("text/plain", ".txt"), "url": ("text/plain", ".txt")},
    "api": {"response": ("application/json", ".json")},
    "data": {"rows": ("application/json", ".json")},
}
_UX_ATTACHMENTS = {"axe": ("application/json", ".json"), "screenshot-phone": ("image/png", ".png"),
                   "aria-phone": ("text/plain", ".txt"), "axe-phone": ("application/json", ".json")}
_DIAGNOSTICS = {"trace": ("application/zip", ".zip"), "screenshot": ("image/png", ".png"),
                "error-context": ("text/markdown", ".md")}


MAX_FRAMES = 8


@functools.cache
def _pillow():
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        logging.getLogger(__name__).warning("Pillow is not installed: QA evidence images are not labeled with their step")
        return None
    return Image, ImageDraw, ImageFont


def label_image(path: Path, label: str) -> bool:
    """Print `label` in a bar above the image at `path`, in place (owner 2026-11-30: r4 epoch 4 reviewer g2 opened
    nine screenshots in one call and gave SC-4's draft page the comment form of an SC-6 published page; a label inside
    the image cannot drift from it). Needs Pillow (the optional `qa` extra); without it, or for an unreadable image,
    the image stays as it was and False is returned."""

    if _pillow() is None:
        return False
    Image, ImageDraw, ImageFont = _pillow()
    try:
        with Image.open(path) as image:
            image_format = image.format or "PNG"
            source = image.convert("RGB")
        try:
            font = ImageFont.load_default(size=max(14, source.width // 50))
        except TypeError:  # Pillow < 10.1 has one fixed-size default font
            font = ImageFont.load_default()
        left, top, right, bottom = ImageDraw.Draw(source).textbbox((0, 0), label, font=font)
        pad = max(6, (bottom - top) // 3)
        bar = bottom - top + 2 * pad
        labeled = Image.new("RGB", (max(source.width, right - left + 2 * pad), source.height + bar), (24, 24, 24))
        labeled.paste(source, (0, bar))
        ImageDraw.Draw(labeled).text((pad - left, pad - top), label, fill=(255, 214, 0), font=font)
        labeled.save(path, format=image_format)
    except OSError:
        return False
    return True


def trace_frames(trace: Path, steps, *, directory: Path, relative) -> dict[str, list[str]]:
    """Screencast frames of each web step, cut from the test's Playwright trace (owner 2026-11-29: one screenshot at the
    end of a step does not show the page as a whole).

    `steps` is [(step_id, reporter title, layer)] in reporter order. The test runner's `test.trace` records each
    qaStep's start and end, and the browser traces record `screencast-frame` events on the same monotonic clock, so a
    web step gets the frames inside its window: at most MAX_FRAMES, evenly spaced, always the first and the last.
    Supplementary evidence: an unreadable trace or a title mismatch yields no frames, never a gate issue.
    """

    try:
        with zipfile.ZipFile(trace) as archive:
            names = set(archive.namelist())
            runner = [json.loads(line) for line in archive.read("test.trace").decode("utf-8").splitlines() if line]
            ends = {row["callId"]: row.get("endTime") for row in runner if row.get("type") == "after"}
            windows = [(row.get("title"), row["startTime"], ends.get(row["callId"])) for row in runner
                       if row.get("type") == "before" and row.get("method") == "test.step"
                       and _STEP.fullmatch(str(row.get("title", "")))]
            frames = sorted(
                (row["timestamp"], row["file"])
                for name in names if name.endswith(".trace") and name != "test.trace"
                for row in (json.loads(line) for line in archive.read(name).decode("utf-8").splitlines() if line)
                if row.get("type") == "screencast-frame" and row.get("file") in names
            )
            result = {}
            for index, (step_id, title, layer) in enumerate(steps):
                if layer != "web" or index >= len(windows) or windows[index][0] != title or windows[index][2] is None:
                    continue
                _, start, end = windows[index]
                inside = [file for stamp, file in frames if start <= stamp <= end]
                if len(inside) > MAX_FRAMES:
                    picks = sorted({round(i * (len(inside) - 1) / (MAX_FRAMES - 1)) for i in range(MAX_FRAMES)})
                    inside = [inside[i] for i in picks]
                refs = []
                for number, file in enumerate(inside, 1):
                    target = directory / f"{step_id}-frame-{number}.jpeg"
                    target.write_bytes(archive.read(file))
                    refs.append(relative(target))
                if refs:
                    result[step_id] = refs
            return result
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return {}


def build_scenarios(requirement, design, design_markdown):
    """Return frozen trace slices and deterministic review groups."""
    sc_map = scenarios(requirement)
    paths = {row["scenario"]: row for row in design["scenario_paths"]}
    if not sc_map or set(sc_map) != set(paths):
        raise ValueError("QA0 requires one approved design path per requirement scenario")
    clauses = {row["id"]: row for row in requirement["uc_clauses"]}
    criteria = {row["id"]: row for row in requirement["acceptance_criteria"]}
    units = {row["id"]: row for row in design["units"]}
    decisions = {row["id"]: row for row in (
        *requirement.get("decisions", ()), *design.get("design_decisions", ()),
        *design.get("design_decisions_from_questions", ()),
    )}
    packets = {}
    for sc, entry in sc_map.items():
        if not re.fullmatch(r"SC-[1-9][0-9]*", sc):
            raise ValueError(f"QA0 invalid approved scenario {sc}")
        path = paths[sc]
        acs = [criteria[ac] for ac in path["acs"]]
        path_units = [units[unit] for unit in path["units"]]
        data_units = [unit["id"] for unit in path_units if unit["kind"] in DATABASE_KINDS]
        refs = {ref for item in (*acs, *path_units) for key in ("decided_by", "decision_refs") for ref in item.get(key, ())}
        # ACs this SC does not own but its units also serve: a journey must not contradict them (r4 SQ: a test of
        # AC-7's address suffix used a published title and met AC-8's 422 refusal).
        neighbours = sorted({ac for unit in path_units for ac in unit.get("serves", ())
                             if ac.startswith("AC-") and ac in criteria and ac not in path["acs"]},
                            key=lambda ac: int(ac.split("-")[1]))
        packets[sc] = {
            "clauses": [clauses[clause] for clause in entry["clauses"]], "acs": acs, "units": path_units,
            "endpoints": [branch for branch in design["endpoint_branches"] if sc in branch["scenarios"]],
            "decisions": [item for key, item in decisions.items() if key in refs],
            "required": {ac["id"]: [layer for layer in ("web", "api") if str(ac.get(layer) or "").strip()] for ac in acs},
            "data_required": bool(data_units),
            "data_units": data_units,
            "related_acs": [criteria[ac] for ac in neighbours],
        }
    return packets, groups(design_markdown, sc_map, size=3)


def design_excerpt(design_markdown, unit_ids):
    """The Design sections of the given units only (the whole Design was 81 KB of every r4 QA packet)."""

    blocks = design_units(design_markdown)
    return "\n\n".join(blocks[unit].strip() for unit in unit_ids if unit in blocks)


def _report_specs(suites):
    for suite in suites:
        yield from suite.get("specs", ())
        yield from _report_specs(suite.get("suites", ()))


def _save_attachment(raw, *, kind, formats, root, output, directory, stem, relative):
    types, suffix = formats[kind]
    if raw.get("contentType", "").split(";", 1)[0] != types:
        raise ValueError(f"QA6 invalid content type for {kind}")
    destination = directory / (stem + suffix)
    if raw.get("path"):
        source = (root / raw["path"]).resolve()
        if not source.is_relative_to(output) or not source.is_file():
            raise ValueError(f"QA6 attachment {kind} is missing or outside the QA output directory")
        shutil.copyfile(source, destination)
    elif isinstance(raw.get("body"), str):
        destination.write_bytes(base64.b64decode(raw["body"], validate=True))
    else:
        raise ValueError(f"QA6 attachment {kind} has no content")
    if not destination.stat().st_size:
        raise ValueError(f"QA6 attachment {kind} is empty")
    return relative(destination)


def build_evidence(report, *, exit_code, head, packets, choices, root: Path, output: Path, directory: Path,
                   relative, ux: bool = False):
    """Read explicit qaStep titles and associate their ordinal evidence names with reporter attachments."""
    root, output = root.resolve(), output.resolve()
    if not output.is_relative_to(root):
        raise ValueError("QA6 Playwright output must stay inside H")
    report_root = Path(report["config"]["rootDir"])
    if not report_root.is_absolute():
        report_root = root / report_root
    directory.mkdir(parents=True, exist_ok=True)
    issues = []
    failed_specs = set()
    evidence = {
        sc: {"required": packet["required"], "data_required": packet["data_required"],
             "data_units": packet["data_units"], "choice": choices[sc], "tests": []}
        for sc, packet in packets.items()
    }

    def issue(code, sc, detail):
        issues.append({"code": code, "sc": sc, "detail": detail})

    for error in report.get("errors", ()):
        issue("QA3", None, error.get("message") or "Playwright reported an error outside a test")
    for spec in _report_specs(report["suites"]):
        file = (report_root / spec["file"]).resolve()
        path = file.relative_to(root).as_posix() if file.is_relative_to(root) else ""
        match = JOURNEY.fullmatch(path)
        sc = f"SC-{match[1]}" if match else None
        title = spec["title"]
        if sc not in evidence or not title.startswith(f"{sc} · ") or path != choices[sc]["spec"]:
            issue("QA3", sc, f"Unexpected journey or title in {spec['file']}: {title}")
            continue
        if not spec["tests"]:
            issue("QA3", sc, f"No test project reported {title}")
        for test in spec["tests"]:
            executions = test["results"]
            test_id = f"{sc}-T{len(evidence[sc]['tests']) + 1}"
            if len(executions) != 1 or test["expectedStatus"] != "passed":
                issue("QA3", sc, f"Expected a single execution with passing expectation for {title}")
                continue
            result = executions[0]
            state = result["status"]
            if state != "passed":
                if state in {"failed", "timedOut"}:
                    failed_specs.add(path)
                issue("QA3", sc, f"{title} reported {state}")
            entry = {"id": test_id, "spec": path, "title": title, "project": test.get("projectName"),
                     "status": state, "steps": [], "attachments": {}}
            evidence[sc]["tests"].append(entry)
            attachments = {}
            for raw in result.get("attachments", ()):
                name = raw["name"]
                if name in attachments and name.startswith("qa-"):
                    issue("QA6", sc, f"Duplicate attachment {name}")
                attachments[name] = raw

            def copy(raw, kind, formats, stem, *, ux_step=None):
                try:
                    return _save_attachment(raw, kind=kind, formats=formats, root=root, output=output,
                                            directory=directory, stem=stem, relative=relative)
                except (OSError, ValueError) as exc:
                    if ux_step:
                        issue("UX0", sc, f"{ux_step} could not save {kind}: {exc}")
                    else:
                        issue("QA6", sc, str(exc))
                    return None

            for name, raw in attachments.items():
                diagnostic = "error-context" if str(raw.get("path", "")).endswith("error-context.md") else name
                if diagnostic in _DIAGNOSTICS:
                    ref = copy(raw, diagnostic, _DIAGNOSTICS, f"{test_id}-{diagnostic}")
                    if ref:
                        entry["attachments"][diagnostic] = ref

            for number, step in enumerate(result.get("steps", ()), 1):
                match_step = _STEP.fullmatch(step["title"])
                if not match_step or step.get("steps"):
                    issue("QA7", sc, f"Unrecognized or nested qaStep in {title}: {step['title']}")
                    continue
                refs, layer, label = match_step.groups()
                refs = refs.split(",") if refs else []
                if (not refs and layer != "data") or len(refs) != len(set(refs)) or set(refs) - packets[sc]["required"].keys():
                    issue("QA7", sc, f"Step cites unknown or duplicate ACs: {step['title']}")
                    continue
                if layer == "web" and len(refs) > 1:
                    issue("QA4", sc, f"A web step cites {', '.join(refs)}; give each AC its own web step: {step['title']}")
                    continue
                step_id = f"{test_id}-S{number}"
                captured = {}
                measure_ux = ux and layer == "web"
                formats = _ATTACHMENTS[layer] | _UX_ATTACHMENTS if measure_ux else _ATTACHMENTS[layer]
                for kind in formats:
                    name = f"qa-{number}-{kind}"
                    ux_kind = kind in _UX_ATTACHMENTS
                    if name not in attachments:
                        issue("UX0" if ux_kind else "QA6", sc, f"{step_id} lacks {kind}")
                    else:
                        ref = copy(attachments[name], kind, formats, f"{step_id}-{kind}",
                                   ux_step=step_id if ux_kind else None)
                        if ref:
                            captured[kind] = ref
                measured = {}
                if measure_ux:
                    error = attachments.get(f"qa-{number}-ux-error")
                    if error is not None:
                        try:
                            detail = json.loads(base64.b64decode(error["body"], validate=True))
                        except (KeyError, TypeError, ValueError):
                            detail = "unreadable error attachment"
                        issue("UX0", sc, f"{step_id} ux-error: {detail}")
                    # Keep the small measurements available to dossier builders without resolving artifact refs.
                    measured["axe"] = {}
                    for kind, size in (("url", None), ("axe", "desktop"), ("axe-phone", "phone")):
                        if kind not in captured:
                            continue
                        try:
                            contents = (directory / f"{step_id}-{kind}{formats[kind][1]}").read_text(encoding="utf-8")
                            if size is None:
                                measured["url"] = contents.strip()
                            else:
                                violations = json.loads(contents)["violations"]
                                if not isinstance(violations, list):
                                    raise ValueError("expected a list of violations")
                                measured["axe"][size] = violations
                        except (OSError, KeyError, TypeError, ValueError) as exc:
                            issue("UX0", sc, f"{step_id} could not read {kind}: {exc}")
                entry["steps"].append({"id": step_id, "refs": refs, "layer": layer, "title": label,
                                       "status": "failed" if step.get("error") else "passed", "attachments": captured,
                                       "reporter_title": step["title"], **measured,
                                       **({"error": step["error"]} if step.get("error") else {})})
            trace = directory / f"{test_id}-trace.zip"
            if "trace" in entry["attachments"] and trace.is_file():
                frames = trace_frames(trace, [(row["id"], row.pop("reporter_title"), row["layer"])
                                              for row in entry["steps"]], directory=directory, relative=relative)
                for row in entry["steps"]:
                    if row["id"] in frames:
                        row["frames"] = frames[row["id"]]
            for row in entry["steps"]:
                row.pop("reporter_title", None)

    for sc, item in evidence.items():
        exempt = set(item["choice"]["exempt"])
        if not item["tests"] and item["choice"]["status"] != "not_observable":
            issue("QA3", sc, "No journey ran")
        passed = [step for test in item["tests"] for step in test["steps"] if step["status"] == "passed"]
        covered = {(ac, step["layer"]) for step in passed for ac in step["refs"]}
        for ac, layers in item["required"].items():
            for layer in layers:
                if layer not in exempt and (ac, layer) not in covered:
                    issue("QA4", sc, f"{ac} has no passing {layer} step")
        if item["data_required"] and "data" not in exempt and not any(step["layer"] == "data" for step in passed):
            issue("QA5", sc, "No passing data step")
    if exit_code != (1 if failed_specs else 0):
        issue("QA3", None, f"Playwright exit code {exit_code} disagrees with the reported test results")
    return {"schema": "qa_evidence_v1", "head": head, "status": "failed" if issues else "passed",
            "scenarios": evidence, "issues": issues, "failed_specs": sorted(failed_specs)}


def review_steps(evidence, group):
    return {sc: {step["id"]: step["status"] for test in evidence["scenarios"][sc]["tests"] for step in test["steps"]}
            for sc in group}


def evidence_markdown(evidence: Mapping[str, object], verdicts, flaky):
    lines = ["# QA theo kịch bản", "", f"Commit kiểm chứng **{evidence['head']}**"]
    by_pair = {(row["sc"], row["ac"]): row["verdict"] for row in verdicts}
    for sc, item in evidence["scenarios"].items():
        lines += ["", f"## {sc}"]
        if data_units := item.get("data_units"):
            lines += ["", "Cần bước data vì đường đi của kịch bản có các unit " + ", ".join(data_units) + "."]
        lines += ["", "| AC | Lớp | Bước | Kết quả | Ảnh | Phán quyết |", "| --- | --- | --- | --- | --- | --- |"]
        steps = [step for test in item["tests"] for step in test["steps"]]
        requirements = [(ac, layer) for ac, layers in item["required"].items() for layer in (layers or ["—"])]
        if item["data_required"]:
            requirements.append(("—", "data"))
        for ac, layer in requirements:
            matches = [step for step in steps if step["layer"] == layer and (ac == "—" or ac in step["refs"])]
            for step in matches or [{}]:
                image = step.get("attachments", {}).get("screenshot", "—")
                if image != "—":
                    image = "[Ảnh](<qa/" + "/".join(Path(image).parts[-2:]) + ">)"
                lines.append(f"| {ac} | {layer} | {step.get('id', '—')} | {step.get('status', '—')} | {image} | "
                             f"{by_pair.get((sc, ac), '—')} |")
        if item["choice"]["status"] == "not_observable":
            lines.extend(["", "Không quan sát được · " + item["choice"]["evidence"]])
        if item["choice"]["status"] == "design_deviation":
            lines.extend(["", "Lệch Design, Requirement vẫn đạt (không bắt buộc sửa) · " + item["choice"]["evidence"]])
    if flaky:
        lines.extend(["", "## Chạy lại do flaky", "", *(f"- {', '.join(event['specs'])} · {event['status']}" for event in flaky)])
    return "\n".join(lines) + "\n"
