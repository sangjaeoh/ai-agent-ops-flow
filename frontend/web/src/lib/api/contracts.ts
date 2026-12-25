import type { components } from "@/lib/api/schema";

export type SchemaComponents = components["schemas"];

export type ActorRole = SchemaComponents["ActorRole"];
export type CurrentUser = SchemaComponents["CurrentUserResponse"];
export type UserDirectoryItem = SchemaComponents["UserDirectoryItem"];
export type DepartmentItem = SchemaComponents["DepartmentItem"];
export type PostResponse = SchemaComponents["PostResponse"];
export type PostCreateRequest = SchemaComponents["PostCreateRequest"];
export type PostUpdateRequest = SchemaComponents["PostUpdateRequest"];
export type PolicyResponse = SchemaComponents["PolicyResponse"];
export type PolicyCreateRequest = SchemaComponents["PolicyCreateRequest"];
export type ChatThreadItem = SchemaComponents["ChatThreadItem"];
export type ChatHistoryItem = SchemaComponents["ChatHistoryItem"];
export type AuditSourceSnapshot = SchemaComponents["AuditSourceSnapshot"];
export type RagSyncStatusResponse = SchemaComponents["RagSyncStatusResponse"];
export type SourceSyncStateSummary = SchemaComponents["SourceSyncStateSummary"];
export type WorkerSyncCounts = SchemaComponents["WorkerSyncCounts"];
export type ServingSyncCounts = SchemaComponents["ServingSyncCounts"];
export type ReadyResponse = SchemaComponents["ReadyResponse"];
export type ProblemDetailResponse = SchemaComponents["ProblemDetailResponse"];
export type ValidationErrorItem = SchemaComponents["ValidationErrorItem"];

export interface NormalizedListResult<T> {
  items: T[];
}

export interface NormalizedPageResult<T> {
  items: T[];
  page: number;
  size: number;
  total_items: number;
  total_pages: number;
  has_next: boolean;
  has_prev: boolean;
}

export interface NormalizedCursorPageResult<T> {
  items: T[];
  next_cursor: string | null;
  has_more: boolean;
}

export type NormalizedRagSyncStatus = Omit<RagSyncStatusResponse, "items"> & {
  items: SourceSyncStateSummary[];
};

export type NormalizedChatHistoryPage = NormalizedCursorPageResult<ChatHistoryItem> & {
  thread_id: string;
};

/**
 * Normalizes OpenAPI 3.1 optional `items?: T[]` (from Pydantic default_factory=list)
 * into a guaranteed non-optional array.
 */
export function normalizeListResult<T>(
  raw: { items?: T[] } | null | undefined,
): NormalizedListResult<T> {
  return {
    items: Array.isArray(raw?.items) ? raw.items : [],
  };
}

export function normalizePageResult<T>(
  raw:
    | {
        items?: T[];
        page: number;
        size: number;
        total_items: number;
        total_pages: number;
        has_next: boolean;
        has_prev: boolean;
      }
    | null
    | undefined,
): NormalizedPageResult<T> {
  const items = Array.isArray(raw?.items) ? raw.items : [];
  return {
    items,
    page: raw?.page ?? 1,
    size: raw?.size ?? 20,
    total_items: raw?.total_items ?? items.length,
    total_pages: raw?.total_pages ?? 0,
    has_next: Boolean(raw?.has_next),
    has_prev: Boolean(raw?.has_prev),
  };
}

export function normalizeCursorPageResult<T>(
  raw:
    | {
        items?: T[];
        next_cursor?: string | null;
        has_more?: boolean;
      }
    | null
    | undefined,
): NormalizedCursorPageResult<T> {
  const nextCursor = typeof raw?.next_cursor === "string" && raw.next_cursor ? raw.next_cursor : null;
  return {
    items: Array.isArray(raw?.items) ? raw.items : [],
    next_cursor: nextCursor,
    has_more: Boolean(raw?.has_more && nextCursor),
  };
}
