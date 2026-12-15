"""Luật G15 xác định các lệnh shell agent H-OC bị cấm chạy.

Owner chốt phạm vi ngày 2026-11-28, tương ứng tầng 3 trong đợt review 2026-11-29.
Sandbox Codex chặn ghi ngoài worktree nhưng vẫn cho kết nối loopback. Vì vậy,
Harness dừng lệnh của lượt khi chương trình được gọi thuộc danh sách cấm. G15 xét
chương trình mở đầu từng lệnh, bỏ qua từ nằm trong đối số, chuỗi và comment.
Ở SQ của r4 ngày 2026-11-29, cả `codegraph explore "... Playwright setup"`,
một lệnh `node -e` đọc URL từ JSON và `python -c "<read>"; npx playwright test <exact>`
đều từng làm dừng cả run.

Dòng log của Codex bọc mã PowerShell trong đối số `-Command`, dùng cách đặt
dấu nháy của Windows hoặc ghép các đoạn có dấu nháy của shell.
Bộ đọc tách lệnh tại `;`, `|`, `&&`, `||` và dấu xuống dòng nằm ngoài dấu nháy.
Phần mã trong `$( )`, `( )`, `{ }` cũng được thực thi và được đọc theo cùng quy tắc,
kể cả lệnh lồng qua `powershell -Command`, `cmd /c` hoặc `bash -c`.
Để lấy tên chương trình, bộ đọc bỏ tiền tố `&`, `rtk` hoặc `rtk proxy`, rồi bỏ
đường dẫn và phần mở rộng của từ đầu tiên. `npx X`, `npm exec X` và
`node node_modules/X/...` gọi chương trình X. `npm run X` và `yarn X` gọi script X của package.

Owner chỉ chọn tầng 3. G15 không đọc nội dung file script do agent viết rồi chạy.
Tên chương trình lấy qua biến bị chặn với lý do `opaque command`. Việc kiểm database
và kiểm sau khi kết thúc lượt nằm ngoài G15."""

from __future__ import annotations

from dataclasses import dataclass
import re
import shlex

QA_CONFIG = "docs/sdlc-local/qa/playwright.qa.config.ts"

# What a blocked agent is told, by rule (the turn is returned to it, owner 2026-11-29).
GUIDANCE = {
    "container": "the Harness runs the containers; leave Docker alone",
    "database client": "the Harness owns the run database; read it only through the fixtures your task names",
    "database change": "the Harness migrates and seeds the database; never run migrations, seeds or db scripts",
    "browser tests": "run browser tests only with the exact command your task gives, as a command of its own",
    "server": "the Harness runs the services; never start a server or a dev/preview script",
    "network": "a turn has no network access",
    "inline script": "inline node/python may read files but not open connections or start processes",
    "package install": "dependencies are fixed; never install, add or remove packages",
    "git history": "the Harness commits and merges; git status, diff, log, show, restore and checkout -- <paths> "
                   "are fine, nothing that changes commits, refs, branches or the stash",
    "process control": "never start or stop processes",
    "system change": "never change system settings",
    "opaque command": "run programs by their own name, not through variables, Invoke-Expression, encoded commands "
                      "or executables inside the worktree",
    "acceptance isolation": "the acceptance lane is private to its test roles",
}

_INLINE_CODE = re.compile(
    r"(require|import)\(\s*['\"](node:)?(https?|net|tls|dgram|child_process|pg|undici)['\"]"
    r"|\bfetch\s*\(|\bnew\s+WebSocket\b|\b(https?|net|tls)\.(get|request|connect|createConnection)\s*\("
    r"|\b(import|from)\s+(socket|urllib|requests|http|subprocess|psycopg2?|httpx|aiohttp)\b"
    r"|\bsubprocess\.|\bsocket\.|\b(spawn|spawnSync|exec|execSync|execFile|execFileSync|fork)\s*\("
    r"|\bos\.(system|popen)\b|\bPrismaClient\b",
    re.IGNORECASE | re.DOTALL,
)
_DOTNET_NETWORK = re.compile(r"(^|\[|\b)(System\.)?Net\.(WebClient|Sockets|Http|WebRequest)|System\.Net\.")
_SCRIPT_DB = re.compile(r"seed|migrat", re.IGNORECASE)
_QA_SPEC = re.compile(r"tests/qa/sc-[1-9][0-9]*\.qa\.ts")
_E2E_SPEC = re.compile(r"tests/e2e/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*\.spec\.ts(:[0-9]+)?")

