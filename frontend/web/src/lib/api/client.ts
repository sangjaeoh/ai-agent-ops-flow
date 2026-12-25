import createClient, { type Middleware } from "openapi-fetch";
import type { paths } from "@/lib/api/schema";
import {
  type ChatHistoryItem,
  type ChatThreadItem,
  type CurrentUser,
  type DepartmentItem,
  type NormalizedChatHistoryPage,
  type NormalizedPageResult,
  type NormalizedRagSyncStatus,
  type PolicyCreateRequest,
  type PolicyResponse,
  type PostCreateRequest,
  type PostResponse,
  type PostUpdateRequest,
  type ReadyResponse,
  type UserDirectoryItem,
  normalizeCursorPageResult,
  normalizeListResult,
  normalizePageResult,
} from "@/lib/api/contracts";
import {
  ApiProblemError,
  extractApiErrorFromResponse,
  parseProblemDetail,
} from "@/lib/errors";
import { generateTraceId } from "@/lib/trace";

const SKIP_DEFAULT_USER_HEADER = "X-Ops-Skip-Default-User";

type UserIdProvider = () => string;

let userIdProvider: UserIdProvider = () => "";

export function setApiUserIdProvider(provider: UserIdProvider): void {
  userIdProvider = provider;
}

export function getApiUserId(): string {
  return String(userIdProvider() ?? "").trim();
}

export function buildUserHeaders(
  userId: string | null | undefined,
  extra: Record<string, string> = {},
): Record<string, string> {
  const headers: Record<string, string> = { ...extra };
  const cleanUserId = (userId ?? "").trim();
  if (cleanUserId) {
    headers["X-User-Id"] = cleanUserId;
  }
  return headers;
}

const requestPipelineMiddleware: Middleware = {
  onRequest({ request }) {
    if (!request.headers.get("X-Trace-Id")) {
      request.headers.set("X-Trace-Id", generateTraceId());
    }

    const skipDefaultUser = request.headers.get(SKIP_DEFAULT_USER_HEADER) === "1";
    if (skipDefaultUser) {
      request.headers.delete(SKIP_DEFAULT_USER_HEADER);
    } else if (!request.headers.has("X-User-Id")) {
      const activeUserId = getApiUserId();
      if (activeUserId) {
        request.headers.set("X-User-Id", activeUserId);
      }
    }

    if (request.method === "DELETE" && request.body === null) {
      request.headers.delete("Content-Type");
    }

    return request;
  },
};

class OriginAwareRequest extends globalThis.Request {
  constructor(input: RequestInfo | URL, init?: RequestInit) {
    if (typeof input === "string" && input.startsWith("/")) {
      const origin =
        typeof window !== "undefined" &&
        window.location?.origin &&
        window.location.origin !== "null"
          ? window.location.origin
          : "http://127.0.0.1:3000";
      super(`${origin}${input}`, init);
      return;
    }
    super(input, init);
  }
}

export const apiClient = createClient<paths>({
  baseUrl: "",
  Request: OriginAwareRequest,
  fetch: (request: Request) => globalThis.fetch(request),
});

apiClient.use(requestPipelineMiddleware);

function buildOverrideHeaders(userIdOverride?: string | null): Record<string, string> | undefined {
  if (userIdOverride === undefined) {
    return undefined;
  }
  const clean = (userIdOverride ?? "").trim();
  if (!clean) {
    return { [SKIP_DEFAULT_USER_HEADER]: "1" };
  }
  return { "X-User-Id": clean };
}

function unwrapOrThrow<T>(result: {
  data?: T;
  error?: unknown;
  response: Response;
}): T {
  if (result.error !== undefined || !result.response.ok) {
    throw parseProblemDetail(result.error, result.response);
  }
  return result.data as T;
}

export async function fetchCurrentUser(options?: {
  userIdOverride?: string | null;
  signal?: AbortSignal;
}): Promise<CurrentUser> {
  const result = await apiClient.GET("/api/v1/users/me", {
    headers: buildOverrideHeaders(options?.userIdOverride),
    signal: options?.signal,
  });
  return unwrapOrThrow(result);
}

export async function fetchUsersList(options?: {
  userIdOverride?: string | null;
  signal?: AbortSignal;
}): Promise<UserDirectoryItem[]> {
  const result = await apiClient.GET("/api/v1/users", {
    headers: buildOverrideHeaders(options?.userIdOverride),
    signal: options?.signal,
  });
  return normalizeListResult(unwrapOrThrow(result)).items;
}

