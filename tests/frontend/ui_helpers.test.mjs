import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  MAX_QUICK_PROFILES,
  formatHitlArgEntry,
  formatPostCategoryLabel,
  formatSyncErrorLabel,
  groupCitationsByDocument,
  parseCitationTarget,
  sortHitlArgEntries,
} from "../../app/static/js/config.js";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "../..");

test("app/static/data/employees.json stays in sync with data/seed/employees.json", () => {
  const seedEmployees = JSON.parse(
    fs.readFileSync(path.join(REPO_ROOT, "data", "seed", "employees.json"), "utf8")
  );
  const staticEmployees = JSON.parse(
    fs.readFileSync(path.join(REPO_ROOT, "app", "static", "data", "employees.json"), "utf8")
  );
  assert.deepEqual(staticEmployees, seedEmployees);
  assert.ok(staticEmployees.length >= MAX_QUICK_PROFILES, "Expected enough seed employees for quick switcher");
  assert.equal(MAX_QUICK_PROFILES, 5);
});

test("index.html uses native popover profile switcher and hides admin password inputs inside native dialogs", () => {
  const html = fs.readFileSync(path.join(REPO_ROOT, "app", "static", "index.html"), "utf8");
  assert.match(html, /id="profile-popover"[^>]*popover="auto"/);
  assert.match(html, /id="admin-auth-dialog"[^>]*closedby="any"/);

  // Strip <dialog>...</dialog> blocks and confirm no permanently exposed password inputs remain
  const outsideDialogs = html.replace(/<dialog\b[\s\S]*?<\/dialog>/gi, "");
  assert.doesNotMatch(outsideDialogs, /type="password"/i);
});

test("every self-hosted /static/fonts/... URL in tokens.css resolves to a local font file", () => {
  const css = fs.readFileSync(path.join(REPO_ROOT, "app", "static", "css", "tokens.css"), "utf8");
  const urls = Array.from(css.matchAll(/url\(["']?(\/static\/fonts\/[^"')]+)["']?\)/g), (m) => m[1]);
  assert.ok(urls.length >= 4, "Expected Pretendard font weights in tokens.css");
  for (const url of urls) {
    const rel = url.slice("/static/".length);
    const full = path.join(REPO_ROOT, "app", "static", rel);
    assert.ok(fs.existsSync(full) && fs.statSync(full).isFile(), `Missing font file: ${url}`);
  }
});

test("UI formatting helpers map categories, sync error codes, HITL args, and citations", () => {
  assert.equal(formatPostCategoryLabel("NOTICE"), "공지");
  assert.equal(formatPostCategoryLabel("QNA"), "Q&A");
  assert.equal(formatPostCategoryLabel("OPS"), "운영");
  assert.equal(formatPostCategoryLabel("CUSTOM"), "CUSTOM");

  assert.equal(formatSyncErrorLabel("ml_service_unavailable"), "임베딩 서버 일시 오류");
  assert.equal(formatSyncErrorLabel("db_error"), "검색 저장소 오류");
  assert.equal(formatSyncErrorLabel("worker_error"), "검색 반영 중 오류");
  assert.equal(formatSyncErrorLabel(""), "");
  assert.equal(formatSyncErrorLabel("unknown_code"), "unknown_code");

  assert.deepEqual(formatHitlArgEntry("channel_key", "general_affairs"), {
    label: "수신 채널",
    value: "총무팀 알림 채널",
  });
  assert.deepEqual(formatHitlArgEntry("title", "휴가 안내"), {
    label: "제목",
    value: "휴가 안내",
  });
  assert.deepEqual(formatHitlArgEntry("custom_field", { a: 1 }), {
    label: "custom_field",
    value: '{"a":1}',
  });

  assert.deepEqual(
    parseCitationTarget({
      source_type: "POLICY_DOC",
      source_id: "policy:POL-EXPENSE:v1",
      title: "사내 경비 집행 및 정산 규정",
    }),
    {
      type: "POLICY_DOC",
      key: "POL-EXPENSE",
      displayCode: "POL-EXPENSE",
      title: "사내 경비 집행 및 정산 규정",
    }
  );

  assert.deepEqual(
    parseCitationTarget({
      source_type: "BOARD_POST",
      source_id: "post:12:v1",
      title: "공지 제목",
    }),
    {
      type: "BOARD_POST",
      key: 12,
      displayCode: "12",
      title: "공지 제목",
    }
  );

  assert.deepEqual(
    sortHitlArgEntries({ message: "내용", title: "제목", channel_key: "general_affairs", extra: 1 }).map(
      ([k]) => k
    ),
    ["channel_key", "title", "message", "extra"]
  );

  const grouped = groupCitationsByDocument([
    { source_type: "POLICY_DOC", source_id: "policy:POL-EXPENSE:v1", title: "경비 규정", score: 0.82 },
    { source_type: "POLICY_DOC", source_id: "policy:POL-EXPENSE:v1", title: "경비 규정", score: 0.95 },
    { source_type: "BOARD_POST", source_id: "post:12:v1", title: "공지", score: 0.71 },
  ]);
  assert.equal(grouped.length, 2);
  assert.equal(grouped[0].displayCode, "POL-EXPENSE");
  assert.equal(grouped[0].chunkCount, 2);
  assert.equal(grouped[0].score, 0.95);
  assert.equal(grouped[1].displayCode, "12");
  assert.equal(grouped[1].chunkCount, 1);
});
