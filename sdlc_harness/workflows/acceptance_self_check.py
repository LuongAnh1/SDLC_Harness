"""Check the acceptance source contract without executing tests or reading the target repo."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

from ..agents.developer import hoc_merge_queue as git
from ..core.console import utf8_console
from ..agents.developer.hoc_qa_packets import QA_DENIED_NAMES
from .acceptance_checks import (
    check_appended_decisions, parse_action_review, parse_baseline_review, parse_check_draft, parse_decision_review,
    parse_review, parse_test_review, parse_triage,
)

_IDENT = re.compile(r"(?:[^\W\d]|[$])[\w$]*")
_TOKEN = re.compile(
    r"\s+|//[^\r\n]*|/\*.*?\*/|'(?:\\.|[^'\\\r\n])*'|\"(?:\\.|[^\"\\\r\n])*\""
    r"|`(?:\\.|[^`\\])*`|(?:[^\W\d]|[$])[\w$]*|\?\.|=>|\.\.\.|.",
    re.DOTALL,
)
_IMPORTS = {"./harness": {"test", "expect", "qaStep", "uniqueName", "reseed"}, "./adapter": {"app"}}
_CLOSE = {"(": ")", "[": "]", "{": "}"}
CHECK_INPUT = "self-check-input.json"
_CHECK_VERDICT = ("Check", "Verdict", "Problem")
_REVIEW_MODES = {
    "checks-review": (parse_review, (_CHECK_VERDICT, ("AC", "Missing outcome"))),
    "tests-review": (parse_test_review, (_CHECK_VERDICT,)),
    "adapter-honesty": (parse_action_review, (("Action", "Verdict", "Problem"),)),
    "baseline-review": (parse_baseline_review, (_CHECK_VERDICT,)),
    "triage": (parse_triage, ((*_CHECK_VERDICT, "Unit"),)),
    "decision-review": (parse_decision_review, (_CHECK_VERDICT,)),
}


def output_paths(checks: list[dict]) -> set[str]:
    return {"adapter.d.ts", *(f"tests/{row['ac_id'].lower()}.acc.ts" for row in checks)}


def _source_file(root: Path, name: str) -> Path:
    file = root / name
    if file.resolve() != file or not file.is_file():
        raise ValueError(f"{name}: missing or unsafe file")
    return file


def _source(root: Path, name: str) -> str:
    return _source_file(root, name).read_text(encoding="utf-8-sig")


def _lex(text: str, newlines: set[int] | None = None) -> list[str]:
    tokens, end = [], 0
    for match in _TOKEN.finditer(text):
        word = match[0]
        if word.isspace() or word.startswith(("//", "/*")):
            continue
        if newlines is not None and "\n" in text[end:match.start()]:
            newlines.add(len(tokens))
        end = match.end()
        tokens.append(word)
    if any(word in {"'", '"', "`"} for word in tokens):
        raise ValueError("Unterminated string literal")
    return tokens


def _pairs(tokens: list[str]) -> dict[int, int]:
    pairs, stack = {}, []
    for index, token in enumerate(tokens):
        if token in _CLOSE:
            stack.append(index)
        elif token in _CLOSE.values():
            if not stack or _CLOSE[tokens[stack[-1]]] != token:
                raise ValueError(f"Unbalanced delimiter {token}")
            pairs[stack.pop()] = index
    if stack:
        raise ValueError("Unclosed delimiter")
    return pairs


def _split(tokens: list[str], pairs: dict[int, int], begin: int, end: int) -> list[list[str]]:
    start = pos = begin
    values = []
    while pos < end:
        if tokens[pos] == ",":
            values.append(tokens[start:pos])
            start = pos + 1
        pos = pairs.get(pos, pos) + 1
    if start < end:
        values.append(tokens[start:end])
    return values


def _literal(token: str) -> str | None:
    if len(token) >= 2 and token[0] in "'\"`" and token[-1] == token[0] and "${" not in token:
        return token[1:-1]
    return None


def _adapter(text: str) -> set[str]:
    newlines: set[int] = set()
    tokens = _lex(text, newlines)
    pairs = _pairs(tokens)
    declarations = [i + 2 for i in range(len(tokens) - 2) if tokens[i:i + 3] == ["interface", "AcceptanceApp", "{"]]
    if len(declarations) != 1:
        raise ValueError("adapter.d.ts must declare one AcceptanceApp interface")
    if any(word in QA_DENIED_NAMES or word == "import" for word in tokens):
        raise ValueError("adapter.d.ts must use local domain declarations and no denied name")
    start, = declarations
    if start < 3 or tokens[start - 3] != "export":
        raise ValueError("adapter.d.ts must export the AcceptanceApp interface")
    actions = set()
    # Keep the comment tokens alongside the ordinary source tokens to check the action documentation.
    documents = {}
    index = 0
    comment = ""
    for match in _TOKEN.finditer(text):
        word = match[0]
        if word.isspace():
            continue
        if word.startswith(("//", "/*")):
            comment = word
        else:
            documents[index] = comment
            index += 1
            comment = ""
    i, angle, boundary = start + 1, 0, True
    while i < pairs[start]:
        token = tokens[i]
        following = tokens[i + 1:i + 3]
        declarator = following[:1] in (["("], [":"], ["<"]) or following[:2] in (["?", "("], ["?", ":"], ["?", "<"])
        if angle == 0 and token in {";", ","}:
            boundary = True
        elif angle == 0 and token == "readonly" and (boundary or i in newlines):
            boundary = True
        elif angle == 0 and (boundary or (i in newlines and tokens[i - 1] not in {"?", ":", "=>", "|", "&"})
                             ) and _IDENT.fullmatch(token) and declarator:
            doc = documents[i] or (documents.get(i - 1, "") if tokens[i - 1] == "readonly" else "")
            if not doc.startswith("/**") or not doc[3:-2].strip(" *\r\n\t"):
                raise ValueError(f"AcceptanceApp action {token} needs a doc comment")
            signature = i + (2 if following[:1] == ["?"] else 1)
            while signature < pairs[start] and tokens[signature] not in {"(", ":", ";", "}"}:
                signature += 1
            if tokens[signature] == "(":
                result = pairs[signature] + 1
                typed = tokens[result:result + 1] == [":"] and tokens[result + 1] not in {";", "}"}
            else:
                end = pairs.get(signature + 1, 0)
                typed = (tokens[signature:signature + 2] == [":", "("] and end
                         and tokens[end + 1:end + 2] == ["=>"] and tokens[end + 2] not in {";", "}"})
            if not typed:
                raise ValueError(f"AcceptanceApp action {token} needs an explicit result type")
            actions.add(token)
            boundary = False
        if token == "<":
            angle += 1
        elif token == ">" and angle:
            angle -= 1
        i = pairs.get(i, i) + 1
    return actions


def _test(text: str, path: str, checks: dict[str, dict], actions: set[str], api_actions: set[str],
          web_actions: set[str]) -> set[str]:
    tokens = _lex(text)
    pairs = _pairs(tokens)
    imported, covered, end_of_import = set(), set(), -1
    web_until = -1
    for i, word in enumerate(tokens):
        if i <= end_of_import:
            continue
        look = tokens[i + 1:i + 4]
        if word in QA_DENIED_NAMES:
            raise ValueError(f"{path}: denied name {word}")
        if word.startswith("`") and "${" in word:
            # Check executable template substitutions too, while keeping ordinary literal text inert.
            for expression in re.findall(r"(?<!\\)\$\{([^{}]*)\}", word, re.DOTALL):
                if any(token in {*QA_DENIED_NAMES, "import", "app", "qaStep"} for token in _lex(expression)):
                    raise ValueError(f"{path}: use module bindings and qaStep outside template substitutions")
            if re.search(r"(?<!\\)\$\{[^}]*\{", word):
                raise ValueError(f"{path}: move nested template expressions into a local variable")
        if word == "import":
            close = pairs.get(i + 1, 0)
            source = tokens[close + 2:close + 3]
            module = _literal(source[0]) if source else None
            names = tokens[i + 2:close:2]
            if (look[:1] != ["{"] or tokens[close + 1:close + 2] != ["from"] or module not in _IMPORTS
                    or not names or set(names) - _IMPORTS[module]
                    or any(token != "," for token in tokens[i + 3:close:2]) or imported.intersection(names)
                    or len(set(names)) != len(names)):
                raise ValueError(f"{path}: imports must use the allowed named bindings from ./harness and ./adapter")
            imported.update(names)
            end_of_import = close + 2
        elif word == "export" and look[:1] in (["*"], ["{"]):
            raise ValueError(f"{path}: re-exporting modules is outside the test contract")
        elif word == "app":
            if "app" not in imported or look[:1] not in (["."], ["?."]) or len(look) < 2 or look[1] not in actions:
                raise ValueError(f"{path}: undeclared app action {''.join([word, *look[:2]])}")
            (api_actions if i > web_until else web_actions).add(look[1])
        elif word == "qaStep" and look[:1] == ["("]:
            arguments = _split(tokens, pairs, i + 2, pairs[i + 1])
            if ("qaStep" not in imported or len(arguments) != 4 or not all(arguments)
                    or arguments[0][:1] != ["["] or arguments[0][-1:] != ["]"] or len(arguments[1]) != 1):
                raise ValueError(f"{path}: expected qaStep([literal check IDs], layer, title, fn)")
            ids = arguments[0][1:-1:2]
            layer = _literal(arguments[1][0])
            if layer == "web":
                web_until = pairs[i + 1]
            if not ids or any(token != "," for token in arguments[0][2:-1:2]):
                raise ValueError(f"{path}: qaStep needs a non-empty array of literal check IDs")
            for token in ids:
                check = _literal(token)
                if check not in checks:
                    raise ValueError(f"{path}: unknown check {token}")
                if path != f"tests/{checks[check]['ac_id'].lower()}.acc.ts":
                    raise ValueError(f"{path}: {check} belongs to another AC file")
                if layer != checks[check]["layer"]:
                    raise ValueError(f"{path}: {check} requires layer {checks[check]['layer']}")
                covered.add(check)
    return covered


def check_tests(root: Path, checks: list[dict], *, extra_writes=(), check_scope: bool = True,
                web: bool = False) -> set[str]:
    outputs = output_paths(checks)
    if check_scope and (root / ".git").is_dir():
        outside = {row[3:] for row in git._paths(git._status(root))} - outputs - set(extra_writes)
        if outside:
            raise ValueError("Only the expected tests and adapter.d.ts may change: " + ", ".join(sorted(outside)))
    expected = outputs - {"adapter.d.ts"}
    folder = root / "tests"
    if folder.resolve() != folder or not folder.is_dir():
        raise ValueError("Expected one tests/<ac-n>.acc.ts per approved AC")
    actual = {path.relative_to(root).as_posix() for path in folder.iterdir()}
    if expected != actual:
        raise ValueError(f"Expected one file per AC. Missing: {sorted(expected - actual)}. Extra: {sorted(actual - expected)}.")
    actions = _adapter(_source(root, "adapter.d.ts"))
    by_id = {row["id"]: row for row in checks}
    covered, api_actions, web_actions = set(), set(), set()
    for path in sorted(expected):
        covered.update(_test(_source(root, path), path, by_id, actions, api_actions, web_actions))
    if by_id.keys() - covered:
        raise ValueError("Missing qaStep coverage for " + ", ".join(sorted(by_id.keys() - covered)))
    return web_actions if web else api_actions


def review_command(mode: str) -> str:
    command = f"python self_check.py {mode} --review -"
    lines = []
    for header in _REVIEW_MODES[mode][1]:
        lines += ["| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * len(header)) + " |", "<your rows>", ""]
    return "\n".join([
        "Before answering, pipe your draft tables to the Harness self-check without writing a file. "
        "Fix any issues and answer only when it prints OK, using the same tables.",
        "Use one PowerShell command with a here-string. Put the closing '@ at the start of its line:",
        "@'", *lines, f"'@ | {command}",
    ])


def parse_review_answer(mode: str, answer: str, arguments):
    parser, _ = _REVIEW_MODES[mode]
    return parser(answer, *arguments)


def main(root: Path, argv=(), *, extra_writes=()) -> int:
    utf8_console()
    try:
        mode = argv[0] if argv else "tests"
        if mode == "tests" and len(argv) <= 1:
            check_tests(root, json.loads(_source(root, "checks.json"))["checks"], extra_writes=extra_writes)
        else:
            context = json.loads(_source(root, CHECK_INPUT))
            if context["mode"] != mode:
                raise ValueError(f"This turn has staged inputs for {context['mode']}, not {mode}")
            if mode == "checks" and len(argv) == 1:
                parse_check_draft(_source_file(root, "checks.md").read_bytes(),
                                  _source_file(root, "addendum.md").read_bytes(),
                                  context["previous"].encode("utf-8"), context["ac_ids"])
            elif mode == "addendum" and len(argv) == 1:
                check_appended_decisions(_source_file(root, "addendum.md").read_bytes(),
                                         context["previous"].encode("utf-8"), *context["arguments"])
            elif mode in _REVIEW_MODES and tuple(argv[1:]) == ("--review", "-"):
                parse_review_answer(mode, sys.stdin.read(), context["arguments"])
            else:
                raise ValueError("Use self_check.py checks, tests, addendum, or a review mode with --review -")
    except (OSError, ValueError, KeyError, git._GitError) as exc:
        print(exc)
        return 1
    print("Acceptance self-check passed" if mode == "tests" else "OK")
    return 0


def check_api_adapter(root: Path, checks: list[dict]) -> set[str]:
    return check_adapter(root, checks, "api")


def check_adapter(root: Path, checks: list[dict], layer: str, *, full: bool = False) -> set[str]:
    """Check direct declarations and imports before running the temporary TypeScript project."""
    permitted = {"adapter/api.ts", "adapter/web.ts"} if full else {"adapter/api.ts"}
    required = check_tests(root, checks, extra_writes=permitted, web=layer == "web")
    tokens = _lex(_source(root, f"adapter/{layer}.ts"))
    pairs = _pairs(tokens)
    allowed_modules = {"../adapter-contract", "../transport"}
    for i, word in enumerate(tokens):
        look = tokens[i + 1:i + 3]
        if word in {"expect", "assert", "qaStep", *QA_DENIED_NAMES} or (word == "test" and look[:1] == ["("]):
            raise ValueError(f"Adapter may not use {word}")
        if word == "import" or (word == "export" and look[:1] in (["*"], ["{"])):
            begin = i + (2 if look[:1] == ["type"] else 1)
            end = pairs.get(begin)
            if (word != "import" or tokens[begin:begin + 1] != ["{"] or end is None
                    or tokens[end + 1:end + 2] != ["from"] or end + 2 >= len(tokens)
                    or _literal(tokens[end + 2]) not in allowed_modules):
                raise ValueError("Adapter imports must use the contract or transport, outside test files")
        if word.startswith("`") and "${" in word:
            if re.search(r"\b(?:expect|assert|qaStep|test|import)\b", word):
                raise ValueError("Adapter may not execute test or import code in template expressions")
    starts = [i + 3 for i in range(len(tokens) - 2) if tokens[i:i + 3] == ["export", "const", layer]]
    if len(starts) != 1:
        raise ValueError(f"Export one {layer} object with the implemented domain actions")
    cursor, = starts
    while cursor < len(tokens) and tokens[cursor] not in {"=", ";"}:
        cursor += 1
    begin = cursor + 1
    if tokens[cursor:begin + 1] != ["=", "{"]:
        raise ValueError(f"Export {layer} as an object literal")
    implemented = set()
    for member in _split(tokens, pairs, begin + 1, pairs[begin]):
        if member[:1] == ["async"]:
            member = member[1:]
        if len(member) >= 2 and _IDENT.fullmatch(member[0]) and member[1] in {"(", ":"}:
            implemented.add(member[0])
    if required - implemented:
        raise ValueError(f"Missing {'web' if layer == 'web' else 'API/data'} actions: " + ", ".join(sorted(required - implemented)))
    return implemented
