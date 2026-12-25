import { cadence, duration, href, html, pickPanel } from "./format.js";
import { actionsTab, watch } from "./actions.js";
import { evalPage, evalTab } from "./eval.js";
import { promptsPage } from "./prompts.js";
import { configPage } from "./config.js";
import { runs } from "./runs.js";
import { header, manifest, stopMessage, tabs } from "./run.js";
import { overview } from "./overview.js";
import { cost } from "./cost.js";
import { journal, journalState } from "./journal.js";
import { turnDetail, turns } from "./turns.js";
import { files } from "./files.js";
import { phaseTab } from "./phases.js";
import { execution } from "./execution.js";
import { artifact } from "./artifact.js";

const byId = id => document.getElementById(id);
const auth = byId("auth");
const tokenKey = "sdlc.apiToken";
const previous = new Map();
let controller, timer, route, journalPage, lastHeader, cacheVersion, openTurn, turnPanel, phasePanel;
const cache = new Map();

function show(id, fragment) {
  const text = String(fragment);
  if (previous.get(id) === text) return;
  const target = byId(id);
  const opened = new Map(Array.from(target.querySelectorAll("details[data-keep]"), d => [d.dataset.keep, d.open]));
  const focused = target.contains(document.activeElement) ? document.activeElement : null;
  const selection = focused?.selectionStart != null ? [focused.selectionStart, focused.selectionEnd, focused.selectionDirection] : null;
  target.innerHTML = text; // Callers supply only escaped html templates or the empty string.
  for (const detail of target.querySelectorAll("details[data-keep]")) {
    if (opened.has(detail.dataset.keep)) detail.open = opened.get(detail.dataset.keep);
  }
  if (focused) {
    const replacement = [...target.querySelectorAll("a, button, input, textarea, select, summary")].find(el =>
      (focused.id && el.id === focused.id) || (focused.href && el.href === focused.href) ||
      (focused.dataset.event && el.dataset.event === focused.dataset.event) ||
      (focused.tagName === "SUMMARY" && el.tagName === "SUMMARY" && el.parentNode.dataset.keep === focused.parentNode.dataset.keep));
    replacement?.focus({ preventScroll: true });
    if (selection && replacement?.setSelectionRange) replacement.setSelectionRange(...selection);
  }
  previous.set(id, text);
  tick();
}

// Running clocks: the markup stays the same between refreshes, only their text moves.
function tick() {
  for (const el of document.querySelectorAll("[data-since]")) el.textContent = duration((Date.now() - Date.parse(el.dataset.since)) / 1000);
}
setInterval(tick, 1000);

// The page below the turn window: the same address without ?turn=.
function pageOf(hash) {
  const [path, query] = hash.split("?"), params = new URLSearchParams(query);
  if (!params.has("turn")) return hash;
  params.delete("turn");
  return path + (params.size ? "?" + params : "");
}

function showTurn(id) {
  if (id === openTurn) return;
  openTurn = id;
  turnPanel = "result";
  if (!id) return void byId("turn").close();
  show("turn-body", html`<header class="turn-head"><h2 id="turn-title">Đang tải…</h2><button type="button" data-close>Đóng</button></header>`);
  if (!byId("turn").open) byId("turn").showModal();
}

function pickTurnPanel(key) {
  turnPanel = key;
  pickPanel(byId("turn"), key);
}

function pickPhasePanel(key) {
  phasePanel = key ?? byId("content").querySelector("[data-panel]")?.dataset.panel;
  pickPanel(byId("content"), phasePanel);
}

function stop() {
  clearTimeout(timer);
  controller?.abort();
}

function tokenDialog() {
  stop();
  byId("api-token").value = sessionStorage.getItem(tokenKey) || "";
  auth.returnValue = "";
  if (!auth.open) auth.showModal();
  byId("api-token").focus();
}

