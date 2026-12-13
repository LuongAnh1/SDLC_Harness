from pathlib import Path
import json

import pytest

from sdlc_harness.workflows import ASSETS
from sdlc_harness.agents.execution.qa_packets import QA_LOCAL
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.workflows.execution.qa import evidence as hoc_qa
from sdlc_harness.workflows.execution.ux import dossier as ux


@pytest.mark.parametrize(("url", "key"), [
    ("http://localhost:4173/#/editor/abc", "editor"),
    ("http://localhost/?preview=1#/article?sort=new", "article"),
    ("http://localhost/#/?filter=1", "home"),
    ("http://localhost/#/", "home"),
    ("http://localhost/", "home"),
    ("http://localhost/editor/abc?filter=1", "editor"),
    ("http://localhost/editor/abc#form", "editor"),
    ("http://localhost/editor/abc#/article/abc", "article"),
    ("http://localhost/editor/abc#/", "home"),
])
def test_page_key(url, key):
    assert ux.page_key(url) == key


def violation(rule, impact, target, *, html="<li>", summary="first failure"):
    return {"id": rule, "impact": impact, "help": rule + " help", "helpUrl": "https://axe.example/" + rule,
            "nodes": [{"target": target, "html": html, "failureSummary": summary}]}


def step(ident, route, desktop=(), phone=(), *, layer="web", attachments=None, **extra):
    return {"id": ident, "layer": layer, "url": "http://localhost/#/" + route,
            "axe": {"desktop": list(desktop), "phone": list(phone)}, "attachments": attachments or {}, **extra}


def evidence(**scenarios):
    return {"scenarios": {sc: {"tests": [{"steps": steps} for steps in tests]} for sc, tests in scenarios.items()}}


def test_axe_groups_visits_and_sizes_by_rule_page_and_selector():
    nested = ["iframe", ["x-host", ["x-inner", "button"]]]
    serious = violation("listitem", "serious", [".errors", "li"])
    moderate = violation("page-has-heading-one", "moderate", ["html"])
    minor = violation("aria-allowed-role", "minor", [".errors"])
    browser = evidence(**{
        "SC-2": [[step("SC-2-T1-S1", "editor/first", [serious, moderate], [minor])],
                 [step("SC-2-T2-S1", "article/first", [serious, violation("contrast", "critical", nested)])]],
        "SC-1": [[step("SC-1-T1-S2", "editor/second", phone=[
            violation("listitem", "critical", [".errors", "li"], html="<li>later", summary="worse failure"),
        ]), step("SC-1-T1-S3", "api", [serious], layer="api")]],
    })
    ax, notes = ux.axe_items(browser)
    assert [(x["id"], x["page"], x["rule"], x["selector"]) for x in ax] == [
        ("AX-1", "article", "contrast", "iframe x-host >> x-inner >> button"),
        ("AX-2", "article", "listitem", ".errors li"),
        ("AX-3", "editor", "listitem", ".errors li"),
    ]
    assert ax[1]["impact"] == "serious" and ax[1]["sizes"] == ["desktop"]
    assert ax[2] == {"id": "AX-3", "rule": "listitem", "impact": "critical", "help": "listitem help",
                     "help_url": "https://axe.example/listitem", "page": "editor", "selector": ".errors li",
                     "sizes": ["desktop", "phone"], "steps": ["SC-1-T1-S2", "SC-2-T1-S1"],
                     "scenarios": ["SC-1", "SC-2"], "html": "<li>", "summary": "first failure"}
    assert [(x["impact"], x["sizes"]) for x in notes] == [("minor", ["phone"]), ("moderate", ["desktop"])]
    assert all("id" not in note for note in notes)
    reordered, _ = ux.axe_items({"scenarios": dict(reversed(list(browser["scenarios"].items())))})
    assert [(x["id"], x["page"], x["rule"], x["selector"]) for x in reordered] == [
        (x["id"], x["page"], x["rule"], x["selector"]) for x in ax
    ]


def test_web_package_matches_the_deepest_containing_directory():
    dirs = ["apps/api", "apps", "apps/web", "apps/web-old", "packages/db"]
    assert ux.web_package(dirs, ["apps/web/src"]) == "apps/web"
    assert ux.web_package(dirs, ["apps/web-old/src"]) == "apps/web-old"
    assert ux.web_package(dirs, ["website/src"]) is None
    assert ux.web_package(["."], ["src"]) == "."
    assert ux.web_package(["."], []) is None


