import "server-only";

import { Agent, fetch as undiciFetch, type RequestInit as UndiciRequestInit } from "undici";
import { getServerEnv, type ServerRuntimeEnv } from "@/lib/env.server";
import { bffLogger } from "@/lib/logger";
import { resolveTraceId } from "@/lib/trace";

export const MAX_PROXY_REQUEST_BYTES = 1_048_576; // 1 MiB
const PROBLEM_JSON_CONTENT_TYPE = "application/problem+json; charset=utf-8";

export interface AllowedRouteSpec {
  readonly method: "GET" | "POST" | "PUT" | "DELETE";
  readonly openApiPath: string;
  readonly segments: readonly (string | ":param")[];
}

// 15 REST /api/v1/* endpoints forwarded by /api/v1/[...path]
export const ALLOWED_REST_ROUTES: readonly AllowedRouteSpec[] = Object.freeze([
  { method: "GET", openApiPath: "/api/v1/departments", segments: ["departments"] },
  { method: "GET", openApiPath: "/api/v1/users/me", segments: ["users", "me"] },
  { method: "GET", openApiPath: "/api/v1/users", segments: ["users"] },
  { method: "GET", openApiPath: "/api/v1/posts", segments: ["posts"] },
  { method: "POST", openApiPath: "/api/v1/posts", segments: ["posts"] },
  { method: "GET", openApiPath: "/api/v1/posts/{post_id}", segments: ["posts", ":param"] },
  { method: "PUT", openApiPath: "/api/v1/posts/{post_id}", segments: ["posts", ":param"] },
  { method: "DELETE", openApiPath: "/api/v1/posts/{post_id}", segments: ["posts", ":param"] },
  { method: "GET", openApiPath: "/api/v1/policies", segments: ["policies"] },
  { method: "POST", openApiPath: "/api/v1/policies", segments: ["policies"] },
  { method: "GET", openApiPath: "/api/v1/policies/{doc_code}", segments: ["policies", ":param"] },
  { method: "DELETE", openApiPath: "/api/v1/policies/{doc_code}", segments: ["policies", ":param"] },
  { method: "GET", openApiPath: "/api/v1/chat/threads", segments: ["chat", "threads"] },
  { method: "GET", openApiPath: "/api/v1/chat/history/{thread_id}", segments: ["chat", "history", ":param"] },
  { method: "GET", openApiPath: "/api/v1/rag/sync-status", segments: ["rag", "sync-status"] },
]);

// 2 SSE /api/v1/chat/* endpoints handled by dedicated unbuffered Route Handlers
export const ALLOWED_SSE_ROUTES: readonly AllowedRouteSpec[] = Object.freeze([
  { method: "POST", openApiPath: "/api/v1/chat/stream", segments: ["chat", "stream"] },
  { method: "POST", openApiPath: "/api/v1/chat/resume", segments: ["chat", "resume"] },
]);

const REQUEST_HEADER_ALLOWLIST = new Set(["accept", "content-type", "x-user-id", "x-trace-id"]);

const RESPONSE_HEADER_ALLOWLIST = new Set([
  "content-type",
  "cache-control",
  "vary",
  "x-trace-id",
  "retry-after",
  "www-authenticate",
]);

const SAFE_API_LOCATION_RE = /^\/api\/v1\/[A-Za-z0-9._~:/?#[\]@!$&'()*+,;=-]*$/;
const FORBIDDEN_RAW_PATH_RE = /(?:\.\.|\\|%00|%2e|%2f|%5c|%3f|%23|%25|\/\/)/i;
const CONTROL_CHAR_RE = /[\u0000-\u001F\u007F]/;
const NULL_BODY_STATUSES = new Set([204, 205, 304]);
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);

interface ProxyAgentsGlobal {
  __opsFlowRestAgent?: Agent;
  __opsFlowSseAgent?: Agent;
}

function getRestAgent(): Agent {
  const g = globalThis as unknown as ProxyAgentsGlobal;
  if (!g.__opsFlowRestAgent) {
    g.__opsFlowRestAgent = new Agent({
      connectTimeout: 5_000,
      headersTimeout: 30_000,
      bodyTimeout: 30_000,
    });
  }
  return g.__opsFlowRestAgent;
}

