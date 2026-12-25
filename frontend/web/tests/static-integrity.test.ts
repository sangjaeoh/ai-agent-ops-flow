import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const WEB_ROOT = path.resolve(__dirname, "..");
const SRC_DIR = path.join(WEB_ROOT, "src");
const PUBLIC_DIR = path.join(WEB_ROOT, "public");

function collectFiles(dir: string, extensions: readonly string[]): string[] {
  const results: string[] = [];
  if (!fs.existsSync(dir)) return results;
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

function extractImports(content: string): string[] {
  const specifiers: string[] = [];
  const staticRe = /^\s*(?:import|export)\s+(?:[\s\S]*?\s+from\s+)?["']([^"']+)["']/gm;
  const dynamicRe = /\bimport\s*\(\s*["']([^"']+)["']\s*\)/g;
  for (const m of content.matchAll(staticRe)) {
    if (m[1]) specifiers.push(m[1]);
  }
  for (const m of content.matchAll(dynamicRe)) {
    if (m[1]) specifiers.push(m[1]);
  }
  return specifiers;
}

describe("Static security hygiene, font resolution, and unidirectional architecture boundaries", () => {
  it("forbids unsafe DOM/XSS sinks, inline style=, hardcoded EMP-001, and legacy X-Admin-Key across frontend/web/src", () => {
    const files = collectFiles(SRC_DIR, [".ts", ".tsx"]);
    expect(files.length).toBeGreaterThan(0);

    const forbiddenLiterals = [
      "dangerouslySetInnerHTML",
      "innerHTML",
      "outerHTML",
      "insertAdjacentHTML",
      "document.write",
      "EMP-001",
      "X-Admin-Key",
      "admin-auth-dialog",
      "ADMIN_KEY_SESSION",
    ];
    const forbiddenRegexes: Array<[string, RegExp]> = [
      ["eval(", /\beval\s*\(/],
      ["new Function", /\bnew\s+Function\b/],
      ["DOMParser", /\bDOMParser\b/],
      ["createContextualFragment", /\bcreateContextualFragment\b/],
      ["srcdoc", /\bsrcdoc\b/],
      ["string setTimeout/setInterval", /\bset(?:Timeout|Interval)\s*\(\s*["'`]/],
    ];

    const violations: string[] = [];

    for (const filePath of files) {
      const rel = path.relative(WEB_ROOT, filePath);
      const content = fs.readFileSync(filePath, "utf8");

      for (const literal of forbiddenLiterals) {
        if (content.includes(literal)) {
          violations.push(`${rel}: forbidden literal '${literal}'`);
        }
      }
      for (const [label, re] of forbiddenRegexes) {
        if (re.test(content)) {
          violations.push(`${rel}: forbidden sink '${label}'`);
        }
      }
      if (filePath.endsWith(".tsx") && /\sstyle=\{\{?/.test(content)) {
        violations.push(`${rel}: inline JSX style= attribute is forbidden under strict CSP`);
      }
    }

    expect(violations).toEqual([]);
  });

  it("blocks client modules from importing openapi.json, env.server, or bff-proxy", () => {
    const files = collectFiles(SRC_DIR, [".ts", ".tsx"]);
    const violations: string[] = [];

    for (const filePath of files) {
      const rel = path.relative(WEB_ROOT, filePath).replaceAll("\\", "/");
      const content = fs.readFileSync(filePath, "utf8");
      const isServerRoute =
        rel.startsWith("src/app/api/") ||
        rel.startsWith("src/app/ready/") ||
        rel.startsWith("src/app/docs/") ||
        rel.startsWith("src/app/openapi.json/") ||
        rel === "src/lib/bff-proxy.ts" ||
        rel === "src/lib/env.server.ts";

      if (isServerRoute) continue;

      for (const spec of extractImports(content)) {
        if (spec.includes("openapi.json")) {
          violations.push(`${rel}: client/shared module must not import openapi.json directly`);
        }
        if (spec.includes("env.server") || spec.includes("bff-proxy")) {
          violations.push(`${rel}: client/shared module must not import server-only '${spec}'`);
        }
      }
    }

    expect(violations).toEqual([]);
  });

  it("enforces unidirectional layer boundaries and forbids cross-imports between features/*", () => {
    const files = collectFiles(SRC_DIR, [".ts", ".tsx"]);
    const violations: string[] = [];

    for (const filePath of files) {
      const rel = path.relative(SRC_DIR, filePath).replaceAll("\\", "/");
      const content = fs.readFileSync(filePath, "utf8");
      const imports = extractImports(content);

      for (const spec of imports) {
        if (!spec.startsWith("@/")) continue;
        const target = spec.slice(2);

        // 1. features/<domain>/* must never import another features/<other>/*
        const featureMatch = /^features\/([^/]+)\//.exec(rel);
        if (featureMatch) {
          const ownFeature = featureMatch[1];
          const targetFeatureMatch = /^features\/([^/]+)\//.exec(target);
          if (targetFeatureMatch && targetFeatureMatch[1] !== ownFeature) {
            violations.push(`${rel}: forbidden cross-feature import '${spec}'`);
          }
          if (target.startsWith("app/")) {
            violations.push(`${rel}: feature must not import app layer '${spec}'`);
          }
        }

        // 2. lib/* must not import features/*, components/*, providers/*, hooks/*, or app/*
        if (rel.startsWith("lib/")) {
          if (/^(?:features|components|providers|hooks|app)\//.test(target)) {
            violations.push(`${rel}: lib layer must not depend on upper layer '${spec}'`);
          }
        }

        // 3. components/ui/* must only depend on lib/* or other components/ui/*
        if (rel.startsWith("components/ui/")) {
          if (/^(?:features|providers|hooks|components\/patterns|app)\//.test(target)) {
            violations.push(`${rel}: UI primitive must not depend on upper layer '${spec}'`);
          }
        }

        // 4. components/patterns/* must not depend on features/* or app/*
        if (rel.startsWith("components/patterns/")) {
          if (/^(?:features|app)\//.test(target)) {
            violations.push(`${rel}: pattern component must not depend on '${spec}'`);
          }
        }

        // 5. hooks/* must not depend on features/*, components/*, providers/*, or app/*
        if (rel.startsWith("hooks/")) {
          if (/^(?:features|components|providers|app)\//.test(target)) {
            violations.push(`${rel}: hook must not depend on upper layer '${spec}'`);
          }
        }
      }
    }

    expect(violations).toEqual([]);
  });

  it("resolves all 4 self-hosted Pretendard woff2 fonts referenced in globals.css to frontend/web/public/fonts/", () => {
    const cssPath = path.join(SRC_DIR, "app", "globals.css");
    const css = fs.readFileSync(cssPath, "utf8");
    const urls = Array.from(css.matchAll(/url\(["']?(\/fonts\/[^"')]+)["']?\)/g), (m) => m[1]!);

    expect(urls.length).toBeGreaterThanOrEqual(4);
    for (const url of urls) {
      const fullPath = path.join(PUBLIC_DIR, url.slice(1));
      expect(fs.existsSync(fullPath) && fs.statSync(fullPath).isFile()).toBe(true);
    }
  });
});
