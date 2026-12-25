export const APP_VERSION = "v0.1.0";
export const DEFAULT_DEPT_CODE = "GA";
export const MAX_CHAT_CHARS = 4000;
export const CHAT_WARN_CHARS = 3600;
export const CHAT_COUNTER_VISIBLE_CHARS = 3000;
export const THREAD_TITLE_MAX_CHARS = 120;
export const MAX_RECENT_THREADS = 20;
export const MAX_PAYLOAD_BYTES = 204_800;
export const PENDING_HITL_SESSION_PREFIX = "ops_hub_hitl_v1:";
export const POLL_INTERVAL_MS = 5000;
export const POLL_TIMEOUT_MS = 6000;
export const OP_RANK_DELETE = 1;

const UUID_HYPHENATED_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const UUID_COMPACT_RE = /^[0-9a-f]{32}$/i;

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

export const ACTOR_ROLE_LABELS = Object.freeze({
  OPERATOR: "운영자",
  MEMBER: "일반",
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

export function isValidUuid(rawValue) {
  const clean = String(rawValue ?? "").trim();
  return UUID_HYPHENATED_RE.test(clean) || UUID_COMPACT_RE.test(clean);
}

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

export function formatActorRoleLabel(role) {
  return ACTOR_ROLE_LABELS[String(role || "").toUpperCase()] || String(role || "");
}

export function formatSyncErrorLabel(errorCode) {
  const key = String(errorCode || "").trim();
  if (!key) {
    return "";
  }
  return SYNC_ERROR_LABELS[key] || key;
}

export function formatSyncRowState(row) {
  const servingStatus = String(row?.serving_status || "NONE").toUpperCase();
  const attemptStatus = String(row?.last_attempt_status || "").toUpperCase();
  const servingVersion = Number(row?.serving_version ?? 0);
  const attemptVersion = Number(row?.last_attempt_version ?? 0);
  const attemptOpRank = Number(row?.last_attempt_op_rank ?? 0);
  const isDeadLetter = attemptStatus === "DEAD_LETTER";
  const isIssue = attemptStatus === "FAILED" || isDeadLetter;

  if (servingStatus === "ACTIVE" && attemptStatus === "SYNCED") {
    return { label: `v${servingVersion} 반영 완료`, tone: "ok", isIssue: false };
  }
  if (servingStatus === "DELETED" && attemptStatus === "SYNCED") {
    return { label: "삭제 반영", tone: "ok", isIssue: false };
  }
  if (servingStatus === "ACTIVE" && isIssue) {
    if (attemptOpRank === OP_RANK_DELETE) {
      return { label: "삭제 미반영(노출 주의)", tone: "danger", isIssue: true };
    }
    const suffix = isDeadLetter ? "반영 중단" : "반영 실패";
    return {
      label: `v${servingVersion} 검색 중 · v${attemptVersion} ${suffix}`,
      tone: isDeadLetter ? "danger" : "warn",
      isIssue: true,
    };
  }
  if (servingStatus === "NONE" && isIssue) {
    return {
      label: "검색 미반영",
      tone: isDeadLetter ? "danger" : "warn",
      isIssue: true,
    };
  }
  if (servingStatus === "DELETED" && isIssue) {
    if (attemptOpRank === OP_RANK_DELETE) {
      return {
        label: isDeadLetter ? "삭제 반영 중단" : "삭제 반영 실패",
        tone: isDeadLetter ? "danger" : "warn",
        isIssue: true,
      };
    }
    const suffix = isDeadLetter ? "재반영 중단" : "재반영 실패";
    return {
      label: `삭제 상태 · v${attemptVersion} ${suffix}`,
      tone: isDeadLetter ? "danger" : "warn",
      isIssue: true,
    };
  }
  return {
    label: attemptStatus || "알 수 없음",
    tone: isIssue ? "danger" : "ok",
    isIssue,
  };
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
    const uuidMatch =
      /^(?:post|board_post):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?::v\d+)?$/i.exec(
        baseId
      );
    const genericMatch = /^(?:post|board_post):([^:]+)(?::v\d+)?$/i.exec(baseId);
    const fullKey = uuidMatch
      ? uuidMatch[1].toLowerCase()
      : genericMatch
        ? genericMatch[1].trim()
        : baseId;
    return {
      type: "BOARD_POST",
      key: fullKey || null,
      displayCode: fullKey ? fullKey.slice(0, 8) : baseId,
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
    const dedupeKey = `${sourceType}:${target?.key ?? displayCode}:${title}`;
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
  deptCode = null,
  departmentName = null,
  category = null,
  docCode = null,
  effectiveDate = null,
  sourceKey = "00000000-0000-7000-8000-000000000000",
  sourceVersion = 1,
} = {}) {
  const envelope = {
    event_id: "00000000-0000-7000-8000-000000000000",
    source_type: sourceType,
    source_key: String(sourceKey),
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
        dept_code: deptCode ?? null,
        department_name: departmentName ?? null,
        category: category ?? null,
        doc_code: docCode ?? null,
        effective_date: effectiveDate ?? null,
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
