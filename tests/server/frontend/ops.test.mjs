import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const source = name => readFileSync("sdlc_server/dashboard/templates/ops/" + name, "utf8");
const moduleUrl = code => "data:text/javascript;base64," + Buffer.from(code).toString("base64");
const formatUrl = moduleUrl(source("format.js"));
const { cadence, html, metered, number, shortage, sourceLabel, table, href, journalSummary } = await import(formatUrl);
const { cost, costSections } = await import(moduleUrl(source("cost.js").replace('"./format.js"', JSON.stringify(formatUrl))));
const { journal, journalState } = await import(moduleUrl(source("journal.js").replace('"./format.js"', JSON.stringify(formatUrl))));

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