def test_ui_scope_uses_files_and_status_and_includes_styles_in_the_same_directory():
    editor = "apps/web/src/editor/Editor.tsx"
    panel = "apps/web/src/panel.tsx"
    styles = "apps/web/src/editor/editor.module.css"
    scss = "apps/web/src/editor/theme.scss"
    trace = {"units": [
        {"id": "U-4", "status": "modify", "kind": "component", "files": ["apps/api/src/view/articleViewer.ts"]},
        {"id": "U-31", "status": "new", "files": [editor, "apps/web-old/src/ignored.ts"]},
        {"id": "U-32", "status": "modify", "files": [panel, "apps/api/src/article.ts"]},
        {"id": "U-33", "status": "unchanged", "files": ["apps/web/src/home/Home.tsx"]},
    ]}
    files = [editor, styles, scss, "apps/web/src/home/home.css", "apps/web/src/editor/nested/deep.scss"]
    assert ux.ui_scope(trace, "apps/web", files) == {
        "units": {"U-31": [editor], "U-32": [panel]}, "files": sorted([editor, panel, styles, scss]),
    }
    assert ux.ui_scope(trace, None, files) == {"units": {}, "files": []}


def test_styles_and_affected_scenarios_include_shared_files():
    web, api = "apps/web/src", "apps/api/src"
    first, second = f"{web}/Editor.tsx", f"{web}/Profile.tsx"
    shared = f"{web}/styles.css"
    styles = [shared, f"{web}/a.module.css", f"{web}/b.scss"]
    assert ux.style_files([*styles, first, f"{api}/style.css", "apps/web-old/style.css"], "apps/web") == sorted(styles)
    assert ux.style_files(styles, None) == []
    trace = {"units": [{"id": "U-1", "files": [first]}, {"id": "U-2", "files": [second]}], "scenario_paths": [
        {"scenario": "SC-1", "units": ["U-1"]}, {"scenario": "SC-2", "units": ["U-2"]},
        {"scenario": "SC-3", "units": ["U-1", "U-2"]},
    ]}
    scenarios = ["SC-1", "SC-2", "SC-3"]
    assert ux.affected_scenarios([first], trace, scenarios) == ["SC-1", "SC-3"]
    assert ux.affected_scenarios([second], trace, scenarios) == ["SC-2", "SC-3"]
    assert ux.affected_scenarios([shared, second], trace, scenarios) == scenarios
    assert ux.affected_scenarios([], trace, scenarios) == []


def _view_evidence(source, tag, *, kinds=None):
    if kinds is None:
        kinds = {"screenshot": "desktop.png", "screenshot-phone": "phone.png", "aria": "desktop.txt",
                 "aria-phone": "phone.txt", "axe": "desktop.json", "axe-phone": "phone.json"}
    folder = source / "artifacts/long/attachments" / tag
    folder.mkdir(parents=True)
    refs = {}
    for kind, name in kinds.items():
        path = folder / name
        path.write_bytes(f"{tag} {kind}".encode())
        refs[kind] = path.relative_to(source).as_posix()
    return evidence(**{"SC-1": [[step("SC-1-T1-S1", "editor", attachments=refs, refs=["AC-1"],
                                      title=f"{tag} published article shows no draft marker")]]})


def test_ux_view_stages_short_refs_and_replaces_an_old_view(tmp_path):
    source, h = tmp_path / "source", tmp_path / "H"
    h.mkdir()
    before = _view_evidence(source, "before")
    dossier = ux.dossier(before, [], [], {"units": {}}, {})
    ref = ux.ux_view(dossier, source_root=source, h=h, name="review")
    folder = h / QA_LOCAL / "ux/review"
    assert h / ref == folder / "dossier.md"
    markdown = (h / ref).read_text(encoding="utf-8")
    assert markdown.count(f"{QA_LOCAL}/ux/review") == 1 and "artifacts/long/attachments" not in markdown
    refs = dossier["pages"]["editor"]["visits"][0]["attachments"]
    assert len(refs) == 6
    for attachment in refs.values():
        name = Path(attachment).name
        assert f"`{name}`" in markdown and (folder / name).read_bytes() == (source / attachment).read_bytes()
    assert refs["screenshot"].startswith("artifacts/long/attachments/")

    after = _view_evidence(source, "after", kinds={"screenshot": "desktop.png"})
    dossier = ux.dossier(after, [], [], {"units": {}}, {})
    assert ux.ux_view(dossier, source_root=source, h=h, name="review") == ref
    assert {path.name for path in folder.iterdir()} == {"desktop.png", "dossier.md"}
    assert (folder / "desktop.png").read_bytes() == b"after screenshot"