async function writeJson(method, path, payload, extraHeaders = {}) {
  const token = sessionStorage.getItem(tokenKey);
  const headers = { "Content-Type": "application/json", ...extraHeaders };
  if (token) headers.Authorization = "Bearer " + token;
  const response = await fetch("/api/v1" + path, { method, headers, redirect: "error", body: JSON.stringify(payload) });
  const data = await response.json();
  if (!response.ok) {
    const message = (data.error_code ?? response.status) + ": " + (data.message ?? response.statusText);
    throw Object.assign(new Error(message), { status: response.status });
  }
  return data;
}

function standalonePage() {
  return ({ "#/eval": evalPage, "#/config": configPage, "#/prompts": promptsPage })[location.hash.split("?")[0]];
}

async function refresh(selectionOnly = false) {
  stop();
  if (document.hidden || auth.open) return;
  const signal = (controller = new AbortController()).signal;
  const hash = location.hash || "#/runs";
  const standalone = standalonePage();
  const check = () => {
    if (signal.aborted || hash !== (location.hash || "#/runs") || document.hidden) throw new DOMException("", "AbortError");
  };
  async function response(path) {
    check();
    const token = sessionStorage.getItem(tokenKey);
    const res = await fetch("/api/v1" + path, {
      signal, cache: "no-store", redirect: "error", headers: token ? { Authorization: "Bearer " + token } : {},
    });
    check();
    if (res.status === 401) {
      byId("message").textContent = "API yêu cầu token hợp lệ.";
      tokenDialog();
      throw new DOMException("", "AbortError");
    }
    if (!res.ok) {
      const error = await res.json().catch(() => ({}));
      const prefix = (path.startsWith("/eval/") || path.endsWith("/eval")) && error.error_code ? error.error_code + ": " : "";
      throw new Error(prefix + (error.message || "HTTP " + res.status));
    }
    return res;
  }
  const json = async path => (await response(path)).json();
  if (route !== pageOf(hash)) {
    route = pageOf(hash);
    lastHeader = null;
    journalPage = journalState();
    phasePanel = null;
    for (const id of ["heading", "controls", "tabs", "content"]) show(id, "");
    byId("tabs").hidden = true;
    byId("message").textContent = "Đang tải…";
  }
  try {
    const url = new URL(hash.slice(1), location.origin);
    const match = /^\/runs(?:\/([A-Za-z0-9_-]+)(?:\/([a-z]+))?)?\/?$/.exec(url.pathname);
    if (!standalone && (!match || (match[2] && !Object.hasOwn(tabs, match[2])))) throw new Error("Đường dẫn trang ops không hợp lệ.");
    for (const link of document.querySelectorAll(".views a")) {
      link.setAttribute("aria-current", link.hash === (standalone ? hash.split("?")[0] : "#/runs") ? "page" : "false");
    }
    const [, id, tab = "overview"] = match ?? [];
    const ctx = { id, tab, params: url.searchParams, base: "/runs/" + encodeURIComponent(id || ""),
      response, json, check, show: (key, fragment) => { check(); show(key, fragment); } };
    const turnId = id && ["overview", "turns"].includes(tab) ? url.searchParams.get("turn") : null;
    showTurn(turnId);
    const health = byId("health");
    try {
      const info = await json("/health");
      check();
      health.textContent = info.ok ? "API · Sẵn sàng" : "API · Chưa sẵn sàng";
      health.classList.toggle("online", info.ok);
    } catch (err) {
      check();
      health.textContent = "API · Mất kết nối";
      health.classList.remove("online");
      throw err;
    }
    let notice = "";
    if (standalone) {
      notice = await standalone(ctx, writeJson, () => {
        route = null; // Rebuild the form after a write, including writes completed while hidden.
        return refresh();
      });
    } else if (!id) {
      lastHeader = await runs(ctx, writeJson, () => refresh());
    } else {
      const data = await json(ctx.base + "/hoc");
      check();
      const version = JSON.stringify([id, data.updated_at, Boolean(data.run_locked || data.hoc_call_active)]);
      if (cacheVersion !== version) {
        cache.clear();
        cacheVersion = version;
      }
      ctx.cached = async (key, read) => {
        if (!cache.has(key)) {
          const value = await read();
          check();
          cache.set(key, value);
        }
        return cache.get(key);
      };
      lastHeader = data;
      header(ctx, data);
      byId("tabs").hidden = false;
      let body;
      switch (tab) {
        case "overview": body = overview(ctx, data, await json(ctx.base + "/hoc/progress")); break;
        case "actions":
          await actionsTab(ctx, data, writeJson, () => {
            previous.delete("content"); // Restore live form controls after submitting the same draft again.
            return refresh();
          });
          break;
        case "requirement":
        case "design":
        case "plan": body = await phaseTab(ctx, data); break;
        case "execution": body = await execution(ctx, data); break;
        case "artifact": body = await artifact(ctx, data); break;
        case "eval": body = evalTab(await json(ctx.base + "/eval")); break;
        case "cost": body = cost(await json(ctx.base + "/cost")); break;
        case "manifest": body = manifest(await json(ctx.base + "/manifest"), id); break;
        case "journal": body = await journal(ctx, journalPage, selectionOnly); break;
        case "turns": body = await turns(ctx); break;
        case "files": body = await files(ctx); break;
      }
      if (body !== undefined) ctx.show("content", body);
      if (tab === "requirement") pickPhasePanel(phasePanel);
      if (turnId) {
        try {
          ctx.show("turn-body", await turnDetail(ctx, turnId));
          pickTurnPanel(turnPanel);
        } catch (err) {
          check();
          show("turn-body", html`<header class="turn-head"><h2 id="turn-title">Không mở được lượt này</h2><button type="button" data-close>Đóng</button></header><p>${err.message}</p>`);
        }
      }
      if (ctx.download) byId("artifact-download").onclick = ctx.download;
      if (selectionOnly) byId("journal-detail")?.focus();
    }
    check();
    byId("message").textContent = notice;
  } catch (err) {
    if (!signal.aborted && err.name !== "AbortError") byId("message").textContent = "Không tải được dữ liệu. " + err.message;
  } finally {
    if (!standalone && !signal.aborted && !document.hidden && !auth.open) timer = setTimeout(refresh, cadence(lastHeader));
  }
}

