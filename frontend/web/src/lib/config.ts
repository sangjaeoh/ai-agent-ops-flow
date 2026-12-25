export const APP_VERSION = process.env.NEXT_PUBLIC_APP_VERSION || "v0.1.0";
export const DEFAULT_DEPT_CODE = "GA";
export const MAX_CHAT_CHARS = 4000;
export const CHAT_WARN_CHARS = 3600;
export const CHAT_COUNTER_VISIBLE_CHARS = 3000;
export const THREAD_TITLE_MAX_CHARS = 120;
export const MAX_RECENT_THREADS = 20;
export const MAX_PAYLOAD_BYTES = 204_800;
export const PENDING_HITL_SESSION_PREFIX = "ops_hub_hitl_v1:";
export const USER_SESSION_STORAGE_KEY = "ops_hub_user_key_v1";
export const POLL_INTERVAL_MS = 5000;
export const POLL_TIMEOUT_MS = 6000;
export const OP_RANK_DELETE = 1;

const UUID_HYPHENATED_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const UUID_COMPACT_RE = /^[0-9a-f]{32}$/i;

export const DOC_CODE_URL_SAFE_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;

export const VIEW_TITLES = Object.freeze({
  chat: "채팅",
  posts: "게시글",
  policies: "사내 규정",
  sync: "동기화 상태",
});

export const POST_CATEGORY_LABELS: Readonly<Record<string, string>> = Object.freeze({
  NOTICE: "공지",
  QNA: "Q&A",
  OPS: "운영",
});

export const ACTOR_ROLE_LABELS: Readonly<Record<string, string>> = Object.freeze({
  OPERATOR: "운영자",
  MEMBER: "일반",
});

export const SYNC_ERROR_LABELS: Readonly<Record<string, string>> = Object.freeze({
  ml_service_unavailable: "임베딩 서버 일시 오류",
  db_error: "검색 저장소 오류",
  invalid_event_payload: "문서 형식 오류",
  worker_error: "검색 반영 중 오류",
});

export const WEBHOOK_CHANNEL_LABELS: Readonly<Record<string, string>> = Object.freeze({
  general_affairs: "총무팀 알림 채널",
  ops_alert: "운영 알림 채널",
});

export const HITL_ARG_LABELS: Readonly<Record<string, string>> = Object.freeze({
  channel_key: "수신 채널",
  title: "제목",
  message: "내용",
});

export const HITL_ARG_ORDER: readonly string[] = Object.freeze(["channel_key", "title", "message"]);

export const NODE_STATUS_LABELS: Readonly<Record<string, string>> = Object.freeze({
  start: "질문을 확인하고 있습니다…",
  prepare_turn: "질문을 확인하고 있습니다…",
  agent_reasoner: "답변을 작성하고 있습니다…",
  execute_read_tools: "사내 규정과 정보를 확인하고 있습니다…",
  execute_write_tool: "승인된 작업을 실행하고 있습니다…",
  finalize_turn: "답변을 정리하고 있습니다…",
});

export function formatNodeStatusLabel(node: string | null | undefined): string {
  const key = String(node ?? "").trim();
  return NODE_STATUS_LABELS[key] ?? "처리 중…";
}

export function isValidUuid(rawValue: unknown): boolean {
  const clean = String(rawValue ?? "").trim();
  return UUID_HYPHENATED_RE.test(clean) || UUID_COMPACT_RE.test(clean);
}

export function normalizeUuid(rawValue: string): string {
  const clean = rawValue.trim().toLowerCase();
  if (UUID_HYPHENATED_RE.test(clean)) {
    return clean;
  }
  if (UUID_COMPACT_RE.test(clean)) {
    return `${clean.slice(0, 8)}-${clean.slice(8, 12)}-${clean.slice(12, 16)}-${clean.slice(16, 20)}-${clean.slice(20)}`;
  }
  return clean;
}

export function normalizeThreadTitle(rawText: unknown, maxChars = THREAD_TITLE_MAX_CHARS): string {
  const collapsed = String(rawText ?? "")
    .trim()
    .replace(/\s+/g, " ");
  if (!collapsed || maxChars <= 0) {
    return "";
  }
  return Array.from(collapsed).slice(0, maxChars).join("").trim();
}

