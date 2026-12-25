import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_DIR = path.resolve(__dirname, "..");
const OPENAPI_PATH = path.join(WEB_DIR, "openapi.json");
const SCHEMA_DTS_PATH = path.join(WEB_DIR, "src", "lib", "api", "schema.d.ts");
const OPENAPI_TS_BIN = path.join(
  WEB_DIR,
  "node_modules",
  ".bin",
  process.platform === "win32" ? "openapi-typescript.cmd" : "openapi-typescript",
);

function main() {
  if (!fs.existsSync(OPENAPI_PATH)) {
    console.error(`Missing ${OPENAPI_PATH}. Run 'make gen-openapi' first.`);
    process.exit(1);
  }
  if (!fs.existsSync(SCHEMA_DTS_PATH)) {
    console.error(`Missing ${SCHEMA_DTS_PATH}. Run 'npm --prefix frontend/web run gen:api' first.`);
    process.exit(1);
  }

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "openapi-check-"));
  const tmpOut = path.join(tmpDir, "schema.d.ts");
  try {
    execFileSync(OPENAPI_TS_BIN, [OPENAPI_PATH, "-o", tmpOut, "--default-non-nullable"], {
      cwd: WEB_DIR,
      stdio: "pipe",
    });
    const expected = fs.readFileSync(tmpOut, "utf8");
    const actual = fs.readFileSync(SCHEMA_DTS_PATH, "utf8");
    if (expected !== actual) {
      console.error(
        "frontend/web/src/lib/api/schema.d.ts is out of sync with frontend/web/openapi.json. Run 'make gen-openapi'.",
      );
      process.exit(1);
    }
    console.log("frontend/web/src/lib/api/schema.d.ts matches frontend/web/openapi.json.");
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main();
