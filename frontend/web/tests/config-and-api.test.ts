import { describe, expect, it, vi } from "vitest";
import { buildPaginationNumbers } from "@/components/patterns/pagination-bar";
import { buildUserHeaders, fetchReady } from "@/lib/api/client";
import {
  normalizeCursorPageResult,
  normalizeListResult,
  normalizePageResult,
} from "@/lib/api/contracts";
import { chatHistoryInfiniteQueryOptions } from "@/lib/api/queries";
import {
  APP_VERSION,
  DEFAULT_DEPT_CODE,
  MAX_PAYLOAD_BYTES,
  MAX_RECENT_THREADS,
  POLL_INTERVAL_MS,
  THREAD_TITLE_MAX_CHARS,
  estimateEventEnvelopeBytes,
  formatActorRoleLabel,
  formatHitlArgEntry,
  formatPostCategoryLabel,
  formatSyncErrorLabel,
  formatSyncRowState,
  groupCitationsByDocument,
  isValidUuid,
  normalizeThreadTitle,
  normalizeUuid,
  parseCitationTarget,
  sortHitlArgEntries,
  utf8ByteLength,
} from "@/lib/config";
import {
  ApiProblemError,
  AppError,
  extractApiErrorFromResponse,
  formatHttpErrorDetail,
  isAbortError,
  isApiProblemError,
  parseProblemDetail,
} from "@/lib/errors";
import {
  chatMessageSchema,
  policyFormSchema,
  postFormSchema,
  userKeySchema,
} from "@/lib/schemas/forms";
import {
  postsListParamsSchema,
  syncListParamsSchema,
} from "@/lib/schemas/url-params";
import { generateTraceId, isValidTraceId, resolveTraceId } from "@/lib/trace";