const closeQuestions = {
  cancel_run: "Đóng lần chạy này?\nDữ liệu giữ nguyên và mở lại được. Use case này sẽ tạo được lần chạy mới.",
  reopen_run: "Mở lại lần chạy này?\nLần chạy quay về đúng chỗ đã dừng. Không gọi agent.",
};
const closeErrors = {
  source_run_open: "Use case này đang có lần chạy khác chưa kết thúc. Đóng lần đó trước rồi mở lại lần này.",
  run_workspace_cleaned: "Thư mục mã của lần chạy này đã bị dọn nên không mở lại được.",
  run_action_locked: "Harness đang làm việc với lần chạy này. Dừng lại trước rồi đóng.",
  acceptance_lane_locked: "Nghiệm thu độc lập đang chạy. Chờ xong rồi đóng.",
};
byId("heading").addEventListener("click", async event => {
  const button = event.target.closest("button[data-close-run]");
  if (!button || !lastHeader || !window.confirm(closeQuestions[button.dataset.closeRun])) return;
  const { run_id } = lastHeader, label = button.textContent, state = { draft: new Map() };
  button.disabled = true;
  button.textContent = "Đang gửi…";
  try {
    const receipt = await writeJson("POST", "/runs/" + encodeURIComponent(run_id) + "/actions",
      { action: button.dataset.closeRun, requested_by: "owner", arguments: {} }, { "Idempotency-Key": crypto.randomUUID() });
    await watch(state, receipt, writeJson, () => {});
    if (state.error) window.alert(closeErrors[state.error] ?? state.notice);
  } catch (err) {
    window.alert(err.message);
  }
  button.disabled = false; // An unchanged heading is not drawn again.
  button.textContent = label;
  refresh();
});
const stopping = new Set();
byId("heading").addEventListener("click", async event => {
  const mode = event.target.closest("button[data-stop]")?.dataset.stop;
  if (!mode || !lastHeader) return;
  const { run_id, active_process } = lastHeader;
  if (stopping.has(run_id)) return;
  const warning = stopMessage(mode, active_process?.pid);
  const reason = window.prompt(warning + "\nLý do dừng (1–500 ký tự)")?.trim();
  if (!reason) return;
  if (reason.length > 500) {
    window.alert("Lý do dài tối đa 500 ký tự.");
    return;
  }
  if (!window.confirm(warning + "\n" + run_id + " · " + reason)) return;
  stopping.add(run_id);
  try {
    await writeJson("POST", "/runs/" + encodeURIComponent(run_id) + "/stop", { mode, reason },
      mode === "now" ? { "If-Match": '"' + active_process.operation_id + '"' } : {});
  } catch (err) {
    window.alert(err.message);
  } finally {
    stopping.delete(run_id);
    refresh();
  }
});
byId("turn").addEventListener("click", e => {
  const panel = e.target.closest("[data-panel]")?.dataset.panel;
  if (panel) {
    pickTurnPanel(panel);
    byId("turn").scrollTop = 0;
  }
  if (e.target.id === "turn" || e.target.closest("[data-close]")) byId("turn").close(); // The dialog itself is hit only outside its body.
});
byId("turn").addEventListener("close", () => {
  openTurn = null;
  if (pageOf(location.hash) === location.hash) return;
  history.replaceState(null, "", pageOf(location.hash));
  refresh();
});
byId("refresh").onclick = () => refresh();
byId("token").onclick = tokenDialog;
byId("cancel").onclick = () => auth.close();
auth.addEventListener("close", () => {
  byId("api-token").value = "";
  if (auth.returnValue === "saved" || (standalonePage() && route !== location.hash)) refresh();
  else if (!standalonePage() && !document.hidden) timer = setTimeout(refresh, cadence(lastHeader));
});
byId("auth-form").onsubmit = event => {
  event.preventDefault();
  const token = byId("api-token").value.trim();
  if (token) sessionStorage.setItem(tokenKey, token);
  else sessionStorage.removeItem(tokenKey);
  cache.clear();
  route = null;
  auth.close("saved");
};
byId("controls").addEventListener("change", e => {
  if (e.target.id === "root-filter") location.hash = href(null, "", e.target.value ? { root: e.target.value } : {});
});
byId("controls").addEventListener("submit", e => {
  if (e.target.id !== "journal-filter") return;
  e.preventDefault();
  const params = Object.fromEntries([...new FormData(e.target)].filter(([, v]) => v.trim()));
  location.hash = href(route.split("/")[2], "journal", params);
});
byId("content").addEventListener("change", e => {
  if (e.target.id !== "artifact-compare") return;
  const url = new URL(location.hash.slice(1), location.origin);
  url.searchParams.set("compare", e.target.value);
  location.hash = url.pathname + url.search;
});
byId("content").addEventListener("click", e => {
  if (e.target.id === "load-more") return void refresh();
  if (lastHeader && location.hash.split(/[/?]/)[3] === "requirement" && e.target.closest("[data-panel]")) {
    pickPhasePanel(e.target.closest("[data-panel]").dataset.panel);
    const box = byId("content").querySelector(".review");
    if (box.getBoundingClientRect().top < 0) box.scrollIntoView();
    return;
  }
  const button = e.target.closest("tr")?.querySelector("button[data-event]");
  if (button) {
    const index = Number(button.dataset.event);
    journalPage.selected = journalPage.selected === index ? null : index;
    if (journalPage.full?.warning) journalPage.full = null;
    refresh(true);
  }
});
window.addEventListener("hashchange", () => refresh());
document.addEventListener("visibilitychange", () => {
  if (document.hidden) stop();
  else if (!standalonePage() || route !== location.hash || !document.querySelector("#config-form, #prompt-form, #eval-list")) refresh();
});
refresh();
