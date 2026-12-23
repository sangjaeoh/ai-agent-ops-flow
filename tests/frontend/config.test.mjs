import assert from "node:assert/strict";
import test from "node:test";

import { buildUserHeaders, formatHttpErrorDetail } from "../../app/static/js/api.js";
import {
  APP_VERSION,
  DEFAULT_DEPARTMENT,
  MAX_PAYLOAD_BYTES,
  POLL_INTERVAL_MS,
  estimateEventEnvelopeBytes,
  utf8ByteLength,
} from "../../app/static/js/config.js";

test("centralized config constants match expected v0.1.0 defaults", () => {
  assert.equal(APP_VERSION, "v0.1.0");
  assert.equal(DEFAULT_DEPARTMENT, "총무팀");
  assert.equal(MAX_PAYLOAD_BYTES, 204_800);
  assert.equal(POLL_INTERVAL_MS, 5000);
});

test("estimateEventEnvelopeBytes accounts for KnowledgeSyncEvent JSON envelope overhead", () => {
  const body = "한글 본문 테스트";
  const rawBodyBytes = utf8ByteLength(body);
  const envelopeBytes = estimateEventEnvelopeBytes({
    sourceType: "BOARD_POST",
    title: "공지 제목",
    body,
    department: DEFAULT_DEPARTMENT,
    category: "NOTICE",
  });

  assert.ok(envelopeBytes > rawBodyBytes + 250, `Expected JSON envelope overhead > 250B, got ${envelopeBytes - rawBodyBytes}`);

  // A body right under MAX_PAYLOAD_BYTES (204,800) should exceed MAX_PAYLOAD_BYTES once wrapped in envelope
  const nearLimitBody = "a".repeat(MAX_PAYLOAD_BYTES - 100);
  const nearLimitEnvelope = estimateEventEnvelopeBytes({
    sourceType: "POLICY_DOC",
    title: "규정",
    body: nearLimitBody,
    docCode: "POL-EXP-01",
  });
  assert.ok(nearLimitEnvelope > MAX_PAYLOAD_BYTES);
});

test("buildUserHeaders includes X-User-Id only when non-empty", () => {
  assert.deepEqual(buildUserHeaders("", { "Content-Type": "application/json" }), {
    "Content-Type": "application/json",
  });
  assert.deepEqual(buildUserHeaders("  user-42  "), {
    "X-User-Id": "user-42",
  });
});

test("formatHttpErrorDetail formats FastAPI validation arrays and strings", () => {
  assert.equal(formatHttpErrorDetail("bad request"), "bad request");
  assert.equal(
    formatHttpErrorDetail([{ loc: ["body", "title"], msg: "Field required" }]),
    "body.title: Field required"
  );
});