function getSseAgent(): Agent {
  const g = globalThis as unknown as ProxyAgentsGlobal;
  if (!g.__opsFlowSseAgent) {
    g.__opsFlowSseAgent = new Agent({
      connectTimeout: 5_000,
      headersTimeout: 30_000,
      bodyTimeout: 60_000,
    });
  }
  return g.__opsFlowSseAgent;
}

export function buildProblemResponse(options: {
  status: number;
  code: string;
  title: string;
  detail: string;
  instance: string;
  traceId: string;
}): Response {
  const body = {
    type: `urn:ops-flow:error:${options.code}`,
    title: options.title,
    status: options.status,
    code: options.code,
    detail: options.detail,
    instance: options.instance,
    trace_id: options.traceId,
  };
  return new Response(JSON.stringify(body), {
    status: options.status,
    headers: {
      "Content-Type": PROBLEM_JSON_CONTENT_TYPE,
      "Cache-Control": "private, no-store",
      Vary: "X-User-Id",
      "X-Trace-Id": options.traceId,
    },
  });
}

function extractRawPathname(requestUrl: string): string {
  const schemeIdx = requestUrl.indexOf("://");
  let rest = requestUrl;
  if (schemeIdx !== -1) {
    const slashIdx = requestUrl.indexOf("/", schemeIdx + 3);
    rest = slashIdx === -1 ? "/" : requestUrl.slice(slashIdx);
  }
  const qIdx = rest.indexOf("?");
  const hIdx = rest.indexOf("#");
  let end = rest.length;
  if (qIdx !== -1 && qIdx < end) end = qIdx;
  if (hIdx !== -1 && hIdx < end) end = hIdx;
  return rest.slice(0, end);
}

export function validateRawApiPath(rawPathname: string): boolean {
  if (!rawPathname.startsWith("/api/v1/")) {
    return false;
  }
  if (rawPathname.endsWith("/")) {
    return false;
  }
  if (FORBIDDEN_RAW_PATH_RE.test(rawPathname) || CONTROL_CHAR_RE.test(rawPathname)) {
    return false;
  }
  if (rawPathname.includes("/./") || rawPathname.endsWith("/.")) {
    return false;
  }
  return true;
}

export function validatePathSegments(segments: readonly string[]): boolean {
  if (segments.length === 0) {
    return false;
  }
  for (const seg of segments) {
    if (
      !seg ||
      seg === "." ||
      seg === ".." ||
      seg.includes("/") ||
      seg.includes("\\") ||
      seg.includes("..") ||
      CONTROL_CHAR_RE.test(seg)
    ) {
      return false;
    }
  }
  return true;
}

function matchesRoutePattern(
  segments: readonly string[],
  pattern: readonly (string | ":param")[],
): boolean {
  if (segments.length !== pattern.length) {
    return false;
  }
  for (let i = 0; i < pattern.length; i += 1) {
    const expected = pattern[i];
    const actual = segments[i];
    if (expected === ":param") {
      if (!actual) {
        return false;
      }
      continue;
    }
    if (actual !== expected) {
      return false;
    }
  }
  return true;
}

export function matchAllowedRestRoute(
  method: string,
  segments: readonly string[],
): AllowedRouteSpec | null {
  const upperMethod = method.toUpperCase();
  for (const route of ALLOWED_REST_ROUTES) {
    if (route.method === upperMethod && matchesRoutePattern(segments, route.segments)) {
      return route;
    }
  }
  return null;
}

function buildFilteredRequestHeaders(
  incoming: Headers,
  traceId: string,
  method: string,
  hasBody: boolean,
): Record<string, string> {
  const out: Record<string, string> = {};
  incoming.forEach((value, key) => {
    const lower = key.toLowerCase();
    if (!REQUEST_HEADER_ALLOWLIST.has(lower)) {
      return;
    }
    if (lower === "content-type" && (method === "GET" || method === "HEAD" || !hasBody)) {
      return;
    }
    if (lower === "x-trace-id") {
      return;
    }
    out[lower] = value;
  });
  out["x-trace-id"] = traceId;
  return out;
}

