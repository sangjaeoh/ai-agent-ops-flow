import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { extractApiError } from "../../app/static/js/api.js";
import { buildPaginationNumbers } from "../../app/static/js/components/pagination.js";
import {
  formatActorRoleLabel,
  formatHitlArgEntry,
  formatPostCategoryLabel,
  formatSyncErrorLabel,
  formatSyncRowState,
  groupCitationsByDocument,
  parseCitationTarget,
  sortHitlArgEntries,
} from "../../app/static/js/config.js";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "../..");

test("legacy admin-auth-dialog.js and static employees.json have been removed", () => {
  assert.equal(
    fs.existsSync(path.join(REPO_ROOT, "app", "static", "js", "components", "admin-auth-dialog.js")),
    false
  );
  assert.equal(fs.existsSync(path.join(REPO_ROOT, "app", "static", "data", "employees.json")), false);
});

test("index.html removes admin password inputs and uses native popover account switcher + dept_code select", () => {
  const html = fs.readFileSync(path.join(REPO_ROOT, "app", "static", "index.html"), "utf8");
  assert.match(html, /id="profile-popover"[^>]*popover="auto"/);
  assert.match(html, /id="profile-custom-error"[^>]*role="alert"/);
  assert.match(html, /<select\s+id="post-dept-input"\s+name="dept_code"\s+required>/);
  assert.doesNotMatch(html, /type="password"/i);
  assert.doesNotMatch(html, /id="admin-auth-dialog"/);
  assert.doesNotMatch(html, /id="admin-auth-trigger"/);
  assert.doesNotMatch(html, /id="confirm-key-section"/);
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

test("UI formatting helpers map categories, roles, sync error codes, HITL args, and UUID citations", () => {
  assert.equal(formatPostCategoryLabel("NOTICE"), "공지");
  assert.equal(formatPostCategoryLabel("QNA"), "Q&A");
  assert.equal(formatPostCategoryLabel("OPS"), "운영");
  assert.equal(formatPostCategoryLabel("CUSTOM"), "CUSTOM");

  assert.equal(formatActorRoleLabel("OPERATOR"), "운영자");
  assert.equal(formatActorRoleLabel("MEMBER"), "일반");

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
      source_id: "policy:POL-EXPENSE:v1#c0",
      title: "사내 경비 집행 및 정산 규정",
    }),
    {
      type: "POLICY_DOC",
      key: "POL-EXPENSE",
      displayCode: "POL-EXPENSE",
      title: "사내 경비 집행 및 정산 규정",
    }
  );

  const postUuidA = "019b76da-a800-7000-8000-000000000001";
  const postUuidB = "019b76da-a800-7000-8000-000000000002"; // Intentionally shares first 8 chars!

  assert.deepEqual(
    parseCitationTarget({
      source_type: "BOARD_POST",
      source_id: `post:${postUuidA}:v1#c0`,
      title: "공지 제목",
    }),
    {
      type: "BOARD_POST",
      key: postUuidA,
      displayCode: "019b76da",
      title: "공지 제목",
    }
  );

  assert.deepEqual(
    sortHitlArgEntries({ message: "내용", title: "제목", channel_key: "general_affairs", extra: 1 }).map(
      ([k]) => k
    ),
    ["channel_key", "title", "message", "extra"]
  );

  // Deduplication must use full UUID target.key so 8-char prefix collisions never merge distinct posts
  const grouped = groupCitationsByDocument([
    { source_type: "POLICY_DOC", source_id: "policy:POL-EXPENSE:v1#c0", title: "경비 규정", score: 0.82 },
    { source_type: "POLICY_DOC", source_id: "policy:POL-EXPENSE:v1#c1", title: "경비 규정", score: 0.95 },
    { source_type: "BOARD_POST", source_id: `post:${postUuidA}:v1#c0`, title: "동일 제목 공지", score: 0.71 },
    { source_type: "BOARD_POST", source_id: `post:${postUuidB}:v1#c0`, title: "동일 제목 공지", score: 0.68 },
  ]);
  assert.equal(grouped.length, 3);
  assert.equal(grouped[0].displayCode, "POL-EXPENSE");
  assert.equal(grouped[0].chunkCount, 2);
  assert.equal(grouped[0].score, 0.95);
  assert.equal(grouped[1].displayCode, "019b76da");
  assert.equal(grouped[1].target.key, postUuidA);
  assert.equal(grouped[2].displayCode, "019b76da");
  assert.equal(grouped[2].target.key, postUuidB);
});

