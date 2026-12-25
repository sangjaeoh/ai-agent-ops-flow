import fs from "node:fs";
import path from "node:path";
import { NextRequest } from "next/server";
import { describe, expect, it, vi } from "vitest";
import {
  ALLOWED_REST_ROUTES,
  ALLOWED_SSE_ROUTES,
  MAX_PROXY_REQUEST_BYTES,
  proxyFixedGet,
  proxyRestRequest,
  proxySsePost,
} from "@/lib/bff-proxy";
import { config as cspConfig, proxy as cspProxy } from "@/proxy";

const TEST_ENV = {
  apiInternalUrl: "http://127.0.0.1:8000",
  apiInternalOrigin: "http://127.0.0.1:8000",
};

describe("BFF proxy allowlist, security guards, streaming, and nonce CSP", () => {
  it("matches frontend/web/openapi.json /api/v1/* routes 1:1 (15 REST + 2 SSE = 17 total)", () => {
    const openApiPath = path.resolve(__dirname, "../openapi.json");
    const spec = JSON.parse(fs.readFileSync(openApiPath, "utf8")) as {
      paths: Record<string, Record<string, unknown>>;
    };

    const openApiApiRoutes = new Set<string>();
    for (const [routePath, methods] of Object.entries(spec.paths)) {
      if (!routePath.startsWith("/api/v1/")) continue;
      for (const method of Object.keys(methods)) {
        if (["get", "post", "put", "delete", "patch"].includes(method.toLowerCase())) {
          openApiApiRoutes.add(`${method.toUpperCase()} ${routePath}`);
        }
      }
    }

    const restSet = new Set(ALLOWED_REST_ROUTES.map((r) => `${r.method} ${r.openApiPath}`));
    const sseSet = new Set(ALLOWED_SSE_ROUTES.map((r) => `${r.method} ${r.openApiPath}`));

    expect(restSet.size).toBe(15);
    expect(sseSet.size).toBe(2);

    // Zero overlap between REST catch-all and dedicated SSE handlers
    for (const key of sseSet) {
      expect(restSet.has(key)).toBe(false);
    }

    const combined = new Set([...restSet, ...sseSet]);
    expect(Array.from(combined).sort()).toEqual(Array.from(openApiApiRoutes).sort());
  });

  it("blocks path traversal, percent-encoded escapes, trailing slashes, and SSE fallback on REST proxy", async () => {
    const spyFetch = vi.fn();

    const badCases: Array<{ url: string; method: string; segments: string[]; expectedStatus: number }> = [
      { url: "http://localhost:3000/api/v1/../metrics", method: "GET", segments: ["..", "metrics"], expectedStatus: 400 },
      { url: "http://localhost:3000/api/v1/posts/%2e%2e/metrics", method: "GET", segments: ["posts", "..", "metrics"], expectedStatus: 400 },
      { url: "http://localhost:3000/api/v1/posts%2f..%2fmetrics", method: "GET", segments: ["posts", "..", "metrics"], expectedStatus: 400 },
      { url: "http://localhost:3000/api/v1/posts/%3fdebug=1", method: "GET", segments: ["posts", "?debug=1"], expectedStatus: 400 },
      { url: "http://localhost:3000/api/v1/posts/", method: "GET", segments: ["posts"], expectedStatus: 400 },
      { url: "http://localhost:3000/api/v1/posts//123", method: "GET", segments: ["posts", "123"], expectedStatus: 400 },
      { url: "http://localhost:3000/api/v1/chat/stream", method: "POST", segments: ["chat", "stream"], expectedStatus: 404 },
      { url: "http://localhost:3000/api/v1/chat/resume", method: "POST", segments: ["chat", "resume"], expectedStatus: 404 },
      { url: "http://localhost:3000/api/v1/metrics", method: "GET", segments: ["metrics"], expectedStatus: 404 },
    ];

    for (const c of badCases) {
      const req = new Request(c.url, { method: c.method });
      const res = await proxyRestRequest(req, c.segments, { fetchImpl: spyFetch, env: TEST_ENV });
      expect(res.status).toBe(c.expectedStatus);
      expect(res.headers.get("content-type")).toContain("application/problem+json");
      expect(res.headers.get("x-trace-id")).toMatch(/^[0-9a-f]{32}$/);
    }
    expect(spyFetch).not.toHaveBeenCalled();
  });

  it("handles 204 No Content with null body, enforces header allowlists, and blocks upstream redirects", async () => {
    const fetch204 = vi.fn(async (_url: string, init: { headers?: Record<string, string>; redirect?: string }) => {
      // Sensitive request headers must not be forwarded
      expect(init.headers?.["cookie"]).toBeUndefined();
      expect(init.headers?.["authorization"]).toBeUndefined();
      expect(init.headers?.["x-user-id"]).toBe("EMP-002");
      expect(init.headers?.["x-trace-id"]).toMatch(/^[0-9a-f]{32}$/);
      expect(init.redirect).toBe("manual");

      return new Response(null, {
        status: 204,
        headers: {
          "x-trace-id": "abcdef0123456789abcdef0123456789",
          "set-cookie": "session=secret",
          "content-encoding": "gzip",
          "x-powered-by": "uvicorn",
        },
      });
    });

    const delReq = new Request("http://localhost:3000/api/v1/posts/019b76da-a800-7000-8000-000000000001", {
      method: "DELETE",
      headers: {
        "X-User-Id": "EMP-002",
        Cookie: "secret=1",
        Authorization: "Bearer leak",
      },
    });

    const delRes = await proxyRestRequest(
      delReq,
      ["posts", "019b76da-a800-7000-8000-000000000001"],
      { fetchImpl: fetch204 as never, env: TEST_ENV },
    );
    expect(delRes.status).toBe(204);
    expect(delRes.body).toBeNull();
    expect(delRes.headers.get("x-trace-id")).toBe("abcdef0123456789abcdef0123456789");
    expect(delRes.headers.get("set-cookie")).toBeNull();
    expect(delRes.headers.get("content-encoding")).toBeNull();
    expect(delRes.headers.get("x-powered-by")).toBeNull();

    // Upstream 302 redirect fails closed as 502
    const fetch302 = vi.fn(async () => new Response(null, { status: 302, headers: { Location: "http://169.254.169.254/" } }));
    const res302 = await proxyRestRequest(
      new Request("http://localhost:3000/api/v1/posts"),
      ["posts"],
      { fetchImpl: fetch302 as never, env: TEST_ENV },
    );
    expect(res302.status).toBe(502);
    expect((await res302.json()).code).toBe("bad_gateway");
  });

  it("enforces 1 MiB body cap (both Content-Length and streaming) and maps upstream network/timeout failures to 502/504", async () => {
    const spyFetch = vi.fn();

    // 1. Oversized streaming body without Content-Length
    const bigStream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new Uint8Array(600_000));
        controller.enqueue(new Uint8Array(600_000));
        controller.close();
      },
    });
    const bigReq = new Request("http://localhost:3000/api/v1/posts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: bigStream,
      // @ts-expect-error Node fetch duplex option
      duplex: "half",
    });
    const res413 = await proxyRestRequest(bigReq, ["posts"], { fetchImpl: spyFetch, env: TEST_ENV });
    expect(res413.status).toBe(413);
    expect((await res413.json()).code).toBe("payload_too_large");
    expect(spyFetch).not.toHaveBeenCalled();

    // 2. Oversized Content-Length fast-fail on SSE endpoint
    const sseBig = new Request("http://localhost:3000/api/v1/chat/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Content-Length": String(MAX_PROXY_REQUEST_BYTES + 1),
      },
      body: "{}",
    });
    const sse413 = await proxySsePost(sseBig, "/api/v1/chat/stream", { fetchImpl: spyFetch, env: TEST_ENV });
    expect(sse413.status).toBe(413);

    // 3. Connection failure -> 502 bad_gateway
    const failFetch = vi.fn(async () => {
      throw new TypeError("fetch failed");
    });
    const res502 = await proxyRestRequest(
      new Request("http://localhost:3000/api/v1/posts"),
      ["posts"],
      { fetchImpl: failFetch as never, env: TEST_ENV },
    );
    expect(res502.status).toBe(502);
    const body502 = await res502.json();
    expect(body502.code).toBe("bad_gateway");
    expect(body502.trace_id).toMatch(/^[0-9a-f]{32}$/);

    // 4. Timeout error -> 504 gateway_timeout
    const timeoutFetch = vi.fn(async () => {
      const err = new Error("Headers timeout");
      (err as unknown as { code: string }).code = "UND_ERR_HEADERS_TIMEOUT";
      throw err;
    });
    const res504 = await proxyRestRequest(
      new Request("http://localhost:3000/api/v1/posts"),
      ["posts"],
      { fetchImpl: timeoutFetch as never, env: TEST_ENV },
    );
    expect(res504.status).toBe(504);
    expect((await res504.json()).code).toBe("gateway_timeout");
  });

  it("propagates both client AbortSignal and stream cancel() to upstream SSE signal & reader", async () => {
    let capturedUpstreamSignal: AbortSignal | undefined;
    let upstreamCancelled = false;

    const sseFetch = vi.fn(async (_url: string, init: { signal?: AbortSignal }) => {
      capturedUpstreamSignal = init.signal;
      const upstreamStream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('event: status\ndata: {"node":"start"}\n\n'));
        },
        cancel() {
          upstreamCancelled = true;
        },
      });
      return new Response(upstreamStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream; charset=utf-8" },
      });
    });

    const clientAbort = new AbortController();
    const req = new Request("http://localhost:3000/api/v1/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ thread_id: null, message: "hello" }),
      signal: clientAbort.signal,
    });

    const res = await proxySsePost(req, "/api/v1/chat/stream", {
      fetchImpl: sseFetch as never,
      env: TEST_ENV,
    });
    expect(res.status).toBe(200);
    expect(res.headers.get("cache-control")).toBe("no-cache, no-transform");
    expect(res.headers.get("x-accel-buffering")).toBe("no");

    const reader = res.body!.getReader();
    const firstChunk = await reader.read();
    expect(firstChunk.done).toBe(false);
    expect(new TextDecoder().decode(firstChunk.value)).toContain("event: status");

    // Aborting client signal immediately aborts upstream AbortController and cancels upstream reader
    clientAbort.abort();
    expect(capturedUpstreamSignal?.aborted).toBe(true);
    await reader.cancel();
    expect(upstreamCancelled).toBe(true);
  });

  it("preserves 503 JSON body on /ready fixed proxy and emits unique per-request nonce CSP in proxy.ts", async () => {
    const fetchReady503 = vi.fn(
      async () =>
        new Response(JSON.stringify({ status: "not_ready", ops_db: "error", draining: false }), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }),
    );

    const readyRes = await proxyFixedGet(new Request("http://localhost:3000/ready"), "/ready", {
      timeoutMs: 6000,
      deps: { fetchImpl: fetchReady503 as never, env: TEST_ENV },
    });
    expect(readyRes.status).toBe(503);
    expect(await readyRes.json()).toEqual({
      status: "not_ready",
      ops_db: "error",
      draining: false,
    });

    const resHttp1 = cspProxy(new NextRequest("http://127.0.0.1:3000/chat"));
    const resHttp2 = cspProxy(new NextRequest("http://127.0.0.1:3000/chat"));
    const resHttps = cspProxy(
      new NextRequest("https://ops.example.com/chat", {
        headers: { "x-forwarded-proto": "https" },
      }),
    );

    const csp1 = resHttp1.headers.get("content-security-policy") ?? "";
    const csp2 = resHttp2.headers.get("content-security-policy") ?? "";
    const cspHttps = resHttps.headers.get("content-security-policy") ?? "";

    const nonce1 = /'nonce-([^']+)'/.exec(csp1)?.[1];
    const nonce2 = /'nonce-([^']+)'/.exec(csp2)?.[1];
    expect(nonce1).toBeTruthy();
    expect(nonce2).toBeTruthy();
    expect(nonce1).not.toBe(nonce2);
    expect(csp1).not.toContain("upgrade-insecure-requests");
    expect(cspHttps).toContain("upgrade-insecure-requests");

    const matcherRe = new RegExp(`^${cspConfig.matcher[0]}$`);
    expect(matcherRe.test("/chat")).toBe(true);
    expect(matcherRe.test("/_next/image")).toBe(true);
    expect(matcherRe.test("/_next/image/nonexistent")).toBe(true);
    expect(matcherRe.test("/_next/static")).toBe(true);
    expect(matcherRe.test("/_next/static-foo")).toBe(true);
    expect(matcherRe.test("/_next/static/chunks/main.js")).toBe(false);
    expect(matcherRe.test("/docs")).toBe(false);
    expect(matcherRe.test("/docs/oauth2-redirect")).toBe(false);
    expect(matcherRe.test("/docs/nonexistent")).toBe(true);
  });

  it("handles client-initiated aborts quietly as 499 without logging bogus 502 upstream errors", async () => {
    const errorLogSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    const abortCtrl = new AbortController();
    const abortingFetch = vi.fn(async () => {
      abortCtrl.abort();
      throw new DOMException("The operation was aborted.", "AbortError");
    });

    const abortedRestReq = new Request("http://localhost:3000/api/v1/posts", {
      method: "GET",
      signal: abortCtrl.signal,
    });
    const res499 = await proxyRestRequest(abortedRestReq, ["posts"], {
      fetchImpl: abortingFetch as never,
      env: TEST_ENV,
    });
    expect(res499.status).toBe(499);
    expect((await res499.json()).code).toBe("client_closed_request");
    expect(errorLogSpy).not.toHaveBeenCalled();

    // Client disconnect mid-body stream should fail gracefully with 499 instead of throwing unhandled 500
    const bodyAbortCtrl = new AbortController();
    const failingStream = new ReadableStream<Uint8Array>({
      pull() {
        bodyAbortCtrl.abort();
        throw new DOMException("Client aborted upload", "AbortError");
      },
    });
    const uploadReq = new Request("http://localhost:3000/api/v1/posts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: failingStream,
      signal: bodyAbortCtrl.signal,
      // @ts-expect-error Node fetch duplex option
      duplex: "half",
    });
    const uploadRes = await proxyRestRequest(uploadReq, ["posts"], {
      fetchImpl: vi.fn() as never,
      env: TEST_ENV,
    });
    expect(uploadRes.status).toBe(499);
    expect(errorLogSpy).not.toHaveBeenCalled();

    errorLogSpy.mockRestore();
  });

  it("maps non-2xx SSE error-body disconnects and timeouts to 502/504 Problem Details and client aborts to 499", async () => {
    const errorLogSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    // 1. Upstream 500 error-body socket reset during arrayBuffer() -> 502 RFC 9457 Problem Details
    const disconnectErrorBodyFetch = vi.fn(async () => {
      const brokenBody = new ReadableStream<Uint8Array>({
        pull() {
          throw new Error("socket hang up");
        },
      });
      return new Response(brokenBody, {
        status: 500,
        headers: { "Content-Type": "application/problem+json" },
      });
    });

    const res502 = await proxySsePost(
      new Request("http://localhost:3000/api/v1/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: null, message: "err-body-reset" }),
      }),
      "/api/v1/chat/stream",
      { fetchImpl: disconnectErrorBodyFetch as never, env: TEST_ENV },
    );
    expect(res502.status).toBe(502);
    expect(res502.headers.get("content-type")).toContain("application/problem+json");
    const problem502 = await res502.json();
    expect(problem502.code).toBe("bad_gateway");
    expect(problem502.status).toBe(502);
    expect(problem502.instance).toBe("/api/v1/chat/stream");
    expect(problem502.trace_id).toMatch(/^[0-9a-f]{32}$/);
    expect(errorLogSpy).toHaveBeenCalledTimes(1);

    // 2. Upstream 500 error-body timeout -> 504 gateway_timeout
    const timeoutErrorBodyFetch = vi.fn(async () => {
      const timeoutBody = new ReadableStream<Uint8Array>({
        pull() {
          const err = new Error("Body timeout");
          (err as unknown as { code: string }).code = "UND_ERR_BODY_TIMEOUT";
          throw err;
        },
      });
      return new Response(timeoutBody, {
        status: 500,
        headers: { "Content-Type": "application/problem+json" },
      });
    });

    const res504 = await proxySsePost(
      new Request("http://localhost:3000/api/v1/chat/resume", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: "t1", approval_id: "a1", decision: "approve" }),
      }),
      "/api/v1/chat/resume",
      { fetchImpl: timeoutErrorBodyFetch as never, env: TEST_ENV },
    );
    expect(res504.status).toBe(504);
    expect((await res504.json()).code).toBe("gateway_timeout");
    expect(errorLogSpy).toHaveBeenCalledTimes(2);

    // 3. Client abort while reading non-2xx error body -> 499 without bogus error log
    const clientAbort = new AbortController();
    const abortingErrorBodyFetch = vi.fn(async () => {
      const abortBody = new ReadableStream<Uint8Array>({
        pull() {
          clientAbort.abort();
          throw new DOMException("Aborted", "AbortError");
        },
      });
      return new Response(abortBody, {
        status: 409,
        headers: { "Content-Type": "application/problem+json" },
      });
    });

    const res499 = await proxySsePost(
      new Request("http://localhost:3000/api/v1/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: null, message: "abort-err-body" }),
        signal: clientAbort.signal,
      }),
      "/api/v1/chat/stream",
      { fetchImpl: abortingErrorBodyFetch as never, env: TEST_ENV },
    );
    expect(res499.status).toBe(499);
    expect((await res499.json()).code).toBe("client_closed_request");
    expect(errorLogSpy).toHaveBeenCalledTimes(2);

    errorLogSpy.mockRestore();
  });

  it("propagates mid-stream SSE upstream errors to the consumer and logs via bffLogger.error instead of masking as 200 EOF", async () => {
    const errorLogSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    let pullCount = 0;
    const midStreamFailFetch = vi.fn(async () => {
      const upstreamStream = new ReadableStream<Uint8Array>({
        pull(controller) {
          pullCount += 1;
          if (pullCount === 1) {
            controller.enqueue(
              new TextEncoder().encode('event: status\ndata: {"node":"agent_reasoner"}\n\n'),
            );
            return;
          }
          const err = new Error("upstream socket reset");
          (err as unknown as { code: string }).code = "UND_ERR_BODY_TIMEOUT";
          throw err;
        },
      });
      return new Response(upstreamStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream; charset=utf-8" },
      });
    });

    const res = await proxySsePost(
      new Request("http://localhost:3000/api/v1/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: null, message: "mid-stream-drop" }),
      }),
      "/api/v1/chat/stream",
      { fetchImpl: midStreamFailFetch as never, env: TEST_ENV },
    );
    expect(res.status).toBe(200);

    const reader = res.body!.getReader();
    const first = await reader.read();
    expect(first.done).toBe(false);
    expect(new TextDecoder().decode(first.value)).toContain("event: status");

    // Second read MUST reject with the upstream error rather than resolving { done: true }
    await expect(reader.read()).rejects.toThrow("upstream socket reset");

    expect(errorLogSpy).toHaveBeenCalledTimes(1);
    const logged = JSON.parse(String(errorLogSpy.mock.calls[0]?.[0])) as Record<string, unknown>;
    expect(logged.level).toBe("ERROR");
    expect(logged.event).toBe("bff_sse_stream_error");
    expect(logged.instance).toBe("/api/v1/chat/stream");
    expect(logged.timeout).toBe(true);
    expect(String(logged.trace_id)).toMatch(/^[0-9a-f]{32}$/);

    // Client-initiated abort mid-stream should still close cleanly without logging an error
    const abortCtrl = new AbortController();
    let abortPullCount = 0;
    const clientAbortMidStreamFetch = vi.fn(async () => {
      const upstreamStream = new ReadableStream<Uint8Array>({
        pull(controller) {
          abortPullCount += 1;
          if (abortPullCount === 1) {
            controller.enqueue(new TextEncoder().encode('event: status\ndata: {"node":"start"}\n\n'));
            return;
          }
          abortCtrl.abort();
          throw new DOMException("Client disconnected", "AbortError");
        },
      });
      return new Response(upstreamStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream; charset=utf-8" },
      });
    });

    const abortedRes = await proxySsePost(
      new Request("http://localhost:3000/api/v1/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: null, message: "client-abort" }),
        signal: abortCtrl.signal,
      }),
      "/api/v1/chat/stream",
      { fetchImpl: clientAbortMidStreamFetch as never, env: TEST_ENV },
    );
    const abortedReader = abortedRes.body!.getReader();
    const abortedFirst = await abortedReader.read();
    expect(abortedFirst.done).toBe(false);
    const abortedSecond = await abortedReader.read();
    expect(abortedSecond.done).toBe(true);
    expect(errorLogSpy).toHaveBeenCalledTimes(1);

    errorLogSpy.mockRestore();
  });
});