function buildFilteredResponseHeaders(
  upstreamHeaders: Headers,
  traceId: string,
  options?: { allowLocationPrefix?: boolean; extra?: Record<string, string> },
): Headers {
  const out = new Headers();
  upstreamHeaders.forEach((value, key) => {
    const lower = key.toLowerCase();
    if (RESPONSE_HEADER_ALLOWLIST.has(lower)) {
      out.set(lower, value);
      return;
    }
    if (
      lower === "location" &&
      options?.allowLocationPrefix &&
      SAFE_API_LOCATION_RE.test(value) &&
      !value.includes("..") &&
      !value.includes("//")
    ) {
      out.set("location", value);
    }
  });
  if (!out.has("x-trace-id")) {
    out.set("x-trace-id", traceId);
  }
  if (options?.extra) {
    for (const [k, v] of Object.entries(options.extra)) {
      out.set(k, v);
    }
  }
  return out;
}

async function readBoundedBody(
  request: Request,
  maxBytes: number,
): Promise<
  | { ok: true; body: Uint8Array | undefined }
  | { ok: false; reason: "too_large" | "aborted" | "read_error" }
> {
  const contentLengthHeader = request.headers.get("content-length");
  if (contentLengthHeader) {
    const declared = Number(contentLengthHeader.trim());
    if (Number.isFinite(declared) && declared > maxBytes) {
      return { ok: false, reason: "too_large" };
    }
  }

  if (!request.body) {
    return { ok: true, body: undefined };
  }

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      if (value) {
        total += value.byteLength;
        if (total > maxBytes) {
          await reader.cancel().catch(() => {});
          return { ok: false, reason: "too_large" };
        }
        chunks.push(value);
      }
    }
  } catch (err) {
    await reader.cancel().catch(() => {});
    if (request.signal.aborted || (err instanceof Error && err.name === "AbortError")) {
      return { ok: false, reason: "aborted" };
    }
    return { ok: false, reason: "read_error" };
  } finally {
    reader.releaseLock();
  }

  if (total === 0) {
    return { ok: true, body: undefined };
  }

  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { ok: true, body: merged };
}

function buildBodyReadFailureResponse(
  reason: "too_large" | "aborted" | "read_error",
  instance: string,
  traceId: string,
): Response {
  if (reason === "too_large") {
    return buildProblemResponse({
      status: 413,
      code: "payload_too_large",
      title: "Payload Too Large",
      detail: "요청 본문이 1 MiB 상한을 초과했습니다.",
      instance,
      traceId,
    });
  }
  if (reason === "aborted") {
    return buildProblemResponse({
      status: 499,
      code: "client_closed_request",
      title: "Client Closed Request",
      detail: "클라이언트가 요청을 취소했습니다.",
      instance,
      traceId,
    });
  }
  return buildProblemResponse({
    status: 400,
    code: "invalid_request_body",
    title: "Bad Request",
    detail: "요청 본문을 읽는 중 오류가 발생했습니다.",
    instance,
    traceId,
  });
}

function isTimeoutError(err: unknown): boolean {
  if (!err || typeof err !== "object") {
    return false;
  }
  const errObj = err as { name?: unknown; code?: unknown; cause?: unknown };
  const name = String(errObj.name ?? "");
  const code = String(errObj.code ?? "");
  if (
    name === "TimeoutError" ||
    code === "UND_ERR_HEADERS_TIMEOUT" ||
    code === "UND_ERR_BODY_TIMEOUT" ||
    code === "UND_ERR_CONNECT_TIMEOUT"
  ) {
    return true;
  }
  if (errObj.cause && errObj.cause !== err) {
    return isTimeoutError(errObj.cause);
  }
  return false;
}

function buildUpstreamErrorResponse(err: unknown, instance: string, traceId: string, event: string): Response {
  const timeout = isTimeoutError(err);
  bffLogger.error({
    event,
    traceId,
    message: timeout ? "Upstream request timed out" : "Upstream connection failed",
    meta: { instance, status: timeout ? 504 : 502 },
  });
  return buildProblemResponse({
    status: timeout ? 504 : 502,
    code: timeout ? "gateway_timeout" : "bad_gateway",
    title: timeout ? "Gateway Timeout" : "Bad Gateway",
    detail: timeout
      ? "백엔드 API 응답 시간이 초과되었습니다."
      : "백엔드 API 서버에 연결할 수 없습니다.",
    instance,
    traceId,
  });
}

export interface BffProxyDeps {
  fetchImpl?: (url: string, init: UndiciRequestInit) => Promise<Response>;
  env?: ServerRuntimeEnv;
}

