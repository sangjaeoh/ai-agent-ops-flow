import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_DIR = path.resolve(__dirname, "..");
const NEXT_DIR = path.join(WEB_DIR, ".next");
const STANDALONE_DIR = path.join(NEXT_DIR, "standalone");
const SERVER_JS = path.join(STANDALONE_DIR, "server.js");

function copyDirSync(src, dest) {
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const srcPath = path.join(src, entry.name);
    const destPath = path.join(dest, entry.name);
    if (entry.isDirectory()) {
      copyDirSync(srcPath, destPath);
    } else {
      fs.copyFileSync(srcPath, destPath);
    }
  }
}

async function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = http.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      const port = typeof addr === "object" && addr ? addr.port : 0;
      srv.close(() => resolve(port));
    });
    srv.on("error", reject);
  });
}

async function waitForHealth(url, timeoutMs = 15_000) {
  const deadline = Date.now() + timeoutMs;
  let lastErr = null;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.status === 200) {
        return res;
      }
      lastErr = new Error(`Unexpected status ${res.status}`);
    } catch (err) {
      lastErr = err;
    }
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error(`Standalone server failed to become healthy within ${timeoutMs}ms: ${String(lastErr)}`);
}

const EXPECTED_STATIC_SECURITY_HEADERS = [
  ["x-content-type-options", "nosniff"],
  ["x-frame-options", "DENY"],
  ["referrer-policy", "no-referrer"],
  ["permissions-policy", "camera=(), geolocation=(), microphone=()"],
  ["cross-origin-opener-policy", "same-origin-allow-popups"],
  ["cross-origin-resource-policy", "same-origin"],
];

function assertStaticSecurityHeaders(res, routeLabel) {
  for (const [key, expected] of EXPECTED_STATIC_SECURITY_HEADERS) {
    assert.equal(
      res.headers.get(key),
      expected,
      `Expected ${key}=${expected} on ${routeLabel}, got ${res.headers.get(key)}`,
    );
  }
}

