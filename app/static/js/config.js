export const APP_VERSION = "v0.1.0";
export const DEFAULT_DEPARTMENT = "총무팀";
export const MAX_CHAT_CHARS = 4000;
export const MAX_PAYLOAD_BYTES = 204_800;
export const ADMIN_KEY_SESSION = "ops_hub_admin_key";
export const THREADS_SESSION_PREFIX = "ops_hub_threads_v1:";
export const POLL_INTERVAL_MS = 5000;
export const POLL_TIMEOUT_MS = 6000;
export const OP_RANK_DELETE = 1;

export const VIEW_TITLES = Object.freeze({
  chat: "채팅",
  posts: "게시글",
  policies: "사내 규정",
  sync: "동기화 · 상태",
});

const textEncoder = new TextEncoder();

export function utf8ByteLength(text) {
  return textEncoder.encode(text || "").length;
}

/**
 * Estimates the serialized UTF-8 JSON envelope size matching
 * `app.shared.contracts.events.KnowledgeSyncEvent` against `MAX_PAYLOAD_BYTES` (204,800 B).
 */
export function estimateEventEnvelopeBytes({
  sourceType = "BOARD_POST",
  title = "",
  body = "",
  department = null,
  category = null,
  docCode = null,
  effectiveDate = null,
  seedKey = null,
  sourceKey = "999999",
  sourceRecordId = 999999,
  sourceVersion = 1,
} = {}) {
  const envelope = {
    event_id: "00000000-0000-0000-0000-000000000000",
    source_type: sourceType,
    source_key: String(sourceKey),
    source_record_id: Number(sourceRecordId) || 1,
    source_version: Number(sourceVersion) || 1,
    op_type: "UPSERT",
    op_rank: 0,
    content_hash: "0".repeat(64),
    trace_id: "0".repeat(32),
    occurred_at: "2026-01-01T00:00:00+00:00",
    payload: {
      title: String(title || ""),
      body: String(body || ""),
      metadata: {
        department: department ?? null,
        category: category ?? null,
        doc_code: docCode ?? null,
        effective_date: effectiveDate ?? null,
        seed_key: seedKey ?? null,
      },
    },
  };
  // Python json.dumps default separators (", ", ": ") add 1 space per key & comma (~36 bytes).
  const PYTHON_JSON_SEPARATOR_MARGIN = 36;
  return textEncoder.encode(JSON.stringify(envelope)).length + PYTHON_JSON_SEPARATOR_MARGIN;
}

export function formatPayloadBytesLabel(bytes) {
  if (bytes < 1024) {
    return `${bytes} B / 200 KiB`;
  }
  return `${(bytes / 1024).toFixed(1)} KiB / 200 KiB`;
}
