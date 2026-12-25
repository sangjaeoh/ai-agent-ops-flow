import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "../..");
const STATIC_DIR = path.join(REPO_ROOT, "app", "static");
const STATIC_JS_DIR = path.join(STATIC_DIR, "js");
const INDEX_HTML_PATH = path.join(STATIC_DIR, "index.html");

function collectFiles(dir, extensions) {
  const results = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...collectFiles(fullPath, extensions));
    } else if (entry.isFile() && extensions.includes(path.extname(entry.name).toLowerCase())) {
      results.push(fullPath);
    }
  }
  return results.sort();
}

test("app/static HTML and JS contain zero unsafe DOM sinks, eval/Function, inline scripts, or inline handlers", () => {
  const staticFiles = collectFiles(STATIC_DIR, [".html", ".js"]);
  assert.ok(staticFiles.length > 0, "Expected HTML/JS files under app/static");

  const forbiddenLiterals = ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"];
  const violations = [];

  for (const filePath of staticFiles) {
    const relPath = path.relative(REPO_ROOT, filePath);
    const content = fs.readFileSync(filePath, "utf8");

    for (const sink of forbiddenLiterals) {
      if (content.includes(sink)) {
        violations.push(`${relPath}: forbidden DOM sink '${sink}'`);
      }
    }
    if (/\beval\s*\(/.test(content)) {
      violations.push(`${relPath}: forbidden 'eval('`);
    }
    if (/\bnew\s+Function\b/.test(content)) {
      violations.push(`${relPath}: forbidden 'new Function'`);
    }
    for (const [label, pattern] of [
      ["DOMParser", /\bDOMParser\b/],
      ["createContextualFragment", /\bcreateContextualFragment\b/],
      ["srcdoc", /\bsrcdoc\b/],
      ["string setTimeout/setInterval", /\bset(?:Timeout|Interval)\s*\(\s*["'`]/],
    ]) {
      if (pattern.test(content)) {
        violations.push(`${relPath}: forbidden CSP/XSS sink '${label}'`);
      }
    }

    if (filePath.endsWith(".html")) {
      const htmlNoComments = content.replace(/<!--[\s\S]*?-->/g, "");
      for (const match of htmlNoComments.matchAll(/<script\b([^>]*)>/gi)) {
        if (!/\bsrc\s*=/i.test(match[1])) {
          violations.push(`${relPath}: inline <script> without src attribute`);
        }
      }
      if (/<style\b/i.test(htmlNoComments)) {
        violations.push(`${relPath}: inline <style> tag violates strict CSP style-src 'self'`);
      }
      for (const tagMatch of htmlNoComments.matchAll(/<[^>]+>/g)) {
        if (/\son[a-z]+\s*=/i.test(tagMatch[0])) {
          violations.push(`${relPath}: inline event handler attribute in tag '${tagMatch[0].slice(0, 60)}'`);
        }
        if (/\sstyle\s*=/i.test(tagMatch[0])) {
          violations.push(`${relPath}: inline style attribute violates strict CSP in tag '${tagMatch[0].slice(0, 60)}'`);
        }
      }
    }
  }

  assert.deepEqual(violations, []);
});

test("every /static/... local href/src in app/static/index.html resolves to an existing file", () => {
  const html = fs.readFileSync(INDEX_HTML_PATH, "utf8");
  const staticUrls = [];

  for (const match of html.matchAll(/(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)')/gi)) {
    const url = match[1] ?? match[2] ?? "";
    if (url.startsWith("/static/")) {
      staticUrls.push(url);
    }
  }

  assert.ok(staticUrls.length > 0, "Expected /static/... asset references in index.html");

  const missing = [];
  for (const url of staticUrls) {
    const cleanRel = url.slice("/static/".length).split(/[?#]/)[0];
    const resolved = path.resolve(STATIC_DIR, cleanRel);
    const insideStatic = resolved.startsWith(STATIC_DIR + path.sep);
    if (!insideStatic || !fs.existsSync(resolved) || !fs.statSync(resolved).isFile()) {
      missing.push(url);
    }
  }

  assert.deepEqual(missing, []);
});

test("every relative ES module import in app/static/js/**/*.js resolves to an existing .js file", () => {
  const jsFiles = collectFiles(STATIC_JS_DIR, [".js"]);
  assert.ok(jsFiles.length > 0, "Expected JS files under app/static/js");

  const missing = [];
  const importRegex = /^\s*(?:import|export)\s+(?:[\s\S]*?\s+from\s+)?["']([^"']+)["']/gm;

  for (const jsFile of jsFiles) {
    const relJs = path.relative(REPO_ROOT, jsFile);
    const content = fs.readFileSync(jsFile, "utf8");
    for (const match of content.matchAll(importRegex)) {
      const specifier = match[1];
      if (!specifier.startsWith("./") && !specifier.startsWith("../")) {
        missing.push(`${relJs}: non-relative import '${specifier}'`);
        continue;
      }
      const resolved = path.resolve(path.dirname(jsFile), specifier);
      const insideJsRoot = resolved.startsWith(STATIC_JS_DIR + path.sep);
      if (!insideJsRoot || !resolved.endsWith(".js") || !fs.existsSync(resolved) || !fs.statSync(resolved).isFile()) {
        missing.push(`${relJs}: unresolved import '${specifier}'`);
      }
    }
  }

  assert.deepEqual(missing, []);
});

test("app/static/js/views/*.js modules do not cross-import each other (static or dynamic)", () => {
  const viewsDir = path.join(STATIC_JS_DIR, "views");
  const viewFiles = collectFiles(viewsDir, [".js"]);
  assert.ok(viewFiles.length > 0, "Expected JS view files under app/static/js/views");

  const violations = [];
  const staticImportRegex = /^\s*(?:import|export)\s+(?:[\s\S]*?\s+from\s+)?["']([^"']+)["']/gm;
  const dynamicImportRegex = /\bimport\s*\(\s*([^)]+)\)/g;

  for (const viewFile of viewFiles) {
    const relView = path.relative(REPO_ROOT, viewFile);
    const content = fs.readFileSync(viewFile, "utf8");

    for (const match of content.matchAll(staticImportRegex)) {
      const specifier = match[1];
      const resolved = path.resolve(path.dirname(viewFile), specifier);
      if (resolved.startsWith(viewsDir + path.sep)) {
        violations.push(`${relView}: forbidden cross-view import '${specifier}'`);
      }
    }

    for (const match of content.matchAll(dynamicImportRegex)) {
      const arg = match[1].trim();
      const literalMatch = /^["']([^"']+)["']$/.exec(arg);
      if (!literalMatch) {
        violations.push(`${relView}: non-literal dynamic import(${arg}) is forbidden in views`);
        continue;
      }
      const specifier = literalMatch[1];
      const resolved = path.resolve(path.dirname(viewFile), specifier);
      if (resolved.startsWith(viewsDir + path.sep)) {
        violations.push(`${relView}: forbidden dynamic cross-view import '${specifier}'`);
      }
    }
  }

  assert.deepEqual(violations, []);
});

test("app/static does not hardcode EMP-001 or legacy X-Admin-Key / admin-auth-dialog references", () => {
  const staticFiles = collectFiles(STATIC_DIR, [".html", ".js", ".css"]);
  const violations = [];
  for (const filePath of staticFiles) {
    const relPath = path.relative(REPO_ROOT, filePath);
    const content = fs.readFileSync(filePath, "utf8");
    for (const forbidden of ["EMP-001", "X-Admin-Key", "admin-auth-dialog", "ADMIN_KEY_SESSION"]) {
      if (content.includes(forbidden)) {
        violations.push(`${relPath}: forbidden literal '${forbidden}'`);
      }
    }
  }
  assert.deepEqual(violations, []);
});