async function defaultUndiciFetch(url: string, init: UndiciRequestInit): Promise<Response> {
  // Cast undici Response to standard Web Response (compatible runtime API in Node 22)
  return (await undiciFetch(url, init)) as unknown as Response;
}

export async function proxyRestRequest(
  request: Request,
  rawSegments: readonly string[],
  deps?: BffProxyDeps,
): Promise<Response> {
  const traceId = resolveTraceId(request.headers.get("x-trace-id"));
  const rawPathname = extractRawPathname(request.url);
  const method = request.method.toUpperCase();

  if (!validateRawApiPath(rawPathname) || !validatePathSegments(rawSegments)) {
    bffLogger.warn({
      event: "bff_path_rejected",
      traceId,
      message: "Rejected unsafe or malformed API proxy path",
      meta: { method, pathname: rawPathname },
    });
    return buildProblemResponse({
      status: 400,
      code: "invalid_proxy_path",
      title: "Bad Request",
      detail: "허용되지 않은 API 경로 형식입니다.",
      instance: rawPathname,
      traceId,
    });
  }

  const matchedRoute = matchAllowedRestRoute(method, rawSegments);
  if (!matchedRoute) {
    return buildProblemResponse({
      status: 404,
      code: "route_not_allowed",
      title: "Not Found",
      detail: "허용되지 않은 API 경로 또는 메서드입니다.",
      instance: rawPathname,
      traceId,
    });
  }

  let bodyBytes: Uint8Array | undefined;
  if (method !== "GET" && method !== "HEAD") {
    const readResult = await readBoundedBody(request, MAX_PROXY_REQUEST_BYTES);
    if (!readResult.ok) {
      return buildBodyReadFailureResponse(readResult.reason, rawPathname, traceId);
    }
    bodyBytes = readResult.body;
  }

  const env = deps?.env ?? getServerEnv();
  const encodedPath = `/api/v1/${rawSegments.map((seg) => encodeURIComponent(seg)).join("/")}`;
  const incomingUrl = new URL(request.url, "http://127.0.0.1");
  const upstreamUrl = new URL(`${encodedPath}${incomingUrl.search}`, env.apiInternalUrl);

  if (upstreamUrl.origin !== env.apiInternalOrigin) {
    return buildProblemResponse({
      status: 400,
      code: "invalid_proxy_origin",
      title: "Bad Request",
      detail: "업스트림 대상 출처 검증에 실패했습니다.",
      instance: rawPathname,
      traceId,
    });
  }

  const fetcher = deps?.fetchImpl ?? defaultUndiciFetch;
  const headers = buildFilteredRequestHeaders(request.headers, traceId, method, bodyBytes !== undefined);

  try {
    const upstreamRes = await fetcher(upstreamUrl.toString(), {
      method,
      headers,
      body: bodyBytes,
      redirect: "manual",
      signal: request.signal,
      dispatcher: getRestAgent(),
    });

    if (REDIRECT_STATUSES.has(upstreamRes.status)) {
      await upstreamRes.body?.cancel().catch(() => {});
      return buildProblemResponse({
        status: 502,
        code: "bad_gateway",
        title: "Bad Gateway",
        detail: "업스트림 API에서 예상하지 않은 리다이렉트를 반환했습니다.",
        instance: rawPathname,
        traceId,
      });
    }

    const resHeaders = buildFilteredResponseHeaders(upstreamRes.headers, traceId, {
      allowLocationPrefix: true,
    });

    if (NULL_BODY_STATUSES.has(upstreamRes.status)) {
      await upstreamRes.body?.cancel().catch(() => {});
      return new Response(null, {
        status: upstreamRes.status,
        headers: resHeaders,
      });
    }

    const payload = await upstreamRes.arrayBuffer();
    return new Response(payload, {
      status: upstreamRes.status,
      headers: resHeaders,
    });
  } catch (err) {
    if (request.signal.aborted) {
      return buildBodyReadFailureResponse("aborted", rawPathname, traceId);
    }
    return buildUpstreamErrorResponse(err, rawPathname, traceId, "bff_rest_upstream_error");
  }
}

