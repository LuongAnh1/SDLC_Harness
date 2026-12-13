"""Kết xuất báo cáo HTML từ ảnh và verdict của công đoạn UX.

`evidence_html` ghép ảnh trước và sau, các hàng finding, kết quả sửa và quyết
định khi reviewer kiểm lại. `_local_evidence` xử lý đường dẫn bằng chứng trong run.

Báo cáo trình bày các kết quả SU đã ghi để owner đọc tại checkpoint cuối."""

from collections import defaultdict
from html import escape
import json
from pathlib import Path
from urllib.parse import quote

from .dossier import _web_steps

_HEADER = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SU UX evidence</title>
<style>
body { color: #182123; background: #f6f8f8; font: 1rem/1.5 system-ui, sans-serif; margin: 0; }
main { max-width: 96rem; margin: auto; padding: 1.5rem; }
section { margin-block: 2rem; }
article { background: #fff; border: 1px solid #cad5d8; padding: 1rem; margin-block: 1rem; }
article h3 { margin-top: 0; }
p, li, code { overflow-wrap: anywhere; }
.shots { display: grid; grid-template-columns: repeat(4, minmax(11rem, 1fr)); gap: 0.75rem; overflow-x: auto; }
figure { margin: 0; }
figcaption { padding-block: 0.35rem; font-weight: 600; }
img { display: block; width: 100%; height: auto; border: 1px solid #cad5d8; box-sizing: border-box; }
</style>
</head>
<body>
<main>
<h1>SU UX evidence</h1>"""


def _local_evidence(root, directory, ref):
    path = (root / ref).resolve()
    if not path.is_relative_to(directory / "ux") or not path.is_file():
        raise ValueError(f"SU evidence is missing or outside the UX directory: {ref}")
    return path


def _comparison_rows(comparisons, root, directory, *, available_only=False):
    visits = {}
    selected = {}
    for row in comparisons:
        for ref in (row["before_ref"], row["after_ref"]):
            if ref not in visits:
                path = _local_evidence(root, directory, ref)
                evidence = json.loads(path.read_text(encoding="utf-8"))
                visits[ref] = {step["id"]: step["attachments"] for _, step in _web_steps(evidence)}
        for step in row["steps"]:
            initial = selected[step][0] if step in selected else visits[row["before_ref"]][step]
            selected[step] = initial, visits[row["after_ref"]][step]
    for step, (before, after) in selected.items():
        yield f'<article><h3>{escape(step)}</h3><div class="shots">'
        for size, key in (("desktop", "screenshot"), ("phone", "screenshot-phone")):
            if available_only and (key not in before or key not in after):
                continue
            for phase, shots in (("Before", before), ("After", after)):
                image = _local_evidence(root, directory, shots[key])
                src = quote(image.relative_to(directory).as_posix())
                caption = f"{phase} {size}"
                yield (f'<figure><figcaption>{caption}</figcaption>'
                       f'<img src="{src}" alt="{escape(step)} — {caption}" loading="lazy"></figure>')
        yield "</div></article>"


def evidence_html(evidence: dict, *, root: Path, directory: Path) -> str:
    directory = directory.resolve()
    fixes, verdicts, machine = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in evidence["fixes"]:
        fixes[row["id"]].append(row)
    for row in evidence["verdicts"]:
        verdicts[row["id"]].append(row)
    for comparison in evidence["comparisons"]:
        current = {_ax_key(item) for item in comparison["ax_after"]}
        for item in comparison["ax_before"]:
            verdict = "still present" if _ax_key(item) in current else "cleared"
            machine[item["id"]].append((comparison["round"], item, verdict))

    head_label, head = ("Acceptance", evidence["acceptance_head"]) if "acceptance_head" in evidence else ("SQ", evidence["sq_head"])
    lines = [_HEADER, f"<p>{head_label} head <code>{escape(head)}</code></p>",
             f"<p>SU head <code>{escape(evidence['head'])}</code></p>", "<section><h2>Findings</h2>"]
    for ident, observations in machine.items():
        lines.append(f"<article><h3>{escape(ident)}</h3>")
        for number, item, verdict in observations:
            location = f"{item['impact']} {item['rule']} on {item['page']} — {item['selector']}"
            lines.extend([f"<p>Round {number} · <strong>Problem</strong> {escape(location)}</p>",
                          f"<p><strong>Proposal</strong> {escape(item['help'])}</p>",
                          f"<p>axe recheck · {verdict}</p>"])
        lines.extend(_fix_rows(fixes[ident]))
        lines.append("</article>")
    for row in evidence["findings"]:
        ident = row["id"]
        lines.extend([f"<article><h3>{escape(ident)}</h3>",
                      f"<p>{escape(row['page'])} · {escape(row['step'])} · {escape(row['shot'])}</p>",
                      f"<p><strong>Problem</strong> {escape(row['problem'])}</p>",
                      f"<p><strong>Proposal</strong> {escape(row['proposal'])}</p>"])
        lines.extend(_fix_rows(fixes[ident]))
        lines.extend(f"<p>{escape(entry['step'])} · {escape(entry['verdict'])} · {escape(entry['evidence'])}</p>"
                     for entry in verdicts[ident])
        lines.append("</article>")
    if not (machine or evidence["findings"]):
        lines.append("<p>No findings.</p>")
    lines.append("</section><section><h2>Before and after</h2>")
    lines.extend(_comparison_rows(evidence["comparisons"], root, directory, available_only="acceptance_head" in evidence))
    lines.append("</section><section><h2>Outside web</h2>")
    lines.extend(_verdict_list([f"{row['page']} · {row['problem']}" for row in evidence["outside_web"]]))
    if suite := evidence.get("acceptance_suite"):
        proof = _local_evidence(root, directory, suite["evidence_ref"])
        ref = quote(proof.relative_to(directory).as_posix())
        lines.extend(["</section><section><h2>Behavior proposals for the owner</h2>",
                      *_verdict_list([f"{row['id']} · {row['page']} · {row['problem']} · {row['proposal']}"
                                     for row in evidence["behavior_findings"]]),
                      "</section><section><h2>Final acceptance suite</h2>",
                      f'<p><a href="{ref}">Evidence</a> · {suite["checks"]["passed"]} checks passed at '
                      f'<code>{escape(suite["head"])}</code></p>'])
    lines.append("</section><section><h2>Test changes</h2>")
    lines.extend(_verdict_list([f"{row['step']} · {row['file']} · {row['verdict']} · {row['evidence']}"
                                for row in evidence["test_changes"]]))
    lines.append("</section><section><h2>Flaky journey reruns</h2>")
    lines.extend(_verdict_list([f"{row['step']} · {', '.join(row['specs'])} · {row['status']} on rerun"
                                for row in evidence.get("flaky_reruns", [])]))
    lines.extend(["</section>", "</main>", "</body>", "</html>", ""])
    return "\n".join(lines)


def _ax_key(item):
    return item["page"], item["rule"], item["selector"]


def _fix_rows(rows):
    for row in rows:
        yield (f"<p>{escape(row['step'])} · {escape(row['status'])} · "
               f"{escape(', '.join(row['files']))} · {escape(row['evidence'])}</p>")


def _verdict_list(values):
    return ["<ul>", *(f"<li>{escape(value)}</li>" for value in values), "</ul>"] if values else ["<p>None.</p>"]
