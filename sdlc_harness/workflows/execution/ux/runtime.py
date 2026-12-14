"""Mở ứng dụng và Chrome cho agent quan sát giao diện ở SU.

`ux_session` chuẩn bị dịch vụ, công cụ trình duyệt và môi trường theo worktree
của lượt. Luồng nghiệm thu cũng có thể dùng `acceptance_browser` khi cần browser.

    `ux_session` → `integration_e2e_session` → chọn cổng → mở Chrome
        → `_wait_for_app_page` → cấp phiên điều khiển cho agent

Dịch vụ và browser phải sẵn sàng trước khi giao phiên. Các tiến trình và file
tạm của phiên được thu hồi lúc thoát."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.request import urlopen
from uuid import uuid4

from ....agents.execution.qa_packets import QA_LOCAL
from ....core.errors import HarnessError
from ....llm.codex import CodexMcp
from ....verification.runner import _run_bounded
from ..engine.e2e import integration_e2e_session
from ..qa.control import control_server, seed_argv
from ..qa.copies import _stop, _wait_up, pick_ports
from ..qa.runtime import isolated_env, readonly_role
from .dossier import CHROME_DEVTOOLS_MCP_VERSION, _tool_script, mcp_tools

VITE_CONFIG = f"{QA_LOCAL}/vite.ux.config.ts"
_WEB_COMMAND = f"npx --offline vite --config {VITE_CONFIG} --port {{port}} --strictPort --host 127.0.0.1"
_VITE_TEXT = r'''import { fileURLToPath } from "node:url";
import path from "node:path";
import { defineConfig, mergeConfig, type Plugin } from "vite";
import base from __BASE_CONFIG__;

const workspace = fileURLToPath(new URL("../../../", import.meta.url));
const web = path.resolve(workspace, __WEB_PACKAGE__);
const main = path.join(web, "src/main.tsx").replace(/\\/g, "/");
const inject: Plugin = {
  name: "sdlc-ux-register", enforce: "pre",
  transform(code, id) {
    return id.replace(/\\/g, "/") === main
      ? { code: `import "react-devtools-cdt-mcp/register";\n${code}`, map: null } : null;
  },
};
export default mergeConfig(base, defineConfig({
  root: web,
  plugins: [inject],
  resolve: { alias: [{ find: /^react-devtools-cdt-mcp\/register$/, replacement: __REGISTER__ }] },
  server: { host: "127.0.0.1", fs: { allow: [workspace, __TOOLS__] } },
  optimizeDeps: { exclude: ["react-devtools-cdt-mcp"] },
}));
'''


def _chrome(root: Path, node: Path, run_id: str) -> Path:
    # On r4, Playwright Chromium's sandbox could not access its executable and its network service crashed.
    install_roots = (os.environ.get("PROGRAMFILES") or "C:/Program Files",
                     os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA"))
    candidates = [Path(directory) / "Google/Chrome/Application/chrome.exe" for directory in install_roots if directory]
    for path in candidates:
        if path.is_file():
            return path

    try:
        result = _run_bounded([str(node), "-e", "console.log(require('@playwright/test').chromium.executablePath())"],
                              cwd=str(root), env=dict(os.environ), timeout=30)
        if not result.returncode and result.stdout.strip():
            path = Path(result.stdout.strip())
            if path.is_file():
                return path
    except (OSError, subprocess.TimeoutExpired):
        pass
    checked = ", ".join(map(str, candidates))
    raise HarnessError("hoc_ux_tools_missing", f"Google Chrome and Playwright Chromium were not found (checked {checked}).",
                       run_id=run_id)


def _wait_for_app_page(process, cdp_url: str, web_url: str, *, chrome: Path, log_path: Path, run_id: str) -> None:
    timeout = 30
    deadline = time.monotonic() + timeout
    diagnostic = f"Chrome binary {chrome}. See Chrome log {log_path}."
    try:
        _wait_up(f"{cdp_url}/json/version", process, log_path, timeout=timeout)
    except HarnessError as exc:
        raise HarnessError("hoc_ux_session_failed", f"Chrome did not answer at {cdp_url}. {diagnostic}",
                           run_id=run_id) from exc

    prefixes = tuple(web_url + delimiter for delimiter in ("/", "?", "#"))
    while process.poll() is None and (remaining := deadline - time.monotonic()) > 0:
        try:
            with urlopen(f"{cdp_url}/json/list", timeout=min(2, remaining)) as response:
                targets = json.load(response)
        except (OSError, ValueError):
            targets = []
        if isinstance(targets, list):
            for target in targets:
                if isinstance(target, dict) and target.get("type") == "page":
                    url = target.get("url")
                    if isinstance(url, str) and (url == web_url or url.startswith(prefixes)):
                        return
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    raise HarnessError("hoc_ux_session_failed", f"Chrome did not open a page at {web_url}. {diagnostic}", run_id=run_id)


@contextmanager
def acceptance_browser(root: Path, *, store, run_id: str, web_url: str, api_url: str):
    """Attach the same restricted DevTools MCP used by SU to an already running app copy."""
    try:
        entry = _tool_script(store.runtime_root.resolve(), "chrome-devtools-mcp", CHROME_DEVTOOLS_MCP_VERSION,
                             "out/Default/gen/src/bin/chrome-devtools-mcp.js")
    except HarnessError as exc:
        if exc.error_code != "hoc_ux_tools_missing":
            raise
        yield None
        return
    node_path = shutil.which("node")
    if not node_path:
        raise HarnessError("hoc_ux_tools_missing", "Node.js is required for the browser session.", run_id=run_id)
    node = Path(node_path)
    chrome = _chrome(root, node, run_id)
    port, = pick_ports(run_id + ":acceptance", 1)
    cdp_url = f"http://127.0.0.1:{port}"
    log_path = store.artifact_path(run_id, f"acceptance_chrome_{uuid4().hex}.log")
    with tempfile.TemporaryDirectory(prefix="sdlc-acceptance-chrome-", ignore_cleanup_errors=True) as profile, \
            log_path.open("wb") as log:
        process = subprocess.Popen(
            [str(chrome), "--headless=new", f"--remote-debugging-port={port}",
             f"--user-data-dir={profile}", "--no-first-run", web_url],
            cwd=root, stdout=log, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            _wait_for_app_page(process, cdp_url, web_url, chrome=chrome, log_path=log_path, run_id=run_id)
            yield CodexMcp(node, (
                entry.as_posix(), f"--browserUrl={cdp_url}",
                "--category-experimental-third-party", "--no-usage-statistics", "--no-performance-crux",
                "--javascriptEvaluation=false", f"--allowedUrlPattern={web_url}/*", f"--allowedUrlPattern={api_url}/*",
            ), store.artifact_path(run_id, f"acceptance_browser_mcp_{uuid4().hex}.log"))
        finally:
            _stop(process)


@contextmanager
def ux_session(root: Path, *, store, run_id: str, verification_policy, web_package: str):
    root = root.resolve()
    runtime_root = store.runtime_root.resolve()
    tools = mcp_tools(runtime_root)
    node_path = shutil.which("node")
    if not node_path:
        raise HarnessError("hoc_ux_tools_missing", "Node.js is required for the UX MCP session.", run_id=run_id)
    node = Path(node_path)
    chrome = _chrome(root, node, run_id)
    vite_path = root / VITE_CONFIG
    vite_text = _VITE_TEXT
    for placeholder, value in (("__BASE_CONFIG__", f"../../../{web_package}/vite.config"),
                               ("__WEB_PACKAGE__", web_package), ("__REGISTER__", tools["register"].as_posix()),
                               ("__TOOLS__", (runtime_root / "qa-tools").as_posix())):
        vite_text = vite_text.replace(placeholder, json.dumps(value, ensure_ascii=False))

    vite_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        vite_path.write_text(vite_text, encoding="utf-8")
        with integration_e2e_session(root, store=store, run_id=run_id, verification_policy=verification_policy,
                                     artifact_prefix="hoc_ux", fresh_database=True, web_command=_WEB_COMMAND) as env, \
                tempfile.TemporaryDirectory(prefix="sdlc-ux-chrome-", ignore_cleanup_errors=True) as profile, \
                ExitStack() as tests:
            web_url, api_url = env["SDLC_UX_WEB_URL"], env["SDLC_UX_API_URL"]
            # What ux's own journey and browser-spec runs use (owner 2026-12-01): the QA read-only role, the reseed
            # control and this session's origins, never the database admin credentials.
            readonly = tests.enter_context(readonly_role(root, env["DATABASE_URL"]))
            control = tests.enter_context(control_server(root, env["DATABASE_URL"], env=env,
                                                         argv=seed_argv(verification_policy, run_id=run_id)))
            test_env = {**isolated_env(env), "DATABASE_URL": readonly, "SDLC_QA_DATABASE_URL": readonly,
                        "SDLC_QA_API_URL": api_url, "SDLC_QA_WEB_URL": web_url, **control}
            port, = pick_ports(run_id, 1)
            cdp_url = f"http://127.0.0.1:{port}"
            log_path = store.artifact_path(run_id, f"hoc_ux_chrome_{uuid4().hex}.log")
            with log_path.open("wb") as log:
                process = subprocess.Popen(
                    [str(chrome), "--headless=new", f"--remote-debugging-port={port}",
                     f"--user-data-dir={profile}", "--no-first-run", web_url],
                    cwd=root, stdout=log, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                try:
                    _wait_for_app_page(process, cdp_url, web_url, chrome=chrome, log_path=log_path, run_id=run_id)
                    def mcp(role: str, log_path: Path) -> CodexMcp:
                        if role not in {"reviewer-ux", "ux"}:
                            raise ValueError(f"UX MCP was requested for role {role!r}")
                        return CodexMcp(node, (
                            tools["entry"].as_posix(), f"--browserUrl={cdp_url}",
                            "--category-experimental-third-party", "--no-usage-statistics", "--no-performance-crux",
                            "--javascriptEvaluation=false", f"--allowedUrlPattern={web_url}/*",
                            f"--allowedUrlPattern={api_url}/*",
                        ), log_path)

                    yield {"env": env, "web_url": web_url, "api_url": api_url, "cdp_url": cdp_url, "mcp": mcp,
                           "guidance": tools["guidance"], "test_env": test_env}
                finally:
                    _stop(process)
    finally:
        vite_path.unlink(missing_ok=True)
