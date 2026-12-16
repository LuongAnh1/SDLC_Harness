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
  assert.match(body, /Hai bản giống nhau/);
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