export async function proxySsePost(
  request: Request,
  fixedUpstreamPath: "/api/v1/chat/stream" | "/api/v1/chat/resume",
  deps?: BffProxyDeps,
): Promise<Response> {
  const traceId = resolveTraceId(request.headers.get("x-trace-id"));
  const readResult = await readBoundedBody(request, MAX_PROXY_REQUEST_BYTES);
  if (!readResult.ok) {
    return buildBodyReadFailureResponse(readResult.reason, fixedUpstreamPath, traceId);
  }

  const env = deps?.env ?? getServerEnv();
  const upstreamUrl = new URL(fixedUpstreamPath, env.apiInternalUrl);
  if (upstreamUrl.origin !== env.apiInternalOrigin) {
    return buildProblemResponse({
      status: 400,
      code: "invalid_proxy_origin",
      title: "Bad Request",
      detail: "업스트림 대상 출처 검증에 실패했습니다.",
      instance: fixedUpstreamPath,
      traceId,
    });
  }

  const upstreamAbort = new AbortController();
  const onClientAbort = () => {
    upstreamAbort.abort();
  };
  if (request.signal.aborted) {
    upstreamAbort.abort();
  } else {
    request.signal.addEventListener("abort", onClientAbort, { once: true });
  }

  const fetcher = deps?.fetchImpl ?? defaultUndiciFetch;
  const headers = buildFilteredRequestHeaders(
    request.headers,
    traceId,
    "POST",
    readResult.body !== undefined,
  );
  if (!headers.accept) {
    headers.accept = "text/event-stream";
  }

  let upstreamRes: Response;
  try {
    upstreamRes = await fetcher(upstreamUrl.toString(), {
      method: "POST",
      headers,
      body: readResult.body,
      redirect: "manual",
      signal: upstreamAbort.signal,
      dispatcher: getSseAgent(),
    });
  } catch (err) {
    request.signal.removeEventListener("abort", onClientAbort);
    if (request.signal.aborted) {
      return buildBodyReadFailureResponse("aborted", fixedUpstreamPath, traceId);
    }
    return buildUpstreamErrorResponse(err, fixedUpstreamPath, traceId, "bff_sse_upstream_error");
  }

  if (REDIRECT_STATUSES.has(upstreamRes.status)) {
    request.signal.removeEventListener("abort", onClientAbort);
    await upstreamRes.body?.cancel().catch(() => {});
    return buildProblemResponse({
      status: 502,
      code: "bad_gateway",
      title: "Bad Gateway",
      detail: "업스트림 SSE 엔드포인트에서 예상하지 않은 리다이렉트를 반환했습니다.",
      instance: fixedUpstreamPath,
      traceId,
    });
  }

  const contentType = upstreamRes.headers.get("content-type") ?? "";
  if (!upstreamRes.ok || !contentType.toLowerCase().includes("text/event-stream") || !upstreamRes.body) {
    try {
      const resHeaders = buildFilteredResponseHeaders(upstreamRes.headers, traceId);
      if (NULL_BODY_STATUSES.has(upstreamRes.status)) {
        await upstreamRes.body?.cancel().catch(() => {});
        return new Response(null, { status: upstreamRes.status, headers: resHeaders });
      }
      const errPayload = await upstreamRes.arrayBuffer();
      return new Response(errPayload, {
        status: upstreamRes.status,
        headers: resHeaders,
      });
    } catch (err) {
      upstreamAbort.abort();
      await upstreamRes.body?.cancel().catch(() => {});
      if (request.signal.aborted) {
        return buildBodyReadFailureResponse("aborted", fixedUpstreamPath, traceId);
      }
      return buildUpstreamErrorResponse(err, fixedUpstreamPath, traceId, "bff_sse_upstream_error");
    } finally {
      request.signal.removeEventListener("abort", onClientAbort);
    }
  }

  const reader = upstreamRes.body.getReader();
  let cleanedUp = false;
  const cleanupUpstream = () => {
    if (cleanedUp) {
      return;
    }
    cleanedUp = true;
    request.signal.removeEventListener("abort", onStreamAbort);
    request.signal.removeEventListener("abort", onClientAbort);
    upstreamAbort.abort();
    void reader.cancel().catch(() => {});
  };

  const onStreamAbort = () => {
    cleanupUpstream();
  };
  if (request.signal.aborted) {
    cleanupUpstream();
  } else {
    request.signal.addEventListener("abort", onStreamAbort, { once: true });
  }

  const stream = new ReadableStream<Uint8Array>({
    async pull(controller) {
      const safeClose = () => {
        try {
          controller.close();
        } catch {
          // Stream already closed or cancelled
        }
      };
      if (cleanedUp) {
        safeClose();
        return;
      }
      try {
        const { value, done } = await reader.read();
        if (done) {
          cleanedUp = true;
          request.signal.removeEventListener("abort", onStreamAbort);
          request.signal.removeEventListener("abort", onClientAbort);
          safeClose();
          return;
        }
        if (value) {
          controller.enqueue(value);
        }
      } catch (err) {
        const wasAborted = request.signal.aborted || upstreamAbort.signal.aborted;
        cleanupUpstream();
        if (wasAborted) {
          safeClose();
          return;
        }
        const timeout = isTimeoutError(err);
        bffLogger.error({
          event: "bff_sse_stream_error",
          traceId,
          message: timeout ? "Upstream SSE stream timed out" : "Upstream SSE stream failed",
          meta: { instance: fixedUpstreamPath, timeout },
        });
        controller.error(err);
      }
    },
    cancel() {
      cleanupUpstream();
    },
  });

  const sseHeaders = buildFilteredResponseHeaders(upstreamRes.headers, traceId, {
    extra: {
      "Content-Type": "text/event-stream; charset=utf-8",
      "Cache-Control": "no-cache, no-transform",
      "X-Accel-Buffering": "no",
      Vary: "X-User-Id",
    },
  });

  return new Response(stream, {
    status: upstreamRes.status,
    headers: sseHeaders,
  });
}