export async function fetchDepartments(options?: {
  userIdOverride?: string | null;
  signal?: AbortSignal;
}): Promise<DepartmentItem[]> {
  const result = await apiClient.GET("/api/v1/departments", {
    headers: buildOverrideHeaders(options?.userIdOverride),
    signal: options?.signal,
  });
  return normalizeListResult(unwrapOrThrow(result)).items;
}

export async function fetchPostsPage(
  params: { category?: string; page: number; size: number },
  signal?: AbortSignal,
): Promise<NormalizedPageResult<PostResponse>> {
  const query: { category?: "NOTICE" | "QNA" | "OPS"; page: number; size: number } = {
    page: params.page,
    size: params.size,
  };
  if (params.category === "NOTICE" || params.category === "QNA" || params.category === "OPS") {
    query.category = params.category;
  }
  const result = await apiClient.GET("/api/v1/posts", {
    params: { query },
    signal,
  });
  return normalizePageResult(unwrapOrThrow(result));
}

export async function fetchPostById(postId: string, signal?: AbortSignal): Promise<PostResponse> {
  const result = await apiClient.GET("/api/v1/posts/{post_id}", {
    params: { path: { post_id: postId } },
    signal,
  });
  return unwrapOrThrow(result);
}

export async function createPost(body: PostCreateRequest): Promise<PostResponse> {
  const result = await apiClient.POST("/api/v1/posts", { body });
  return unwrapOrThrow(result);
}

export async function updatePost(postId: string, body: PostUpdateRequest): Promise<PostResponse> {
  const result = await apiClient.PUT("/api/v1/posts/{post_id}", {
    params: { path: { post_id: postId } },
    body,
  });
  return unwrapOrThrow(result);
}

export async function deletePost(postId: string): Promise<void> {
  const result = await apiClient.DELETE("/api/v1/posts/{post_id}", {
    params: { path: { post_id: postId } },
  });
  if (result.error !== undefined || !result.response.ok) {
    throw parseProblemDetail(result.error, result.response);
  }
}

export async function fetchPoliciesPage(
  params: { page: number; size: number },
  signal?: AbortSignal,
): Promise<NormalizedPageResult<PolicyResponse>> {
  const result = await apiClient.GET("/api/v1/policies", {
    params: { query: { page: params.page, size: params.size } },
    signal,
  });
  return normalizePageResult(unwrapOrThrow(result));
}

export async function fetchPolicyByCode(docCode: string, signal?: AbortSignal): Promise<PolicyResponse> {
  const result = await apiClient.GET("/api/v1/policies/{doc_code}", {
    params: { path: { doc_code: docCode } },
    signal,
  });
  return unwrapOrThrow(result);
}

export async function upsertPolicy(body: PolicyCreateRequest): Promise<PolicyResponse> {
  const result = await apiClient.POST("/api/v1/policies", { body });
  return unwrapOrThrow(result);
}

export async function deactivatePolicy(docCode: string): Promise<void> {
  const result = await apiClient.DELETE("/api/v1/policies/{doc_code}", {
    params: { path: { doc_code: docCode } },
  });
  if (result.error !== undefined || !result.response.ok) {
    throw parseProblemDetail(result.error, result.response);
  }
}

export async function fetchChatThreads(
  options?: { limit?: number; cursor?: string | null; userIdOverride?: string | null; signal?: AbortSignal },
): Promise<{ items: ChatThreadItem[]; next_cursor: string | null; has_more: boolean }> {
  const result = await apiClient.GET("/api/v1/chat/threads", {
    params: {
      query: {
        limit: options?.limit ?? 20,
        cursor: options?.cursor ?? undefined,
      },
    },
    headers: buildOverrideHeaders(options?.userIdOverride),
    signal: options?.signal,
  });
  return normalizeCursorPageResult(unwrapOrThrow(result));
}