def test_pair_view_keeps_both_sizes_from_both_runs_separate(tmp_path):
    source, h = tmp_path / "source", tmp_path / "H"
    h.mkdir()
    before, after = (_view_evidence(source, phase) for phase in ("before", "after"))
    ref = ux.pair_view(before, after, ["SC-1-T1-S1"], source_root=source, h=h, name="round-1")
    markdown = (h / ref).read_text(encoding="utf-8")
    assert markdown.count(f"{QA_LOCAL}/ux/round-1") == 1 and "artifacts/long/attachments" not in markdown
    assert markdown.count("## SC-1-T1-S1") == 1
    assert "## SC-1-T1-S1\n\n(AC-1) before published article shows no draft marker\n" in markdown
    for name in ("before-desktop.png", "after-desktop.png", "before-phone.png", "after-phone.png"):
        phase, size = name.removesuffix(".png").split("-")
        kind = "screenshot" + ("-phone" if size == "phone" else "")
        assert f"- {phase} {size} `{name}`" in markdown
        assert (h / ref).with_name(name).read_bytes() == f"{phase} {kind}".encode()
    with pytest.raises(ValueError, match="before desktop screenshot for SC-2"):
        ux.pair_view(before, after, ["SC-2-T1-S1"], source_root=source, h=h, name="round-1")
    assert (h / ref).read_text(encoding="utf-8") == markdown


def test_acceptance_pairs_compare_each_available_viewport(tmp_path):
    source, h = tmp_path / "source", tmp_path / "H"
    h.mkdir()
    before, after = (_view_evidence(source, phase) for phase in ("before", "after"))
    _, visit = next(ux._web_steps(after))
    visit["attachments"].pop("screenshot-phone")
    ref = ux.pair_view(before, after, [visit["id"]], source_root=source, h=h, name="round-1", available_only=True)
    markdown = (h / ref).read_text(encoding="utf-8")
    assert "before-desktop.png" in markdown and "after-desktop.png" in markdown
    assert "phone.png" not in markdown


def test_views_refuse_an_escape_from_h_or_from_the_source_root(tmp_path):
    source, h = tmp_path / "source", tmp_path / "H"
    h.mkdir()
    browser = _view_evidence(source, "before")
    dossier = ux.dossier(browser, [], [], {"units": {}}, {})
    with pytest.raises(ValueError, match="inside H"):
        ux.ux_view(dossier, source_root=source, h=h, name="../../outside")
    with pytest.raises(ValueError, match="inside H"):
        ux.pair_view(browser, browser, ["SC-1-T1-S1"], source_root=source, h=h, name=str(tmp_path / "outside"))
    outside = tmp_path / "outside.png"
    outside.touch()
    dossier["pages"]["editor"]["visits"][0]["attachments"]["screenshot"] = "../outside.png"
    with pytest.raises(ValueError, match="outside its source root"):
        ux.ux_view(dossier, source_root=source, h=h, name="review")


def test_ux_view_rejects_a_symlinked_destination(tmp_path):
    source, h, external = (tmp_path / name for name in ("source", "H", "external"))
    external.mkdir()
    root = h / QA_LOCAL
    root.mkdir(parents=True)
    try:
        (root / "ux").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks requires permission on this machine")
    dossier = ux.dossier(_view_evidence(source, "before"), [], [], {"units": {}}, {})
    with pytest.raises(ValueError, match="inside H"):
        ux.ux_view(dossier, source_root=source, h=h, name="review")
    assert list(external.iterdir()) == []


