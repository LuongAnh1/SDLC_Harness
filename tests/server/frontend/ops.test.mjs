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
    ambiguity: measured({ questions: 23, owner_written: 0, recommended: 21, unanswered: 0, not_asked: 2 }),
    cost: measured({ minutes: 2.5, total_tokens: 10000, by_model: { "<model>": { minutes: 2.5, total_tokens: 10000 } } }),
    g15_blocked: measured({ count: 0 }), owner_interventions: measured({ count: 26, codes: { "<resume>": 26 } }),
  }, diagnostics: { requirement: null, design: null, plan: null, execution: null } };
}

test("renders measured Eval scores, unavailable reasons and versioned selections", () => {
  const card = evalCard("first", true), old = evalCard("old", false);
  old.criteria.ac_pass = { status: "not_scored", value: null, detail: "Không chấm <AC>" };
  old.criteria.ambiguity = { status: "pending", value: null, detail: "Chưa có câu hỏi" };
  const body = String(evalList([card, old], ["first", "old"]));
  for (const expected of ["18/20 (90%)", "0 lệnh", "2 phút 30 giây · 10.000 token", "26 lần",
    "21 câu · chọn theo đề xuất 21 · 2 câu khác không cần hỏi", "<li>Kiểm thử có sẵn bị hỏng: Chưa có nguồn</li>",
    'title="Không chấm &lt;AC&gt;">Không chấm', 'title="Chưa có câu hỏi">Chưa có', "&lt;state&gt;",
    "#/runs/old/eval", "Không so được"]) assert.ok(body.includes(expected), expected);
  assert.match(body, /aria-label="So sánh first"\s+checked>/);
  assert.doesNotMatch(body, /value="old"|<th scope="col">Kiểm thử có sẵn/);
  assert.equal(criterionText("g15_blocked", { status: "measured", value: { count: 0, execution_only: true } }), "0 lệnh (chỉ đếm ở Thực thi)");
  assert.equal(String(criterionText("ac_pass", old.criteria.ac_pass)), '<span title="Không chấm &lt;AC&gt;">Không chấm</span>');
  assert.equal(criterionText("cost", { status: "measured", value: { minutes: 0, total_tokens: 5, unmetered_turns: 2 } }),
    "— · 5 token");
});

test("shows common phases, counted factors, notes and model costs alongside Eval scores", () => {
  const runs = [evalCard("a", true), evalCard("b", true)];
  const factor = { kind: "harness", name: "commit", phases: ["plan"], values: { a: "abc", b: "def+dirty" } };
  const result = { phases: ["plan"], runs, factors: [factor], single_factor: true, notes: [
    { kind: "prompt_source", name: "<draft>", phases: ["plan"], values: { a: { source: "default" }, b: { source: "custom", version: 1 } } }] };
  const body = String(comparisonPanel(result));
  for (const expected of ["Chỉ khác một yếu tố (xét ở giai đoạn Lập kế hoạch): Phiên bản Harness · commit", "Yếu tố khác nhau", "def+dirty", "Khác biệt không tính",
    "Nguồn hoặc phiên bản prompt", "&lt;draft&gt;", "custom", "Bảng điểm cạnh nhau", "&lt;model&gt;", "2 phút 30 giây · 10.000 token"])
    assert.ok(body.includes(expected), expected);
  assert.match(String(comparisonPanel({ ...result, factors: [] })), /Các lần chạy giống nhau về phiên bản/);
  assert.match(String(comparisonPanel({ ...result, phases: [], factors: [] })), /không có giai đoạn chung để so/);
  assert.match(String(comparisonPanel({ ...result, factors: [factor, { ...factor, kind: "model", name: "effort" }],
    single_factor: false })), /khác nhau 2 yếu tố/);
});

test("shows failed criteria, intervention codes and only the phases that have diagnostics", () => {
  const card = evalCard("a", true);
  card.diagnostics.execution = { fix_requests: { reviewer: 5, "<new>": 1 } };
  const body = String(evalTab(card));
  for (const expected of ["&lt;AC-1&gt;", "&lt;resume&gt;", "Nguồn &lt;file&gt;", "từ agent đánh giá: 5 · &lt;new&gt;: 1", "<h3>Thực thi</h3>"])
    assert.ok(body.includes(expected), expected);
  assert.doesNotMatch(body, /<h3>Thiết kế|undefined/);
});