export async function fetchChatHistoryPage(
  threadId: string,
  options?: { limit?: number; cursor?: string | null; userIdOverride?: string | null; signal?: AbortSignal },
): Promise<NormalizedChatHistoryPage> {
  const result = await apiClient.GET("/api/v1/chat/history/{thread_id}", {
    params: {
      path: { thread_id: threadId },
      query: {
        limit: options?.limit ?? 100,
        cursor: options?.cursor ?? undefined,
      },
    },
    headers: buildOverrideHeaders(options?.userIdOverride),
    signal: options?.signal,
  });
  const raw = unwrapOrThrow(result);
  const normalized = normalizeCursorPageResult<ChatHistoryItem>(raw);
  return {
    ...normalized,
    thread_id: raw.thread_id || threadId,
  };
}

export async function fetchRagSyncStatus(
  params: { status: "all" | "issues"; page: number; size: number },
  signal?: AbortSignal,
): Promise<NormalizedRagSyncStatus> {
  const result = await apiClient.GET("/api/v1/rag/sync-status", {
    params: {
      query: {
        status: params.status,
        page: params.page,
        size: params.size,
      },
    },
    signal,
  });
  const raw = unwrapOrThrow(result);
  return {
    ...raw,
    items: Array.isArray(raw.items) ? raw.items : [],
  };
}

export interface ReadyProbeResult {
  ok: boolean;
  status: number;
  data: ReadyResponse | null;
}

function parseReadyResponsePayload(value: unknown): ReadyResponse | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const obj = value as Record<string, unknown>;
  if (
    (obj.status !== "ready" && obj.status !== "not_ready") ||
    (obj.ops_db !== "ok" && obj.ops_db !== "error") ||
    (obj.draining !== undefined && typeof obj.draining !== "boolean")
  ) {
    return null;
  }
  return {
    status: obj.status,
    ops_db: obj.ops_db,
    draining: obj.draining ?? false,
  };
}

function isProblemDetailObject(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return false;
  }
  const obj = value as Record<string, unknown>;
  const hasCode = typeof obj.code === "string" && obj.code.trim().length > 0;
  const hasDetail =
    (typeof obj.detail === "string" && obj.detail.trim().length > 0) ||
    Array.isArray(obj.detail);
  const hasTitle = typeof obj.title === "string" && obj.title.trim().length > 0;
  const hasType = typeof obj.type === "string" && obj.type.trim().length > 0;
  return hasCode || hasDetail || hasTitle || hasType;
}

export async function fetchReady(signal?: AbortSignal): Promise<ReadyProbeResult> {
  const response = await fetch("/ready", {
    headers: {
      Accept: "application/json",
      "X-Trace-Id": generateTraceId(),
    },
    signal,
  });
  let parsed: unknown = null;
  try {
    parsed = await response.json();
  } catch {
    // Non-JSON /ready body treated as error
  }
  if (response.status === 200 || response.status === 503) {
    const readyData = parseReadyResponsePayload(parsed);
    if (readyData) {
      return {
        ok: response.ok,
        status: response.status,
        data: readyData,
      };
    }
  }
  if (!response.ok && isProblemDetailObject(parsed)) {
    throw parseProblemDetail(parsed, response);
  }
  throw new ApiProblemError({
    status: response.status,
    code: "ready_probe_invalid",
    detail: `HTTP ${response.status}`,
    traceId: response.headers.get("X-Trace-Id") ?? "",
  });
}

export async function openChatStreamResponse(
  body: { thread_id: string | null; message: string },
  options: { userId?: string; signal: AbortSignal },
): Promise<Response> {
  const response = await fetch("/api/v1/chat/stream", {
    method: "POST",
    headers: buildUserHeaders(options.userId ?? getApiUserId(), {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      "X-Trace-Id": generateTraceId(),
    }),
    body: JSON.stringify(body),
    signal: options.signal,
  });
  if (!response.ok) {
    throw await extractApiErrorFromResponse(response);
  }
  return response;
}

export async function openChatResumeResponse(
  body: {
    thread_id: string;
    approval_id: string;
    decision: "approve" | "reject";
    comment: string | null;
  },
  options: { userId?: string; signal: AbortSignal },
): Promise<Response> {
  const response = await fetch("/api/v1/chat/resume", {
    method: "POST",
    headers: buildUserHeaders(options.userId ?? getApiUserId(), {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      "X-Trace-Id": generateTraceId(),
    }),
    body: JSON.stringify(body),
    signal: options.signal,
  });
  if (!response.ok) {
    throw await extractApiErrorFromResponse(response);
  }
  return response;
}
