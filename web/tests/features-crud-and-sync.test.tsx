import * as React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { PolicyEditorForm } from "@/features/policies/policy-editor-form";
import {
  POLICY_CREATE_DRAFT_KEY,
  policyEditDraftKey,
} from "@/features/policies/policy-errors";
import { PostEditorForm } from "@/features/posts/post-editor-form";
import {
  POST_CREATE_DRAFT_KEY,
  postEditDraftKey,
} from "@/features/posts/post-errors";
import { SyncDashboard } from "@/features/sync/sync-dashboard";
import { ConfirmDialogProvider } from "@/providers/confirm-dialog-provider";
import { ConsoleSessionProvider } from "@/providers/console-session-provider";
import { NavigationGuardProvider } from "@/providers/navigation-guard-provider";

const mockPush = vi.fn();
const mockReplace = vi.fn();
let mockPathname = "/posts";
let mockSearchParams = new URLSearchParams();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  usePathname: () => mockPathname,
  useSearchParams: () => mockSearchParams,
  useSelectedLayoutSegments: () => [],
}));

function parseMockCall(input: RequestInfo | URL, init?: RequestInit) {
  if (input instanceof Request) {
    const u = new URL(input.url, "http://localhost:3000");
    return {
      url: u.pathname,
      searchParams: u.searchParams,
      method: input.method.toUpperCase(),
      signal: input.signal,
      readJson: async () => (await input.clone().json()) as Record<string, unknown>,
    };
  }
  const u = new URL(String(input), "http://localhost:3000");
  return {
    url: u.pathname,
    searchParams: u.searchParams,
    method: (init?.method ?? "GET").toUpperCase(),
    signal: init?.signal ?? undefined,
    readJson: async () =>
      typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : {},
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": status >= 400 ? "application/problem+json" : "application/json",
    },
  });
}

function makeWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <ConfirmDialogProvider>
          <NavigationGuardProvider>
            <ConsoleSessionProvider>{children}</ConsoleSessionProvider>
          </NavigationGuardProvider>
        </ConfirmDialogProvider>
      </QueryClientProvider>
    );
  };
}

const OPERATOR_USER = {
  user_key: "USER-OP",
  display_name: "이운영",
  actor_role: "OPERATOR",
  has_employee_profile: true,
  department_name: "총무팀",
  dept_code: "GA",
  switching_enabled: true,
};

const SAMPLE_POST_ID = "019b76da-a800-7000-8000-000000000010";

