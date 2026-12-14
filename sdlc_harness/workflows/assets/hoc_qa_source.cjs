/* Inspect journey syntax without executing journey code. */
const fs = require("node:fs");
const path = require("node:path");
const ts = require(require.resolve("typescript", { paths: [process.cwd()] }));
const harness = "../../docs/sdlc-local/qa/harness";
const filePattern = /^tests\/qa\/sc-([1-9][0-9]*)\.qa\.ts$/;
const symbols = new Set(["test", "expect", "qaStep", "uniqueName", "reseed"]);
const deny = new Set(["require", "eval", "Function", "process", "module", "global", "globalThis", "Deno", "Bun"]);

function check(file) {
  const sc = filePattern.exec(file);
  if (!sc) return [{ code: "QA3", detail: "Expected one approved SC file" }];
  const parsed = ts.createSourceFile(file, fs.readFileSync(path.resolve(file), "utf8"), ts.ScriptTarget.Latest, true);
  const issues = new Map();
  // Every issue names its lines: r4 SQ 2026-11-29, a bare "only the staged QA harness may load modules" for a local
  // variable named `global` cost qa-g1 its whole fix chain, since the agent could not tell what to change.
  function reject(code, detail, node) {
    const issue = issues.get(code + detail) || { code, detail, lines: [] };
    const line = node && parsed.getLineAndCharacterOfPosition(node.getStart(parsed)).line + 1;
    if (line && !issue.lines.includes(line)) issue.lines.push(line);
    issues.set(code + detail, issue);
  }
  if (parsed.parseDiagnostics.length) reject("QA2", "Journey TypeScript syntax is invalid");
  let tests = 0;

  function visit(node, inStep = false) {
    if (ts.isImportDeclaration(node)) {
      const clause = node.importClause;
      if (node.moduleSpecifier.text !== harness || clause?.name || !clause?.namedBindings ||
          !ts.isNamedImports(clause.namedBindings) ||
          clause.namedBindings.elements.some(e => e.propertyName || !symbols.has(e.name.text))) {
        reject("QA2", "only the named QA harness imports are allowed", node);
      }
      return;
    }
    if (ts.isImportEqualsDeclaration(node) || ts.isImportTypeNode(node) ||
        (ts.isExportDeclaration(node) && node.moduleSpecifier)) {
      reject("QA2", "only the staged QA harness may load modules and capture evidence", node);
    }
    if (ts.isIdentifier(node) && deny.has(node.text)) {
      reject("QA2", `\`${node.text}\` is a Node.js global name and is forbidden anywhere in a journey, even as a ` +
             "local variable, property or key name; rename it", node);
    }
    if (ts.isPropertyAccessExpression(node) && node.expression.getText(parsed) === "test" &&
        ["step", "info", "extend", "use"].includes(node.name.text)) {
      reject("QA2", `\`test.${node.name.text}\` is reserved for the QA harness; wrap checks in qaStep instead`, node);
    }
    if (ts.isCallExpression(node)) {
      const expression = node.expression;
      if (expression.kind === ts.SyntaxKind.ImportKeyword)
        reject("QA2", "dynamic imports are forbidden", node);
      const call = expression.getText(parsed);
      if (call === "test" || /^test\.(only|fixme|skip|fail)$/.test(call)) {
        tests++;
        const title = node.arguments[0];
        if (!title || !(ts.isStringLiteral(title) || ts.isNoSubstitutionTemplateLiteral(title)) ||
            !title.text.startsWith("SC-" + sc[1] + " · "))
          reject("QA3", "test titles must start with the file's SC ID", node);
      }
      if (call === "expect" || call.startsWith("expect.")) {
        if (!inStep) reject("QA2", "every expect call must be inside qaStep", node);
      }
      if (call === "qaStep") {
        const callback = node.arguments[3];
        if (inStep || !callback || !(ts.isArrowFunction(callback) || ts.isFunctionExpression(callback)))
          reject("QA2", "qaStep needs an inline callback and cannot be nested", node);
        ts.forEachChild(node, child => visit(child, child === callback));
        return;
      }
    }
    ts.forEachChild(node, child => visit(child, inStep));
  }

  visit(parsed);
  if (!tests) reject("QA3", "journey file contains no scenario test");
  return [...issues.values()].map(({ code, detail, lines }) => ({
    code, detail: lines.length ? `${detail} (line${lines.length > 1 ? "s" : ""} ${lines.slice(0, 8).join(", ")})` : detail,
  }));
}

process.stdout.write(JSON.stringify(Object.fromEntries(process.argv.slice(2).map(file => [file, check(file)]))));
