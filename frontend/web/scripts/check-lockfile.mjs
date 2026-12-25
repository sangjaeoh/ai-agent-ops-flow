import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_DIR = path.resolve(__dirname, "..");
const PKG_PATH = path.join(WEB_DIR, "package.json");
const LOCK_PATH = path.join(WEB_DIR, "package-lock.json");

function compareDeps(label, pkgDeps, lockDeps) {
  const pkgEntries = Object.entries(pkgDeps || {}).sort(([a], [b]) => a.localeCompare(b));
  const lockEntries = Object.entries(lockDeps || {}).sort(([a], [b]) => a.localeCompare(b));

  const pkgMap = new Map(pkgEntries);
  const lockMap = new Map(lockEntries);
  const errors = [];

  for (const [name, spec] of pkgMap.entries()) {
    if (!lockMap.has(name)) {
      errors.push(`${label}: missing '${name}' in package-lock.json`);
    } else if (lockMap.get(name) !== spec) {
      errors.push(
        `${label}: spec drift for '${name}' (package.json=${spec}, package-lock.json=${lockMap.get(name)})`,
      );
    }
  }
  for (const [name] of lockMap.entries()) {
    if (!pkgMap.has(name)) {
      errors.push(`${label}: stale '${name}' in package-lock.json not present in package.json`);
    }
  }
  return errors;
}

function main() {
  if (!fs.existsSync(PKG_PATH)) {
    console.error(`Missing ${PKG_PATH}`);
    process.exit(1);
  }
  if (!fs.existsSync(LOCK_PATH)) {
    console.error(`Missing ${LOCK_PATH}. Run 'npm --prefix frontend/web install' first.`);
    process.exit(1);
  }

  const pkg = JSON.parse(fs.readFileSync(PKG_PATH, "utf8"));
  const lock = JSON.parse(fs.readFileSync(LOCK_PATH, "utf8"));

  if (typeof lock.lockfileVersion !== "number" || lock.lockfileVersion < 3) {
    console.error(`Expected lockfileVersion >= 3, got ${String(lock.lockfileVersion)}`);
    process.exit(1);
  }

  const rootPkg = lock.packages?.[""];
  if (!rootPkg || typeof rootPkg !== "object") {
    console.error("Missing root package entry packages[''] in package-lock.json");
    process.exit(1);
  }

  const errors = [
    ...compareDeps("dependencies", pkg.dependencies, rootPkg.dependencies),
    ...compareDeps("devDependencies", pkg.devDependencies, rootPkg.devDependencies),
  ];

  if (pkg.name && rootPkg.name && pkg.name !== rootPkg.name) {
    errors.push(`name drift: package.json=${pkg.name}, package-lock.json=${rootPkg.name}`);
  }
  if (pkg.version && rootPkg.version && pkg.version !== rootPkg.version) {
    errors.push(`version drift: package.json=${pkg.version}, package-lock.json=${rootPkg.version}`);
  }

  if (errors.length > 0) {
    console.error("frontend/web/package-lock.json is out of sync with frontend/web/package.json:");
    for (const err of errors) {
      console.error(`  - ${err}`);
    }
    process.exit(1);
  }
  console.log("frontend/web/package-lock.json parity verified.");
}

main();