test("formatSyncRowState renders all 6 serving/attempt status matrix rows", () => {
  assert.deepEqual(
    formatSyncRowState({
      serving_status: "ACTIVE",
      serving_version: 2,
      last_attempt_status: "SYNCED",
      last_attempt_version: 2,
      last_attempt_op_rank: 0,
    }),
    { label: "v2 반영 완료", tone: "ok", isIssue: false }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "DELETED",
      serving_version: 2,
      last_attempt_status: "SYNCED",
      last_attempt_version: 2,
      last_attempt_op_rank: 1,
    }),
    { label: "삭제 반영", tone: "ok", isIssue: false }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "ACTIVE",
      serving_version: 1,
      last_attempt_status: "FAILED",
      last_attempt_version: 2,
      last_attempt_op_rank: 0,
    }),
    { label: "v1 검색 중 · v2 반영 실패", tone: "warn", isIssue: true }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "ACTIVE",
      serving_version: 1,
      last_attempt_status: "DEAD_LETTER",
      last_attempt_version: 3,
      last_attempt_op_rank: 0,
    }),
    { label: "v1 검색 중 · v3 반영 중단", tone: "danger", isIssue: true }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "ACTIVE",
      serving_version: 2,
      last_attempt_status: "DEAD_LETTER",
      last_attempt_version: 2,
      last_attempt_op_rank: 1,
    }),
    { label: "삭제 미반영(노출 주의)", tone: "danger", isIssue: true }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "NONE",
      serving_version: 0,
      last_attempt_status: "FAILED",
      last_attempt_version: 1,
      last_attempt_op_rank: 0,
    }),
    { label: "검색 미반영", tone: "warn", isIssue: true }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "NONE",
      serving_version: 0,
      last_attempt_status: "DEAD_LETTER",
      last_attempt_version: 1,
      last_attempt_op_rank: 1,
    }),
    { label: "검색 미반영", tone: "danger", isIssue: true }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "DELETED",
      serving_version: 2,
      last_attempt_status: "FAILED",
      last_attempt_version: 3,
      last_attempt_op_rank: 0,
    }),
    { label: "삭제 상태 · v3 재반영 실패", tone: "warn", isIssue: true }
  );

  assert.deepEqual(
    formatSyncRowState({
      serving_status: "DELETED",
      serving_version: 2,
      last_attempt_status: "DEAD_LETTER",
      last_attempt_version: 3,
      last_attempt_op_rank: 0,
    }),
    { label: "삭제 상태 · v3 재반영 중단", tone: "danger", isIssue: true }
  );
});

test("buildPaginationNumbers generates compact page slots with ellipses", () => {
  assert.deepEqual(buildPaginationNumbers(1, 0), []);
  assert.deepEqual(buildPaginationNumbers(1, 1), [1]);
  assert.deepEqual(buildPaginationNumbers(3, 5), [1, 2, 3, 4, 5]);
  assert.deepEqual(buildPaginationNumbers(1, 10), [1, 2, "ellipsis", 10]);
  assert.deepEqual(buildPaginationNumbers(5, 10), [1, "ellipsis", 4, 5, 6, "ellipsis", 10]);
  assert.deepEqual(buildPaginationNumbers(10, 10), [1, "ellipsis", 9, 10]);
});

test("extractApiError parses RFC 9457 Problem Details including trace_id and errors array", async () => {
  const response = new Response(
    JSON.stringify({
      type: "urn:ops-flow:error:validation_error",
      title: "Validation Failed",
      status: 422,
      code: "validation_error",
      detail: "body.title: title must not be blank",
      instance: "/api/v1/posts",
      trace_id: "0123456789abcdef0123456789abcdef",
      errors: [{ field: "body.title", reason: "value_error", message: "title must not be blank" }],
    }),
    {
      status: 422,
      headers: {
        "Content-Type": "application/problem+json",
        "X-Trace-Id": "0123456789abcdef0123456789abcdef",
      },
    }
  );
  const err = await extractApiError(response);
  assert.equal(err.status, 422);
  assert.equal(err.code, "validation_error");
  assert.equal(err.traceId, "0123456789abcdef0123456789abcdef");
  assert.equal(err.errors.length, 1);
  assert.equal(err.errors[0].field, "body.title");
});