describe("Config, formatting helpers, errors, trace, schemas, and query factories", () => {
  it("exports expected v0.1.0 defaults and UUID helpers", () => {
    expect(APP_VERSION).toBe("v0.1.0");
    expect(DEFAULT_DEPT_CODE).toBe("GA");
    expect(MAX_PAYLOAD_BYTES).toBe(204_800);
    expect(POLL_INTERVAL_MS).toBe(5000);
    expect(THREAD_TITLE_MAX_CHARS).toBe(120);
    expect(MAX_RECENT_THREADS).toBe(20);

    expect(isValidUuid("019b76da-a800-7000-8000-000000000001")).toBe(true);
    expect(isValidUuid("019B76DA-A800-7000-8000-000000000001")).toBe(true);
    expect(isValidUuid("019b76daa80070008000000000000001")).toBe(true);
    expect(normalizeUuid("019B76DAA80070008000000000000001")).toBe(
      "019b76da-a800-7000-8000-000000000001",
    );
    expect(isValidUuid("not-a-uuid")).toBe(false);
    expect(isValidUuid("")).toBe(false);
    expect(isValidUuid(null)).toBe(false);
  });

  it("normalizes thread titles cleanly at 120 Unicode code points without splitting emoji", () => {
    expect(normalizeThreadTitle("  안녕\n\t하세요   세계  ")).toBe("안녕 하세요 세계");
    expect(normalizeThreadTitle("   \n\t  ")).toBe("");
    expect(normalizeThreadTitle(null)).toBe("");
    expect(normalizeThreadTitle(`${"a".repeat(119)} ${"b".repeat(20)}`)).toBe("a".repeat(119));
    expect(normalizeThreadTitle("가".repeat(150)).length).toBe(120);

    const withEmojiBoundary = `${"a".repeat(119)}🎉후속`;
    const normalizedEmoji = normalizeThreadTitle(withEmojiBoundary);
    expect(normalizedEmoji).toBe(`${"a".repeat(119)}🎉`);
    expect(Array.from(normalizedEmoji).length).toBe(120);
  });

  it("estimates KnowledgeSyncEvent JSON envelope overhead accurately", () => {
    const body = "한글 본문 테스트";
    const rawBodyBytes = utf8ByteLength(body);
    const envelopeBytes = estimateEventEnvelopeBytes({
      sourceType: "BOARD_POST",
      title: "공지 제목",
      body,
      deptCode: DEFAULT_DEPT_CODE,
      departmentName: "총무팀",
      category: "NOTICE",
    });
    expect(envelopeBytes).toBeGreaterThan(rawBodyBytes + 250);

    const nearLimitEnvelope = estimateEventEnvelopeBytes({
      sourceType: "POLICY_DOC",
      title: "규정",
      body: "a".repeat(MAX_PAYLOAD_BYTES - 100),
      docCode: "POL-EXP-01",
    });
    expect(nearLimitEnvelope).toBeGreaterThan(MAX_PAYLOAD_BYTES);
  });

  it("maps labels, HITL args, and deduplicates citations using full UUID keys", () => {
    expect(formatPostCategoryLabel("NOTICE")).toBe("공지");
    expect(formatPostCategoryLabel("QNA")).toBe("Q&A");
    expect(formatPostCategoryLabel("OPS")).toBe("운영");
    expect(formatActorRoleLabel("OPERATOR")).toBe("운영자");
    expect(formatActorRoleLabel("MEMBER")).toBe("일반");
    expect(formatSyncErrorLabel("ml_service_unavailable")).toBe("임베딩 서버 일시 오류");
    expect(formatSyncErrorLabel("db_error")).toBe("검색 저장소 오류");
    expect(formatSyncErrorLabel("unknown_code")).toBe("unknown_code");

    expect(formatHitlArgEntry("channel_key", "general_affairs")).toEqual({
      label: "수신 채널",
      value: "총무팀 알림 채널",
    });
    expect(
      sortHitlArgEntries({ message: "내용", title: "제목", channel_key: "ops_alert", extra: 1 }).map(
        ([k]) => k,
      ),
    ).toEqual(["channel_key", "title", "message", "extra"]);

    const postUuidA = "019b76da-a800-7000-8000-000000000001";
    const postUuidB = "019b76da-a800-7000-8000-000000000002"; // Same first 8 chars

    expect(
      parseCitationTarget({
        source_type: "BOARD_POST",
        source_id: `post:${postUuidA}:v1#c0`,
        title: "공지 제목",
      }),
    ).toEqual({
      type: "BOARD_POST",
      key: postUuidA,
      displayCode: "019b76da",
      title: "공지 제목",
    });

    const grouped = groupCitationsByDocument([
      { source_type: "POLICY_DOC", source_id: "policy:POL-EXPENSE:v1#c0", title: "경비 규정", score: 0.82 },
      { source_type: "POLICY_DOC", source_id: "policy:POL-EXPENSE:v1#c1", title: "경비 규정", score: 0.95 },
      { source_type: "BOARD_POST", source_id: `post:${postUuidA}:v1#c0`, title: "동일 제목 공지", score: 0.71 },
      { source_type: "BOARD_POST", source_id: `post:${postUuidB}:v1#c0`, title: "동일 제목 공지", score: 0.68 },
    ]);
    expect(grouped).toHaveLength(3);
    expect(grouped[0]?.chunkCount).toBe(2);
    expect(grouped[0]?.score).toBe(0.95);
    expect(grouped[1]?.target?.key).toBe(postUuidA);
    expect(grouped[2]?.target?.key).toBe(postUuidB);
  });

  it("renders all 6 serving/attempt sync status matrix states", () => {
    expect(
      formatSyncRowState({
        serving_status: "ACTIVE",
        serving_version: 2,
        last_attempt_status: "SYNCED",
        last_attempt_version: 2,
        last_attempt_op_rank: 0,
      }),
    ).toEqual({ label: "v2 반영 완료", tone: "ok", isIssue: false });

    expect(
      formatSyncRowState({
        serving_status: "DELETED",
        serving_version: 2,
        last_attempt_status: "SYNCED",
        last_attempt_version: 2,
        last_attempt_op_rank: 1,
      }),
    ).toEqual({ label: "삭제 반영", tone: "ok", isIssue: false });

    expect(
      formatSyncRowState({
        serving_status: "ACTIVE",
        serving_version: 1,
        last_attempt_status: "FAILED",
        last_attempt_version: 2,
        last_attempt_op_rank: 0,
      }),
    ).toEqual({ label: "v1 검색 중 · v2 반영 실패", tone: "warn", isIssue: true });

    expect(
      formatSyncRowState({
        serving_status: "ACTIVE",
        serving_version: 2,
        last_attempt_status: "DEAD_LETTER",
        last_attempt_version: 2,
        last_attempt_op_rank: 1,
      }),
    ).toEqual({ label: "삭제 미반영(노출 주의)", tone: "danger", isIssue: true });

    expect(
      formatSyncRowState({
        serving_status: "NONE",
        serving_version: 0,
        last_attempt_status: "DEAD_LETTER",
        last_attempt_version: 1,
        last_attempt_op_rank: 0,
      }),
    ).toEqual({ label: "검색 미반영", tone: "danger", isIssue: true });

    expect(
      formatSyncRowState({
        serving_status: "DELETED",
        serving_version: 2,
        last_attempt_status: "DEAD_LETTER",
        last_attempt_version: 3,
        last_attempt_op_rank: 0,
      }),
    ).toEqual({ label: "삭제 상태 · v3 재반영 중단", tone: "danger", isIssue: true });
  });

  it("generates compact pagination slots with ellipses", () => {
    expect(buildPaginationNumbers(1, 0)).toEqual([]);
    expect(buildPaginationNumbers(1, 1)).toEqual([1]);
    expect(buildPaginationNumbers(3, 5)).toEqual([1, 2, 3, 4, 5]);
    expect(buildPaginationNumbers(1, 10)).toEqual([1, 2, "ellipsis", 10]);
    expect(buildPaginationNumbers(5, 10)).toEqual([1, "ellipsis", 4, 5, 6, "ellipsis", 10]);
    expect(buildPaginationNumbers(10, 10)).toEqual([1, "ellipsis", 9, 10]);
  });

  it("handles Problem Details cleanly via both parseProblemDetail (without re-reading body) and extractApiErrorFromResponse", async () => {
    expect(buildUserHeaders("", { "Content-Type": "application/json" })).toEqual({
      "Content-Type": "application/json",
    });
    expect(buildUserHeaders("  user-42  ")).toEqual({ "X-User-Id": "user-42" });
    expect(
      formatHttpErrorDetail([{ loc: ["body", "title"], msg: "Field required" }]),
    ).toBe("body.title: Field required");

    const problemPayload = {
      type: "urn:ops-flow:error:validation_error",
      title: "Validation Failed",
      status: 422,
      code: "validation_error",
      detail: "body.title: title must not be blank",
      instance: "/api/v1/posts",
      trace_id: "0123456789abcdef0123456789abcdef",
      errors: [{ field: "body.title", reason: "value_error", message: "title must not be blank" }],
    };

    const resA = new Response(JSON.stringify(problemPayload), {
      status: 422,
      headers: {
        "Content-Type": "application/problem+json",
        "X-Trace-Id": "0123456789abcdef0123456789abcdef",
        "Retry-After": "5",
      },
    });
    // Simulate openapi-fetch already having consumed resA body
    const alreadyParsed = await resA.json();
    expect(resA.bodyUsed).toBe(true);

    const errA = parseProblemDetail(alreadyParsed, resA);
    expect(errA).toBeInstanceOf(AppError);
    expect(errA).toBeInstanceOf(ApiProblemError);
    expect(isApiProblemError(errA)).toBe(true);
    expect(errA.status).toBe(422);
    expect(errA.code).toBe("validation_error");
    expect(errA.traceId).toBe("0123456789abcdef0123456789abcdef");
    expect(errA.retryAfterSec).toBe(5);
    expect(errA.isValidationError()).toBe(true);
    expect(errA.fieldErrors[0]?.field).toBe("body.title");

    const resB = new Response(JSON.stringify(problemPayload), {
      status: 422,
      headers: { "Content-Type": "application/problem+json" },
    });
    const errB = await extractApiErrorFromResponse(resB);
    expect(errB.code).toBe("validation_error");
    expect(errB.traceId).toBe("0123456789abcdef0123456789abcdef");

    const abortErr = new DOMException("Aborted", "AbortError");
    expect(isAbortError(abortErr)).toBe(true);
    expect(isAbortError(errA)).toBe(false);
  });

  it("generates and validates 32-hex trace IDs matching backend middleware rules", () => {
    const generated = generateTraceId();
    expect(generated).toMatch(/^[0-9a-f]{32}$/);
    expect(isValidTraceId(generated)).toBe(true);
    expect(resolveTraceId("ABCDEF0123456789ABCDEF0123456789")).toBe(
      "abcdef0123456789abcdef0123456789",
    );
    expect(resolveTraceId("not-valid-trace")).toMatch(/^[0-9a-f]{32}$/);
  });

  it("validates Zod v4 form and URL param schemas and normalizes API wrappers & infinite history", () => {
    expect(userKeySchema.safeParse("valid_user").success).toBe(true);
    expect(userKeySchema.safeParse("bad\x00user").success).toBe(false);
    expect(chatMessageSchema.safeParse("   ").success).toBe(false);
    expect(
      postFormSchema.safeParse({
        title: "공지",
        category: "NOTICE",
        dept_code: "ga",
        content: "본문",
      }),
    ).toMatchObject({ success: true, data: { dept_code: "GA" } });
    expect(
      policyFormSchema.safeParse({
        doc_code: "POL..BAD",
        effective_date: "",
        title: "규정",
        content_md: "# 본문",
      }).success,
    ).toBe(false);

    expect(postsListParamsSchema.parse({ category: "INVALID", page: "-3", size: "999" })).toEqual({
      category: "",
      page: 1,
      size: 20,
    });
    // Must match backend MAX_PAGE_NUMBER = 1000 to prevent 422 validation errors
    expect(postsListParamsSchema.parse({ page: "1000" }).page).toBe(1000);
    expect(postsListParamsSchema.parse({ page: "5000" }).page).toBe(1);
    expect(syncListParamsSchema.parse({ status: "issues", page: "2", size: "50" })).toEqual({
      status: "issues",
      page: 2,
      size: 50,
    });

    expect(normalizeListResult({})).toEqual({ items: [] });
    expect(
      normalizePageResult({
        page: 1,
        size: 20,
        total_items: 0,
        total_pages: 0,
        has_next: false,
        has_prev: false,
      }),
    ).toMatchObject({ items: [], page: 1 });
    expect(normalizeCursorPageResult({ has_more: true, next_cursor: null })).toEqual({
      items: [],
      next_cursor: null,
      has_more: false,
    });

    const opts = chatHistoryInfiniteQueryOptions("u-1", "t-1", true);
    const merged = opts.select!({
      pageParams: [null, "cursor-older"],
      pages: [
        {
          thread_id: "t-1",
          has_more: true,
          next_cursor: "cursor-older",
          items: [
            { role: "user", content: "newest-q", turn_id: "2", created_at: "2026-01-02T00:00:00Z" },
            { role: "assistant", content: "newest-a", turn_id: "2", created_at: "2026-01-02T00:00:01Z" },
          ],
        },
        {
          thread_id: "t-1",
          has_more: false,
          next_cursor: null,
          items: [
            { role: "user", content: "older-q", turn_id: "1", created_at: "2026-01-01T00:00:00Z" },
          ],
        },
      ],
    });
    expect(merged.items.map((i) => i.content)).toEqual(["older-q", "newest-q", "newest-a"]);
    expect(merged.hasMore).toBe(false);
  });

  it("rejects BFF 502/504 Problem Details JSON in fetchReady() while returning 503/200 ReadyResponse payloads", async () => {
    const fetchSpy = vi.fn<typeof fetch>();
    vi.stubGlobal("fetch", fetchSpy);
    try {
      // 1. BFF 502 RFC 9457 Problem Details has numeric status: 502 -> must throw ApiProblemError
      fetchSpy.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            type: "urn:ops-flow:error:bad_gateway",
            title: "Bad Gateway",
            status: 502,
            code: "bad_gateway",
            detail: "Upstream API service is unavailable.",
            instance: "/ready",
            trace_id: "0123456789abcdef0123456789abcdef",
          }),
          {
            status: 502,
            headers: {
              "Content-Type": "application/problem+json",
              "X-Trace-Id": "0123456789abcdef0123456789abcdef",
            },
          },
        ),
      );
      let caught502: unknown;
      try {
        await fetchReady();
      } catch (err) {
        caught502 = err;
      }
      expect(caught502).toBeInstanceOf(ApiProblemError);
      expect((caught502 as ApiProblemError).status).toBe(502);
      expect((caught502 as ApiProblemError).code).toBe("bad_gateway");
      expect((caught502 as ApiProblemError).traceId).toBe("0123456789abcdef0123456789abcdef");

      // 2. BFF 504 RFC 9457 Problem Details -> must throw ApiProblemError
      fetchSpy.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            type: "urn:ops-flow:error:gateway_timeout",
            title: "Gateway Timeout",
            status: 504,
            code: "gateway_timeout",
            detail: "Upstream API request timed out.",
            instance: "/ready",
            trace_id: "abcdef0123456789abcdef0123456789",
          }),
          {
            status: 504,
            headers: { "Content-Type": "application/problem+json" },
          },
        ),
      );
      await expect(fetchReady()).rejects.toMatchObject({
        name: "ApiProblemError",
        status: 504,
        code: "gateway_timeout",
      });

      // 3. Standard RFC 9457 502 Problem Details without custom `code` -> preserves detail & traceId
      fetchSpy.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            type: "about:blank",
            title: "Bad Gateway",
            status: 502,
            detail: "Upstream API unreachable",
            instance: "/ready",
            trace_id: "11111111111111111111111111111111",
          }),
          {
            status: 502,
            headers: { "Content-Type": "application/problem+json" },
          },
        ),
      );
      await expect(fetchReady()).rejects.toMatchObject({
        name: "ApiProblemError",
        status: 502,
        code: "http_502",
        detail: "Upstream API unreachable",
        traceId: "11111111111111111111111111111111",
      });

      // 4. Non-RFC-9457 reverse-proxy 502 JSON with string `status` -> must reject, not misclassify as ReadyResponse
      fetchSpy.mockResolvedValueOnce(
        new Response(JSON.stringify({ status: "error", message: "upstream down" }), {
          status: 502,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await expect(fetchReady()).rejects.toMatchObject({
        name: "ApiProblemError",
        status: 502,
        code: "ready_probe_invalid",
      });

      // 5. Misrouted 200 JSON lacking ReadyResponse schema -> rejects with ready_probe_invalid
      fetchSpy.mockResolvedValueOnce(
        new Response(JSON.stringify({ status: "ok", service: "web" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await expect(fetchReady()).rejects.toMatchObject({
        name: "ApiProblemError",
        status: 200,
        code: "ready_probe_invalid",
      });

      // 6. Non-JSON 502 error body -> throws ready_probe_invalid ApiProblemError
      fetchSpy.mockResolvedValueOnce(
        new Response("<html>502 Bad Gateway</html>", {
          status: 502,
          headers: { "Content-Type": "text/html" },
        }),
      );
      await expect(fetchReady()).rejects.toMatchObject({
        name: "ApiProblemError",
        status: 502,
        code: "ready_probe_invalid",
      });

      // 7. 503 ReadyResponse with string status -> returned as structured probe result
      const notReadyPayload = { status: "not_ready", ops_db: "error", draining: false };
      fetchSpy.mockResolvedValueOnce(
        new Response(JSON.stringify(notReadyPayload), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await expect(fetchReady()).resolves.toEqual({
        ok: false,
        status: 503,
        data: notReadyPayload,
      });

      // 8. 503 draining ReadyResponse -> returned with draining: true
      const drainingPayload = { status: "not_ready", ops_db: "ok", draining: true };
      fetchSpy.mockResolvedValueOnce(
        new Response(JSON.stringify(drainingPayload), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await expect(fetchReady()).resolves.toEqual({
        ok: false,
        status: 503,
        data: drainingPayload,
      });

      // 9. 200 ReadyResponse with string status -> returned as healthy probe result
      const readyPayload = { status: "ready", ops_db: "ok", draining: false };
      fetchSpy.mockResolvedValueOnce(
        new Response(JSON.stringify(readyPayload), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await expect(fetchReady()).resolves.toEqual({
        ok: true,
        status: 200,
        data: readyPayload,
      });
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
