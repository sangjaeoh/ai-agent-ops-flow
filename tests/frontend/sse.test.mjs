import assert from "node:assert/strict";
import test from "node:test";

import { consumeSseStream, parseSseChunk } from "../../app/static/js/sse.js";

test("parseSseChunk parses event name and multi-line JSON payload", () => {
  const parsed = parseSseChunk('event: token\ndata: {"content": "안녕"}\n');
  assert.deepEqual(parsed, {
    event: "token",
    data: { content: "안녕" },
  });

  const multiline = parseSseChunk('event: done\ndata: {"route":\ndata: "rag"}');
  assert.deepEqual(multiline, {
    event: "done",
    data: { route: "rag" },
  });
});

test("parseSseChunk returns null for empty or malformed JSON frames", () => {
  assert.equal(parseSseChunk("event: ping\n: keep-alive"), null);
  assert.equal(parseSseChunk("event: token\ndata: {not-json"), null);
  assert.equal(parseSseChunk('event: token\ndata: "just-a-string"'), null);
});

test("consumeSseStream reassembles split UTF-8 chunks, CRLF frames, and trailing buffer", async () => {
  const encoder = new TextEncoder();
  const payload =
    'event: status\r\ndata: {"node":"router","thread_id":"t-1"}\r\n\r\n' +
    'event: token\ndata: {"content":"안녕하"}\n\n' +
    'event: token\ndata: {"content":"세요"}\n\n' +
    'event: done\ndata: {"route":"simple","latency_ms":42}';

  const bytes = encoder.encode(payload);
  // Split arbitrarily across multi-byte UTF-8 boundary
  const splitA = bytes.slice(0, 63);
  const splitB = bytes.slice(63, 95);
  const splitC = bytes.slice(95);

  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(splitA);
      controller.enqueue(splitB);
      controller.enqueue(splitC);
      controller.close();
    },
  });

  const received = [];
  await consumeSseStream({ body: stream }, (evt) => received.push(evt));

  assert.deepEqual(received, [
    { event: "status", data: { node: "router", thread_id: "t-1" } },
    { event: "token", data: { content: "안녕하" } },
    { event: "token", data: { content: "세요" } },
    { event: "done", data: { route: "simple", latency_ms: 42 } },
  ]);
});

test("consumeSseStream throws when response body is missing", async () => {
  await assert.rejects(() => consumeSseStream({}, () => {}), /응답 스트림/);
});
