import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const source = name => readFileSync("sdlc_server/dashboard/templates/ops/" + name, "utf8");
const moduleUrl = code => "data:text/javascript;base64," + Buffer.from(code).toString("base64");
const formatUrl = moduleUrl(source("format.js"));
const { cadence, html, metered, number, shortage, sourceLabel, table, href, journalSummary } = await import(formatUrl);
const { cost, costSections } = await import(moduleUrl(source("cost.js").replace('"./format.js"', JSON.stringify(formatUrl))));
const { journal, journalState } = await import(moduleUrl(source("journal.js").replace('"./format.js"', JSON.stringify(formatUrl))));

function opsModule(name) {
  return moduleUrl(source(name).replace(/from "\.\/([^"]+)"/g,
    (_, dependency) => "from " + JSON.stringify(dependency === "format.js" ? formatUrl : opsModule(dependency))));
}
const { markdown } = await import(opsModule("markdown.js"));
const { questions } = await import(opsModule("phases.js"));
const { artifact, family, diffLines } = await import(opsModule("artifact.js"));
const { lockBadge } = await import(formatUrl);
const { comparisonPanel, criterionText, evalList, evalTab } = await import(opsModule("eval.js"));

function evalCard(id, versioned) {
  const measured = value => ({ status: "measured", value, detail: "Nguồn <file>" });
  return { run_id: id, status: "<state>", versioned, criteria: {
    ac_pass: measured({ passed: 18, total: 20, rate: 0.9, failed: ["<AC-1>"], checks_total: 25, checks_passed: 22 }),
    existing_tests_broken: { status: "no_source", value: null, detail: "Chưa có nguồn" },
    ambiguity: measured({ questions: 23, owner_written: 0, recommended: 21, unanswered: 2 }),
    cost: measured({ minutes: 2.5, total_tokens: 10000, by_model: { "<model>": { minutes: 2.5, total_tokens: 10000 } } }),
    g15_blocked: measured({ count: 0 }), owner_interventions: measured({ count: 26, codes: { "<resume>": 26 } }),
  }, diagnostics: { requirement: null, design: null, plan: null, execution: null } };
}

test("renders measured Eval scores, unavailable reasons and versioned selections", () => {
  const card = evalCard("first", true), old = evalCard("old", false);
  old.criteria.ac_pass = { status: "not_scored", value: null, detail: "Không chấm <AC>" };
  old.criteria.ambiguity = { status: "pending", value: null, detail: "Chưa có câu hỏi" };
  const body = String(evalList([card, old], ["first", "old"]));
  for (const expected of ["18/20 AC (90%)", "0 lệnh", "2,5 phút · 10.000 token", "26 lần",
    "23 câu · owner viết 0 · chọn đề xuất 21 · chưa trả lời 2", 'title="Chưa có nguồn">Chưa có nguồn đo',
    'title="Không chấm &lt;AC&gt;">Không chấm', 'title="Chưa có câu hỏi">Chưa có kết quả', "&lt;state&gt;",
    "#/runs/old/eval", "Không rõ phiên bản"]) assert.ok(body.includes(expected), expected);
  assert.match(body, /aria-label="So sánh first"\s+checked>/);
  assert.match(body, /aria-label="So sánh old"\s+disabled\s*>/);
  assert.equal(String(criterionText("ac_pass", old.criteria.ac_pass)), '<span title="Không chấm &lt;AC&gt;">Không chấm</span>');
  assert.equal(criterionText("cost", { status: "measured", value: { minutes: 0, total_tokens: 5, unmetered_turns: 2 } }),
    "— phút · 5 token");
});

test("shows common phases, counted factors, notes and model costs alongside Eval scores", () => {
  const runs = [evalCard("a", true), evalCard("b", true)];
  const factor = { kind: "harness", name: "commit", phases: ["plan"], values: { a: "abc", b: "def+dirty" } };
  const result = { phases: ["plan"], runs, factors: [factor], single_factor: true, notes: [
    { kind: "prompt_source", name: "<draft>", phases: ["plan"], values: { a: { source: "default" }, b: { source: "custom", version: 1 } } }] };
  const body = String(comparisonPanel(result));
  for (const expected of ["So một yếu tố: harness commit", "Yếu tố khác nhau", "def+dirty", "Khác biệt không tính",
    "Nguồn hoặc phiên bản prompt", "&lt;draft&gt;", "custom", "Bảng điểm cạnh nhau", "&lt;model&gt;", "2,5 phút · 10.000 token"])
    assert.ok(body.includes(expected), expected);
  assert.match(String(comparisonPanel({ ...result, factors: [] })), /Các run cùng phiên bản/);
  assert.match(String(comparisonPanel({ ...result, factors: [factor, { ...factor, kind: "model", name: "effort" }],
    single_factor: false })), /Khác 2 yếu tố: không phải so một yếu tố/);
});

