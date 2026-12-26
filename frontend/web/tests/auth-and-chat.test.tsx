import * as React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { ConsoleShell } from "@/components/patterns/console-shell";
import { ChatWorkspace } from "@/features/chat/chat-workspace";
import { useDraftPersistence } from "@/hooks/use-draft-persistence";
import { queryKeys } from "@/lib/api/queries";
import {
  PENDING_HITL_SESSION_PREFIX,
  USER_SESSION_STORAGE_KEY,
} from "@/lib/config";
import { ConfirmDialogProvider } from "@/providers/confirm-dialog-provider";
import {
  ConsoleSessionProvider,
  useConsoleSession,
} from "@/providers/console-session-provider";
import { NavigationGuardProvider } from "@/providers/navigation-guard-provider";

const mockPush = vi.fn();
const mockReplace = vi.fn();
let mockPathname = "/chat";
let mockParams: { threadId?: string } = {};

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  usePathname: () => mockPathname,
  useParams: () => mockParams,
  useSearchParams: () => new URLSearchParams(),
  useSelectedLayoutSegments: () => [],
}));

function parseMockCall(input: RequestInfo | URL, init?: RequestInit) {
  if (input instanceof Request) {
    return {
      url: new URL(input.url, "http://localhost:3000").pathname,
      userHeader: input.headers.get("X-User-Id"),
    };
  }
  const raw = String(input);
  const url = new URL(raw, "http://localhost:3000").pathname;
  const headers = new Headers(init?.headers);
  return { url, userHeader: headers.get("X-User-Id") };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

function sseResponse(frames: string[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const frame of frames) {
        controller.enqueue(encoder.encode(frame));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream; charset=utf-8" },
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

describe("Session bootstrap, account switching, chat SSE/HITL, and draft optimistic locking", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    mockPush.mockReset();
    mockReplace.mockReset();
    mockPathname = "/chat";
    mockParams = {};
    vi.restoreAllMocks();
  });

  it("gates directory queries until /users/me succeeds and auto-recovers stale 403 sessionStorage user key", async () => {
    window.sessionStorage.setItem(USER_SESSION_STORAGE_KEY, "STALE-INACTIVE");
    const calls: Array<{ url: string; userHeader: string | null }> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url, userHeader } = parseMockCall(input, init);
        calls.push({ url, userHeader });

        if (url === "/api/v1/users/me") {
          if (userHeader === "STALE-INACTIVE") {
            return jsonResponse({ code: "user_inactive", detail: "inactive" }, 403);
          }
          return jsonResponse({
            user_key: "USER-DEFAULT",
            display_name: "기본사원",
            actor_role: "MEMBER",
            has_employee_profile: true,
            department_name: "총무팀",
            dept_code: "GA",
          });
        }
        if (url === "/api/v1/departments") {
          return jsonResponse({ items: [{ dept_code: "GA", name: "총무팀" }] });
        }
        if (url === "/api/v1/users") {
          return jsonResponse({
            items: [
              {
                user_key: "USER-DEFAULT",
                display_name: "기본사원",
                actor_role: "MEMBER",
                has_employee_profile: true,
                department_name: "총무팀",
                dept_code: "GA",
              },
            ],
          });
        }
        return jsonResponse({}, 404);
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    function Probe() {
      const { bootstrapStatus, currentUser, departments } = useConsoleSession();
      return (
        <div>
          <span data-testid="status">{bootstrapStatus}</span>
          <span data-testid="user">{currentUser?.user_key ?? "none"}</span>
          <span data-testid="depts">{departments.length}</span>
        </div>
      );
    }

    render(<Probe />, { wrapper: makeWrapper(queryClient) });

    await waitFor(() => {
      expect(screen.getByTestId("status").textContent).toBe("ready");
      expect(screen.getByTestId("user").textContent).toBe("USER-DEFAULT");
      expect(screen.getByTestId("depts").textContent).toBe("1");
    });

    // Stale key was cleared from sessionStorage and directory endpoints were never called with STALE-INACTIVE
    expect(window.sessionStorage.getItem(USER_SESSION_STORAGE_KEY)).toBeNull();
    expect(
      calls.filter((c) => c.url !== "/api/v1/users/me" && c.userHeader === "STALE-INACTIVE"),
    ).toHaveLength(0);
  });

  it("preserves existing user & chat cache on failed switch and cancels/clears chat queries on successful switch", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url, userHeader } = parseMockCall(input, init);

        if (url === "/api/v1/users/me") {
          if (userHeader === "BAD-KEY") {
            return jsonResponse({ code: "unauthorized", detail: "unknown user" }, 401);
          }
          if (userHeader === "USER-OP") {
            return jsonResponse({
              user_key: "USER-OP",
              display_name: "이운영",
              actor_role: "OPERATOR",
              has_employee_profile: true,
              department_name: "운영팀",
              dept_code: "OPS",
            });
          }
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
            department_name: "총무팀",
            dept_code: "GA",
          });
        }
        if (url === "/api/v1/departments") return jsonResponse({ items: [] });
        if (url === "/api/v1/users") return jsonResponse({ items: [] });
        return jsonResponse({}, 404);
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(queryKeys.chat.threads("USER-MEM"), {
      items: [{ thread_id: "t-old", title: "기존 대화", created_at: "", updated_at: "" }],
      next_cursor: null,
      has_more: false,
    });
    const cancelSpy = vi.spyOn(queryClient, "cancelQueries");

    let switchFn: ((key: string) => Promise<{ ok: boolean }>) | undefined;
    function Probe() {
      const { currentUser, switchUser } = useConsoleSession();
      switchFn = switchUser;
      return <span data-testid="active-user">{currentUser?.user_key ?? "none"}</span>;
    }

    render(<Probe />, { wrapper: makeWrapper(queryClient) });
    await waitFor(() => expect(screen.getByTestId("active-user").textContent).toBe("USER-MEM"));

    // 1. Failed switch must NOT destroy USER-MEM or its chat cache
    const failedOutcome = await act(async () => switchFn!("BAD-KEY"));
    expect(failedOutcome.ok).toBe(false);
    expect(screen.getByTestId("active-user").textContent).toBe("USER-MEM");
    expect(queryClient.getQueryData(queryKeys.chat.threads("USER-MEM"))).toBeDefined();

    // 2. Successful switch cancels + evicts old chat queries and commits USER-OP
    const okOutcome = await act(async () => switchFn!("USER-OP"));
    expect(okOutcome.ok).toBe(true);
    expect(cancelSpy).toHaveBeenCalledWith({ queryKey: queryKeys.chat.all });
    expect(queryClient.getQueryData(queryKeys.chat.threads("USER-MEM"))).toBeUndefined();
    await waitFor(() => expect(screen.getByTestId("active-user").textContent).toBe("USER-OP"));
  });

  it("blocks invalid UUID chat URLs without calling /history API", async () => {
    mockPathname = "/chat/not-a-uuid";
    mockParams = { threadId: "not-a-uuid" };
    const requestedUrls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        requestedUrls.push(url);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<ChatWorkspace />, { wrapper: makeWrapper(queryClient) });

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain("올바른 UUID 형식");
    });
    expect(requestedUrls.some((u) => u.includes("/chat/history/"))).toBe(false);
  });

  it("streams new chat -> syncs URL without redundant /history fetch -> renders & approves HITL via /chat/resume", async () => {
    const threadId = "019b76da-a800-7000-8000-000000000099";
    const requestedUrls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        requestedUrls.push(url);

        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === "/api/v1/chat/stream") {
          return sseResponse([
            `event: status\ndata: {"thread_id":"${threadId}","node":"agent_reasoner"}\n\n`,
            `event: token\ndata: {"content":"총무팀 알림을 보낼까요?"}\n\n`,
            `event: approval_required\ndata: {"thread_id":"${threadId}","approval_id":"apr-1","tool_name":"send_team_webhook","arguments":{"channel_key":"general_affairs","title":"휴가 안내","message":"내일 연차"}}\n\n`,
          ]);
        }
        if (url === "/api/v1/chat/resume") {
          return sseResponse([
            `event: token\ndata: {"content":"알림을 정상 발송했습니다."}\n\n`,
            `event: done\ndata: {"thread_id":"${threadId}","stop_reason":"completed"}\n\n`,
          ]);
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(<ChatWorkspace />, { wrapper: makeWrapper(queryClient) });

    // Wait for bootstrap ready
    await waitFor(() => expect(requestedUrls).toContain("/api/v1/users/me"));

    const textarea = screen.getByPlaceholderText("무엇이든 물어보세요...");
    fireEvent.change(textarea, { target: { value: "총무팀에 휴가 알림 보내줘" } });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith(`/chat/${threadId}`, { scroll: false });
      expect(screen.getByText("알림 발송 승인")).toBeInTheDocument();
      expect(screen.getByText("총무팀 알림 채널")).toBeInTheDocument();
    });

    // Simulate Next.js updating params after router.replace — must NOT trigger /chat/history GET
    mockParams = { threadId };
    mockPathname = `/chat/${threadId}`;
    rerender(<ChatWorkspace />);

    expect(requestedUrls.some((u) => u.includes("/api/v1/chat/history/"))).toBe(false);
    expect(
      window.sessionStorage.getItem(`${PENDING_HITL_SESSION_PREFIX}USER-MEM:${threadId}`),
    ).toContain("apr-1");

    // Approve HITL card -> calls /api/v1/chat/resume and renders completion token
    fireEvent.click(screen.getByRole("button", { name: "승인" }));

    await waitFor(() => {
      expect(screen.getByText("알림을 정상 발송했습니다.")).toBeInTheDocument();
      expect(screen.getByText("승인 완료")).toBeInTheDocument();
    });
    expect(
      window.sessionStorage.getItem(`${PENDING_HITL_SESSION_PREFIX}USER-MEM:${threadId}`),
    ).toBeNull();
  });

  it("useDraftPersistence preserves baseVersion for optimistic lock detection and transfers drafts atomically", () => {
    const schema = z.object({ title: z.string(), body: z.string() });
    const editKey = "draft:edit:1";
    const createKey = "draft:new";

    window.sessionStorage.setItem(
      editKey,
      JSON.stringify({
        userKey: "USER-OP",
        baseVersion: 2,
        updatedAt: "2026-01-01T00:00:00Z",
        data: { title: "임시 저장 제목", body: "작성 중 본문" },
      }),
    );

    let hookApi: ReturnType<typeof useDraftPersistence<{ title: string; body: string }>> | undefined;

    function DraftProbe({ serverVersion }: { serverVersion: number }) {
      const api = useDraftPersistence({
        storageKey: editKey,
        userKey: "USER-OP",
        serverVersion,
        initialValue: { title: "서버 제목", body: "서버 본문" },
        dataSchema: schema,
      });
      hookApi = api;
      return (
        <div>
          <span data-testid="title">{api.values.title}</span>
          <span data-testid="eff-ver">{String(api.effectiveVersion)}</span>
          <span data-testid="conflict">{String(api.hasVersionConflict)}</span>
        </div>
      );
    }

    // Server version bumped to 3 while restored draft has baseVersion 2
    render(<DraftProbe serverVersion={3} />);
    expect(screen.getByTestId("title").textContent).toBe("임시 저장 제목");
    expect(screen.getByTestId("eff-ver").textContent).toBe("2");
    expect(screen.getByTestId("conflict").textContent).toBe("true");

    // Atomic transfer moves draft to createKey and deletes editKey
    act(() => {
      hookApi!.transferDraft(createKey, null);
    });
    expect(window.sessionStorage.getItem(editKey)).toBeNull();
    const transferred = JSON.parse(window.sessionStorage.getItem(createKey) ?? "{}");
    expect(transferred.baseVersion).toBeNull();
    expect(transferred.data).toEqual({ title: "임시 저장 제목", body: "작성 중 본문" });
  });

  it("restores pending HITL card on F5 reload of /chat/[threadId] and retains resolved badge after approval", async () => {
    const threadId = "019b76da-a800-7000-8000-000000000123";
    mockPathname = `/chat/${threadId}`;
    mockParams = { threadId };

    window.sessionStorage.setItem(
      `${PENDING_HITL_SESSION_PREFIX}USER-MEM:${threadId}`,
      JSON.stringify({
        thread_id: threadId,
        approval_id: "apr-restored",
        tool_name: "send_team_webhook",
        arguments: { channel_key: "ops_alert", title: "점검 안내", message: "내용" },
      }),
    );

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === `/api/v1/chat/history/${threadId}`) {
          return jsonResponse({
            thread_id: threadId,
            has_more: false,
            next_cursor: null,
            items: [
              {
                turn_id: "t1",
                role: "user",
                content: "운영팀에 점검 안내 보내줘",
                created_at: "2026-01-01T00:00:00Z",
              },
            ],
          });
        }
        if (url === "/api/v1/chat/resume") {
          return sseResponse([
            `event: token\ndata: {"content":"운영팀 알림을 발송했습니다."}\n\n`,
            `event: done\ndata: {"thread_id":"${threadId}","stop_reason":"completed"}\n\n`,
          ]);
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<ChatWorkspace />, { wrapper: makeWrapper(queryClient) });

    await waitFor(() => {
      expect(screen.getByText("운영팀에 점검 안내 보내줘")).toBeInTheDocument();
      expect(screen.getByText("운영 알림 채널")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "승인" }));

    await waitFor(() => {
      expect(screen.getByText("운영팀 알림을 발송했습니다.")).toBeInTheDocument();
      // Restored card must remain visible with resolved status even after sessionStorage is cleared
      expect(screen.getByText("승인 완료")).toBeInTheDocument();
    });
    expect(
      window.sessionStorage.getItem(`${PENDING_HITL_SESSION_PREFIX}USER-MEM:${threadId}`),
    ).toBeNull();
  });

  it("scopes pending HITL to its thread without soft-locking /chat or other threads and restores on return", async () => {
    const threadA = "019b76da-a800-7000-8000-000000000aaa";
    const threadB = "019b76da-a800-7000-8000-000000000bbb";
    mockPathname = `/chat/${threadA}`;
    mockParams = { threadId: threadA };

    window.sessionStorage.setItem(
      `${PENDING_HITL_SESSION_PREFIX}USER-MEM:${threadA}`,
      JSON.stringify({
        thread_id: threadA,
        approval_id: "apr-thread-a",
        tool_name: "send_team_webhook",
        arguments: { channel_key: "ops_alert", title: "A 알림", message: "내용" },
      }),
    );

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === `/api/v1/chat/history/${threadA}` || url === `/api/v1/chat/history/${threadB}`) {
          return jsonResponse({
            thread_id: url.endsWith(threadA) ? threadA : threadB,
            has_more: false,
            next_cursor: null,
            items: [],
          });
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(<ChatWorkspace />, { wrapper: makeWrapper(queryClient) });

    // On threadA: HITL card is visible and composer is locked
    await waitFor(() => {
      expect(screen.getByText("알림 발송 승인")).toBeInTheDocument();
      expect(
        screen.getByText("위 요청을 승인하거나 거절하면 대화를 이어갈 수 있습니다."),
      ).toBeInTheDocument();
    });

    // Navigate to /chat (new conversation): composer MUST be unlocked (not soft-locked by threadA)
    mockPathname = "/chat";
    mockParams = {};
    rerender(<ChatWorkspace />);

    await waitFor(() => {
      const composer = screen.getByPlaceholderText("무엇이든 물어보세요...");
      expect(composer).not.toBeDisabled();
    });

    // Navigate to threadB: composer MUST also be unlocked
    mockPathname = `/chat/${threadB}`;
    mockParams = { threadId: threadB };
    rerender(<ChatWorkspace />);

    await waitFor(() => {
      const composer = screen.getByPlaceholderText("무엇이든 물어보세요...");
      expect(composer).not.toBeDisabled();
    });

    // Return to threadA: sessionStorage cache was preserved so HITL card restores cleanly
    mockPathname = `/chat/${threadA}`;
    mockParams = { threadId: threadA };
    rerender(<ChatWorkspace />);

    await waitFor(() => {
      expect(screen.getByText("알림 발송 승인")).toBeInTheDocument();
    });
  });

  it("aborts in-flight SSE stream on ChatWorkspace unmount and recovers from bootstrap errors via retry", async () => {
    let streamSignal: AbortSignal | undefined;
    let meAttempts = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          meAttempts += 1;
          if (meAttempts === 1) {
            return jsonResponse({ code: "bad_gateway", detail: "temporary outage" }, 502);
          }
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === "/api/v1/chat/stream") {
          streamSignal = init?.signal ?? undefined;
          return new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () => {
              reject(new DOMException("Aborted", "AbortError"));
            });
          });
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { unmount } = render(<ChatWorkspace />, { wrapper: makeWrapper(queryClient) });

    // 1. Initial bootstrap failure disables composer and exposes retry button
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "다시 시도" })).toBeInTheDocument();
      expect(screen.getByPlaceholderText("무엇이든 물어보세요...")).toBeDisabled();
    });

    // 2. Clicking retry recovers session and unlocks composer
    fireEvent.click(screen.getByRole("button", { name: "다시 시도" }));
    await waitFor(() => {
      expect(screen.getByPlaceholderText("무엇이든 물어보세요...")).not.toBeDisabled();
    });

    // 3. Start streaming and unmount immediately -> upstream AbortSignal MUST abort
    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "스트림 중 화면 이탈 테스트" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(streamSignal).toBeDefined();
      expect(streamSignal?.aborted).toBe(false);
    });

    unmount();
    expect(streamSignal?.aborted).toBe(true);
  });

  it("loads T1 history cleanly and updates topbar on newly created T1 -> T2 -> T1 navigation", async () => {
    const thread1 = "019b76da-a800-7000-8000-000000000101";
    const thread2 = "019b76da-a800-7000-8000-000000000202";
    const historyFetches: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === "/api/v1/chat/stream") {
          return sseResponse([
            `event: status\ndata: {"thread_id":"${thread1}","node":"agent_reasoner"}\n\n`,
            `event: token\ndata: {"content":"T1 실시간 응답"}\n\n`,
            `event: done\ndata: {"thread_id":"${thread1}","stop_reason":"completed"}\n\n`,
          ]);
        }
        if (url === `/api/v1/chat/history/${thread1}`) {
          historyFetches.push(thread1);
          return jsonResponse({
            thread_id: thread1,
            has_more: false,
            next_cursor: null,
            items: [
              {
                turn_id: "t1-u1",
                role: "user",
                content: "T1 첫 질문",
                created_at: "2026-01-01T00:00:00Z",
              },
              {
                turn_id: "t1-a1",
                role: "assistant",
                content: "T1 서버 저장 응답",
                created_at: "2026-01-01T00:00:01Z",
              },
            ],
          });
        }
        if (url === `/api/v1/chat/history/${thread2}`) {
          historyFetches.push(thread2);
          return jsonResponse({
            thread_id: thread2,
            has_more: false,
            next_cursor: null,
            items: [
              {
                turn_id: "t2-u1",
                role: "user",
                content: "T2 질문",
                created_at: "2026-01-01T00:01:00Z",
              },
              {
                turn_id: "t2-a1",
                role: "assistant",
                content: "T2 응답",
                created_at: "2026-01-01T00:01:01Z",
              },
            ],
          });
        }
        return jsonResponse({ items: [] });
      }),
    );

    function TopbarMetaProbe() {
      const { activeThreadId, activeThreadTitle } = useConsoleSession();
      return (
        <div>
          <span data-testid="topbar-thread-id">{activeThreadId ?? "none"}</span>
          <span data-testid="topbar-thread-title">{activeThreadTitle}</span>
        </div>
      );
    }

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
      { wrapper: makeWrapper(queryClient) },
    );

    await waitFor(() => {
      expect(screen.getByPlaceholderText("무엇이든 물어보세요...")).not.toBeDisabled();
    });

    // 1. Create T1 from /chat -> seamless handoff null -> T1 must skip redundant history fetch
    // and retain topbar thread ID & title even if stream finishes before router.replace settles
    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "T1 첫 질문" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith(`/chat/${thread1}`, { scroll: false });
      expect(screen.getByText("T1 실시간 응답")).toBeInTheDocument();
      expect(screen.getByText("Enter로 전송")).toBeInTheDocument();
    });

    // Even after streaming finishes before router.replace settles, topbar must keep T1 meta
    expect(screen.getByTestId("topbar-thread-id").textContent).toBe(thread1);
    expect(screen.getByTestId("topbar-thread-title").textContent).toBe("T1 첫 질문");

    mockPathname = `/chat/${thread1}`;
    mockParams = { threadId: thread1 };
    rerender(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
    );
    expect(historyFetches.filter((id) => id === thread1)).toHaveLength(0);
    expect(screen.getByTestId("topbar-thread-id").textContent).toBe(thread1);
    expect(screen.getByTestId("topbar-thread-title").textContent).toBe("T1 첫 질문");

    // 2. Switch T1 -> T2
    mockPathname = `/chat/${thread2}`;
    mockParams = { threadId: thread2 };
    rerender(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
    );

    await waitFor(() => {
      expect(screen.getByText("T2 응답")).toBeInTheDocument();
      expect(screen.getByTestId("topbar-thread-id").textContent).toBe(thread2);
      expect(screen.getByTestId("topbar-thread-title").textContent).toBe("T2 질문");
    });

    // 3. Return T2 -> T1: seamlessThread must be cleared so history loads and topbar updates to T1
    mockPathname = `/chat/${thread1}`;
    mockParams = { threadId: thread1 };
    rerender(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
    );

    await waitFor(() => {
      expect(historyFetches.filter((id) => id === thread1)).toHaveLength(1);
      expect(screen.getByText("T1 서버 저장 응답")).toBeInTheDocument();
      expect(screen.getByTestId("topbar-thread-id").textContent).toBe(thread1);
      expect(screen.getByTestId("topbar-thread-title").textContent).toBe("T1 첫 질문");
    });
    expect(screen.queryByText("T1 실시간 응답")).not.toBeInTheDocument();
    const messageLog = screen.getByLabelText("대화 기록");
    expect(within(messageLog).getAllByText("T1 첫 질문")).toHaveLength(1);
    expect(within(messageLog).getAllByText("T1 서버 저장 응답")).toHaveLength(1);
  });

  it("renders each turn and HITL card once without duplicates on existing T1 send -> T2 -> T1", async () => {
    const thread1 = "019b76da-a800-7000-8000-000000000301";
    const thread2 = "019b76da-a800-7000-8000-000000000302";
    mockPathname = `/chat/${thread1}`;
    mockParams = { threadId: thread1 };

    const t1HistoryItems = [
      {
        turn_id: "t1-u1",
        role: "user",
        content: "기존 질문 1",
        created_at: "2026-01-01T00:00:00Z",
      },
      {
        turn_id: "t1-a1",
        role: "assistant",
        content: "기존 답변 1",
        created_at: "2026-01-01T00:00:01Z",
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === `/api/v1/chat/history/${thread1}`) {
          return jsonResponse({
            thread_id: thread1,
            has_more: false,
            next_cursor: null,
            items: [...t1HistoryItems],
          });
        }
        if (url === `/api/v1/chat/history/${thread2}`) {
          return jsonResponse({
            thread_id: thread2,
            has_more: false,
            next_cursor: null,
            items: [
              {
                turn_id: "t2-u1",
                role: "user",
                content: "T2 기존 질문",
                created_at: "2026-01-01T00:02:00Z",
              },
            ],
          });
        }
        if (url === "/api/v1/chat/stream") {
          t1HistoryItems.push(
            {
              turn_id: "t1-u2",
              role: "user",
              content: "추가 질문 2",
              created_at: "2026-01-01T00:01:00Z",
            },
            {
              turn_id: "t1-a2",
              role: "assistant",
              content: "추가 답변 2",
              created_at: "2026-01-01T00:01:01Z",
            },
          );
          return sseResponse([
            `event: status\ndata: {"thread_id":"${thread1}","node":"agent_reasoner"}\n\n`,
            `event: token\ndata: {"content":"추가 답변 2"}\n\n`,
            `event: approval_required\ndata: {"thread_id":"${thread1}","approval_id":"apr-t1-turn2","tool_name":"send_team_webhook","arguments":{"channel_key":"general_affairs","title":"안내","message":"내용"}}\n\n`,
          ]);
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(<ChatWorkspace />, { wrapper: makeWrapper(queryClient) });

    await waitFor(() => {
      expect(screen.getByText("기존 답변 1")).toBeInTheDocument();
    });

    // 1. Send a follow-up turn on existing T1 (produces live message + pending HITL)
    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "추가 질문 2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(screen.getByText("추가 답변 2")).toBeInTheDocument();
      expect(screen.getByText("알림 발송 승인")).toBeInTheDocument();
    });

    // 2. Navigate away to T2
    mockPathname = `/chat/${thread2}`;
    mockParams = { threadId: thread2 };
    rerender(<ChatWorkspace />);

    await waitFor(() => {
      expect(screen.getByText("T2 기존 질문")).toBeInTheDocument();
    });

    // 3. Return to T1: history refetches Turn 1 + Turn 2; stale liveBucket must NOT duplicate them
    mockPathname = `/chat/${thread1}`;
    mockParams = { threadId: thread1 };
    rerender(<ChatWorkspace />);

    await waitFor(() => {
      expect(screen.getByText("기존 질문 1")).toBeInTheDocument();
      expect(screen.getByText("추가 질문 2")).toBeInTheDocument();
      expect(screen.getByText("추가 답변 2")).toBeInTheDocument();
      expect(screen.getByText("알림 발송 승인")).toBeInTheDocument();
    });

    expect(screen.getAllByText("기존 질문 1")).toHaveLength(1);
    expect(screen.getAllByText("기존 답변 1")).toHaveLength(1);
    expect(screen.getAllByText("추가 질문 2")).toHaveLength(1);
    expect(screen.getAllByText("추가 답변 2")).toHaveLength(1);
    expect(screen.getAllByText("알림 발송 승인")).toHaveLength(1);
  });

  it("shows a clean empty new-chat stage without leaking T1 messages on Browser Back from T1 to /chat", async () => {
    const thread1 = "019b76da-a800-7000-8000-000000000401";
    const thread2 = "019b76da-a800-7000-8000-000000000402";
    const sentPayloads: Array<{ thread_id: string | null; message: string }> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === "/api/v1/chat/stream") {
          const rawBody =
            input instanceof Request
              ? await input.clone().text()
              : typeof init?.body === "string"
                ? init.body
                : "{}";
          const parsed = JSON.parse(rawBody) as { thread_id: string | null; message: string };
          sentPayloads.push(parsed);
          const emittedTid = sentPayloads.length === 1 ? thread1 : thread2;
          return sseResponse([
            `event: status\ndata: {"thread_id":"${emittedTid}","node":"agent_reasoner"}\n\n`,
            `event: token\ndata: {"content":"${sentPayloads.length === 1 ? "T1 전용 응답" : "새 대화 응답"}"}\n\n`,
            `event: done\ndata: {"thread_id":"${emittedTid}","stop_reason":"completed"}\n\n`,
          ]);
        }
        return jsonResponse({ items: [] });
      }),
    );

    function TopbarMetaProbe() {
      const { activeThreadId, activeThreadTitle } = useConsoleSession();
      return (
        <div>
          <span data-testid="topbar-thread-id">{activeThreadId ?? "none"}</span>
          <span data-testid="topbar-thread-title">{activeThreadTitle}</span>
        </div>
      );
    }

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
      { wrapper: makeWrapper(queryClient) },
    );

    await waitFor(() => {
      expect(screen.getByPlaceholderText("무엇이든 물어보세요...")).not.toBeDisabled();
    });

    // 1. Create T1 from /chat and complete seamless handoff to /chat/T1
    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "T1 전용 질문" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(screen.getByText("T1 전용 응답")).toBeInTheDocument();
      expect(screen.getByTestId("topbar-thread-id").textContent).toBe(thread1);
    });

    mockPathname = `/chat/${thread1}`;
    mockParams = { threadId: thread1 };
    rerender(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
    );
    expect(screen.getByText("T1 전용 응답")).toBeInTheDocument();

    // 2. Browser Back from /chat/T1 to /chat (no triggerChatReset called)
    mockPathname = "/chat";
    mockParams = {};
    rerender(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
    );

    await waitFor(() => {
      expect(screen.getByText("무엇을 도와드릴까요?")).toBeInTheDocument();
      expect(screen.getByTestId("topbar-thread-id").textContent).toBe("none");
      expect(screen.getByTestId("topbar-thread-title").textContent).toBe("");
    });
    expect(screen.queryByText("T1 전용 질문")).not.toBeInTheDocument();
    expect(screen.queryByText("T1 전용 응답")).not.toBeInTheDocument();

    // 3. Sending a message on /chat after Browser Back starts a fresh thread (thread_id: null)
    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "완전히 새 질문" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(screen.getByText("새 대화 응답")).toBeInTheDocument();
    });
    expect(sentPayloads).toEqual([
      { thread_id: null, message: "T1 전용 질문" },
      { thread_id: null, message: "완전히 새 질문" },
    ]);
  });

  it("aborts mid-flight stream on Browser Back without letting late abort callbacks clobber the new route", async () => {
    const thread1 = "019b76da-a800-7000-8000-000000000501";
    const thread2 = "019b76da-a800-7000-8000-000000000502";
    mockPathname = `/chat/${thread1}`;
    mockParams = { threadId: thread1 };

    let firstStreamSignal: AbortSignal | undefined;
    let rejectFirstStream: ((err: unknown) => void) | undefined;
    let streamCalls = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === `/api/v1/chat/history/${thread1}`) {
          return jsonResponse({
            thread_id: thread1,
            has_more: false,
            next_cursor: null,
            items: [
              {
                turn_id: "t1-u1",
                role: "user",
                content: "기존 T1 질문",
                created_at: "2026-01-01T00:00:00Z",
              },
            ],
          });
        }
        if (url === "/api/v1/chat/stream") {
          streamCalls += 1;
          if (streamCalls === 1) {
            firstStreamSignal = init?.signal ?? undefined;
            return new Promise<Response>((_resolve, reject) => {
              rejectFirstStream = reject;
            });
          }
          return sseResponse([
            `event: status\ndata: {"thread_id":"${thread2}","node":"agent_reasoner"}\n\n`,
            `event: token\ndata: {"content":"새 대화 정상 응답"}\n\n`,
            `event: done\ndata: {"thread_id":"${thread2}","stop_reason":"completed"}\n\n`,
          ]);
        }
        return jsonResponse({ items: [] });
      }),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(<ChatWorkspace />, { wrapper: makeWrapper(queryClient) });

    await waitFor(() => {
      expect(screen.getByText("기존 T1 질문")).toBeInTheDocument();
    });

    // 1. Start streaming on T1 (fetch stays pending)
    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "중단될 T1 질문" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(firstStreamSignal).toBeDefined();
      expect(firstStreamSignal?.aborted).toBe(false);
    });

    // 2. Browser Back to /chat while stream is still in-flight
    mockPathname = "/chat";
    mockParams = {};
    rerender(<ChatWorkspace />);

    await waitFor(() => {
      expect(firstStreamSignal?.aborted).toBe(true);
      expect(screen.getByText("무엇을 도와드릴까요?")).toBeInTheDocument();
      // Composer must unlock immediately instead of staying stuck in streaming mode on the dead T1 stream
      expect(screen.getByRole("button", { name: "메시지 전송" })).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "여기서 어떤 걸 물어볼 수 있나요?" }),
      ).not.toBeDisabled();
    });

    // 3. Immediately start a new message on /chat BEFORE T1's aborted promise settles
    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "새 대화 질문" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(screen.getByText("새 대화 정상 응답")).toBeInTheDocument();
    });

    // 4. Now T1's delayed AbortError settles -> MUST NOT clobber /chat's live messages or status
    await act(async () => {
      rejectFirstStream?.(new DOMException("Aborted", "AbortError"));
      await Promise.resolve();
    });

    expect(screen.getByText("새 대화 질문")).toBeInTheDocument();
    expect(screen.getByText("새 대화 정상 응답")).toBeInTheDocument();
    expect(screen.queryByText("중단될 T1 질문")).not.toBeInTheDocument();
  });

  it("clears stale previous thread title on 404 navigation and normalizes mixed-case SSE thread_id", async () => {
    const thread1 = "019b76da-a800-7000-8000-000000000601";
    const threadMissing = "019b76da-a800-7000-8000-000000000602";
    const upperNewThread = "019B76DA-A800-7000-8000-000000000603";
    const lowerNewThread = upperNewThread.toLowerCase();
    mockPathname = `/chat/${thread1}`;
    mockParams = { threadId: thread1 };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url } = parseMockCall(input, init);
        if (url === "/api/v1/users/me") {
          return jsonResponse({
            user_key: "USER-MEM",
            display_name: "김일반",
            actor_role: "MEMBER",
            has_employee_profile: true,
          });
        }
        if (url === `/api/v1/chat/history/${thread1}`) {
          return jsonResponse({
            thread_id: thread1,
            has_more: false,
            next_cursor: null,
            items: [
              {
                turn_id: "t1-u1",
                role: "user",
                content: "T1 제목",
                created_at: "2026-01-01T00:00:00Z",
              },
            ],
          });
        }
        if (url === `/api/v1/chat/history/${threadMissing}`) {
          return jsonResponse({ code: "not_found", detail: "missing" }, 404);
        }
        if (url === "/api/v1/chat/stream") {
          return sseResponse([
            `event: status\ndata: {"thread_id":"${upperNewThread}","node":"agent_reasoner"}\n\n`,
            `event: approval_required\ndata: {"thread_id":"${upperNewThread}","approval_id":"apr-upper","tool_name":"send_team_webhook","arguments":{"channel_key":"ops_alert","title":"대문자","message":"테스트"}}\n\n`,
          ]);
        }
        return jsonResponse({ items: [] });
      }),
    );

    function TopbarMetaProbe() {
      const { activeThreadId, activeThreadTitle } = useConsoleSession();
      return (
        <div>
          <span data-testid="topbar-thread-id">{activeThreadId ?? "none"}</span>
          <span data-testid="topbar-thread-title">{activeThreadTitle}</span>
        </div>
      );
    }

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
      { wrapper: makeWrapper(queryClient) },
    );

    await waitFor(() => {
      expect(screen.getByTestId("topbar-thread-title").textContent).toBe("T1 제목");
    });

    // Navigate T1 -> missing T2 (404): topbar MUST NOT keep T1's stale title
    mockPathname = `/chat/${threadMissing}`;
    mockParams = { threadId: threadMissing };
    rerender(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("topbar-thread-id").textContent).toBe(threadMissing);
      expect(screen.getByTestId("topbar-thread-title").textContent).toBe("");
    });

    // Navigate to /chat and stream uppercase thread_id -> router.replace called ONCE with lowercase
    // and HITL approval lock matches normalized route thread_id
    mockPathname = "/chat";
    mockParams = {};
    rerender(
      <>
        <TopbarMetaProbe />
        <ChatWorkspace />
      </>,
    );

    await waitFor(() => {
      expect(screen.getByPlaceholderText("무엇이든 물어보세요...")).not.toBeDisabled();
    });

    fireEvent.change(screen.getByPlaceholderText("무엇이든 물어보세요..."), {
      target: { value: "대문자 UUID 테스트" },
    });
    fireEvent.click(screen.getByRole("button", { name: "메시지 전송" }));

    await waitFor(() => {
      expect(screen.getByText("알림 발송 승인")).toBeInTheDocument();
    });
    expect(mockReplace).toHaveBeenCalledTimes(1);
    expect(mockReplace).toHaveBeenCalledWith(`/chat/${lowerNewThread}`, { scroll: false });
    expect(
      screen.getByText("위 요청을 승인하거나 거절하면 대화를 이어갈 수 있습니다."),
    ).toBeInTheDocument();
  });

  it("keeps ConsoleShell account switcher always enabled without switching_enabled and disables trigger while streaming", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const { url, userHeader } = parseMockCall(input, init);

        if (url === "/api/v1/users/me") {
          if (userHeader === "EMP-002") {
            return jsonResponse({
              user_key: "EMP-002",
              display_name: "이서연",
              actor_role: "OPERATOR",
              has_employee_profile: true,
              department_name: "총무팀",
              dept_code: "GA",
            });
          }
          return jsonResponse({
            user_key: "EMP-001",
            display_name: "김민수",
            actor_role: "MEMBER",
            has_employee_profile: true,
            department_name: "백엔드팀",
            dept_code: "BACKEND",
          });
        }
        if (url === "/api/v1/users") {
          return jsonResponse({
            items: [
              {
                user_key: "EMP-001",
                display_name: "김민수",
                actor_role: "MEMBER",
                has_employee_profile: true,
                department_name: "백엔드팀",
                dept_code: "BACKEND",
              },
              {
                user_key: "EMP-002",
                display_name: "이서연",
                actor_role: "OPERATOR",
                has_employee_profile: true,
                department_name: "총무팀",
                dept_code: "GA",
              },
            ],
          });
        }
        if (url === "/api/v1/departments") {
          return jsonResponse({ items: [{ dept_code: "GA", name: "총무팀" }] });
        }
        if (url === "/api/v1/chat/threads") {
          return jsonResponse({ items: [], next_cursor: null, has_more: false });
        }
        if (url === "/api/v1/rag/sync-status") {
          return jsonResponse({
            outbox_pending: 0,
            outbox_publishing: 0,
            outbox_dead_letter: 0,
            knowledge_status: "ok",
            worker_counts: { queued: 0, indexed: 1, failed: 0, dead_letter: 0 },
            serving_counts: { active_documents: 1, active_chunks: 1 },
            items: [],
            page: 1,
            size: 1,
            total_items: 0,
            total_pages: 0,
            has_next: false,
            has_prev: false,
          });
        }
        return jsonResponse({}, 404);
      }),
    );

    let setStreamingFn: ((streaming: boolean) => void) | undefined;
    function StreamController() {
      const { setIsStreaming } = useConsoleSession();
      setStreamingFn = setIsStreaming;
      return <div data-testid="shell-child">본문</div>;
    }

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <ConsoleShell>
        <StreamController />
      </ConsoleShell>,
      { wrapper: makeWrapper(queryClient) },
    );

    const trigger = screen.getByRole("button", { name: "사용자 계정 전환" });
    await waitFor(() => {
      expect(trigger).toHaveTextContent("김민수");
      expect(trigger).not.toBeDisabled();
      expect(trigger).toHaveAttribute("title", "사용자 계정 전환");
    });

    // Clicking the trigger opens the popover showing active users and the custom user key form
    fireEvent.click(trigger);
    const popover = screen.getByLabelText("사용자 계정 선택");
    expect(popover).not.toHaveAttribute("hidden");
    const operatorOption = await within(popover).findByRole("button", { name: /이서연/ });
    expect(within(popover).getByLabelText("사용자 키 입력")).toBeInTheDocument();

    // Switching account via popover updates the active user in the header and closes popover
    fireEvent.click(operatorOption);
    await waitFor(() => {
      expect(trigger).toHaveTextContent("이서연");
      expect(trigger).toHaveTextContent("운영자");
    });

    // While streaming, the switcher trigger is disabled with the streaming tooltip
    act(() => {
      setStreamingFn!(true);
    });
    expect(trigger).toBeDisabled();
    expect(trigger).toHaveAttribute("title", "답변을 생성하는 중에는 계정을 바꿀 수 없습니다.");
  });
});
