"""Chạy một file Playwright cần dữ liệu riêng và trả kết quả của đúng spec đó.

Harness cũng chép module này thành `run_finding.py` để người viết test dùng
cùng cách chọn spec và cấp môi trường như lượt kiểm tự động.

    `run` kiểm đường dẫn → `seed_spec_environment` mở dịch vụ cho case
        → `spec_filter` chọn file → `child_env` cấp biến môi trường → đọc báo cáo

Chỉ chấp nhận file đúng mẫu trong `tests/e2e/`. Context manager trả lại môi
trường đã mượn kể cả khi Playwright gặp lỗi."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen


@contextmanager
def seed_spec_environment(session):
    def post(path):
        request = Request(session["SDLC_SEED_URL"] + path, method="POST",
                          headers={"X-SDLC-Token": session["SDLC_SEED_TOKEN"]})
        with urlopen(request, timeout=300) as response:
            return json.load(response)

    case = post("/spec")
    try:
        yield {"SEED_CASE_API_URL": case["apiUrl"], "SEED_CASE_DATABASE_URL": case["databaseUrl"]}
    finally:
        post("/close/" + case["id"])


def spec_filter(path):
    # Playwright treats a file argument as a regular expression on a platform-native path.
    return r"[/\\]" + r"[/\\]".join(re.escape(part) for part in path.split("/")) + "$"


def child_env(source, case):
    keys = {"path", "pathext", "systemroot", "windir", "comspec", "home", "userprofile", "appdata",
            "localappdata", "temp", "tmp", "tmpdir", "lang", "playwright_browsers_path", "ci"}
    env = {**{k: v for k, v in source.items() if k.lower() in keys}, **case,
           "DATABASE_URL": case["SEED_CASE_DATABASE_URL"]}
    npm = shutil.which("npm")
    if npm:
        launcher = Path(npm).resolve()
        cli = launcher if launcher.name == "npm-cli.js" else launcher.parent / "node_modules/npm/bin/npm-cli.js"
        if cli.is_file():
            env["npm_execpath"] = str(cli)
    return env


def run(root, filename):
    file = root / filename
    if (not filename.startswith("tests/e2e/") or "\\" in filename or ":" in filename or
            not filename.endswith(".seed.spec.ts") or file.resolve() != file or not file.is_file()):
        raise ValueError("Expected a repo-relative tests/e2e/*.seed.spec.ts file")
    node = shutil.which("node")
    cli = root / "node_modules/@playwright/test/cli.js"
    if not node or not cli.is_file():
        raise ValueError("The repository Playwright installation is unavailable")
    with seed_spec_environment(os.environ) as case, tempfile.TemporaryDirectory(dir=root / "docs/sdlc-local") as directory:
        report = Path(directory) / "report.json"
        argv = [node, str(cli), "test", spec_filter(filename), "--config", "docs/sdlc-local/playwright.harness.config.ts",
                "--workers=1", "--retries=0", "--reporter=json", "--global-timeout=240000"]
        env = {**child_env(os.environ, case), "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report),
               "TEMP": directory, "TMP": directory, "TMPDIR": directory, "PWTEST_CACHE_DIR": directory}
        with subprocess.Popen(argv, cwd=root, env=env, start_new_session=os.name != "nt") as process:
            try:
                exit_code = process.wait(timeout=270)
            finally:
                if process.poll() is None:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
        if not report.is_file():
            raise ValueError("Playwright produced no JSON report")
        data = json.loads(report.read_bytes())
        def cases(suite):
            for spec in suite.get("specs", ()):
                if (Path(data["config"]["rootDir"]) / spec["file"]).resolve() != file:
                    raise ValueError("Unexpected spec in Playwright report")
                for test in spec["tests"]:
                    results = test["results"]
                    status = results[0]["status"] if len(results) == 1 else "invalid"
                    print(f"{spec['title']}: {status}", flush=True)
                    for result in results:
                        for error in result.get("errors", ()):
                            print(str(error.get("message", ""))[-3000:], file=sys.stderr)
                    yield status == "passed" and test["expectedStatus"] == "passed"
            for nested in suite.get("suites", ()):
                yield from cases(nested)
        passed = list(cases(data))
        for error in data.get("errors", ()):
            print(str(error.get("message", ""))[-3000:], file=sys.stderr)
        return 0 if passed and all(passed) and not exit_code and not data.get("errors") else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python docs/sdlc-local/run_finding.py tests/e2e/name.seed.spec.ts")
    sys.exit(run(Path.cwd().resolve(), sys.argv[1]))