test("shows failed ACs, intervention codes and explicitly missing phase diagnostics", () => {
  const body = String(evalTab(evalCard("a", true)));
  for (const expected of ["&lt;AC-1&gt;", "&lt;resume&gt;", "Nguồn &lt;file&gt;", "Journal đã cất vào audit khi restart không tính."])
    assert.ok(body.includes(expected), expected);
  assert.equal(body.match(/Không có dữ liệu/g).length, 4);
});

test("renders Markdown blocks and escapes untrusted text throughout", () => {
  const source = ["# Title", "###### Sub", "- first", "  1. nested", "- last", "", "> **bold** *italics*",
    "---", "| Text | Link |", "|---|---|", '| <a href="x"> | [x](javascript:bad) |',
    "\x60\x60\x60html", "<script>**literal**</script>", "\x60\x60\x60", "",
    "![x](pic) <img src=x onerror=bad> \x60<code>\x60"].join("\n");
  const rendered = String(markdown(source));
  for (const expected of ["<h1>Title</h1>", "<h6>Sub</h6>", "<ul><li>first<ol><li>nested</li></ol></li>",
    "<blockquote><strong>bold</strong> <em>italics</em>", "<hr>", "<table", "&lt;a href=&quot;x&quot;&gt;",
    "[x](javascript:bad)", "<pre><code>&lt;script&gt;**literal**", "![x](pic)", "&lt;img src=x onerror=bad&gt;",
    "<code>&lt;code&gt;</code>"]) assert.ok(rendered.includes(expected), expected);
  assert.doesNotMatch(rendered, /<(?:a|img|script)\b/);
});

test("groups numbered drafts and revisions and marks only checkpoint approvals", () => {
  assert.equal(family("requirement_markdown_draft_r2.md"), family("requirement_markdown_draft_r1.md"));
  for (const p of ["design_markdown_rev2_a1.md", "design_markdown_rev1_a1.md", "design_markdown_a1.md"])
    assert.equal(family(p), "design_markdown.md");
  assert.equal(String(lockBadge(null)), "");
  assert.match(String(lockBadge({ at: null })), /Đã khóa bởi checkpoint · —/);
});

test("joins answers to question IDs and leaves unanswered rows visible", () => {
  const body = String(questions({ questions: [
    { id: "Q-1", proposed_blocking: false }, { id: "Q-2", question: "<why>", options: [{ key: "b", answer: "<no>" }] }],
    answers: [{ question_id: "Q-2", answer: "resolved", source: "manual", answered_by: "owner" }] }));
  assert.match(body, /Q-1.*?Chưa trả lời.*?Q-2.*?&lt;why&gt;.*?b: &lt;no&gt;.*?resolved.*?manual.*?owner/s);
});