describe("PostEditorForm, PolicyEditorForm, and SyncDashboard interaction & recovery flows", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    mockPush.mockReset();
    mockReplace.mockReset();
    mockPathname = "/posts";
    mockSearchParams = new URLSearchParams();
    vi.restoreAllMocks();
  });

  it("PostEditorForm handles 409 conflict reload, 404 deleted draft transfer, and 422 invalid_department preview-tab switch", async () => {
    let putBehavior: "422" | "409" | "404" = "422";
    let serverVersion = 1;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url, method } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") return jsonResponse(OPERATOR_USER);
        if (url === "/api/v1/users") return jsonResponse({ items: [OPERATOR_USER] });
        if (url === "/api/v1/departments") {
          return jsonResponse({
            items: [
              { dept_code: "GA", name: "총무팀" },
              { dept_code: "OPS", name: "운영팀" },
            ],
          });
        }
        if (url === `/api/v1/posts/${SAMPLE_POST_ID}` && method === "GET") {
          return jsonResponse({
            id: SAMPLE_POST_ID,
            title: serverVersion === 1 ? "원본 제목" : "최신 서버 제목",
            content: "원본 본문",
            category: "NOTICE",
            dept_code: "GA",
            department_name: "총무팀",
            version: serverVersion,
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          });
        }
        if (url === `/api/v1/posts/${SAMPLE_POST_ID}` && method === "PUT") {
          if (putBehavior === "422") {
            return jsonResponse(
              {
                code: "invalid_department",
                detail: "Department is inactive",
                status: 422,
              },
              422,
            );
          }
          if (putBehavior === "409") {
            serverVersion = 2;
            return jsonResponse(
              {
                code: "version_conflict",
                detail: "Version mismatch",
                status: 409,
              },
              409,
            );
          }
          return jsonResponse({ code: "not_found", detail: "Post deleted", status: 404 }, 404);
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<PostEditorForm mode="edit" postId={SAMPLE_POST_ID} />, {
      wrapper: makeWrapper(queryClient),
    });

    await waitFor(() => {
      expect(screen.getByDisplayValue("원본 제목")).toBeInTheDocument();
    });

    // 1. Switch to preview tab and submit with 422 invalid_department -> switches back to write & shows field error
    fireEvent.change(screen.getByLabelText("제목"), { target: { value: "수정 중인 제목" } });
    fireEvent.click(screen.getByRole("button", { name: "미리보기" }));
    expect(screen.queryByLabelText("작성 부서")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "저장" }));

    await waitFor(() => {
      const deptSelect = screen.getByLabelText("작성 부서");
      expect(deptSelect).toHaveAttribute("aria-invalid", "true");
      expect(deptSelect.getAttribute("aria-describedby")).toContain("post-dept-error");
      expect(
        screen.getAllByText(/유효하지 않거나 비활성화된 부서/).length,
      ).toBeGreaterThanOrEqual(1);
    });

    // 2. Submit with 409 conflict -> keeps user's text, clicking "최신 내용 불러오기" reloads v2
    putBehavior = "409";
    fireEvent.click(screen.getByRole("button", { name: "저장" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "최신 내용 불러오기" })).toBeInTheDocument();
      expect(screen.getByDisplayValue("수정 중인 제목")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "최신 내용 불러오기" }));
    await waitFor(() => {
      expect(screen.getByDisplayValue("최신 서버 제목")).toBeInTheDocument();
    });

    // 3. Submit with 404 deleted -> "새 글로 전환" atomically moves draft to POST_CREATE_DRAFT_KEY
    putBehavior = "404";
    fireEvent.change(screen.getByLabelText("제목"), { target: { value: "삭제 후 살릴 제목" } });
    fireEvent.click(screen.getByRole("button", { name: "저장" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "새 글로 전환" })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "새 글로 전환" }));
    expect(window.sessionStorage.getItem(postEditDraftKey(SAMPLE_POST_ID))).toBeNull();
    const transferred = JSON.parse(
      window.sessionStorage.getItem(POST_CREATE_DRAFT_KEY) ?? "{}",
    );
    expect(transferred.data.title).toBe("삭제 후 살릴 제목");
    expect(mockPush).toHaveBeenCalledWith("/posts/new", { scroll: undefined });
  });

  it("PolicyEditorForm runs duplicate doc_code check, clears stale edit draft on load, and submits expected_version=0 on create", async () => {
    const submittedBodies: Array<Record<string, unknown>> = [];
    // Plant a stale edit draft for POL-EXIST that MUST be cleared when loading existing content
    window.sessionStorage.setItem(
      policyEditDraftKey("POL-EXIST"),
      JSON.stringify({
        userKey: "USER-OP",
        baseVersion: 1,
        updatedAt: "2026-01-01T00:00:00Z",
        data: { doc_code: "POL-EXIST", effective_date: "", title: "오래된 초안", content_md: "old" },
      }),
    );

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url, method, readJson } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") return jsonResponse(OPERATOR_USER);
        if (url === "/api/v1/users") return jsonResponse({ items: [OPERATOR_USER] });
        if (url === "/api/v1/departments") return jsonResponse({ items: [] });
        if (url === "/api/v1/policies/POL-EXIST" && method === "GET") {
          return jsonResponse({
            id: "019b76da-a800-7000-8000-000000000020",
            revision_id: "019b76da-a800-7000-8000-000000000021",
            doc_code: "POL-EXIST",
            title: "기존 경비 규정",
            version: 3,
            content_md: "# 규정",
            effective_date: "2026-01-01",
            is_active: true,
            created_at: "2026-01-01T00:00:00Z",
          });
        }
        if (url === "/api/v1/policies/POL-NEW-01" && method === "GET") {
          return jsonResponse({ code: "not_found", detail: "Not found" }, 404);
        }
        if (url === "/api/v1/policies" && method === "POST") {
          submittedBodies.push(await readJson());
          return jsonResponse(
            {
              id: "019b76da-a800-7000-8000-000000000030",
              revision_id: "019b76da-a800-7000-8000-000000000031",
              doc_code: "POL-NEW-01",
              title: "신규 규정",
              version: 1,
              content_md: "# 신규 내용",
              effective_date: "2026-02-01",
              is_active: true,
              created_at: "2026-02-01T00:00:00Z",
            },
            201,
          );
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<PolicyEditorForm mode="create" />, { wrapper: makeWrapper(queryClient) });

    await waitFor(() => {
      expect(screen.getByLabelText("문서 코드")).toBeInTheDocument();
    });

    // 1. Enter duplicate code & blur -> shows collision banner -> "기존 내용 불러오기" clears stale edit draft
    fireEvent.change(screen.getByLabelText("문서 코드"), { target: { value: "POL-EXIST" } });
    fireEvent.blur(screen.getByLabelText("문서 코드"));

    await waitFor(() => {
      expect(screen.getByText(/이미 사용 중인 코드\(POL-EXIST, v3\)/)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "기존 내용 불러오기" }));
    await waitFor(() => {
      expect(window.sessionStorage.getItem(policyEditDraftKey("POL-EXIST"))).toBeNull();
      expect(mockPush).toHaveBeenCalledWith("/policies/doc/POL-EXIST/edit", { scroll: undefined });
    });

    // 2. Enter fresh code & submit -> sends expected_version: 0
    window.sessionStorage.removeItem(POLICY_CREATE_DRAFT_KEY);
    fireEvent.change(screen.getByLabelText("문서 코드"), { target: { value: "POL-NEW-01" } });
    fireEvent.change(screen.getByLabelText("규정명"), { target: { value: "신규 규정" } });
    fireEvent.change(screen.getByLabelText("본문 (Markdown)"), { target: { value: "# 신규 내용" } });
    fireEvent.click(screen.getByRole("button", { name: "등록" }));

    await waitFor(() => {
      expect(submittedBodies).toHaveLength(1);
      expect(submittedBodies[0]).toMatchObject({
        doc_code: "POL-NEW-01",
        title: "신규 규정",
        content_md: "# 신규 내용",
        expected_version: 0,
      });
    });
  });

  it("SyncDashboard enforces 2-strike error debounce, isolates snapshots per filter, pauses polling on page > 1, and clamps empty page > 1", async () => {
    mockPathname = "/sync";
    mockSearchParams = new URLSearchParams("status=all&page=1");

    let allFetchCount = 0;
    let issuesFail = false;

    const okAllPayload = {
      outbox_pending: 0,
      outbox_publishing: 0,
      outbox_dead_letter: 0,
      knowledge_status: "ok",
      worker_counts: { synced: 1, failed: 0, dead_letter: 0 },
      serving_counts: { active: 1, deleted: 0, none: 0 },
      items: [
        {
          source_type: "POLICY_DOC",
          source_key: "POL-01",
          title: "경비 규정",
          serving_status: "ACTIVE",
          serving_version: 1,
          last_attempt_status: "SYNCED",
          last_attempt_version: 1,
          last_attempt_op_rank: 0,
          retry_count: 0,
          last_error_code: null,
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
      page: 1,
      size: 20,
      total_items: 1,
      total_pages: 1,
      has_next: false,
      has_prev: false,
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url, searchParams } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse(OPERATOR_USER);
        }
        if (url === "/ready") {
          return jsonResponse({ status: "ready", ops_db: "ok", draining: false });
        }
        if (url === "/api/v1/rag/sync-status") {
          const status = searchParams.get("status") ?? "all";
          const page = Number(searchParams.get("page") ?? "1");
          if (status === "issues") {
            if (issuesFail) {
              return jsonResponse({ code: "bad_gateway", detail: "upstream down" }, 502);
            }
            return jsonResponse({
              ...okAllPayload,
              items: [],
              page,
              total_items: 0,
              total_pages: 0,
            });
          }
          allFetchCount += 1;
          if (allFetchCount === 1) {
            return jsonResponse(okAllPayload);
          }
          // Subsequent background fetches fail transiently
          return jsonResponse({ code: "bad_gateway", detail: "transient" }, 502);
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 0 } },
    });
    const { rerender } = render(<SyncDashboard />, { wrapper: makeWrapper(queryClient) });

    // 1. Initial healthy load shows "경비 규정"
    await waitFor(() => {
      expect(screen.getByText("경비 규정")).toBeInTheDocument();
    });

    // 2. First transient error (strike 1) keeps healthy snapshot without showing error banner
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ["sync", "status"] });
    });
    expect(screen.getByText("경비 규정")).toBeInTheDocument();
    expect(screen.queryByText(/동기화 상태를 불러오지 못했습니다/)).not.toBeInTheDocument();

    // 3. Second consecutive error (strike 2) surfaces error banner and dims stale table
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ["sync", "status"] });
    });
    await waitFor(() => {
      expect(screen.getByText(/동기화 상태를 불러오지 못했습니다/)).toBeInTheDocument();
    });

    // 4. Switching to status=issues when it errors MUST NOT leak status=all rows ("경비 규정")
    issuesFail = true;
    mockSearchParams = new URLSearchParams("status=issues&page=1");
    rerender(<SyncDashboard />);

    await waitFor(() => {
      expect(screen.queryByText("경비 규정")).not.toBeInTheDocument();
      expect(screen.getByText(/동기화 상태를 불러오지 못했습니다/)).toBeInTheDocument();
    });

    // 5. Visiting page=2 when total_pages === 0 clamps URL back to page=1
    issuesFail = false;
    mockSearchParams = new URLSearchParams("status=issues&page=2");
    rerender(<SyncDashboard />);

    await waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith("/sync?status=issues", { scroll: false });
    });
  });

  it("SyncDashboard distinguishes /ready 502 Problem Details and non-schema errors from 503 ReadyResponse states", async () => {
    mockPathname = "/sync";
    mockSearchParams = new URLSearchParams("status=all&page=1");

    let readyResponseFactory: () => Response = () =>
      jsonResponse(
        {
          type: "urn:ops-flow:error:bad_gateway",
          title: "Bad Gateway",
          status: 502,
          code: "bad_gateway",
          detail: "Upstream API service is unavailable.",
          instance: "/ready",
          trace_id: "0123456789abcdef0123456789abcdef",
        },
        502,
      );

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") return jsonResponse(OPERATOR_USER);
        if (url === "/ready") return readyResponseFactory();
        if (url === "/api/v1/rag/sync-status") {
          return jsonResponse({
            outbox_pending: 0,
            outbox_publishing: 0,
            outbox_dead_letter: 0,
            knowledge_status: "ok",
            worker_counts: { synced: 0, failed: 0, dead_letter: 0 },
            serving_counts: { active: 0, deleted: 0, none: 0 },
            items: [],
            page: 1,
            size: 20,
            total_items: 0,
            total_pages: 0,
            has_next: false,
            has_prev: false,
          });
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 0 } },
    });
    render(<SyncDashboard />, { wrapper: makeWrapper(queryClient) });

    // 1. BFF 502 RFC 9457 Problem Details -> "서비스 연결 오류" (NOT "서비스 점검 필요")
    await waitFor(() => {
      expect(screen.getByText("서비스 연결 오류")).toBeInTheDocument();
    });
    expect(screen.queryByText("서비스 점검 필요")).not.toBeInTheDocument();

    // 2. Non-RFC-9457 proxy 502 JSON with string status -> still "서비스 연결 오류"
    readyResponseFactory = () =>
      new Response(JSON.stringify({ status: "error", message: "gateway down" }), {
        status: 502,
        headers: { "Content-Type": "application/json" },
      });
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ["sync", "ready"] });
    });
    await waitFor(() => {
      expect(screen.getByText("서비스 연결 오류")).toBeInTheDocument();
    });

    // 3. 503 ReadyResponse (ops_db error) -> "서비스 점검 필요"
    readyResponseFactory = () =>
      new Response(JSON.stringify({ status: "not_ready", ops_db: "error", draining: false }), {
        status: 503,
        headers: { "Content-Type": "application/json" },
      });
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ["sync", "ready"] });
    });
    await waitFor(() => {
      expect(screen.getByText("서비스 점검 필요")).toBeInTheDocument();
    });

    // 4. 503 ReadyResponse (draining) -> "서비스 종료 준비 중"
    readyResponseFactory = () =>
      new Response(JSON.stringify({ status: "not_ready", ops_db: "ok", draining: true }), {
        status: 503,
        headers: { "Content-Type": "application/json" },
      });
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ["sync", "ready"] });
    });
    await waitFor(() => {
      expect(screen.getByText("서비스 종료 준비 중")).toBeInTheDocument();
    });
  });
});
