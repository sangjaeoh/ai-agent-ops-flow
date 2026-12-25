import { describe, expect, it } from "vitest";
import { consumeSseStream, parseSseChunk } from "@/lib/sse";
import type { SseEvent } from "@/lib/api/sse-types";

describe("SSE parser & stream consumer", () => {
  it("parses event name and multi-line JSON payload", () => {
    const parsed = parseSseChunk('event: token\ndata: {"content": "안녕"}\n');
    expect(parsed).toEqual({
      event: "token",
      data: { content: "안녕" },
    });

    const multiline = parseSseChunk(
      'event: done\ndata: {"thread_id":"t-1","trace_id":"0123456789abcdef0123456789abcdef",\ndata: "stop_reason":"completed","iterations":1,"latency_ms":42}',
    );
    expect(multiline).toEqual({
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

  it("returns null for comment-only, malformed JSON, or non-object frames", () => {
    expect(parseSseChunk("event: ping\n: keep-alive")).toBeNull();
    expect(parseSseChunk("event: token\ndata: {not-json")).toBeNull();
    expect(parseSseChunk('event: token\ndata: "just-a-string"')).toBeNull();
    expect(parseSseChunk("event: token\ndata: [1, 2, 3]")).toBeNull();
  });

  it("reassembles split multi-byte UTF-8 chunks, CRLF frames, and trailing buffer", async () => {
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
    // Split arbitrarily mid-codepoint of "하"
    const utf8SplitPoint = encoder.encode(statusAndPrefix).length + 1;
    const splitA = bytes.slice(0, utf8SplitPoint);
    const splitB = bytes.slice(utf8SplitPoint, utf8SplitPoint + 32);
    const splitC = bytes.slice(utf8SplitPoint + 32);

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(splitA);
        controller.enqueue(splitB);
        controller.enqueue(splitC);
        controller.close();
      },
    });

    const received: SseEvent[] = [];
    await consumeSseStream({ body: stream }, (evt) => received.push(evt));

    expect(received).toEqual([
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

  it("throws when response body is missing", async () => {
    await expect(consumeSseStream({ body: null }, () => {})).rejects.toThrow(/응답 스트림/);
  });
});
