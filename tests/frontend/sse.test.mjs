import assert from "node:assert/strict";
import test from "node:test";

import { consumeSseStream, parseSseChunk } from "../../app/static/js/sse.js";

test("parseSseChunk parses event name and multi-line JSON payload", () => {
  const parsed = parseSseChunk('event: token\ndata: {"content": "안녕"}\n');
  assert.deepEqual(parsed, {
    event: "token",
    data: { content: "안녕" },
  });

  const multiline = parseSseChunk(
    'event: done\ndata: {"thread_id":"t-1","trace_id":"0123456789abcdef0123456789abcdef",\ndata: "stop_reason":"completed","iterations":1,"latency_ms":42}'
  );
  assert.deepEqual(multiline, {
    event: "done",
    data: {
      thread_id: "t-1",
      trace_id: "0123456789abcdef0123456789abcdef",
      stop_reason: "completed",
      iterations: 1,
      latency_ms: 42,
    },
  });
});

test("parseSseChunk returns null for empty or malformed JSON frames", () => {
  assert.equal(parseSseChunk("event: ping\n: keep-alive"), null);
  assert.equal(parseSseChunk("event: token\ndata: {not-json"), null);
  assert.equal(parseSseChunk('event: token\ndata: "just-a-string"'), null);
});

test("consumeSseStream reassembles split UTF-8 chunks, CRLF frames, and trailing buffer", async () => {
  const encoder = new TextEncoder();
  const statusAndPrefix =
    'event: status\r\ndata: {"thread_id":"t-1","node":"agent_reasoner"}\r\n\r\n' +
    'event: token\ndata: {"content":"안녕';
  const payload =
    statusAndPrefix +
    '하"}\n\n' +
    'event: token\ndata: {"content":"세요"}\n\n' +
    'event: done\ndata: {"thread_id":"t-1","trace_id":"0123456789abcdef0123456789abcdef","stop_reason":"completed","iterations":1,"latency_ms":42}';

  const bytes = encoder.encode(payload);
  // Split arbitrarily across multi-byte UTF-8 boundary of "하"
  const utf8SplitPoint = encoder.encode(statusAndPrefix).length + 1;
  const splitA = bytes.slice(0, utf8SplitPoint);
  const splitB = bytes.slice(utf8SplitPoint, utf8SplitPoint + 32);
  const splitC = bytes.slice(utf8SplitPoint + 32);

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
    { event: "status", data: { thread_id: "t-1", node: "agent_reasoner" } },
    { event: "token", data: { content: "안녕하" } },
    { event: "token", data: { content: "세요" } },
    {
      event: "done",
      data: {
        thread_id: "t-1",
        trace_id: "0123456789abcdef0123456789abcdef",
        stop_reason: "completed",
        iterations: 1,
        latency_ms: 42,
      },
    },
  ]);
});

test("consumeSseStream throws when response body is missing", async () => {
  await assert.rejects(() => consumeSseStream({}, () => {}), /응답 스트림/);
});
