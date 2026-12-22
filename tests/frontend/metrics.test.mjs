import assert from "node:assert/strict";
import test from "node:test";

import {
  aggregateMetricsSamples,
  estimateQuantile,
  formatDurationSec,
  parsePrometheusText,
} from "../../app/static/js/metrics.js";

test("formatDurationSec formats sub-second as ms and >=1s with 2 decimals", () => {
  assert.equal(formatDurationSec(0.045), "45ms");
  assert.equal(formatDurationSec(1.5), "1.50s");
  assert.equal(formatDurationSec(-1), "-");
  assert.equal(formatDurationSec(Number.NaN), "-");
});

test("parsePrometheusText parses counters, labels with escapes, and ignores comments", () => {
  const raw = [
    "# HELP api_http_requests_total Total HTTP requests",
    "# TYPE api_http_requests_total counter",
    'api_http_requests_total{method="GET",path="/api/v1/posts",status="200"} 14',
    'api_http_requests_total{method="POST",path="/api/v1/posts",status="401"} 2',
    "api_active_sse_connections 3",
  ].join("\n");

  const samples = parsePrometheusText(raw);
  assert.equal(samples.length, 3);
  assert.deepEqual(samples[0], {
    name: "api_http_requests_total",
    labels: { method: "GET", path: "/api/v1/posts", status: "200" },
    value: 14,
  });
  assert.equal(samples[2].value, 3);
});

test("estimateQuantile computes linear interpolation within finite buckets", () => {
  const buckets = new Map([
    [0.1, 2],
    [0.5, 8],
    [1.0, 10],
    [Infinity, 10],
  ]);
  const p95 = estimateQuantile(buckets, 10, 0.95);
  assert.equal(p95.exceeded, false);
  // target = 9.5 -> 0.5 + ((9.5 - 8) / 2) * 0.5 = 0.875
  assert.ok(Math.abs(p95.value - 0.875) < 1e-9);
  assert.equal(p95.label, "875ms");
});

test("estimateQuantile returns >30s exceeded object instead of clamping on +Inf overflow", () => {
  const buckets = new Map([
    [1.0, 1],
    [5.0, 2],
    [30.0, 4],
    [Infinity, 10],
  ]);
  const p95 = estimateQuantile(buckets, 10, 0.95);
  assert.deepEqual(p95, {
    exceeded: true,
    bound: 30,
    label: ">30s",
  });
});

test("aggregateMetricsSamples aggregates HTTP, SSE, guard counters, and +Inf p95", () => {
  const text = [
    "api_active_sse_connections 2",
    'api_http_requests_total{method="GET",path="/ready",status="200"} 10',
    'api_http_requests_total{method="POST",path="/api/v1/posts",status="409"} 1',
    'api_http_requests_total{method="POST",path="/api/v1/chat/stream",status="503"} 2',
    'api_http_request_duration_seconds_sum{method="GET",path="/ready"} 0.2',
    'api_http_request_duration_seconds_count{method="GET",path="/ready"} 10',
    'api_sse_stream_duration_seconds_sum{path="/api/v1/chat/stream"} 4.0',
    'api_sse_stream_duration_seconds_count{path="/api/v1/chat/stream"} 2',
    'api_sse_ttft_seconds_sum{path="/api/v1/chat/stream"} 35.0',
    'api_sse_ttft_seconds_count{path="/api/v1/chat/stream"} 10',
    'api_sse_ttft_seconds_bucket{path="/api/v1/chat/stream",le="30.0"} 8',
    'api_sse_ttft_seconds_bucket{path="/api/v1/chat/stream",le="+Inf"} 10',
    "api_rag_unavailable_total 3",
    "api_db_pool_exhausted_total 1",
    "api_lock_lost_total 0",
    "api_lock_backend_unavailable_total 2",
  ].join("\n");

  const summary = aggregateMetricsSamples(parsePrometheusText(text));
  assert.equal(summary.activeSse, 2);
  assert.equal(summary.httpTotal, 13);
  assert.equal(summary.http4xx, 1);
  assert.equal(summary.http5xx, 2);
  assert.equal(summary.ttftP95.exceeded, true);
  assert.equal(summary.ttftP95.label, ">30s");
  assert.equal(summary.ragUnavailable, 3);
  assert.equal(summary.dbPoolExhausted, 1);
  assert.equal(summary.lockLost, 0);
  assert.equal(summary.lockUnavailable, 2);
});
