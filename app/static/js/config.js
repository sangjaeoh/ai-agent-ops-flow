export const APP_VERSION = "v0.1.0";
export const DEFAULT_DEPARTMENT = "총무팀";
export const MAX_CHAT_CHARS = 4000;
export const CHAT_WARN_CHARS = 3600;
export const CHAT_COUNTER_VISIBLE_CHARS = 3000;
export const THREAD_TITLE_MAX_CHARS = 120;
export const MAX_RECENT_THREADS = 20;
export const MAX_PAYLOAD_BYTES = 204_800;
export const ADMIN_KEY_SESSION = "ops_hub_admin_key";
export const PENDING_HITL_SESSION_PREFIX = "ops_hub_hitl_v1:";
export const POLL_INTERVAL_MS = 5000;
export const POLL_TIMEOUT_MS = 6000;
export const OP_RANK_DELETE = 1;
export const EMPLOYEES_DATA_URL = "/static/data/employees.json";
export const MAX_QUICK_PROFILES = 5;

export const VIEW_TITLES = Object.freeze({
  chat: "채팅",
  posts: "게시글",
  policies: "사내 규정",
  sync: "동기화 상태",
});

export const POST_CATEGORY_LABELS = Object.freeze({
  NOTICE: "공지",
  QNA: "Q&A",
  OPS: "운영",
});

export const SYNC_ERROR_LABELS = Object.freeze({
  ml_service_unavailable: "임베딩 서버 일시 오류",
  db_error: "검색 저장소 오류",
  invalid_event_payload: "문서 형식 오류",
  worker_error: "검색 반영 중 오류",
});

export const WEBHOOK_CHANNEL_LABELS = Object.freeze({
  general_affairs: "총무팀 알림 채널",
  ops_alert: "운영 알림 채널",
});

export const HITL_ARG_LABELS = Object.freeze({
  channel_key: "수신 채널",
  title: "제목",
  message: "내용",
});

export const HITL_ARG_ORDER = Object.freeze(["channel_key", "title", "message"]);

export function normalizeThreadTitle(rawText, maxChars = THREAD_TITLE_MAX_CHARS) {
  const collapsed = String(rawText ?? "")
    .trim()
    .replace(/\s+/g, " ");
  if (!collapsed || maxChars <= 0) {
    return "";
  }
  return Array.from(collapsed).slice(0, maxChars).join("").trim();
}

export function sortHitlArgEntries(argsObj) {
  const entries = Object.entries(argsObj && typeof argsObj === "object" ? argsObj : {});
  return entries.sort(([a], [b]) => {
    const ia = HITL_ARG_ORDER.indexOf(a);
    const ib = HITL_ARG_ORDER.indexOf(b);
    if (ia !== -1 && ib !== -1) {
      return ia - ib;
    }
    if (ia !== -1) {
      return -1;
    }
    if (ib !== -1) {
      return 1;
    }
    return a.localeCompare(b);
  });
}

export function formatPostCategoryLabel(category) {
  return POST_CATEGORY_LABELS[String(category || "").toUpperCase()] || String(category || "");
}

export function formatSyncErrorLabel(errorCode) {
  const key = String(errorCode || "").trim();
  if (!key) {
    return "";
  }
  return SYNC_ERROR_LABELS[key] || key;
}

export function formatHitlArgEntry(key, value) {
  const label = HITL_ARG_LABELS[key] || key;
  if (key === "channel_key") {
    const channelStr = String(value ?? "");
    return { label, value: WEBHOOK_CHANNEL_LABELS[channelStr] || channelStr };
  }
  if (value === null || value === undefined) {
    return { label, value: "-" };
  }
  if (typeof value === "object") {
    return { label, value: JSON.stringify(value) };
  }
  return { label, value: String(value) };
}

export function parseCitationTarget(item) {
  if (!item || typeof item !== "object") {
    return null;
  }
  const sourceType = String(item.source_type || "").toUpperCase();
  const rawId = String(item.source_id || "").trim();
  const baseId = rawId.split("#")[0].trim();

  if (sourceType === "POLICY_DOC") {
    const policyPrefixMatch = /^(?:policy|POLICY_DOC):([^:]+)(?::v\d+)?$/i.exec(baseId);
    const cleaned = policyPrefixMatch ? policyPrefixMatch[1].trim() : baseId;
    return {
      type: "POLICY_DOC",
      key: cleaned,
      displayCode: cleaned,
      title: String(item.title || ""),
    };
  }
  if (sourceType === "BOARD_POST") {
    const postPrefixMatch = /^(?:post|board_post):(\d+)(?::v\d+)?$/i.exec(baseId);
    const numericMatch = postPrefixMatch || /(\d+)$/.exec(baseId);
    const idNum = numericMatch ? Number(numericMatch[1]) : null;
    return {
      type: "BOARD_POST",
      key: idNum,
      displayCode: idNum !== null ? String(idNum) : baseId,
      title: String(item.title || ""),
    };
  }
  return null;
}

export function groupCitationsByDocument(items) {
  if (!Array.isArray(items)) {
    return [];
  }
  const grouped = new Map();
  for (const item of items) {
    if (!item || typeof item !== "object") {
      continue;
    }
    const target = parseCitationTarget(item);
    const sourceType = String(item.source_type || "").toUpperCase();
    const displayCode = target?.displayCode || String(item.source_id || "").split("#")[0];
    const title = String(item.title ?? "(제목 없음)");
    const dedupeKey = `${sourceType}:${displayCode}:${title}`;
    const score = typeof item.score === "number" ? item.score : null;

    const existing = grouped.get(dedupeKey);
    if (existing) {
      existing.chunkCount += 1;
      if (score !== null && (existing.score === null || score > existing.score)) {
        existing.score = score;
      }
    } else {
      grouped.set(dedupeKey, {
        sourceType,
        displayCode,
        title,
        score,
        chunkCount: 1,
        target,
      });
    }
  }
  return Array.from(grouped.values());
}

const textEncoder = new TextEncoder();

export function utf8ByteLength(text) {
  return textEncoder.encode(text || "").length;
}

// app.shared.contracts.events.KnowledgeSyncEvent 직렬화 크기를 MAX_PAYLOAD_BYTES 기준으로 추정한다.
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
  // Python json.dumps 기본 구분자(", ", ": ") 공백 여유분
  const PYTHON_JSON_SEPARATOR_MARGIN = 36;
  return textEncoder.encode(JSON.stringify(envelope)).length + PYTHON_JSON_SEPARATOR_MARGIN;
}

export function formatPayloadBytesLabel(bytes) {
  if (bytes < 1024) {
    return `${bytes} B / 200 KiB`;
  }
  return `${(bytes / 1024).toFixed(1)} KiB / 200 KiB`;
}