test("renders Markdown blocks and escapes untrusted text throughout", () => {
  const source = ["# Title", "###### Sub", "- first", "  1. nested", "- last", "", "> **bold** *italics*",
    "---", "| Text | Link |", "|---|---|", '| <a href="x"> | [x](javascript:bad) |',
    "\x60\x60\x60html", "<script>**literal**</script>", "\x60\x60\x60", "",
    "![x](pic) <img src=x onerror=bad> \x60<code>\x60"].join("\n");
  const rendered = String(markdown(source));
  assert.match(String(markdown("1. **one\n   two** x\n2. three\n\ntext")), /<ol start="1"><li><strong>one two<\/strong> x<\/li><li>three<\/li><\/ol><p>text/);
  assert.match(String(markdown("1. one\n\n2. two")), /<ol start="2"><li>two/);
  for (const expected of ["<h1>Title</h1>", "<h6>Sub</h6>", "<ul><li>first<ol start=\"1\"><li>nested</li></ol></li>",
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
  assert.match(body, /Q-1.*?Chưa trả lời.*?Q-2.*?&lt;why&gt;.*?Chủ dự án trả lời.*?resolved.*?&lt;no&gt;/s);
  const later = String(questions({ questions: [{ id: "Q-1" }] }, { questions: [{ id: "Q-1", proposed_disposition: "deferred_to_design" }, { id: "Q-9", question: "Mới" }],
    decisions: [{ question_id: "Q-9", answer: "x", answered_by: "refiner" }] }));
  assert.match(later, /Q-1.*?Để lại cho Thiết kế.*?Q-9.*?Mới.*?Agent tự quyết/s);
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
    field("AUTH", "secret", "private-value", { secret: true, is_set: true, advanced: true }),
    field("PATH", "path", "../repo"), field("TEXT", "string", "hello"),
  ] };
  const sections = [section, { id: "sync", label: "Sync", fields: [] }];
  const f = (name, a, b, differs = false) => ({ name, section: "api", differs, pinned: { requirement: a, design: b },
    pinned_sources: { requirement: "default", design: "default" } });
  const comparison = { known: true, phases: ["requirement", "design"], retired: [],
    fields: [f("PORT", null, null), f("FLAG", false, false, true), f("MODEL", "x", "y", true)] };
  const body = String(configContent(sections, section, "abc", comparison, []));
  for (const part of ['href="#/config?section=sync&amp;run=abc"', "<small>2 khác</small>", "Giống lần chạy", "Nâng cao (1)", "1 trường đang khóa",
    'name="PORT" disabled type="number"', 'min="1"', 'max="100"', 'type="checkbox" checked', "Đang bật",
    '<select id="config-MODEL"', 'type="password"', "Đã đặt · để trống để giữ nguyên", 'type="text" value="../repo"',
    'type="text" value="hello"', "Chỉ xem, đặt khi bật server", "Đang khóa: đặt trong biến môi trường", "&lt;b&gt;label", "&lt;b&gt;help",
    "Lần chạy dùng: Tắt (mặc định)", "Làm rõ yêu cầu: x (mặc định) · Thiết kế: y (mặc định)", "Lần chạy này chưa ghi giá trị", "Khác với hiện tại"])
    assert.ok(body.includes(part), part);
  assert.doesNotMatch(body, /private-value|<b>/);
  assert.match(String(configContent(sections, section, "abc", { known: false }, [])), /không lưu cấu hình đã dùng/);
  const fold = extra => String(configContent(sections, section, "abc", { ...comparison, fields: extra }, []));
  assert.match(fold([]), /<details class="config-advanced" data-keep/);
  assert.match(fold([f("AUTH", "a", "a", true)]), /<details class="config-advanced" open/);
});