_CONTAINER = {"docker", "docker-compose", "podman", "nerdctl"}
_DB_CLIENT = {"psql", "pg_dump", "pg_dumpall", "pg_restore", "pg_ctl", "createdb", "dropdb"}
_NETWORK = {"curl", "wget", "nc", "ncat", "telnet", "ssh", "scp", "sftp", "ftp", "invoke-webrequest",
            "invoke-restmethod", "iwr", "irm", "test-netconnection", "start-bitstransfer"}
_SERVERS = {"serve", "http-server", "live-server", "webpack-dev-server", "nodemon", "next", "nuxt"}
_PROCESS = {"stop-process", "spps", "start-process", "saps", "start", "taskkill", "pkill", "killall", "kill"}
_SYSTEM = {"setx", "schtasks", "set-itemproperty", "new-itemproperty", "set-executionpolicy"}
_OPAQUE = {"invoke-expression", "iex", "invoke-command", "icm", "start-job", "invoke-item", "ii"}
_INSTALLERS = {"winget", "choco", "scoop"}
_RUNNERS = {"tsx", "ts-node", "esno", "vite-node"}
_SHELLS = {"powershell", "pwsh"}
_POSIX_SHELLS = {"bash", "sh", "zsh", "wsl"}
_GIT_HISTORY = {"push", "fetch", "pull", "remote", "reset", "switch", "commit", "worktree", "rebase", "merge",
                "cherry-pick", "revert", "clone", "submodule", "update-ref", "filter-branch", "tag", "config", "gc",
                "stash", "clean", "am", "notes", "replace", "symbolic-ref"}
_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
_BRANCH_CHANGES = {"-d", "-D", "-m", "-M", "-f", "-c", "-C", "--delete", "--move", "--force", "--copy"}
_INSTALL_SUBCOMMANDS = {"install", "i", "ci", "add", "remove", "rm", "uninstall", "update", "up", "upgrade", "link",
                        "dlx", "create", "init"}
_EXTENSIONS = re.compile(r"\.(exe|cmd|bat|com|ps1|sh)$", re.IGNORECASE)


@dataclass(frozen=True)
class _Context:
    e2e_config: str | None
    qa: bool
    ux: bool


def names_path(command: str, paths) -> bool:
    def normalize(text):
        return re.sub(r"[\\/]+", "/", str(text)).casefold().rstrip("/")

    command = normalize(command)
    return any(re.search(re.escape(path) + r"""(?=$|[/\s"'`);|])""", command)
               for path in map(normalize, paths) if path and path != ".")


def forbidden_command(command: str, *, e2e_config: str | None = None, qa: bool = False, ux: bool = False,
                      forbidden_paths=()) -> str | None:
    """The G15 rule a Codex shell command breaks, or None.

    `e2e_config` is the Harness-staged Playwright config of a turn whose services the Harness runs: browser tests
    naming only that config are allowed. A QA turn (`qa`) may run only `npx playwright test <its specs> --config
    <QA config>`. SU roles (`ux`) use the browser through MCP and may run only `playwright test` on journeys with the
    QA config or on tests/e2e specs with the turn's e2e config (owner 2026-12-01).
    """

    code = _unwrap(command)
    if names_path(command, forbidden_paths) or names_path(code, forbidden_paths):
        return "acceptance isolation"
    return _code(code, _Context(e2e_config, qa, ux), 0)


# The Codex log line ---------------------------------------------------------------------------------------------

_WRAPPER = re.compile(
    r"""^\s*(?P<prog>"[^"]*"|\S+)\s+(?:-(?:NoProfile|NonInteractive|NoLogo)\s+|-ExecutionPolicy\s+\S+\s+)*"""
    r"""-Command\s+(?P<arg>.*?)\s*$""",
    re.IGNORECASE | re.DOTALL,
)
_SHELL_QUOTED_ARGUMENT = re.compile(r"""'[^']*'(?:"(?:[^"\\]|\\.)*"'[^']*')*""", re.DOTALL)