def test_dossier_groups_visits_web_acs_and_scope():
    refs = {"screenshot": "editor.png", "screenshot-phone": "phone.png", "aria": "editor.txt",
            "aria-phone": "phone.txt", "axe": "editor.json", "axe-phone": "phone.json"}
    listitem = violation("listitem", "serious", ["li"])
    browser = evidence(**{
        "SC-1": [[step("SC-1-T1-S1", "editor/edit", [listitem], attachments=refs, refs=["AC-1", "AC-2"],
                       title="saved draft shows its marker"),
                  step("SC-1-T1-S2", "", phone=[violation("heading", "moderate", ["html"])])]],
        "SC-2": [[step("SC-2-T1-S1", "editor/new", phone=[listitem])]],
    })
    scope = {"units": {"U-31": ["Editor.tsx"], "U-32": ["Home.tsx"]}, "files": ["Editor.tsx", "Home.tsx"]}
    ac_web = {"SC-1": {"AC-1": "Save a draft", "AC-2": "Keep the button label"}, "SC-2": {"AC-3": "Show the editor"},
              "SC-3": {"AC-4": "Unused text"}}
    ax, notes = ux.axe_items(browser)
    dossier = ux.dossier(browser, ax, notes, scope, ac_web, {"editor": {"ArticleEditor": "Editor.tsx"}})
    assert dossier["schema"] == "ux_dossier_v1"
    assert dossier["ax"] == ax
    editor, home = (dossier["pages"][key] for key in ("editor", "home"))
    assert editor == {"visits": [
        {"sc": "SC-1", "step": "SC-1-T1-S1", "url": "http://localhost/#/editor/edit", "attachments": refs,
         "title": "saved draft shows its marker", "refs": ["AC-1", "AC-2"]},
        {"sc": "SC-2", "step": "SC-2-T1-S1", "url": "http://localhost/#/editor/new", "attachments": {},
         "title": "", "refs": []},
    ], "ac_web": {sc: ac_web[sc] for sc in ("SC-1", "SC-2")}, "ax": ["AX-1"], "notes": [],
        "units": {"U-31": ["Editor.tsx"]}, "components": {"ArticleEditor": "Editor.tsx"}}
    assert home["notes"] == notes and home["ac_web"] == {"SC-1": ac_web["SC-1"]} and home["units"] == {}
    markdown = ux.dossier_markdown(dossier)
    editor_md, home_md = markdown.split("## home\n")
    assert ("- AX-1 serious listitem `li` (desktop, phone; steps SC-1-T1-S1, SC-2-T1-S1): "
            "listitem help https://axe.example/listitem") in editor_md
    assert ("- moderate heading `html` (phone; steps SC-1-T1-S2): "
            "heading help https://axe.example/heading") in home_md
    assert ("- SC-1 SC-1-T1-S1 (AC-1, AC-2) saved draft shows its marker `http://localhost/#/editor/edit`"
            in editor_md)
    assert "- SC-2 SC-2-T1-S1 `http://localhost/#/editor/new`" in editor_md
    for expected in ["## editor", "SC-1-T1-S1", "`phone.png`", "`editor.txt`", "`phone.txt`",
                     "SC-1 AC-2 Keep the button label", "ArticleEditor `Editor.tsx`", "U-31"]:
        assert expected in markdown
    assert "U-32" not in markdown and "Unused text" not in markdown

    no_components = ux.dossier(browser, ax, notes, scope, ac_web)
    assert no_components["units"] == scope["units"]
    markdown = ux.dossier_markdown(no_components)
    assert markdown.index("U-32") < markdown.index("## editor")
    assert markdown.count("U-31") == markdown.count("U-32") == 1


def test_label_shots_prints_step_tag_and_size(tmp_path, monkeypatch):
    image = pytest.importorskip("PIL.Image")
    draw = pytest.importorskip("PIL.ImageDraw")
    font = pytest.importorskip("PIL.ImageFont")
    monkeypatch.setattr(hoc_qa, "_pillow", lambda: (image, draw, font))
    names = {"screenshot": "desktop.png", "screenshot-phone": "phone.png"}
    for name in names.values():
        image.new("RGB", (240, 40)).save(tmp_path / name)
    seen = []
    original = hoc_qa.label_image

    def label(path, text):
        seen.append((path.name, text))
        return original(path, text)

    monkeypatch.setattr(hoc_qa, "label_image", label)
    browser = evidence(**{"SC-1": [[step("SC-1-T1-S1", "editor", attachments=names),
                                    step("SC-1-T1-S2", "api", layer="api", attachments=names)]]})
    assert ux.label_shots(browser, tmp_path, "before") == 2
    assert seen == [("desktop.png", "SC-1-T1-S1 | before | desktop 1280x720"),
                    ("phone.png", "SC-1-T1-S1 | before | phone 390x844")]
    for name in names.values():
        with image.open(tmp_path / name) as shot:
            assert shot.height > 40


def test_label_shots_without_pillow_leaves_files_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(hoc_qa, "_pillow", lambda: None)
    path = tmp_path / "editor.png"
    path.write_bytes(b"screenshot")
    browser = evidence(**{"SC-1": [[step("SC-1-T1-S1", "editor", attachments={"screenshot": path.name})]]})
    assert ux.label_shots(browser, tmp_path, "after") == 0
    assert path.read_bytes() == b"screenshot"