test("config summary names the model of each job and what replaces QA", () => {
  const field = (name, value) => ({ name, value, kind: "string", label: name });
  const fields = ["PHASE_CODEX", "PHASE_CODEX_REVIEWER", "HOC_CODEX", "HOC_CODEX_REVIEWER", "ACCEPTANCE_CODEX", "ACCEPTANCE_REVIEWER"]
    .flatMap(p => [field(`SDLC_${p}_MODEL`, p + "<m>"), field(`SDLC_${p}_EFFORT`, "medium")]);
  const show = (lane, mode) => String(configContent([{ id: "phases", label: "P", fields: [...fields, field("SDLC_ACCEPTANCE_LANE", lane),
    field("SDLC_HOC_QA_ENABLED", true), field("SDLC_HOC_EXECUTION_MODE", mode), field("SDLC_HOC_PARALLEL_AGENTS", 3)] }], undefined, "", null, []));
  assert.match(show(false, "b"), /HOC_CODEX_REVIEWER&lt;m&gt;[\s\S]+cùng lúc<\/td><td>3<[\s\S]+tiêu chí<\/td><td>Bật/);
  assert.doesNotMatch(show(false, "b"), /ACCEPTANCE_CODEX/);
  assert.match(show(true, "a"), /ACCEPTANCE_CODEX&lt;m&gt;[\s\S]+cùng lúc<\/td><td>1<[\s\S]+Được thay bằng nghiệm thu/);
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
  assert.match(body, /Làm rõ yêu cầu[\s\S]+a\.md[\s\S]+Thiết kế[\s\S]+b\.md[\s\S]+Lập kế hoạch[\s\S]+c\.md/);
  for (const text of ["Đang dùng bản sửa v1 · Mặc định đã đổi", "Đang dùng", "Giống mặc định",
    "Tạo từ bản mặc định cũ", "Lệch chỗ tự điền: Missing {{A}}", "Tệp hỏng", "Dùng bản mặc định",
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

test("prompts follow the order Harness uses them, unknown ones last", async () => {
  const { promptOrder } = await import(opsModule("labels.js"));
  assert.deepEqual(["z.md", "requirement_json_conversion.md", "a.md", "requirement_markdown_draft.md"].map(id => ({ id })).sort(promptOrder).map(p => p.id),
    ["requirement_markdown_draft.md", "requirement_json_conversion.md", "z.md", "a.md"]);
});

test("prompt slot check compares sets, ignores lowercase and reports missing and extra names", () => {
  assert.equal(slotCheck("{{A}} {{A}} {{lower}}", ["{{A}}"]), "Đủ các chỗ Harness tự điền");
  assert.equal(slotCheck("no slots", []), "Đủ các chỗ Harness tự điền");
  assert.equal(slotCheck("{{EXTRA_2}}", ["{{A}}"]), "Thiếu chỗ tự điền: {{A}}; Thừa chỗ tự điền: {{EXTRA_2}}");
});

const { turnDetail } = await import(opsModule("turns.js"));

test("turn window puts the document, commands and prompt in panels and escapes them", async () => {
  const view = turn => turnDetail({ id: "r", base: "/runs/r", json: async () => ({ id: "a_1", role: "phase-reviewer", files: {}, ...turn }),
    cached: (_, read) => read(), response: async url => ({ text: async () => "# <i>Góp ý</i> " + url }) }, "a_1").then(String);
  const sent = await view({ prompt: "<b>Do it</b>", step: "requirement_review", verdict: "needs_fix", output: "artifacts/review r1.md",
    measurement: { duration_seconds: 99, prompt_tokens: 5 } });
  assert.match(sent, /data-panel-body="prompt"[^>]*><pre>&lt;b&gt;Do it&lt;\/b&gt;<\/pre>/);
  assert.deepEqual([...sent.matchAll(/data-panel="(\w+)"/g)].map(m => m[1]), [...sent.matchAll(/data-panel-body="(\w+)"/g)].map(m => m[1]));
  assert.match(sent, /Đánh giá bản yêu cầu: cần sửa/);
  assert.match(sent, /&lt;i&gt;Góp ý&lt;\/i&gt; \/runs\/r\/files\/artifacts\/review%20r1\.md/);
  assert.match(sent, /1 phút 39 giây/);
  assert.match(await view({ step: "requirement_review", verdict: "ok", answer: "OK" }), /Đạt, không có góp ý/);
  assert.match(await view({ answer: "<raw>" }), /Lượt này không lưu prompt[\s\S]*&lt;raw&gt;/);
  assert.match(await view({ active: true, started_at: "2026-01-01T00:00:00Z" }), /data-since="2026-01-01T00:00:00Z"[\s\S]*chưa làm xong/);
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
  assert.match(body, /Cần trả lời: câu 3/);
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
    ["requirement_approval", "Harness chuyển sang giai đoạn 2, Thiết kế, và gọi agent ngay."],
    ["design_approval", "Harness chuyển sang giai đoạn 3, Lập kế hoạch, và gọi agent ngay."],
    ["implementation_plan_review", "Harness khóa bản yêu cầu, thiết kế, kế hoạch và cấu hình, rồi bắt đầu viết mã ngay."],
    ["hoc_base_review", "Các agent bắt đầu viết mã song song trên phần nền này."],
    ["hoc_execution_review", "Lần chạy hoàn thành, không gọi thêm agent."],
    ["other", "Harness chạy bước tiếp theo."],
  ]) {
    const pending = { writable: true, run_id: "r", allowed_next_actions: ["approve_checkpoint"],
      pending_checkpoint: { type, checkpoint_id: "current", artifact_path: ".runtime/test/runs/r/artifacts/report.md",
        review_projection_ref: "artifacts/review.md", counts: { units: 2 }, review_limit_reached: true } };
    const body = String(actionContent(pending, [], new Map([["confirm-previous", "duyệt"]])));
    assert.ok(body.includes(consequence));
    assert.match(body, /disabled>Duyệt/);
    assert.match(body, /đạt giới hạn vòng đánh giá/);
    assert.match(body, /path=artifacts%2Freport.md/);
    assert.match(body, /path=artifacts%2Freview.md/);
    assert.doesNotMatch(String(actionContent(pending, [], new Map([["confirm-current", "approve"]]))), /disabled>Duyệt/);
  }
});

test("the approval page puts agent decisions first and separates them from the owner's", () => {
  const pending = { writable: true, run_id: "r", allowed_next_actions: ["approve_checkpoint"], pending_checkpoint: { type: "requirement_approval",
    checkpoint_id: "c", artifact_path: ".runtime/x/runs/r/artifacts/trace.json", open_questions: ["Q-3"], counts: { questions: 3 } } };
  const trace = { uc_clauses: [1, 2], implied_obligations: [], acceptance_criteria: [{ id: "AC-1", title: "<Lưu>", text: "t", covers: ["UC-1", "UC-1"] }],
    questions: [{ id: "Q-1", question: "Hỏi 1" }, { id: "Q-2", question: "Hỏi 2", reason: "lý do" }, { id: "Q-3", question: "Hỏi 3" }],
    decisions: [{ id: "D-1", question_id: "Q-1", answer: "a", answered_by: "owner" }, { id: "D-2", question_id: "Q-2", answer: "`b`", answered_by: "refiner" }] };
  const body = String(actionContent(pending, [], new Map(), "", "", null, {}, { trace, text: "# Toàn bộ" }));
  const attention = body.slice(body.indexOf('data-panel-body="attention"'), body.indexOf('data-panel-body="criteria"'));
  assert.match(attention, /Hỏi 2[\s\S]*<code>b<\/code>[\s\S]*lý do[\s\S]*Hỏi 3/);
  assert.doesNotMatch(attention, /Hỏi 1/);
  assert.match(body, /Cần xem kỹ \(2\)/);
  assert.match(body, /&lt;Lưu&gt;/);
  assert.match(body, /<dd>UC-1<\/dd>/);
  assert.match(body, />chủ dự án quyết<\/dt><dd>1</);
  assert.match(body, /<h1>Toàn bộ<\/h1>/);
  assert.equal(body.match(/<form/g).length, 1);
  assert.doesNotMatch(body.slice(body.indexOf("<form"), body.indexOf("</form")), /type="button"/); // The input handler toggles the form's first button.
  const failed = String(actionContent(pending, [], new Map([["confirm-c", "duyệt"]]), "", "", null, {}, { trace: null, text: null }));
  assert.match(failed, /Không đọc được bản cần duyệt[\s\S]*path=artifacts%2Ftrace.json[\s\S]*class="primary" >Duyệt/);
});

test("says so when nothing waits for the owner", () => {
  const pending = { writable: true, run_id: "r", allowed_next_actions: ["get_status"] };
  assert.match(String(actionContent(pending, [], new Map(), "một bước của Harness")), /now-live[\s\S]*không có việc nào cần chủ dự án/);
  assert.match(String(actionContent(pending, [], new Map())), /now-idle/);
});

test("shows only permitted short actions and requires a reason and an integer repair limit", () => {
  const pending = { writable: true, run_id: "r", allowed_next_actions: ["adjust_budget", "restart_plan", "rerun_qa"] };
  const draft = new Map([["reason-adjust_budget", "thêm lượt"], ["reason-restart_plan", "  "], ["limit", "1.5"]]);
  const render = () => String(actionContent(pending, [], draft));
  assert.match(render(), /disabled>Đổi giới hạn sửa/);
  assert.match(render(), /disabled>Lập lại kế hoạch/);
  assert.doesNotMatch(render(), /data-action="(?:resume_execution|restart_execution|rerun_qa_review|approve_checkpoint|answer_markdown_questions)"/);
  draft.set("limit", "0");
  draft.set("budget_id", "hoc_ux_repairs");
  assert.doesNotMatch(render(), /disabled>Đổi giới hạn sửa/);
  assert.match(render(), /value="hoc_ux_repairs" selected/);
  const busy = String(actionContent(pending, [{ command: "restart-plan", operation_status: "running", error_code: "<mã>" }],
    draft, "restart-plan"));
  assert.match(busy, /Đang chạy: Lập lại kế hoạch/);
  assert.match(busy, />server</);
  assert.match(busy, /&lt;mã&gt;/);
  assert.match(busy, /disabled>Đổi giới hạn sửa/);
});

const { closeControl, stopControls, stopMessage } = await import(opsModule("run.js"));

test("stop controls follow the run lock, process owner and pending request", () => {
  const run = { run_id: "r", writable: true, run_locked: true };
  assert.match(String(stopControls(run)), /^\s*<button data-stop="after_turn">Dừng sau lượt này/);
  assert.doesNotMatch(String(stopControls(run)), /Dừng ngay/);
  assert.doesNotMatch(String(stopControls({ ...run, writable: false })), /<button/);
  assert.doesNotMatch(String(stopControls({ ...run, run_locked: false })), /<button/);
  run.active_process = { command: "continue_run", pid: 345, started_at: 0, log: "ops_processes/op_1/output.log" };
  assert.match(String(stopControls(run)), /Chạy tiếp.*345.*Xem log.*Dừng sau lượt này.*Dừng ngay/s);
  run.stop_request = { requested_at: 0, reason: "<nghỉ>" };
  assert.match(String(stopControls(run)), /Đã yêu cầu dừng.*&lt;nghỉ&gt;.*Dừng ngay/s);
  assert.doesNotMatch(String(stopControls(run)), /Dừng sau lượt này/);
  delete run.stop_request;
  run.active_process.command = "acceptance_lane";
  run.run_locked = false;
  assert.doesNotMatch(String(stopControls(run)), /Dừng sau lượt này/);
  assert.match(String(stopControls(run)), /Dừng ngay/);
  assert.match(stopMessage("now", 345), /345.*mọi tiến trình con.*mất phần dở.*Chạy tiếp.*Chạy lại kiểm thử.*Chạy lại phần giao diện/);
  assert.match(stopMessage("after_turn"), /trước lượt agent kế tiếp.*được làm xong.*Chạy tiếp/);
});

test("a resting run can be closed and a closed one reopened, never from another root or while working", () => {
  const run = { run_id: "r", writable: true, run_locked: false, status: "waiting_requirement_approval", allowed_next_actions: [] };
  assert.match(String(closeControl(run)), /data-close-run="cancel_run">Đóng lần chạy/);
  assert.match(String(closeControl({ ...run, status: "cancelled" })), /data-close-run="reopen_run">Mở lại lần chạy/);
  for (const other of [{ writable: false }, { run_locked: true }, { active_process: {} }, { status: "failed" }]) assert.equal(closeControl({ ...run, ...other }), "");
  assert.match(String(actionContent({ ...run, status: "cancelled", allowed_next_actions: ["reopen_run"], pending_checkpoint: { checkpoint_id: "c", type: "requirement_approval" } }, [], new Map())),
    /Lần chạy đã đóng[\s\S]*Mở lại lần chạy/);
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
  assert.match(body, /data-action="continue_run".*Chạy công đoạn tiếp theo. Gọi agent thật, có thể lâu/s);
  assert.match(body, /Chạy nền, tắt server không ảnh hưởng/);
  assert.match(body, /Tiến trình.*Đã dừng ngay.*42.*path=ops_processes%2Fop_1%2Foutput.log/s);
  assert.match(body, /Giữ mã như hiện tại.*value="456"\s+disabled.*would drop product code/s);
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

test("create form keeps the draft, escapes it and locks while a run is being created", async () => {
  const { createForm } = await import(opsModule("runs.js"));
  const cases = [{ use_case: "UC1", name: "A<b>", text: "Use case name: A<b>\n1. The step: go" }, { use_case: "UC4", name: "", text: "x" }];
  const idle = String(createForm({ draft: new Map([["use_case", "UC1"]]), notice: "source_not_found: <x>" }, cases));
  assert.match(idle, /<option value="UC1" selected>UC1 · A&lt;b&gt;</);
  assert.match(idle, /<strong>Use case name:<\/strong> A&lt;b&gt;<\/p><p>1\. The step: go/);
  assert.ok(idle.includes("source_not_found: &lt;x&gt;"));
  assert.match(String(createForm({ draft: new Map(), notice: "" }, cases)), /<option value="UC4" selected>/);
  assert.match(String(createForm({ draft: new Map(), notice: "" }, [])), /disabled[\s\S]*Không có use case nào/);
  const taken = String(createForm({ draft: new Map(), notice: "" }, [{ ...cases[1], open_run: "run_1" }]));
  assert.match(taken, /href="#\/runs\/run_1"[^>]*>Mở lần chạy hiện có/);
  assert.doesNotMatch(taken, /type="submit"/);
  assert.doesNotMatch(idle, /disabled/);
  assert.match(String(createForm({ draft: new Map(), notice: "", operation: "op-1" }, cases)), /<button[^>]*disabled/);
});

test("a running phase tab never reuses the empty first read", async () => {
  const { phaseTab } = await import(opsModule("phases.js"));
  const cache = new Map();
  let reply = { flow: null, status: "current", documents: {} };
  const ctx = { id: "r", tab: "requirement", base: "/runs/r", json: async () => reply,
    cached: async (key, read) => cache.get(key) ?? cache.set(key, await read()).get(key), check: () => {},
    response: async url => { if (!url.endsWith("f1.md")) throw new Error("404"); return { text: async () => "1. <Sai>\n\n2. Thiếu" }; } };
  assert.match(String(await phaseTab(ctx, { run_locked: true })), /Chưa có bản nháp/);
  reply = { flow: { rounds: [{ round: 1, kind: "draft", markdown_artifact: "artifacts/d1.md" }] }, status: "current", documents: {} };
  assert.match(String(await phaseTab(ctx, { run_locked: true })), /d1\.md[\s\S]*Chưa đọc được bản yêu cầu/);
  reply.flow = { rounds: [{ kind: "draft", markdown_artifact: "artifacts/d1.md", review: { status: "needs_fix", feedback_artifact: "artifacts/f1.md" } }],
    answered_rounds: [{ kind: "answers", markdown_artifact: "artifacts/d2.md", review: { status: "ok" } }] };
  reply.documents = { answers: [{ question_id: "Q-1" }] };
  const loop = String(await phaseTab(ctx, { run_locked: true }));
  assert.match(loop, /Bản 1<[\s\S]*Cần sửa · 2 góp ý[\s\S]*&lt;Sai&gt;[\s\S]*Chủ dự án trả lời 1 câu hỏi[\s\S]*Bản 2<[\s\S]*Đạt[\s\S]*compare=artifacts%2Fd1.md/);
  reply = { flow: null, status: "not_started", documents: {} };
  assert.match(String(await phaseTab({ ...ctx, tab: "design" }, {})), /Lần chạy chưa tới giai đoạn này/);
});

const { now, overview, storyRow } = await import(opsModule("overview.js"));
const progress = (over = {}) => ({ active: [], story: [], earlier: 0, phases: Object.fromEntries(["requirement", "design", "plan", "execution"].map(p =>
  [p, { status: p === "requirement" ? "current" : "not_started", facts: p === "requirement" ? { questions: 16 } : {}, turns: 0, minutes: 0, total_tokens: 0 }])), ...over });
const working = { role: "phase-reviewer", step: "requirement_review", started_at: "2026-01-01T00:00:00Z", commands: 3 };

test("the overview says who works, what the owner must do, or why the run stopped", () => {
  const run = { status: "requirement_drafting", writable: true, allowed_next_actions: [] };
  assert.equal(now({ ...run, run_locked: true }, progress({ active: [working] })).title, "Agent đánh giá đang kiểm tra bản yêu cầu");
  assert.match(now({ ...run, run_locked: true }, progress({ active: [working, working] })).title, /^2 agent/);
  assert.match(now({ ...run, run_locked: true }, progress()).title, /^Harness đang/);
  const ask = now({ ...run, status: "waiting_requirement_clarification" }, progress());
  assert.deepEqual([ask.tone, ask.title, ask.button], ["wait", "Chờ chủ dự án trả lời 16 câu hỏi", "Trả lời câu hỏi"]);
  assert.equal(now({ ...run, status: "waiting_design_approval", writable: false, pending_checkpoint: { kind: "design_approval" } }, progress()).button, "");
  const bad = now({ ...run, status: "requirement_paused", last_error: { message: "mất mạng" } }, progress());
  assert.deepEqual([bad.tone, bad.title, bad.detail], ["bad", "Tạm dừng ở bước yêu cầu", "mất mạng"]);
  assert.equal(now({ ...run, status: "hoc_execution_approved" }, progress()).tone, "done");
  assert.match(now({ ...run, status: "cancelled" }, progress()).kicker, /^Đã đóng/);
  assert.deepEqual([{ status: "cancelled" }, { status: "waiting_design_approval", previous_status: "cancelled" }].map(e => storyRow({ type: "workflow_state_changed", ...e }).title),
    ["Đã đóng lần chạy", "Đã mở lại lần chạy"]);
});

test("the totals show cached tokens as a part of the input", () => {
  const p = progress(), phases = Object.fromEntries(Object.keys(p.phases).map(k => [k, { artifacts: [] }]));
  const text = () => String(overview({ id: "r" }, { status: "requirement_drafting", phases }, p)).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ");
  assert.doesNotMatch(text(), /NaN|%/);
  Object.assign(p.phases.requirement, { turns: 1, prompt_tokens: 100, cached_input_tokens: 90, completion_tokens: 7, total_tokens: 107 });
  Object.assign(p.phases.design, { turns: 1, prompt_tokens: 100, cached_input_tokens: 60, completion_tokens: 3, total_tokens: 103 });
  assert.match(text(), /Token đầu vào 200 Trong đó lấy từ cache 150 \(75%\) Token đầu ra 10 Tổng token \(vào \+ ra\) 210/);
});

test("the story names known steps, keeps unknown ones and escapes everything", () => {
  assert.equal(storyRow({ type: "turn", role: "phase-reviewer", step: "requirement_review", verdict: "needs_fix", number: 2 }).title,
    "Đánh giá bản yêu cầu lần 2: cần sửa");
  assert.equal(storyRow({ type: "turn", role: "<new>", step: null }).who, "Agent <new>");
  assert.equal(storyRow({ type: "workflow_state_changed", status: "design_investigating", previous_status: "waiting_requirement_approval" }), null);
  const phases = Object.fromEntries(["requirement", "design", "plan", "execution"].map(p => [p, { artifacts: [] }]));
  const body = String(overview({ id: "r" }, { status: "requirement_drafting", run_locked: true, phases },
    progress({ active: [working], story: [{ type: "turn", role: "<new>", at: "2026-01-01T00:00:00Z", turn_id: "t" }] })));
  assert.match(body, /data-since="2026-01-01T00:00:00Z"/);
  assert.match(body, /Agent &lt;new&gt;/);
  assert.match(body, /aria-current="step"/);
  const at = "2026-01-01T00:00:00Z", answered = [{ type: "workflow_state_changed", at, previous_status: "waiting_requirement_clarification" },
    { type: "checkpoint_approved", at, checkpoint_type: "requirement_clarification" }];
  assert.equal(String(overview({ id: "r" }, { status: "requirement_drafting", phases }, progress({ story: answered }))).match(/Đã trả lời câu hỏi/g).length, 1);
  assert.match(body, /16 câu hỏi, chưa trả lời<[\s\S]*Chia việc cho các agent/);
});

test("the home page introduces the phases and shows only runs that run or need this owner", async () => {
  const { needsAttention, phaseName, runs } = await import(opsModule("runs.js"));
  assert.deepEqual(["waiting_requirement_approval", "waiting_hoc_base_review", "waiting_implementation_plan_review", "design_x"].map(phaseName),
    ["Làm rõ yêu cầu", "Thực thi", "Lập kế hoạch", "Thiết kế"]);
  const run = { run_id: "r1", use_case: "UC<4>", root: "a", status: "waiting_requirement_approval", writable: true, pending_checkpoint: { kind: "requirement_approval" } };
  assert.deepEqual([run, { ...run, writable: false }, { ...run, writable: false, run_locked: true }, { ...run, status: "design_paused" }, { ...run, status: "hoc_execution_approved" }, { ...run, status: "cancelled" }]
    .map(needsAttention), [true, false, true, true, false, false]);
  const page = {}, form = { querySelector: () => ({}) }, old = globalThis.document;
  globalThis.document = { getElementById: () => form };
  const answers = { "/ops/use-cases?dataset=conduit": { use_cases: [{ use_case: "UC4", name: "", text: "x" }] }, "/ops/roots": { roots: [{ root: "a", exists: true, run_count: 2 }] }, "/ops/runs?limit=200": { runs: [run, { ...run, run_id: "bad" }] }, "/runs/r1/hoc/progress": progress() };
  const ctx = { params: new URLSearchParams(), check: () => {}, show: (key, body) => { page[key] = String(body); },
    json: async url => { if (!answers[url]) throw new Error("500"); return answers[url]; } };
  try {
    assert.equal((await runs(ctx)).hoc_call_active, false);
    assert.match(page.heading, /Làm rõ yêu cầu[\s\S]*Chủ dự án duyệt bản yêu cầu[\s\S]*Thực thi[\s\S]*UC&lt;4&gt; · Cần quyết định[\s\S]*runs\/r1\/actions/);
    assert.match(page.content, /bad/);
    assert.doesNotMatch(page.controls, /root-filter/);
    answers["/ops/runs?limit=200"].runs = [{ ...run, run_locked: true }];
    assert.equal((await runs(ctx)).hoc_call_active, true);
    assert.match(page.heading, /href="#\/runs\/r1\/overview"[^>]*>Theo dõi/);
    answers["/ops/runs?limit=200"].runs = [];
    await runs(ctx);
    assert.doesNotMatch(page.heading, /Đang cần chú ý/);
  } finally { globalThis.document = old; }
});