test("distinguishes diff headers, removed and added lines", () => {
  const body = String(diffLines({ diff: "--- a\n+++ b\n@@ -1 +1 @@\n-old\n+<new>", truncated: true }));
  assert.match(body, /diff-header">--- a/);
  assert.match(body, /diff-remove">-old/);
  assert.match(body, /diff-add">\+&lt;new&gt;/);
  assert.match(body, /rút gọn/);
  assert.match(String(diffLines({ identical: true })), /Hai bản giống nhau/);
});

test("compares with the preceding numeric revision and opens Markdown as text on request", async () => {
  const paths = [10, 2, 1].map(n => "artifacts/draft_r" + n + ".md");
  const ctx = { id: "test", base: "/runs/test", params: new URLSearchParams({ path: paths[0], raw: "1" }),
    cached: (_, read) => read(), response: async () => ({ blob: () => new Blob(["# Title"]) }),
    json: async url => {
      if (url.includes("/diff?")) {
        const query = new URL(url, "http://localhost").searchParams;
        assert.equal(query.get("a"), paths[1]);
        assert.equal(query.get("b"), paths[0]);
        return { identical: true };
      }
      return { approved: url.endsWith("/plan") ? { at: null, paths: [paths[0]] } : null };
    } };
  const body = String(await artifact(ctx, { phases: { plan: { artifacts: paths.map(path => ({ path })) } } }));
  assert.match(body, /<pre># Title<\/pre>/);
  assert.match(body, /Hai bản giống nhau[\s\S]*<details data-keep="artifact-body"><summary>Nội dung file<\/summary><pre># Title/);
  assert.equal(typeof ctx.download, "function");
});

test("formats Codex minutes, tokens and missing measurements", () => {
  assert.equal(number(4.567), "4,57");
  assert.equal(number(123456), "123.456");
  assert.equal(number(0), "0");
  assert.equal(number(null), "—");
  assert.equal(shortage({ unmetered_turns: 3 }), "Thiếu số đo · 3 lượt");
  assert.equal(shortage({}), "");
  assert.equal(metered({ unmetered_turns: 138, minutes: 0 }, "minutes"), "—");
  assert.equal(metered({ unmetered_turns: 2, minutes: 90 }, "minutes"), number(90));
  assert.equal(metered({ minutes: 0 }, "minutes"), "0");
});

test("labels prompt sources and polls according to the run header", () => {
  assert.deepEqual(["default", "custom", "unknown"].map(sourceLabel), ["Mặc định", "Bản sửa", "Không rõ phiên bản"]);
  assert.equal(cadence(null), 30000);
  assert.equal(cadence({ run_locked: false }), 30000);
  assert.equal(cadence({ run_locked: true }), 5000);
  assert.equal(cadence({ hoc_call_active: { role: "base" } }), 5000);
});

test("summarizes a journal row on one line", () => {
  assert.equal(journalSummary({ type: "StageFinished", stage: "S1", status: "ok", note: "two\nlines" }),
    "status: ok · note: two lines");
  assert.equal(journalSummary({ version: 1 }), "—");
  assert.ok(journalSummary({ note: "x".repeat(1000) }).length <= 180);
});

test("journal table appends from the filtered cursor and expands the full row", async () => {
  const state = journalState();
  const queries = [];
  const row = { type: "TurnStarted", version: 8, stage: "S1", note: "preview" };
  const ctx = { id: "run_1", base: "/runs/run_1", params: new URLSearchParams({ type: row.type, stage: row.stage }),
    show() {}, check() {},
    async json(url) {
      queries.push(new URL(url, "http://localhost").searchParams);
      return { rows: queries.length === 1 ? [row] : [], truncated: true, next_cursor: 8 };
    },
    async response() { return { text: async () => JSON.stringify({ ...row, note: "<full>" }) }; },
  };
  await journal(ctx, state, false);
  await journal(ctx, state, false);
  state.selected = 0;
  const markup = String(await journal(ctx, state, true));
  assert.deepEqual(queries.map(q => [q.get("cursor"), q.get("stage"), q.get("type")]),
    [["0", "S1", "TurnStarted"], ["8", "S1", "TurnStarted"]]);
  assert.equal(state.rows.length, 1);
  assert.match(markup, /&lt;full&gt;/);
});

test("keeps API text literal in links, cells and nested markup", () => {
  const title = '<img src=x onerror="alert(1)"> & \'';
  const link = html`<a title="${title}">${title}</a>`;
  const markup = String(table(title, [title], [[link], [title]]));
  assert.doesNotMatch(markup, /<img|onerror="alert/);
  assert.match(markup, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt; &amp; &#39;/);
  assert.match(markup, /<td><a title=/);
  const path = "artifacts/a #b?.md";
  const hash = href("run_1", "files", { path });
  assert.equal(new URLSearchParams(hash.split("?")[1]).get("path"), path);
});

test("renders all cost groups and both Phase 4 totals only on a mismatch", () => {
  const total = { turns: 2, minutes: 3, prompt_tokens: 12, cached_input_tokens: 8, completion_tokens: 2,
    reasoning_output_tokens: 1, total_tokens: 14 };
  const data = { total, by_model: { writer: total }, by_model_effort: [{ model: "writer", effort: "max", ...total }],
    by_role: { base: total }, by_phase: { hoc_execution: total }, mismatch: null };
  assert.equal(costSections(data).length, 5);
  const markup = String(cost(data));
  for (const label of ["writer / max", "base", "hoc_execution", "Cached input", "Reasoning"]) assert.ok(markup.includes(label));
  assert.doesNotMatch(markup, /không khớp/);
  data.mismatch = { events: total, metrics: { ...total, total_tokens: 93 } };
  assert.match(String(cost(data)), /không khớp.*?Sự kiện Codex.*?14.*?Báo cáo S6.*?93/s);
});

const { execution } = await import(opsModule("execution.js"));

function executionView(stage, rows, header, selected) {
  const stages = Object.fromEntries(["S0-S2", "S3", "S4", "S5", "SQ", "SA", "SU", "S6"].map(k =>
    [k, { status: "not_started", rows: [], spans: [], documents: [] }]));
  stages[stage] = { status: "started", spans: [{ stage, status: "started" }],
    rows: rows.map((r, i) => ({ line: i + 1, ...r })), documents: [] };
  const params = new URLSearchParams(selected === undefined ? {} : { stage: selected });
  const ctx = { base: "/runs/a", id: "a", params, json: async () => ({ stages, unassigned: [] }), cached: (_, read) => read() };
  return execution(ctx, header).then(String);
}

test("selects the header stage or latest stage with spans and labels interrupted work", async () => {
  let view = await executionView("S5", [], { stage: "S1" });
  assert.match(view, /aria-current="page">S0-S2/);
  assert.match(view, /Stage chưa chạy ở run này/);
  view = await executionView("S5", [], {});
  assert.match(view, /aria-current="page">S5\s*<small>Dừng giữa chừng/);
  for (const header of [{ run_locked: true }, { hoc_call_active: { role: "qa" } }])
    assert.match(await executionView("SQ", [], header), /aria-current="page">SQ\s*<small>Đang chạy/);
  await assert.rejects(executionView("S5", [], {}, "constructor"), /không hợp lệ/);
});

test("joins latest finding results, escapes problems and exposes unmatched events", async () => {
  const rows = [
    { type: "FinalReview", findings: [{ finding_id: "F-1", problem: "<img src=x onerror=bad>", units: ["U-1"] }] },
    ...["red", "green", "coverage"].flatMap(phase => ["superseded", phase + "-last"].map(status =>
      ({ type: "FindingTest", phase, finding_id: "F-1", status, test: "test.ts" }))),
    ...["initial", "resolved"].map(result => ({ type: "FindingDisposition", finding_id: "F-1", result })),
    ...["initial", "verified"].map(verdict => ({ type: "FindingRecheck", finding_id: "F-1", verdict })),
    { type: "FindingDisposition", finding_id: "F-2", result: "new" }, { type: "Delivered", agent_id: "agent-1" },
  ];
  const view = await executionView("S5", rows, {});
  assert.ok(view.includes(["F-1", "U-1", "&lt;img src=x onerror=bad&gt;", "test.ts", "red-last", "green-last", "coverage-last",
    "resolved", "verified"].map(v => "<td>" + v + "</td>").join("")));
  assert.match(view, /<td>F-2<\/td>/);
  assert.doesNotMatch(view, /<img/);
  const other = view.split('data-keep="other-S5"')[1];
  assert.match(other, /<td>13<\/td><td>Delivered<\/td><td>agent-1<\/td>/);
  assert.doesNotMatch(other, /<td>1<\/td><td>FinalReview/);
});

test("shows final SC × AC verdicts of the newest reviewed epoch and pending turns", async () => {
  const review = (qa_epoch, ac, verdict) => ({ type: "QaReview", qa_epoch, verdicts: [{ sc: "SC-1", ac, verdict }] });
  const turn = (type, step) => ({ type, step, qa_epoch: 4, group: ["SC-1"] });
  const view = await executionView("SQ", [
    review(3, "AC-1", "first"), review(3, "AC-2", "kept"), review(2, "AC-3", "old"),
    review(3, "AC-1", "final"), turn("QaTurnStarted", "a"), { ...turn("QaTurnChecked", "a"), status: "ok" },
    turn("QaTurnStarted", "a"), turn("QaTurnStarted", "b"), { type: "MergeStarted" },
  ], {});
  const matrix = view.split('<table aria-label="SC × AC · epoch 3">')[1].split("</table>")[0];
  assert.match(matrix, /AC-1<\/td><td>final/);
  assert.match(matrix, /AC-2<\/td><td>kept/);
  assert.doesNotMatch(matrix, /first|AC-3/);
  assert.equal(view.match(/Chưa có kết quả/g).length, 2);
  assert.match(view.split('data-keep="other-SQ"')[1], /<td>9<\/td><td>MergeStarted/);
});

test("lists reviewer fix requests by finding when they name no failing check", async () => {
  const view = await executionView("S5", [{ type: "FixRequested", route_id: "final-review:base",
    findings: [{ finding_id: "F-1", units: ["U-5", "U-27"], test: "e2e.ts:1", problem: "<b>stale</b>" }] }], {});
  assert.ok(view.includes("<td>final-review:base</td><td>U-5, U-27</td><td>F-1 · e2e.ts:1</td><td>&lt;b&gt;stale&lt;/b&gt;</td>"));
});

const { configContent, configUpdates } = await import(opsModule("config.js"));

test("config renders schema controls, sources, groups and pinned values as escaped text", () => {
  const field = (name, kind, value, extra = {}) => ({ name, kind, value, editable: true, label: "<b>label",
    help: "<b>help", source: "default", ...extra });
  const section = { id: "api", label: "Server", fields: [
    field("PORT", "integer", 80, { minimum: 1, maximum: 100, editable: false, bootstrap: true }),
    field("FLAG", "boolean", true, { source: "os", editable: false }),
    field("MODEL", "enum", "x", { options: ["x", "y"] }),
    field("AUTH", "secret", "private-value", { secret: true, is_set: true }),
    field("PATH", "path", "../repo"), field("TEXT", "string", "hello"),
  ] };
  const sections = [section, { id: "sync", label: "Sync", fields: [] }];
  const f = (name, a, b, differs = false) => ({ name, section: "api", differs, pinned: { requirement: a, design: b },
    pinned_sources: { requirement: "default", design: "default" } });
  const comparison = { known: true, phases: ["requirement", "design"], retired: [],
    fields: [f("PORT", null, null), f("FLAG", false, false, true), f("MODEL", "x", "y", true)] };
  const body = String(configContent(sections, section, "abc", comparison, []));
  for (const part of ['href="#/config?section=sync&amp;run=abc"', "6 trường · 2 khác", "0 trường · 0 khác",
    'name="PORT" disabled type="number"', 'min="1"', 'max="100"', 'type="checkbox" checked', "Đang bật",
    '<select id="config-MODEL"', 'type="password"', "Đã đặt · để trống để giữ nguyên", 'type="text" value="../repo"',
    'type="text" value="hello"', "bootstrap · chỉ đọc", "OS env · đã khóa", "&lt;b&gt;label", "&lt;b&gt;help",
    "Đã ghim: Tắt (mặc định)", "requirement: x (mặc định) · design: y (mặc định)", "Chưa có lúc ghim", "Khác hiện tại"])
    assert.ok(body.includes(part), part);
  assert.doesNotMatch(body, /private-value|<b>/);
  assert.match(String(configContent(sections, section, "abc", { known: false }, [])), /không có cấu hình đã ghim/);
});

test("configUpdates collects changed editable draft values across sections", () => {
  const field = (name, kind, value, editable = true) => ({ name, kind, value, editable, secret: kind === "secret" });
  const sections = [{ fields: [field("bool", "boolean", false), field("count", "integer", 1),
    field("same", "integer", 5), field("empty", "integer", 1), field("locked", "string", "", false)] },
    { fields: [field("text", "string", "old"), field("secret", "secret", "********"), field("absent", "string", "")] }];
  const draft = new Map(Object.entries({ bool: 1, count: "2", same: "5", empty: "", locked: "x", text: " new ", secret: "" }));
  const expected = { bool: true, count: 2, empty: "", text: "new" };
  assert.deepEqual(configUpdates(sections, draft), expected);
  draft.set("secret", "********");
  assert.deepEqual(configUpdates(sections, draft), expected);
  draft.set("secret", "replacement");
  assert.deepEqual(configUpdates(sections, draft), { ...expected, secret: "replacement" });
});

const { promptContent, slotCheck } = await import(opsModule("prompts.js"));

test("prompt page groups phases, marks slots, escapes prompt text and shows version and usage status", () => {
  const prompts = [
    { id: "a.md", phase: "requirement", active: 1, used_by: 3, default_changed: true },
    { id: "b.md", phase: "design", active: null, used_by: 0 },
    { id: "c.md", phase: "plan", active: null, used_by: 2 },
  ];
  const p = { ...prompts[0], placeholders: ["{{A}}"], default_sha256: "abcdef0123456",
    versions: [1, 2, 3, 4].map(n => ({ version: n, sha256: "1234", note: "<b>note", intact: n !== 4,
      same_as_default: n === 2, made_from_old_default: n <= 2, placeholder_errors: n === 3 ? ["Missing {{A}}"] : [] })),
    usage: ["store_version", "current_default", "other"].map((matches, i) =>
      ({ run_id: "run" + i, phase: "requirement", root: "root", source: i ? "default" : "custom", version: 1, matches })) };
  const body = String(promptContent(prompts, p, "1", "<b> {{A}}", "", null));
  assert.match(body, /Requirement[\s\S]+a\.md[\s\S]+Design[\s\S]+b\.md[\s\S]+Plan[\s\S]+c\.md/);
  for (const text of ["v1 · 3 run · Mặc định đã đổi", "Mặc định · 0 run", "Đang dùng", "Giống mặc định",
    "Tạo từ bản mặc định cũ", "Lệch chỗ điền: Missing {{A}}", "File hỏng", "Dùng bản mặc định",
    "Bản v1 trong kho này", "Giống mặc định hiện tại", "Không còn trong kho này", "#/runs/run0/manifest",
    "&lt;b&gt;note", "&lt;b&gt; <mark>{{A}}</mark>", 'id="prompt-form"', 'maxlength="500"'])
    assert.ok(body.includes(text), text);
  assert.doesNotMatch(body, /<b>/);
  assert.ok(!body.includes("Giống mặc định · Tạo từ"), "an exported version is not from an old default");
  for (const n of [1, 3, 4]) assert.ok(body.includes('data-use="' + n + '" disabled'));
  assert.doesNotMatch(body, /data-use="2" disabled/);
  assert.match(body, /data-use="4"[\s\S]+data-use="3"[\s\S]+data-use="2"[\s\S]+data-use="1"/);
  const diff = (a, b) => String(promptContent(prompts, p, "1", b, "default", a));
  assert.match(diff("one\r\ntwo\r\n", "one\ntwo\n"), /Hai bản giống nhau/);
  assert.match(diff("first\n<b>old\nlast", "first\n<b>new\nlast"), /diff-remove">-&lt;b&gt;old[\s\S]+diff-add">\+&lt;b&gt;new/);
});

test("prompt slot check compares sets, ignores lowercase and reports missing and extra names", () => {
  assert.equal(slotCheck("{{A}} {{A}} {{lower}}", ["{{A}}"]), "Chỗ điền: đủ");
  assert.equal(slotCheck("no slots", []), "Chỗ điền: đủ");
  assert.equal(slotCheck("{{EXTRA_2}}", ["{{A}}"]), "Thiếu: {{A}}; Thừa: {{EXTRA_2}}");
});

const { turns } = await import(opsModule("turns.js"));

test("turn detail shows the sent prompt as text, or says the turn kept none", async () => {
  const ctx = turn => ({ id: "r", base: "/runs/r", params: new URLSearchParams("turn=a_1"),
    json: async url => url.endsWith("/hoc/turns") ? { turns: [{ id: "a_1", role: "a", mtime: 0, files: {} }] } : turn });
  const sent = String(await turns(ctx({ id: "a_1", role: "a", files: {}, prompt: "<b>Do it</b>" })));
  assert.ok(sent.includes("<summary>Prompt đã gửi</summary><pre>&lt;b&gt;Do it&lt;/b&gt;</pre>"));
  assert.match(String(await turns(ctx({ id: "a_1", role: "a", files: {} }))), /Lượt này không lưu prompt/);
});

const { actionContent, answerSummary, approvalMatches, shortArguments } = await import(opsModule("actions.js"));
const ownerQuestions = [
  { id: "Q-1", question: "Có <b>nháp</b>?", category: "<scope>", proposed_blocking: true, recommended_option: "A",
    options: [{ key: "A", answer: "Có" }, { key: "B", answer: "<Chưa>" }] },
  { id: "Q-2", recommended_option: "A", options: [{ key: "A", answer: "Có" }] },
  { id: "Q-3", question: "Tên?", options: [] },
  { id: "Q-4", suggested_answer: "Bản nháp", options: [] },
];

test("keeps recommended answers implicit and counts explicit answers and missing IDs", () => {
  const draft = new Map([["choice-Q-1", "B"], ["choice-Q-2", "A"], ["choice-Q-3", ""], ["text-Q-3", "  "]]);
  let summary = answerSummary(ownerQuestions, draft);
  assert.deepEqual({ ...summary.answers }, { "Q-1": "B" });
  assert.deepEqual(summary.missing, ["Q-3"]);
  assert.equal(summary.written, 1);
  assert.equal(summary.recommended, 2);
  draft.set("text-Q-3", "  Tên mới  ");
  summary = answerSummary(ownerQuestions, draft);
  assert.deepEqual({ ...summary.answers }, { "Q-1": "B", "Q-3": "Tên mới" });
  assert.deepEqual(summary.missing, []);
  assert.equal(summary.written, 2);
  assert.equal(summary.recommended, 2);
});

test("requires a typed NFC-equivalent approval in Vietnamese or English", () => {
  for (const value of ["duyệt", "Duyệt", " APPROVE ", "duyệt".normalize("NFD")]) assert.ok(approvalMatches(value));
  for (const value of ["duyet", "ok", "", "duyệt hai"]) assert.equal(approvalMatches(value), false);
});

test("renders escaped owner questions, restores choices and text, and isolates read-only runs", () => {
  const pending = { writable: true, run_id: "r", status: "waiting_requirement_clarification",
    pending_checkpoint: { questions: ownerQuestions }, allowed_next_actions: ["answer_markdown_questions", "continue_run"] };
  assert.doesNotMatch(String(actionContent({ ...pending, writable: false })), /<form|<button/);
  const readonly = String(actionContent({ ...pending, writable: false }));
  assert.match(readonly, /--runtime-root/);
  const draft = new Map();
  let body = String(actionContent(pending, [], draft));
  assert.match(body, /Có &lt;b&gt;nháp&lt;\/b&gt;\?/);
  assert.match(body, /value="A" checked>[\s\S]*đề xuất/);
  assert.match(body, /Cần trả lời: Q-3/);
  assert.match(body, /Gợi ý: Bản nháp/);
  assert.doesNotMatch(body, /id="other-Q-4" value="" checked/);
  draft.set("choice-Q-1", "B");
  draft.set("choice-Q-3", "");
  draft.set("text-Q-3", "<Tên mới>");
  body = String(actionContent(pending, [], draft));
  assert.match(body, /value="B" checked>/);
  assert.match(body, /id="other-Q-3" value="" checked>/);
  assert.match(body, /&lt;Tên mới&gt;<\/textarea>/);
  assert.doesNotMatch(body, /Cần trả lời|class="primary" disabled/);
  assert.match(String(actionContent(pending, [], draft, "resume_execution")), /class="primary" disabled/);
});

test("shows the consequence for each checkpoint and scopes confirmation to its ID", () => {
  for (const [type, consequence] of [
    ["requirement_approval", "Phase 2 Design bắt đầu ngay: Harness gọi Codex thật (Designer và reviewer)."],
    ["design_approval", "Phase 3 Plan bắt đầu ngay: Harness gọi Codex thật (Planner)."],
    ["implementation_plan_review", "Ghim cấu hình Phase 4, đóng băng Requirement, Design, Plan và bắt đầu S0: Harness gọi Codex thật."],
    ["hoc_base_review", "Base được duyệt, Harness chạy tiếp từ S3: gọi Codex thật."],
    ["hoc_execution_review", "Run kết thúc ở hoc_execution_approved, không gọi Codex."],
    ["other", "Harness chạy bước tiếp theo của run."],
  ]) {
    const pending = { writable: true, run_id: "r", allowed_next_actions: ["approve_checkpoint"],
      pending_checkpoint: { type, checkpoint_id: "current", artifact_path: ".runtime/test/runs/r/artifacts/report.md",
        review_projection_ref: "artifacts/review.md", counts: { units: 2 }, review_limit_reached: true } };
    const body = String(actionContent(pending, [], new Map([["confirm-previous", "duyệt"]])));
    assert.ok(body.includes(consequence));
    assert.match(body, /disabled>Duyệt/);
    assert.match(body, /đạt giới hạn vòng review/);
    assert.match(body, /path=artifacts%2Freport.md/);
    assert.match(body, /path=artifacts%2Freview.md/);
    assert.doesNotMatch(String(actionContent(pending, [], new Map([["confirm-current", "approve"]]))), /disabled>Duyệt/);
  }
});

test("shows only permitted short actions and requires a reason and an integer repair limit", () => {
  const pending = { writable: true, run_id: "r", allowed_next_actions: ["adjust_budget", "restart_plan", "rerun_qa"] };
  const draft = new Map([["reason-adjust_budget", "thêm lượt"], ["reason-restart_plan", "  "], ["limit", "1.5"]]);
  const render = () => String(actionContent(pending, [], draft));
  assert.match(render(), /disabled>Gửi adjust_budget/);
  assert.match(render(), /disabled>Gửi restart_plan/);
  assert.doesNotMatch(render(), /data-action="(?:resume_execution|restart_execution|rerun_qa_review|approve_checkpoint|answer_markdown_questions)"/);
  draft.set("limit", "0");
  draft.set("budget_id", "hoc_ux_repairs");
  assert.doesNotMatch(render(), /disabled>Gửi adjust_budget/);
  assert.match(render(), /value="hoc_ux_repairs" selected/);
  const busy = String(actionContent(pending, [{ command: "restart-plan", operation_status: "running", error_code: "<mã>" }],
    draft, "restart-plan"));
  assert.match(busy, /Đang chạy restart-plan/);
  assert.match(busy, />server</);
  assert.match(busy, /&lt;mã&gt;/);
  assert.match(busy, /disabled>Gửi adjust_budget/);
});

const { stopControls, stopMessage } = await import(opsModule("run.js"));

test("stop controls follow the run lock, process owner and pending request", () => {
  const run = { run_id: "r", writable: true, run_locked: true };
  assert.match(String(stopControls(run)), /ngoài trang \(CLI\).*Dừng sau lượt này/s);
  assert.doesNotMatch(String(stopControls(run)), /Dừng ngay/);
  assert.doesNotMatch(String(stopControls({ ...run, writable: false })), /<button/);
  assert.doesNotMatch(String(stopControls({ ...run, run_locked: false })), /<button/);
  run.active_process = { command: "continue_run", pid: 345, started_at: 0, log: "ops_processes/op_1/output.log" };
  assert.match(String(stopControls(run)), /continue_run.*345.*Xem log.*Dừng sau lượt này.*Dừng ngay/s);
  run.stop_request = { requested_at: 0, reason: "<nghỉ>" };
  assert.match(String(stopControls(run)), /Đã yêu cầu dừng.*&lt;nghỉ&gt;.*Dừng ngay/s);
  assert.doesNotMatch(String(stopControls(run)), /Dừng sau lượt này/);
  delete run.stop_request;
  run.active_process.command = "acceptance_lane";
  run.run_locked = false;
  assert.doesNotMatch(String(stopControls(run)), /Dừng sau lượt này/);
  assert.match(String(stopControls(run)), /Dừng ngay/);
  assert.match(stopMessage("now", 345), /345.*mọi tiến trình con.*mất phần dở.*continue_run.*rerun_qa.*rerun_ux/);
  assert.match(stopMessage("after_turn"), /trước lượt Codex kế tiếp.*được làm xong.*continue_run/);
});

test("rerun forms accept only listed valid commits and show the operation process", () => {
  const actions = ["continue_run", "rerun_qa", "rerun_ux"];
  const pending = { writable: true, run_id: "r", allowed_next_actions: actions, process_actions: actions };
  const commits = [{ sha: "123", short: "123", subject: "QA", valid: true },
    { sha: "456", short: "456", subject: "Product", valid: false, reason: "would drop product code" }];
  const reruns = Object.fromEntries(actions.slice(1).map(a => [a, { available: true, commits }]));
  const draft = new Map();
  const history = [{ operation_status: "interrupted", error_code: "operation_killed", process: { pid: 42, log: "ops_processes/op_1/output.log" } }];
  const body = String(actionContent(pending, history, draft, "", "", null, reruns));
  assert.match(body, /data-action="continue_run".*Chạy công đoạn tiếp theo, gọi Codex thật, có thể lâu/s);
  assert.match(body, /Chạy nền \(tiến trình riêng\)/);
  assert.match(body, /Tiến trình.*đã dừng ngay.*42.*path=ops_processes%2Fop_1%2Foutput.log/s);
  assert.match(body, /Giữ H như hiện tại.*value="456"\s+disabled.*would drop product code/s);
  assert.deepEqual(shortArguments("continue_run", draft), {});
  for (const action of actions.slice(1)) {
    assert.match(body, new RegExp('select name="commit-' + action + '"'));
    assert.equal(shortArguments(action, draft, reruns), null);
    draft.set("reason-" + action, "  chạy lại ");
    assert.deepEqual(shortArguments(action, draft, reruns), { reason: "chạy lại" });
    for (const sha of ["456", "unknown", "123"]) {
      draft.set("commit-" + action, sha);
      assert.deepEqual(shortArguments(action, draft, reruns), sha === "123" ? { reason: "chạy lại", from_commit: sha } : null);
    }
  }
});