def _unwrap(command: str) -> str:
    """The PowerShell code inside Codex's `"<powershell>" -Command <arg>` log line, or the line itself."""

    wrapped = _WRAPPER.match(command)
    if not wrapped or _name(wrapped["prog"].strip('"')) not in _SHELLS:
        return command
    arg = wrapped["arg"]
    if len(arg) >= 2 and arg[0] == arg[-1] == "'":
        # Codex can render one argument as alternating single- and double-quoted fragments.
        if _SHELL_QUOTED_ARGUMENT.fullmatch(arg):
            return shlex.split(arg)[0]
        return arg[1:-1]
    if arg.startswith('"'):
        return " ".join(_argv(arg))
    return arg


def _argv(text: str) -> list[str]:
    """Split a Windows command line like CommandLineToArgvW: quotes group, `\\"` is a quote, `""` inside quotes too."""

    args: list[str] = []
    buf: list[str] = []
    quoted = started = False
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            j = i
            while j < len(text) and text[j] == "\\":
                j += 1
            if j < len(text) and text[j] == '"':
                buf.append("\\" * ((j - i) // 2))
                if (j - i) % 2:
                    buf.append('"')
                    j += 1
                i, started = j, True
                continue
            buf.append(text[i:j])
            i, started = j, True
            continue
        if char == '"':
            if quoted and text[i + 1:i + 2] == '"':
                buf.append('"')
                i += 2
                continue
            quoted, started = not quoted, True
            i += 1
            continue
        if char in " \t" and not quoted:
            if started:
                args.append("".join(buf))
                buf, started = [], False
            i += 1
            continue
        buf.append(char)
        i, started = i + 1, True
    if started:
        args.append("".join(buf))
    return args


# PowerShell-like code -------------------------------------------------------------------------------------------

def _group(code: str, start: int, opening: str, closing: str) -> tuple[int, str]:
    """End index and content of the bracket group opening at `start` (quotes inside are skipped)."""

    depth, quote, j = 0, None, start
    while j < len(code):
        char = code[j]
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return j + 1, code[start + 1:j]
        j += 1
    return len(code), code[start + 1:]


def _parse(code: str) -> tuple[list[list[tuple[str, bool]]], list[str]]:
    """Commands of the code as (word, quoted) lists, and the nested code that also runs ($(), (), {})."""

    commands: list[list[tuple[str, bool]]] = []
    nested: list[str] = []
    words: list[tuple[str, bool]] = []
    buf: list[str] = []
    state = {"quoted": False, "started": False}

    def word():
        if state["started"]:
            words.append(("".join(buf), state["quoted"]))
        buf.clear()
        state.update(quoted=False, started=False)

    def command():
        nonlocal words
        word()
        if words:
            commands.append(words)
        words = []

    i = 0
    while i < len(code):
        char = code[i]
        if char == "`" and i + 1 < len(code):
            buf.append(code[i + 1])
            state["started"] = True
            i += 2
        elif char == "'":
            j, text = i + 1, []
            while j < len(code):
                if code[j] == "'":
                    if code[j + 1:j + 2] == "'":
                        text.append("'")
                        j += 2
                        continue
                    break
                text.append(code[j])
                j += 1
            buf.append("".join(text))
            state.update(quoted=True, started=True)
            i = j + 1
        elif char == '"':
            j, text = i + 1, []
            while j < len(code) and code[j] != '"':
                if code[j] in "`\\" and code[j + 1:j + 2] == '"':  # PowerShell `" and the argv habit \"
                    text.append('"')
                    j += 2
                    continue
                if code[j] == "$" and code[j + 1:j + 2] == "(":  # "$(...)" runs inside double quotes
                    end, inner = _group(code, j + 1, "(", ")")
                    nested.append(inner)
                    text.append(code[j:end])
                    j = end
                    continue
                text.append(code[j])
                j += 1
            buf.append("".join(text))
            state.update(quoted=True, started=True)
            i = j + 1
        elif char in "$@" and code[i + 1:i + 2] == "(" or char in "({":
            start = i + 1 if char in "$@" else i
            end, inner = _group(code, start, code[start], ")" if code[start] == "(" else "}")
            nested.append(inner)
            buf.append(code[i:end])
            state["started"] = True
            i = end
        elif char in ";\r\n":
            command()
            i += 1
        elif char == "|":
            command()
            i += 2 if code[i + 1:i + 2] == "|" else 1
        elif char == "&":
            if code[i + 1:i + 2] == "&":
                command()
                i += 2
            else:
                word()
                words.append(("&", False))
                i += 1
        elif char in "<>":
            if "".join(buf) in ("1", "2", "3", "4", "5", "6", "*"):
                buf.clear()  # the stream number of `2>&1`, not an argument
                state.update(quoted=False, started=False)
            command()  # a redirect target is a file, never a program
            i += 1
        elif char in " \t":
            word()
            i += 1
        else:
            buf.append(char)
            state["started"] = True
            i += 1
    command()
    return commands, nested


def _code(code: str, ctx: _Context, depth: int) -> str | None:
    if depth > 8:
        return "opaque command"
    commands, nested = _parse(code)
    for words in commands:
        rule = _command(words, ctx, depth)
        if rule:
            return rule
    for inner in nested:
        rule = _code(inner, ctx, depth + 1)
        if rule:
            return rule
    return None


def _name(word: str) -> str:
    return _EXTENSIONS.sub("", re.split(r"[\\/]", word.strip())[-1]).lower()


def _command(words: list[tuple[str, bool]], ctx: _Context, depth: int) -> str | None:
    if any(not quoted and _DOTNET_NETWORK.search(value) for value, quoted in words):
        return "network"
    values = [value for value, _ in words]
    if values[:1] == ["."]:
        return "opaque command"  # dot-sourcing runs a script file
    if values[:1] == ["&"]:
        values = values[1:]
        if not values or values[0].startswith(("$", "(", "@")):
            return "opaque command"  # & $program / . $script
        if re.match(r"\.{1,2}[\\/]|[A-Za-z0-9_-]+[\\/]", values[0]) and re.search(r"\.(exe|com)$", values[0], re.I):
            return "opaque command"  # an executable inside the worktree
    if values and _name(values[0]) == "rtk":
        values = values[2:] if values[1:2] and values[1].lower() == "proxy" else values[1:]
    while values and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", values[0]):
        values = values[1:]  # `FOO=1 program` (POSIX shells)
    if not values or values[0].startswith(("$", "@", "[", "(", "{", "#", "-")) or (
            "=" in values[0] and not re.match(r"[A-Za-z]:[\\/]", values[0])):
        return None  # an assignment, expression or comment; nested code was collected by the parser
    if re.match(r"\.{1,2}[\\/]", values[0]) and re.search(r"\.(exe|com)$", values[0], re.I):
        return "opaque command"
    return _program(_name(values[0]), values[1:], ctx, depth)


def _first_operand(args: list[str], value_options: frozenset[str] = frozenset()) -> tuple[int, str | None]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in value_options else 1
    return i, args[i] if i < len(args) else None


def _program(prog: str, args: list[str], ctx: _Context, depth: int) -> str | None:
    lowered = [arg.lower() for arg in args]
    if ctx.ux and (prog in {"chrome", "chrome-headless-shell", "chromium", "google-chrome", "msedge", "firefox"}
                   or (prog == "vitest" and any(arg.startswith("--browser") for arg in lowered))):
        return "browser tests"
    if prog in _SHELLS:
        for i, arg in enumerate(lowered):
            if arg in ("-encodedcommand", "-enc", "-ec", "-e", "-file", "-f"):
                return "opaque command"
            if len(arg) > 1 and "-command".startswith(arg):
                return _code(" ".join(args[i + 1:]), ctx, depth + 1)
        return None
    if prog == "cmd":
        for i, arg in enumerate(lowered):
            if arg in ("/c", "/k"):
                return _code(" ".join(args[i + 1:]), ctx, depth + 1)
        return None
    if prog in _POSIX_SHELLS:
        for i, arg in enumerate(lowered):
            if re.fullmatch(r"-[a-z]*c", arg):
                return _code(" ".join(args[i + 1:]), ctx, depth + 1)
        return None
    if prog in ("npx", "pnpx"):
        i = 0
        while i < len(args) and args[i].startswith("-"):
            if lowered[i] in ("-y", "--yes", "-p", "--package") or lowered[i].startswith("--package="):
                return "package install"
            i += 1
        if i < len(args) and re.search(r".@", args[i]):
            return "package install"  # `npx name@version` asks the registry for that version
        return _program(_name(args[i]), args[i + 1:], ctx, depth) if i < len(args) else None
    if prog in ("npm", "pnpm", "yarn"):
        return _package_manager(prog, args, lowered, ctx, depth)
    if prog in ("node", "bun", "deno") or re.fullmatch(r"python[0-9.]*|py", prog):
        return _interpreter(prog, args, lowered, ctx, depth)
    if prog in _RUNNERS:
        _, script = _first_operand(args)
        return "database change" if script and _SCRIPT_DB.search(_name(script)) else None
    if prog == "playwright":
        return _playwright(args, ctx)
    if prog == "modern-web-guidance":
        # Its CLI also installs, updates and opts in skills; agents only read guides (owner 2026-12-01).
        _, sub = _first_operand(lowered, frozenset({"--skill-version"}))
        return None if sub in (None, "search", "list", "retrieve") else "package install"
    if prog == "vite":
        return None if lowered[:1] == ["build"] else "server"
    if prog == "prisma":
        _, sub = _first_operand(lowered, frozenset({"--schema"}))
        return {"migrate": "database change", "db": "database change", "studio": "server"}.get(sub or "")
    if prog == "git":
        return _git(args)
    if prog == "rg":
        for i, arg in enumerate(lowered):
            if arg == "--pre" and i + 1 < len(args):
                return _program(_name(args[i + 1]), [], ctx, depth) or "opaque command"
            if arg.startswith("--pre="):
                return _program(_name(args[i][6:]), [], ctx, depth) or "opaque command"
        return None
    if prog in ("pip", "pip3"):
        return "package install" if lowered[:1] == ["install"] else None
    if prog == "reg":
        return "system change" if lowered[:1] in (["add"], ["delete"], ["import"]) else None
    for rule, programs in (("container", _CONTAINER), ("database client", _DB_CLIENT), ("network", _NETWORK),
                           ("server", _SERVERS), ("process control", _PROCESS), ("system change", _SYSTEM),
                           ("opaque command", _OPAQUE), ("package install", _INSTALLERS)):
        if prog in programs:
            return rule
    return None


def _package_manager(prog, args, lowered, ctx, depth):
    if ctx.ux and any(arg.startswith("--browser") or re.search(r"(^|[:_-])(e2e|playwright|browser)($|[:_-])", arg)
                      for arg in lowered):
        return "browser tests"
    sub, rest = (lowered[0], args[1:]) if args else ("", [])
    if sub in _INSTALL_SUBCOMMANDS:
        return "package install"
    if sub in ("exec", "x"):
        rest = rest[1:] if rest[:1] == ["--"] else rest
        return _program("npx", rest, ctx, depth)
    if sub in ("run", "run-script", "rum"):
        script = rest[0] if rest else ""
    elif prog != "npm" or sub in ("start", "test", "restart", "stop"):
        script = args[0] if args else ""  # `yarn dev`, `pnpm seed`, `npm start`
    else:
        return None
    if re.fullmatch(r"dev|start|preview|serve", script, re.IGNORECASE):
        return "server"
    if re.fullmatch(r"db:\S*|seed|test:e2e|e2e|verify\S*", script, re.IGNORECASE):
        return "database change"
    return None


def _interpreter(prog, args, lowered, ctx, depth):
    python = prog not in ("node", "bun", "deno")
    code_flags = ("-c",) if python else ("-e", "--eval", "-p", "--print")
    i = 0
    while i < len(args) and args[i].startswith("-"):
        flag = lowered[i]
        if flag in code_flags or (not python and flag.startswith(("--eval=", "--print="))):
            code = args[i + 1] if "=" not in flag and i + 1 < len(args) else args[i].partition("=")[2]
            return "inline script" if _INLINE_CODE.search(code) else None
        if python and flag == "-m":
            module, rest = (lowered[i + 1], lowered[i + 2:]) if i + 1 < len(args) else ("", [])
            if module == "pip" and rest[:1] == ["install"]:
                return "package install"
            return "server" if module == "http.server" else None
        i += 2 if flag in ("-x", "-w", "-r", "--require", "--import", "--loader") else 1
    if i >= len(args):
        return None
    script = args[i].replace("\\", "/")
    found = re.search(r"node_modules/(?:\.bin/)?(@[^/]+/)?([^/]+)", script)
    if found:
        package = "playwright" if found.group(1) == "@playwright/" else _name(found.group(2))
        return _program(package, args[i + 1:], ctx, depth)
    return "database change" if _SCRIPT_DB.search(_name(script)) else None


# Flags that only change how a run is selected or printed (owner 2026-11-29: `--reporter=list` of qa-g5 was blocked);
# None = a flag without a value. Anything else, `--ui` and `--debug` included, still breaks G15.
_PLAYWRIGHT_FLAGS = {
    "--reporter": re.compile(r"list|line|dot"), "-g": None, "--grep": None, "--grep-invert": None, "-x": None,
    "--max-failures": re.compile(r"[0-9]{1,3}"), "--workers": re.compile(r"1"), "-j": re.compile(r"1"),
    "--timeout": re.compile(r"[0-9]{1,7}"), "--output": re.compile(r"test-results/hoc-qa-[a-z0-9-]+"),
}
_PLAYWRIGHT_VALUELESS = {"-x"}
_PLAYWRIGHT_SERVES = {"--ui", "--ui-port", "--ui-host", "--debug"}


def _playwright(args: list[str], ctx: _Context) -> str | None:
    if not args or args[0].lower() != "test":
        return "browser tests"  # show-report and codegen serve pages, install downloads
    if any(arg.split("=", 1)[0] in _PLAYWRIGHT_SERVES for arg in args):
        return "browser tests"
    if ctx.ux:
        # SU: ux reruns the journeys and browser specs its UI change touches (owner 2026-12-01), nothing else
        ok = _run_ok(args[1:], QA_CONFIG, _QA_SPEC) or bool(
            ctx.e2e_config and _run_ok(args[1:], ctx.e2e_config, _E2E_SPEC))
        return None if ok else "browser tests"
    if ctx.qa:
        return None if ctx.e2e_config == QA_CONFIG and _run_ok(args[1:], QA_CONFIG, _QA_SPEC) else "browser tests"
    if ctx.e2e_config and _uses_only_config(" ".join(args), ctx.e2e_config):
        return None
    return "browser tests"


def _run_ok(args: list[str], wanted: str, spec_pattern: re.Pattern[str]) -> bool:
    """`<specs matching spec_pattern> --config <wanted>` plus only the harmless flags above."""

    specs, config, i = [], [], 0
    while i < len(args):
        arg = args[i].replace("\\", "/")
        name, has_value, value = arg.partition("=")
        if name == "--config":
            if not has_value:
                i += 1
                value = args[i].replace("\\", "/") if i < len(args) else ""
            config.append(value)
        elif name in _PLAYWRIGHT_FLAGS:
            if not has_value and name not in _PLAYWRIGHT_VALUELESS:
                i += 1
                value = args[i] if i < len(args) else ""
            pattern = _PLAYWRIGHT_FLAGS[name]
            if pattern is not None and not pattern.fullmatch(value.replace("\\", "/")):
                return False
        elif arg.startswith("-"):
            return False
        else:
            specs.append(arg)
        i += 1
    return config == [wanted] and bool(specs) and all(spec_pattern.fullmatch(spec) for spec in specs)


def _git(args: list[str]) -> str | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_VALUE_OPTIONS else 1
    sub = args[i].lower() if i < len(args) else ""
    rest = args[i + 1:]
    if sub in _GIT_HISTORY:
        return "git history"
    if sub == "checkout" and rest[:1] != ["--"]:
        return "git history"
    if sub == "branch" and any(arg in _BRANCH_CHANGES or arg.startswith(("--delete", "--move")) for arg in rest):
        return "git history"
    return None


def _uses_only_config(command: str, config: str) -> bool:
    configs = re.findall(r"--config(?:=|\s+)[\"']?([^\s\"';|&]+)", command.replace("\\", "/"))
    return bool(configs) and all(item == config for item in configs)