export async function proxyFixedGet(
  request: Request,
  fixedUpstreamPath: "/ready" | "/docs" | "/docs/oauth2-redirect" | "/openapi.json",
  options?: { timeoutMs?: number; deps?: BffProxyDeps },
): Promise<Response> {
  const traceId = resolveTraceId(request.headers.get("x-trace-id"));
  const env = options?.deps?.env ?? getServerEnv();
  const incomingUrl = new URL(request.url, "http://127.0.0.1");
  const upstreamUrl = new URL(`${fixedUpstreamPath}${incomingUrl.search}`, env.apiInternalUrl);

  if (upstreamUrl.origin !== env.apiInternalOrigin) {
    return buildProblemResponse({
      status: 400,
      code: "invalid_proxy_origin",
      title: "Bad Request",
      detail: "업스트림 대상 출처 검증에 실패했습니다.",
      instance: fixedUpstreamPath,
      traceId,
    });
  }

  const timeoutMs = options?.timeoutMs ?? 10_000;
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const combinedSignal =
    typeof AbortSignal.any === "function"
      ? AbortSignal.any([request.signal, timeoutSignal])
      : timeoutSignal;

  const fetcher = options?.deps?.fetchImpl ?? defaultUndiciFetch;
  const reqHeaders = buildFilteredRequestHeaders(request.headers, traceId, "GET", false);

  try {
    const upstreamRes = await fetcher(upstreamUrl.toString(), {
      method: "GET",
      headers: reqHeaders,
      redirect: "manual",
      signal: combinedSignal,
      dispatcher: getRestAgent(),
    });

    if (REDIRECT_STATUSES.has(upstreamRes.status)) {
      await upstreamRes.body?.cancel().catch(() => {});
      return buildProblemResponse({
        status: 502,
        code: "bad_gateway",
        title: "Bad Gateway",
        detail: "업스트림에서 예상하지 않은 리다이렉트를 반환했습니다.",
        instance: fixedUpstreamPath,
        traceId,
      });
    }

    const resHeaders = buildFilteredResponseHeaders(upstreamRes.headers, traceId);
    if (NULL_BODY_STATUSES.has(upstreamRes.status)) {
      await upstreamRes.body?.cancel().catch(() => {});
      return new Response(null, { status: upstreamRes.status, headers: resHeaders });
    }
    const payload = await upstreamRes.arrayBuffer();
    return new Response(payload, {
      status: upstreamRes.status,
      headers: resHeaders,
    });
  } catch (err) {
    if (request.signal.aborted) {
      return buildBodyReadFailureResponse("aborted", fixedUpstreamPath, traceId);
    }
    return buildUpstreamErrorResponse(err, fixedUpstreamPath, traceId, "bff_fixed_get_error");
  }
}