export function sortHitlArgEntries(argsObj: Record<string, unknown> | null | undefined): [string, unknown][] {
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

export function formatPostCategoryLabel(category: string | null | undefined): string {
  const upper = String(category ?? "").toUpperCase();
  return POST_CATEGORY_LABELS[upper] ?? String(category ?? "");
}

export function formatActorRoleLabel(role: string | null | undefined): string {
  const upper = String(role ?? "").toUpperCase();
  return ACTOR_ROLE_LABELS[upper] ?? String(role ?? "");
}

export function formatSyncErrorLabel(errorCode: string | null | undefined): string {
  const key = String(errorCode ?? "").trim();
  if (!key) {
    return "";
  }
  return SYNC_ERROR_LABELS[key] ?? key;
}

export interface SyncRowInput {
  serving_status?: string | null;
  serving_version?: number | null;
  last_attempt_status?: string | null;
  last_attempt_version?: number | null;
  last_attempt_op_rank?: number | null;
}

export interface SyncRowPresentation {
  label: string;
  tone: "ok" | "warn" | "danger";
  isIssue: boolean;
}

export function formatSyncRowState(row: SyncRowInput | null | undefined): SyncRowPresentation {
  const servingStatus = String(row?.serving_status ?? "NONE").toUpperCase();
  const attemptStatus = String(row?.last_attempt_status ?? "").toUpperCase();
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

export function formatHitlArgEntry(key: string, value: unknown): { label: string; value: string } {
  const label = HITL_ARG_LABELS[key] ?? key;
  if (key === "channel_key") {
    const channelStr = String(value ?? "");
    return { label, value: WEBHOOK_CHANNEL_LABELS[channelStr] ?? channelStr };
  }
  if (value === null || value === undefined) {
    return { label, value: "-" };
  }
  if (typeof value === "object") {
    return { label, value: JSON.stringify(value) };
  }
  return { label, value: String(value) };
}

export interface CitationItemInput {
  source_type?: string | null;
  source_id?: string | null;
  title?: string | null;
  score?: number | null;
}

export interface CitationTarget {
  type: "POLICY_DOC" | "BOARD_POST";
  key: string | null;
  displayCode: string;
  title: string;
}

export interface GroupedCitation {
  sourceType: string;
  displayCode: string;
  title: string;
  score: number | null;
  chunkCount: number;
  target: CitationTarget | null;
}

export function parseCitationTarget(item: CitationItemInput | null | undefined): CitationTarget | null {
  if (!item || typeof item !== "object") {
    return null;
  }
  const sourceType = String(item.source_type ?? "").toUpperCase();
  const rawId = String(item.source_id ?? "").trim();
  const baseId = (rawId.split("#")[0] ?? "").trim();

  if (sourceType === "POLICY_DOC") {
    const policyPrefixMatch = /^(?:policy|POLICY_DOC):([^:]+)(?::v\d+)?$/i.exec(baseId);
    const cleaned = policyPrefixMatch?.[1] ? policyPrefixMatch[1].trim() : baseId;
    return {
      type: "POLICY_DOC",
      key: cleaned,
      displayCode: cleaned,
      title: String(item.title ?? ""),
    };
  }
  if (sourceType === "BOARD_POST") {
    const uuidMatch =
      /^(?:post|board_post):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?::v\d+)?$/i.exec(
        baseId,
      );
    const genericMatch = /^(?:post|board_post):([^:]+)(?::v\d+)?$/i.exec(baseId);
    const fullKey = uuidMatch?.[1]
      ? uuidMatch[1].toLowerCase()
      : genericMatch?.[1]
        ? genericMatch[1].trim()
        : baseId;
    return {
      type: "BOARD_POST",
      key: fullKey || null,
      displayCode: fullKey ? fullKey.slice(0, 8) : baseId,
      title: String(item.title ?? ""),
    };
  }
  return null;
}

export function groupCitationsByDocument(items: readonly CitationItemInput[] | null | undefined): GroupedCitation[] {
  if (!Array.isArray(items)) {
    return [];
  }
  const grouped = new Map<string, GroupedCitation>();
  for (const item of items) {
    if (!item || typeof item !== "object") {
      continue;
    }
    const target = parseCitationTarget(item);
    const sourceType = String(item.source_type ?? "").toUpperCase();
    const displayCode = target?.displayCode || (String(item.source_id ?? "").split("#")[0] ?? "");
    const title = String(item.title ?? "(제목 없음)");
    // Full UUID key prevents 8-char prefix collisions from merging distinct posts.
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

export function utf8ByteLength(text: string): number {
  return textEncoder.encode(text || "").length;
}

export interface EnvelopeByteEstimateInput {
  sourceType?: "BOARD_POST" | "POLICY_DOC";
  title?: string;
  body?: string;
  deptCode?: string | null;
  departmentName?: string | null;
  category?: string | null;
  docCode?: string | null;
  effectiveDate?: string | null;
  sourceKey?: string;
  sourceVersion?: number;
}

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
}: EnvelopeByteEstimateInput = {}): number {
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
  // Margin for Python json.dumps default separator whitespace (", ", ": ").
  const PYTHON_JSON_SEPARATOR_MARGIN = 36;
  return textEncoder.encode(JSON.stringify(envelope)).length + PYTHON_JSON_SEPARATOR_MARGIN;
}

export function formatPayloadBytesLabel(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B / 200 KiB`;
  }
  return `${(bytes / 1024).toFixed(1)} KiB / 200 KiB`;
}

export function shortPostCode(postId: string | null | undefined): string {
  const clean = String(postId ?? "").trim();
  return clean.length > 8 ? clean.slice(0, 8) : clean;
}

export function formatIsoDate(value: string | null | undefined): string {
  if (!value) {
    return "-";
  }
  const str = String(value).trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(str)) {
    return str;
  }
  const date = new Date(str);
  if (Number.isNaN(date.getTime())) {
    return str;
  }
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, "0");
  const dd = String(date.getDate()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd}`;
}

export function formatDateTimeMin(value: string | null | undefined): string {
  if (!value) {
    return "-";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return String(value);
  }
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, "0");
  const dd = String(date.getDate()).padStart(2, "0");
  const hh = String(date.getHours()).padStart(2, "0");
  const mi = String(date.getMinutes()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd} ${hh}:${mi}`;
}

export function formatShortTime(value: string | null | undefined): string {
  if (!value) {
    return "-";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return String(value);
  }
  const mm = String(date.getMonth() + 1).padStart(2, "0");
  const dd = String(date.getDate()).padStart(2, "0");
  const hh = String(date.getHours()).padStart(2, "0");
  const mi = String(date.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}