async function main() {
  if (!fs.existsSync(SERVER_JS)) {
    throw new Error(`Missing standalone server bundle at ${SERVER_JS}. Run 'make build-frontend' first.`);
  }

  // Stage static assets and public directory identically to frontend/web/Dockerfile
  const standaloneStatic = path.join(STANDALONE_DIR, ".next", "static");
  const standalonePublic = path.join(STANDALONE_DIR, "public");
  if (fs.existsSync(path.join(NEXT_DIR, "static"))) {
    copyDirSync(path.join(NEXT_DIR, "static"), standaloneStatic);
  }
  if (fs.existsSync(path.join(WEB_DIR, "public"))) {
    copyDirSync(path.join(WEB_DIR, "public"), standalonePublic);
  }

  let metricsHitCount = 0;
  let sseUpstreamClosed = false;
  let resolveUpstreamClosed = null;
  const upstreamClosedPromise = new Promise((resolve) => {
    resolveUpstreamClosed = resolve;
  });

  // Ephemeral mock FastAPI upstream
  const mockBackend = http.createServer((req, res) => {
    const reqUrl = req.url || "/";
    if (reqUrl.startsWith("/metrics")) {
      metricsHitCount += 1;
      res.writeHead(200, { "Content-Type": "text/plain" });
      res.end("secret_metrics 1\n");
      return;
    }
    if (reqUrl.startsWith("/ready")) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "ready", ops_db: "ok", draining: false }));
      return;
    }
    if (reqUrl === "/docs" || reqUrl.startsWith("/docs?")) {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end("<!doctype html><html><head><title>Swagger UI</title></head><body>Swagger UI</body></html>");
      return;
    }
    if (reqUrl === "/docs/oauth2-redirect" || reqUrl.startsWith("/docs/oauth2-redirect?")) {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end("<!doctype html><html><head><title>Swagger OAuth2</title></head><body>OAuth2</body></html>");
      return;
    }
    if (reqUrl === "/api/v1/chat/stream" && req.method === "POST") {
      let bodyText = "";
      req.on("data", (chunk) => {
        bodyText += chunk.toString();
      });
      req.on("end", () => {
        if (bodyText.includes("SMOKE_ERR_BODY_DROP")) {
          res.writeHead(500, {
            "Content-Type": "application/problem+json",
            "Content-Length": "500",
          });
          res.write('{"partial":');
          setTimeout(() => {
            res.destroy();
          }, 50);
          return;
        }
        if (bodyText.includes("SMOKE_MID_STREAM_DROP")) {
          res.writeHead(200, {
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "X-Trace-Id": req.headers["x-trace-id"] || "0123456789abcdef0123456789abcdef",
          });
          res.write(
            'event: status\ndata: {"thread_id":"019b76da-a800-7000-8000-000000000002","node":"start"}\n\n',
          );
          setTimeout(() => {
            res.destroy();
          }, 80);
          return;
        }

        res.writeHead(200, {
          "Content-Type": "text/event-stream; charset=utf-8",
          "Cache-Control": "no-cache",
          "X-Trace-Id": req.headers["x-trace-id"] || "0123456789abcdef0123456789abcdef",
        });
        // Immediately flush first SSE chunk and keep stream open until client aborts
        res.write(
          'event: status\ndata: {"thread_id":"019b76da-a800-7000-8000-000000000001","node":"start"}\n\n',
        );
        const keepAlive = setInterval(() => {
          if (!res.writableEnded) {
            res.write(": ping\n\n");
          }
        }, 5_000);
        req.on("close", () => {
          clearInterval(keepAlive);
          sseUpstreamClosed = true;
          resolveUpstreamClosed?.(true);
          if (!res.writableEnded) {
            res.end();
          }
        });
      });
      return;
    }
    res.writeHead(404, { "Content-Type": "application/problem+json" });
    res.end(JSON.stringify({ code: "not_found", detail: "not found" }));
  });

  await new Promise((resolve) => mockBackend.listen(0, "127.0.0.1", resolve));
  const mockAddr = mockBackend.address();
  const mockPort = typeof mockAddr === "object" && mockAddr ? mockAddr.port : 0;

  const webPort = await getFreePort();
  const baseUrl = `http://127.0.0.1:${webPort}`;

  const stderrChunks = [];
  const serverProc = spawn(process.execPath, [SERVER_JS], {
    cwd: STANDALONE_DIR,
    env: {
      ...process.env,
      NODE_ENV: "production",
      HOSTNAME: "127.0.0.1",
      PORT: String(webPort),
      API_INTERNAL_URL: `http://127.0.0.1:${mockPort}`,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  serverProc.stderr.on("data", (d) => stderrChunks.push(d.toString()));

  try {
    // 1. /api/web-health returns 200 + all 6 global static security headers
    const healthRes = await waitForHealth(`${baseUrl}/api/web-health`);
    const healthJson = await healthRes.json();
    assert.deepEqual(healthJson, { status: "ok", service: "web" });
    assertStaticSecurityHeaders(healthRes, "/api/web-health");

    // 2. Self-hosted Pretendard font serves 200 non-empty woff2
    const fontRes = await fetch(`${baseUrl}/fonts/Pretendard-Regular.subset.woff2`);
    assert.equal(fontRes.status, 200);
    const fontBuf = await fontRes.arrayBuffer();
    assert.ok(fontBuf.byteLength > 10_000, "Expected non-empty Pretendard woff2 binary");

    // 3. /chat HTML serves per-request nonce CSP matching rendered <script nonce="...">
    const chatRes1 = await fetch(`${baseUrl}/chat`);
    assert.equal(chatRes1.status, 200);
    const csp1 = chatRes1.headers.get("content-security-policy") || "";
    const nonce1 = /'nonce-([^']+)'/.exec(csp1)?.[1];
    assert.ok(nonce1, `Missing CSP nonce on /chat: ${csp1}`);
    const html1 = await chatRes1.text();
    const scriptNonces = Array.from(html1.matchAll(/<script[^>]*\bnonce="([^"]+)"/g), (m) => m[1]);
    assert.ok(scriptNonces.length > 0, "Expected Next.js scripts with nonce attribute in /chat HTML");
    for (const sn of scriptNonces) {
      assert.equal(sn, nonce1, "Rendered <script nonce> must match response CSP header nonce");
    }

    const chatRes2 = await fetch(`${baseUrl}/chat`);
    const nonce2 = /'nonce-([^']+)'/.exec(chatRes2.headers.get("content-security-policy") || "")?.[1];
    assert.ok(nonce2 && nonce2 !== nonce1, "Expected distinct per-request CSP nonce");

    // 3b. Real /_next/static/* asset referenced by /chat HTML still serves 200 bypassing proxy, and nonexistent /_next/static/* returns non-HTML 404
    const staticAssetMatch = /src="(\/_next\/static\/[^"]+)"/.exec(html1);
    assert.ok(staticAssetMatch?.[1], "Expected at least one /_next/static/* script asset in /chat HTML");
    const staticAssetRes = await fetch(`${baseUrl}${staticAssetMatch[1]}`);
    assert.equal(staticAssetRes.status, 200, `Expected 200 for ${staticAssetMatch[1]}, got ${staticAssetRes.status}`);
    assertStaticSecurityHeaders(staticAssetRes, staticAssetMatch[1]);
    assert.equal(
      staticAssetRes.headers.get("content-security-policy"),
      null,
      `Expected static asset ${staticAssetMatch[1]} to bypass proxy CSP`,
    );
    const missingStaticRes = await fetch(`${baseUrl}/_next/static/nonexistent.html`);
    assert.equal(missingStaticRes.status, 404);
    assertStaticSecurityHeaders(missingStaticRes, "/_next/static/nonexistent.html");
    assert.doesNotMatch(
      missingStaticRes.headers.get("content-type") || "",
      /text\/html/i,
      "Expected missing /_next/static/* response to be non-HTML",
    );

    // 4. Undefined routes (including /docs/*, /health, /api/*, /ready/*, /_next/image*, /_next/static*, /fonts/nonexistent, /favicon.ico) render 404 HTML with security headers & per-request nonce CSP
    const notFoundRoutes = [
      "/non-existent-route-smoke-404",
      "/docs/nonexistent",
      "/health",
      "/api/nonexistent",
      "/api/v1",
      "/ready/nonexistent",
      "/_next/image",
      "/_next/image?url=%2Ffoo.png&w=64&q=75",
      "/_next/image/nonexistent",
      "/_next/static",
      "/_next/static-foo",
      "/fonts/nonexistent",
      "/favicon.ico",
    ];
    const seenNotFoundNonces = new Set();
    for (const route of notFoundRoutes) {
      const notFoundRes = await fetch(`${baseUrl}${route}`);
      assert.equal(notFoundRes.status, 404, `Expected 404 for ${route}, got ${notFoundRes.status}`);
      assertStaticSecurityHeaders(notFoundRes, route);
      const notFoundCsp = notFoundRes.headers.get("content-security-policy") || "";
      const nfNonce = /'nonce-([^']+)'/.exec(notFoundCsp)?.[1];
      assert.ok(nfNonce, `Missing per-request CSP nonce on 404 route ${route}: ${notFoundCsp}`);
      assert.equal(
        seenNotFoundNonces.has(nfNonce),
        false,
        `Expected unique CSP nonce on ${route}`,
      );
      seenNotFoundNonces.add(nfNonce);
      const nfHtml = await notFoundRes.text();
      const nfScriptNonces = Array.from(
        nfHtml.matchAll(/<script[^>]*\bnonce="([^"]+)"/g),
        (m) => m[1],
      );
      assert.ok(nfScriptNonces.length > 0, `Expected <script nonce> in 404 HTML for ${route}`);
      for (const sn of nfScriptNonces) {
        assert.equal(sn, nfNonce, `Rendered <script nonce> must match CSP header on ${route}`);
      }
    }

    // 4b. Proxied Swagger UI routes (/docs and /docs/oauth2-redirect) receive all 6 static security headers without strict Nonce CSP
    for (const docsRoute of ["/docs", "/docs/oauth2-redirect"]) {
      const docsRes = await fetch(`${baseUrl}${docsRoute}`);
      assert.equal(docsRes.status, 200, `Expected 200 for ${docsRoute}, got ${docsRes.status}`);
      assertStaticSecurityHeaders(docsRes, docsRoute);
      assert.equal(
        docsRes.headers.get("content-security-policy"),
        null,
        `Expected Swagger UI route ${docsRoute} to be exempt from strict Nonce CSP`,
      );
    }

    // 5. Path traversal attempts blocked before reaching upstream /metrics
    const rawTraversalStatus = await new Promise((resolve, reject) => {
      const req = http.request(
        {
          host: "127.0.0.1",
          port: webPort,
          path: "/api/v1/../metrics",
          method: "GET",
        },
        (res) => {
          res.resume();
          res.on("end", () => resolve(res.statusCode));
        },
      );
      req.on("error", reject);
      req.end();
    });
    assert.ok(
      rawTraversalStatus === 400 || rawTraversalStatus === 404,
      `Expected /api/v1/../metrics to be blocked (400/404), got ${rawTraversalStatus}`,
    );

    const encodedTraversal = await fetch(`${baseUrl}/api/v1/posts/%2e%2e/metrics`);
    assert.ok(
      encodedTraversal.status === 400 || encodedTraversal.status === 404,
      `Expected encoded traversal blocked, got ${encodedTraversal.status}`,
    );
    assert.equal(metricsHitCount, 0, "Upstream /metrics must never be reachable through web BFF");

    // 6. /ready proxied cleanly
    const readyRes = await fetch(`${baseUrl}/ready`);
    assert.equal(readyRes.status, 200);
    assert.deepEqual(await readyRes.json(), { status: "ready", ops_db: "ok", draining: false });

    // 7. SSE unbuffered first-chunk flush + client abort propagation to upstream
    const sseAbort = new AbortController();
    const sseRes = await fetch(`${baseUrl}/api/v1/chat/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ thread_id: null, message: "smoke test" }),
      signal: sseAbort.signal,
    });
    assert.equal(sseRes.status, 200);
    assert.equal(sseRes.headers.get("cache-control"), "no-cache, no-transform");
    assert.equal(sseRes.headers.get("x-accel-buffering"), "no");

    const reader = sseRes.body.getReader();
    const first = await Promise.race([
      reader.read(),
      new Promise((_, reject) => setTimeout(() => reject(new Error("SSE chunk timed out (buffered!)")), 3000)),
    ]);
    assert.equal(first.done, false);
    const chunkText = new TextDecoder().decode(first.value);
    assert.match(chunkText, /event: status/);

    // Abort client request and assert upstream closes quickly (releasing Redis thread lock)
    sseAbort.abort();
    await reader.cancel().catch(() => {});
    const closedInTime = await Promise.race([
      upstreamClosedPromise,
      new Promise((resolve) => setTimeout(() => resolve(false), 3000)),
    ]);
    assert.equal(closedInTime && sseUpstreamClosed, true, "Upstream SSE connection must close promptly on client abort");

    // 8. Non-2xx SSE error-body socket drop returns 502 RFC 9457 Problem Details (no unhandled 500)
    const errDropRes = await fetch(`${baseUrl}/api/v1/chat/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ thread_id: null, message: "SMOKE_ERR_BODY_DROP" }),
    });
    assert.equal(errDropRes.status, 502, `Expected 502 on error-body socket drop, got ${errDropRes.status}`);
    assert.match(errDropRes.headers.get("content-type") || "", /application\/problem\+json/);
    const errDropJson = await errDropRes.json();
    assert.equal(errDropJson.code, "bad_gateway");

    // 9. Mid-stream SSE upstream TCP drop propagates a stream error to the client (never masked as clean 200 EOF)
    const midDropRes = await fetch(`${baseUrl}/api/v1/chat/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ thread_id: null, message: "SMOKE_MID_STREAM_DROP" }),
    });
    assert.equal(midDropRes.status, 200);
    const midDropReader = midDropRes.body.getReader();
    const midFirst = await midDropReader.read();
    assert.equal(midFirst.done, false);
    assert.match(new TextDecoder().decode(midFirst.value), /event: status/);

    let midDropErrored = false;
    try {
      while (true) {
        const next = await midDropReader.read();
        if (next.done) {
          break;
        }
      }
    } catch {
      midDropErrored = true;
    }
    assert.equal(
      midDropErrored,
      true,
      "Mid-stream upstream TCP drop must surface as a stream error to the HTTP client, not clean 200 EOF",
    );

    // Confirm standalone server remains healthy after upstream stream error propagation
    const postErrorHealth = await fetch(`${baseUrl}/api/web-health`);
    assert.equal(postErrorHealth.status, 200);

    console.log("Standalone Next.js smoke verification PASSED (10/10 checks).");
  } catch (err) {
    if (stderrChunks.length > 0) {
      console.error("Standalone server stderr:\n", stderrChunks.join(""));
    }
    throw err;
  } finally {
    serverProc.kill("SIGTERM");
    await new Promise((resolve) => mockBackend.close(resolve));
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
