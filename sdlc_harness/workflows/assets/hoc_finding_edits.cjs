// Check the source surrounding authorized Playwright calls without executing the spec.
const fs = require("node:fs");
const ts = require(require.resolve("typescript", { paths: [process.cwd()] }));
const input = JSON.parse(fs.readFileSync(0, "utf8"));
function inspect(source) {
  const file = ts.createSourceFile(input.path, source, ts.ScriptTarget.Latest, true);
  if (file.parseDiagnostics.length) throw Error("Invalid spec syntax");
  const cases = [];
  function visit(node) {
    if (ts.isExpressionStatement(node) && ts.isCallExpression(node.expression)) {
      const call = node.expression;
      const start = node.getStart(file);
      const line = file.getLineAndCharacterOfPosition(start).line + 1;
      if (call.expression.getText(file) === "test") {
        const lineStart = file.getPositionOfLineAndCharacter(line - 1, 0);
        const indent = source.slice(lineStart, start);
        const ending = /^[ \t]*(?:\n|$)/.exec(source.slice(node.end));
        const standalone = /^[ \t]*$/.test(indent) && ending !== null;
        const prefix = standalone ? indent : "";
        const suffix = standalone ? ending[0] : "";
        cases.push({ line, start: start - prefix.length, end: node.end + suffix.length, prefix, suffix,
                     title: call.arguments[0]?.getText(file), text: source.slice(start, node.end) });
        return;
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(file);
  return cases;
}
const before = inspect(input.before), after = inspect(input.after);
const allowed = new Set(input.lines);
for (const line of input.lines) {
  if (before.filter(c => c.line === line).length !== 1) throw Error("Expected one test at line " + line);
}
// When the strict comparison fails, isolate shared-source edits for human review.
// Existing sibling tests still have to match verbatim and in order.
if (input.review) {
  const changed = [], removed = [], moved = {}, pairs = [];
  function byTitle(cases) {
    const groups = new Map();
    for (const c of cases) {
      if (!groups.has(c.title)) groups.set(c.title, []);
      groups.get(c.title).push(c);
    }
    return groups;
  }
  const oldGroups = byTitle(before), newGroups = byTitle(after), occurrences = new Map();
  let cursor = 0;
  for (const old of before) {
    const originals = oldGroups.get(old.title), candidates = newGroups.get(old.title) || [];
    if (originals.length !== candidates.length && Math.max(originals.length, candidates.length) > 1)
      throw Error("Ambiguous case identity at original line " + old.line);
    const index = occurrences.get(old.title) || 0;
    occurrences.set(old.title, index + 1);
    const next = candidates[index];
    if (!next && allowed.has(old.line)) {
      changed.push(old.line);
      removed.push(old.line);
      continue;
    }
    if (!next || next.start < cursor || (!allowed.has(old.line) && input.before.slice(old.start, old.end) !==
        input.after.slice(next.start, next.end)))
      throw Error("Restore the protected case or case order at original line " + old.line);
    cursor = next.end;
    if (next.line !== old.line) moved[old.line] = next.line;
    if (next.text !== old.text) changed.push(old.line);
    pairs.push([old, next]);
  }
  function shared(source, omit) {
    let result = "", end = 0;
    for (const c of omit) {
      result += source.slice(end, c.start);
      end = c.end;
    }
    return result + source.slice(end);
  }
  const oldView = shared(input.before, before.filter(c => allowed.has(c.line)));
  const newView = shared(input.after, pairs.filter(([c]) => allowed.has(c.line)).map(([, c]) => c));
  process.stdout.write(JSON.stringify({ changed, removed, moved, oldView, newView }));
  return;
}
const changed = [], removed = [], moved = {};
let index = 0, oldEnd = 0;
let cursors = [0];
// In a shared spec an edit replaces a statement in place. Everything between statements stays literal.
for (const [i, old] of before.entries()) {
  const next = after[index];
  const gap = input.before.slice(oldEnd, old.start);
  cursors = cursors.filter(pos => input.after.startsWith(gap, pos)).map(pos => pos + gap.length);
  if (!cursors.length) throw Error("Edits outside authorized cases");
  oldEnd = old.end;
  if (allowed.has(old.line) && before.length - i > after.length - index &&
      (!next || !cursors.includes(next.start) || (next.title !== old.title &&
       before.slice(i + 1).some(c => c.title === next.title)))) {
    removed.push(old.line);
    changed.push(old.line);
    // Either remove the complete line or leave the original blank space as older writers did.
    const padding = old.prefix + old.text.replace(/[^\n]/g, "") + old.suffix;
    const blanks = ["", old.prefix + old.suffix, padding];
    cursors = [...new Set(cursors.flatMap(pos => blanks.filter(s => input.after.startsWith(s, pos))
                                                       .map(s => pos + s.length)))];
    continue;
  }
  if (!next || !cursors.includes(next.start) || old.prefix !== next.prefix || old.suffix !== next.suffix ||
      (!allowed.has(old.line) && old.text !== next.text))
    throw Error("Edits outside authorized cases at original line " + old.line);
  if (old.text !== next.text) changed.push(old.line);
  if (old.line !== next.line) moved[old.line] = next.line;
  cursors = [next.end];
  index++;
}
if (index !== after.length || !cursors.some(pos => input.before.slice(oldEnd) === input.after.slice(pos)))
  throw Error("Edits outside authorized cases");
process.stdout.write(JSON.stringify({ changed, removed, moved }));