@pytest.mark.parametrize("version", [None, "4.13.0"])
def test_axe_script_reports_the_install_command_for_missing_or_wrong_version(tmp_path, version):
    tools = tmp_path / "qa-tools"
    if version:
        package = tools / "node_modules" / "axe-core"
        package.mkdir(parents=True)
        (package / "package.json").write_text(f'{{"version": "{version}"}}', encoding="utf-8")
        (package / "axe.min.js").touch()
    with pytest.raises(HarnessError) as error:
        ux.axe_script(tmp_path)
    assert error.value.error_code == "hoc_ux_tools_missing"
    assert str(tools) in str(error.value)
    assert "npm install --save-exact --ignore-scripts axe-core@4.14.0" in str(error.value)


def test_axe_script_returns_the_pinned_script(tmp_path):
    package = tmp_path / "qa-tools" / "node_modules" / "axe-core"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"version": "4.14.0"}', encoding="utf-8")
    script = package / "axe.min.js"
    script.touch()
    assert ux.axe_script(tmp_path) == script


@pytest.mark.parametrize(("package", "wrong_version"), [
    ("chrome-devtools-mcp", False), ("chrome-devtools-mcp", True),
    ("react-devtools-cdt-mcp", False), ("react-devtools-cdt-mcp", True),
    ("modern-web-guidance", False), ("modern-web-guidance", True), (None, False),
])
def test_mcp_tools_require_every_pinned_package(tmp_path, package, wrong_version):
    tools = tmp_path / "qa-tools"
    pins = {
        "chrome-devtools-mcp": ("1.13.0", "entry", "out/Default/gen/src/bin/chrome-devtools-mcp.js"),
        "react-devtools-cdt-mcp": ("0.1.0", "register", "dist/register.js"),
        "modern-web-guidance": ("1.0.0", "guidance", "skills/modern-web-guidance/modern-web.mjs"),
    }
    expected = {}
    for name, (version, key, entry) in pins.items():
        if name == package and not wrong_version:
            continue
        root = tools / "node_modules" / name
        script = root / entry
        script.parent.mkdir(parents=True)
        script.touch()
        (root / "package.json").write_text(json.dumps({"version": "0.0.1" if name == package else version}),
                                           encoding="utf-8")
        expected[key] = script
    if package is None:
        assert ux.mcp_tools(tmp_path) == expected
    else:
        with pytest.raises(HarnessError) as error:
            ux.mcp_tools(tmp_path)
        assert error.value.error_code == "hoc_ux_tools_missing"
        assert str(tools) in str(error.value)
        assert f"npm install --save-exact --ignore-scripts {package}@{pins[package][0]}" in str(error.value)


def test_fixture_gates_all_five_ux_attachments():
    fixture = (ASSETS / "hoc_qa_fixture.ts.txt").read_text(encoding="utf-8")
    call = 'if (process.env.SDLC_QA_UX === "1") await uxShots(journey.page, info, number);'
    assert fixture.index('await attach("url",') < fixture.index(call)
    for kind in ("axe", "screenshot-phone", "aria-phone", "axe-phone", "ux-error"):
        assert f'"{kind}"' in fixture


def _journey(sc, *steps, status="passed"):
    return {sc: {"tests": [{"status": status, "steps": [
        {"id": ident, "refs": refs, "layer": layer, "title": title} for ident, refs, layer, title in steps]}]}}


def test_journey_step_changes_keep_the_step_list_of_green_journeys_only():
    # owner 2026-12-01: ux adapts web assertions but never the qaStep list (id, AC refs, layer, title, order)
    web = ("SC-1-T1-S1", ["AC-1"], "web", "editor shows the error")
    api = ("SC-1-T1-S2", ["AC-2"], "api", "API refuses the save")
    before = {"scenarios": {**_journey("SC-1", web, api), **_journey("SC-2", web)}}
    assert ux.journey_step_changes(before, before) == []
    renamed = {"scenarios": {**_journey("SC-1", (*web[:3], "editor shows a message"), api), **_journey("SC-2", web)}}
    issue, = ux.journey_step_changes(before, renamed)
    assert issue["code"] == "UX5" and issue["sc"] == "SC-1" and "SC-1-T1-S1" in issue["detail"]
    dropped = {"scenarios": {**_journey("SC-1", web), **_journey("SC-2", web)}}
    assert "SC-1-T1-S2" in ux.journey_step_changes(before, dropped)[0]["detail"]
    reordered = {"scenarios": {**_journey("SC-1", api, web), **_journey("SC-2", web)}}
    assert [row["sc"] for row in ux.journey_step_changes(before, reordered)] == ["SC-1"]
    red = {"scenarios": {**_journey("SC-1", web, status="failed"), **_journey("SC-2", web)}}
    assert ux.journey_step_changes(before, red) == []  # a red journey stops early and goes back to ux anyway
