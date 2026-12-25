"use client";

import * as React from "react";
import { usePathname } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import {
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  ChevronDown,
  ChevronRight,
  Copy,
  FileText,
  History,
  Link2,
  MessageSquare,
  Plus,
  RefreshCw,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  chatThreadsQueryOptions,
  syncBadgeQueryOptions,
} from "@/lib/api/queries";
import {
  APP_VERSION,
  VIEW_TITLES,
  formatActorRoleLabel,
  formatShortTime,
  isValidUuid,
  normalizeUuid,
} from "@/lib/config";
import { cn } from "@/lib/cn";
import { isApiProblemError } from "@/lib/errors";
import { userKeySchema } from "@/lib/schemas/forms";
import { useConsoleSession } from "@/providers/console-session-provider";
import { GuardedLink, useGuardedRouter } from "@/providers/navigation-guard-provider";

function initialsForName(name: string | null | undefined, fallbackKey = ""): string {
  const clean = String(name ?? "").trim();
  if (clean) {
    return clean.slice(0, 1);
  }
  const key = String(fallbackKey).trim();
  return key ? key.slice(0, 1).toUpperCase() : "사";
}

function formatUserMeta(user: {
  has_employee_profile: boolean;
  department_name?: string | null;
}): string {
  if (user.has_employee_profile && user.department_name) {
    return user.department_name;
  }
  if (!user.has_employee_profile) {
    return "직원 미연결";
  }
  return "부서 미지정";
}

function formatSwitchError(err: unknown, attemptedKey: string): string {
  if (isApiProblemError(err)) {
    if (err.status === 400 && err.code === "bad_request") {
      return "사용자 키 형식이 올바르지 않습니다. 제어문자 없이 64자 이하로 입력해 주세요. (400)";
    }
    if (err.status === 401) {
      return "등록되지 않은 사용자 키입니다. 유효한 사용자 키를 입력해 주세요. (401)";
    }
    if (err.status === 403 && err.code === "user_inactive") {
      return `비활성화된 계정(${attemptedKey})입니다. 활성 사용자 계정으로 전환해 주세요. (403)`;
    }
    return err.message;
  }
  return err instanceof Error ? err.message : "계정 전환 중 오류가 발생했습니다.";
}

function detectActiveSection(pathname: string): "chat" | "posts" | "policies" | "sync" {
  if (pathname.startsWith("/posts")) return "posts";
  if (pathname.startsWith("/policies")) return "policies";
  if (pathname.startsWith("/sync")) return "sync";
  return "chat";
}

export function ConsoleShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const guardedRouter = useGuardedRouter();
  const activeSection = detectActiveSection(pathname);

  const {
    isHydrated,
    bootstrapStatus,
    currentUser,
    activeUserKey,
    switchingEnabled,
    users,
    switchUser,
    isStreaming,
    activeThreadId,
    activeThreadTitle,
    clearInMemoryPendingHitl,
    confirmLeavePendingHitl,
    confirmAbortStream,
    triggerChatReset,
    topbarCount,
  } = useConsoleSession();

  const [historyCollapsedOverride, setHistoryCollapsedOverride] = React.useState<boolean | null>(
    null,
  );
  const [mobileDrawerOpen, setMobileDrawerOpen] = React.useState(false);
  const [threadLookupOpen, setThreadLookupOpen] = React.useState(false);
  const [threadLookupInput, setThreadLookupInput] = React.useState("");
  const [threadLookupError, setThreadLookupError] = React.useState("");
  const [copiedFeedback, setCopiedFeedback] = React.useState(false);

  // Profile switcher popover state
  const popoverId = React.useId();
  const popoverRef = React.useRef<HTMLDivElement | null>(null);
  const customDetailsRef = React.useRef<HTMLDetailsElement | null>(null);
  const customInputRef = React.useRef<HTMLInputElement | null>(null);
  const threadInputRef = React.useRef<HTMLInputElement | null>(null);

  const [customUserKey, setCustomUserKey] = React.useState("");
  const [customKeyError, setCustomKeyError] = React.useState("");
  const [switchingBusy, setSwitchingBusy] = React.useState(false);
  const [fallbackPopoverOpen, setFallbackPopoverOpen] = React.useState(false);

  const historyCollapsed =
    historyCollapsedOverride !== null ? historyCollapsedOverride : activeSection !== "chat";

  const threadsQuery = useQuery(
    chatThreadsQueryOptions(activeUserKey, bootstrapStatus === "ready" && Boolean(activeUserKey)),
  );
  const syncBadgeQuery = useQuery(syncBadgeQueryOptions());

  const threads = threadsQuery.data?.items ?? [];

  // Derive sidebar sync badge from syncBadgeQuery
  const syncBadge = React.useMemo(() => {
    const data = syncBadgeQuery.data;
    if (syncBadgeQuery.isError) {
      return { visible: true, tone: "danger" as const, label: "오류" };
    }
    if (!data) {
      return { visible: false, tone: "ok" as const, label: "" };
    }
    if (data.knowledge_status !== "ok" || !data.worker_counts) {
      return { visible: true, tone: "danger" as const, label: "오류" };
    }
    const failed = Number(data.worker_counts.failed ?? 0);
    const totalDlq =
      Number(data.outbox_dead_letter ?? 0) + Number(data.worker_counts.dead_letter ?? 0);
    const totalIssues = failed + totalDlq;
    const queued = Number(data.outbox_pending ?? 0) + Number(data.outbox_publishing ?? 0);

    if (totalIssues > 0) {
      return {
        visible: true,
        tone: totalDlq > 0 ? ("danger" as const) : ("warn" as const),
        label: String(totalIssues),
      };
    }
    if (queued > 0) {
      return { visible: true, tone: "warn" as const, label: String(queued) };
    }
    return { visible: false, tone: "ok" as const, label: "" };
  }, [syncBadgeQuery.data, syncBadgeQuery.isError]);

  const isReadOnlySwitching = !switchingEnabled && Boolean(currentUser);
  const triggerDisabled = isStreaming || isReadOnlySwitching || switchingBusy;
  const triggerTitle = isStreaming
    ? "답변을 생성하는 중에는 계정을 바꿀 수 없습니다."
    : isReadOnlySwitching
      ? "현재 환경에서는 사용자 계정을 전환할 수 없습니다."
      : "사용자 계정 전환";

  const hidePopoverDomOnly = React.useCallback(() => {
    const el = popoverRef.current;
    if (el && typeof el.hidePopover === "function") {
      try {
        el.hidePopover();
      } catch {
        // Already hidden
      }
    }
  }, []);

  const hidePopoverSafe = React.useCallback(() => {
    setFallbackPopoverOpen(false);
    hidePopoverDomOnly();
  }, [hidePopoverDomOnly]);

  React.useEffect(() => {
    if (triggerDisabled) {
      hidePopoverDomOnly();
    }
  }, [triggerDisabled, hidePopoverDomOnly]);

  const handleSelectUser = async (candidateKey: string) => {
    const clean = candidateKey.trim();
    if (!clean) {
      return false;
    }
    if (currentUser && clean === currentUser.user_key) {
      hidePopoverSafe();
      return true;
    }
    setSwitchingBusy(true);
    setCustomKeyError("");
    try {
      const outcome = await switchUser(clean);
      if (!outcome.ok) {
        if (outcome.error) {
          setCustomKeyError(formatSwitchError(outcome.error, clean));
        }
        return false;
      }
      setCustomKeyError("");
      hidePopoverSafe();
      return true;
    } finally {
      setSwitchingBusy(false);
    }
  };

  const handleCustomUserSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const parsed = userKeySchema.safeParse(customUserKey);
    if (!parsed.success) {
      setCustomKeyError(parsed.error.issues[0]?.message ?? "사용자 키를 입력해 주세요.");
      customInputRef.current?.focus();
      return;
    }
    const ok = await handleSelectUser(parsed.data);
    if (ok) {
      setCustomUserKey("");
      if (customDetailsRef.current) {
        customDetailsRef.current.open = false;
      }
    } else {
      customInputRef.current?.focus();
    }
  };

  const handleNewConversation = async () => {
    if (isStreaming) {
      return;
    }
    const hitlOk = await confirmLeavePendingHitl("새 대화를 시작할까요?");
    if (!hitlOk) {
      return;
    }
    setMobileDrawerOpen(false);
    const navigated = await guardedRouter.push("/chat");
    if (navigated) {
      clearInMemoryPendingHitl();
      triggerChatReset({ focusComposer: true });
    }
  };

  const handleThreadLookupSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (isStreaming) {
      return;
    }
    const clean = threadLookupInput.trim();
    if (!clean) {
      setThreadLookupError("스레드 ID를 입력해 주세요.");
      threadInputRef.current?.focus();
      return;
    }
    if (!isValidUuid(clean)) {
      setThreadLookupError("올바른 UUID 형식의 스레드 ID를 입력해 주세요.");
      threadInputRef.current?.focus();
      return;
    }
    const hitlOk = await confirmLeavePendingHitl("다른 대화를 불러올까요?");
    if (!hitlOk) {
      return;
    }
    const normalized = normalizeUuid(clean);
    setThreadLookupError("");
    setThreadLookupInput("");
    setThreadLookupOpen(false);
    setMobileDrawerOpen(false);
    const navigated = await guardedRouter.push(`/chat/${normalized}`);
    if (navigated) {
      clearInMemoryPendingHitl();
    }
  };

  const handleSelectThread = async (threadId: string) => {
    if (isStreaming) {
      return;
    }
    if (threadId !== activeThreadId) {
      const hitlOk = await confirmLeavePendingHitl("다른 대화로 이동할까요?");
      if (!hitlOk) {
        return;
      }
    }
    setMobileDrawerOpen(false);
    const navigated = await guardedRouter.push(`/chat/${threadId}`);
    if (navigated && threadId !== activeThreadId) {
      clearInMemoryPendingHitl();
    }
  };

  const handlePrimaryNavBeforeNavigate = async (targetKey: string): Promise<boolean> => {
    if (activeSection !== "chat") {
      return true;
    }
    if (targetKey === "chat") {
      if (!activeThreadId && pathname === "/chat") {
        return true;
      }
      const streamOk = await confirmAbortStream("새 대화를 시작할까요?");
      if (!streamOk) {
        return false;
      }
      const hitlOk = await confirmLeavePendingHitl("새 대화를 시작할까요?");
      if (!hitlOk) {
        return false;
      }
      clearInMemoryPendingHitl();
      triggerChatReset({ focusComposer: true });
      return true;
    }

    const streamOk = await confirmAbortStream("다른 화면으로 이동할까요?");
    if (!streamOk) {
      return false;
    }
    const hitlOk = await confirmLeavePendingHitl("다른 화면으로 이동할까요?");
    if (!hitlOk) {
      return false;
    }
    clearInMemoryPendingHitl();
    return true;
  };

  const handleCopyThreadId = async () => {
    if (!activeThreadId) {
      return;
    }
    try {
      await navigator.clipboard.writeText(activeThreadId);
      setCopiedFeedback(true);
      window.setTimeout(() => setCopiedFeedback(false), 1500);
    } catch {
      // Clipboard fallback: reveal lookup input and select full thread ID for manual copy
      setHistoryCollapsedOverride(false);
      setThreadLookupOpen(true);
      setThreadLookupInput(activeThreadId);
      window.requestAnimationFrame(() => {
        threadInputRef.current?.focus();
        threadInputRef.current?.select();
      });
    }
  };

  const headingTitle =
    activeSection === "chat"
      ? activeThreadTitle || VIEW_TITLES.chat
      : VIEW_TITLES[activeSection];

  const showTopbarCount =
    (activeSection === "posts" || activeSection === "policies") && topbarCount !== null;

  const shortThreadId =
    activeThreadId && activeThreadId.length > 14
      ? activeThreadId.slice(0, 12)
      : activeThreadId;

  const handleTriggerClick = () => {
    if (triggerDisabled) {
      return;
    }
    if (typeof HTMLElement !== "undefined" && !Object.hasOwn(HTMLElement.prototype, "popover")) {
      setFallbackPopoverOpen((prev) => !prev);
    }
  };

  const supportsNativePopover =
    !isHydrated ||
    (typeof HTMLElement !== "undefined" && Object.hasOwn(HTMLElement.prototype, "popover"));

  return (
    <div className="app-shell">
      <a href="#main-stage" className="skip-link">
        본문으로 건너뛰기
      </a>

      {/* Left Navigation Rail (232px, #F7F7F8) */}
      <aside
        className="sidebar"
        data-mobile-drawer={mobileDrawerOpen ? "history" : ""}
        aria-label="기본 내비게이션"
      >
        <div className="h-12 px-3.5 flex items-center justify-between gap-2 flex-none">
          <div className="inline-flex items-center gap-2 min-w-0">
            <span
              aria-hidden="true"
              className="w-[22px] h-[22px] rounded-[5px] bg-ink text-white font-mono text-[11px] font-bold grid place-items-center flex-none tracking-tighter"
            >
              ai
            </span>
            <span className="text-sm font-semibold tracking-tight text-ink truncate">
              Ops Flow
            </span>
          </div>
          <button
            type="button"
            className="mobile-only-btn items-center justify-center w-9 h-9 -mr-1.5 rounded text-ink-subtle hover:bg-hover hover:text-ink cursor-pointer"
            aria-expanded={mobileDrawerOpen}
            aria-label="최근 대화 목록 열기"
            onClick={() => setMobileDrawerOpen((prev) => !prev)}
          >
            <History className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        {/* 4 Main Navigation Views */}
        <nav className="primary-nav px-2 pt-1.5 pb-2.5 flex flex-col gap-0.5 flex-none" aria-label="주요 화면">
          {[
            { key: "chat", href: "/chat", label: "채팅", Icon: MessageSquare },
            { key: "posts", href: "/posts", label: "게시글", Icon: FileText },
            { key: "policies", href: "/policies", label: "사내 규정", Icon: BookOpen },
            { key: "sync", href: "/sync", label: "동기화 상태", Icon: RefreshCw },
          ].map(({ key, href, label, Icon }) => {
            const active = activeSection === key;
            return (
              <GuardedLink
                key={key}
                href={href}
                aria-current={active ? "page" : undefined}
                beforeNavigate={() => handlePrimaryNavBeforeNavigate(key)}
                onClick={() => setMobileDrawerOpen(false)}
                className={cn(
                  "flex items-center justify-between gap-2 w-full min-h-9 px-1.5 py-1.5 rounded-lg text-[13px] transition-colors no-underline whitespace-nowrap",
                  active
                    ? "bg-nav-active text-ink font-semibold"
                    : "text-ink-muted font-medium hover:bg-hover hover:text-ink",
                )}
              >
                <span className="inline-flex items-center gap-2 min-w-0">
                  <Icon className="h-4 w-4 flex-none" aria-hidden="true" />
                  <span>{label}</span>
                </span>
                {key === "sync" && syncBadge.visible ? (
                  <span
                    data-testid="outbox-sync-badge"
                    data-tone={syncBadge.tone}
                    className={cn(
                      "inline-flex items-center gap-1 text-xs num-tabular whitespace-nowrap",
                      syncBadge.tone === "danger" && "text-danger-text",
                      syncBadge.tone === "warn" && "text-warn-text",
                      syncBadge.tone === "ok" && "text-ink-subtle",
                    )}
                  >
                    <span
                      aria-hidden="true"
                      className={cn(
                        "dot",
                        syncBadge.tone === "danger"
                          ? "dot-danger"
                          : syncBadge.tone === "warn"
                            ? "dot-warn"
                            : "dot-ok",
                      )}
                    />
                    <span>{syncBadge.label}</span>
                  </span>
                ) : null}
              </GuardedLink>
            );
          })}
        </nav>

        {/* Collapsible Recent Conversations Section */}
        <section
          className="history-section flex-1 min-h-0 border-t border-line px-2 pt-3 pb-2 flex flex-col gap-2"
          data-collapsed={String(historyCollapsed)}
          aria-label="최근 대화"
        >
          <div className="flex items-center justify-between gap-1 px-0.5">
            <button
              type="button"
              aria-expanded={!historyCollapsed}
              onClick={() => setHistoryCollapsedOverride(!historyCollapsed)}
              className="inline-flex items-center gap-1 px-1 py-0.5 rounded text-xs font-medium text-ink-subtle hover:text-ink hover:bg-hover cursor-pointer transition-colors"
            >
              <ChevronRight
                className="h-3 w-3 history-toggle-chevron transition-transform"
                aria-hidden="true"
              />
              <span>최근 대화</span>
              {threads.length > 0 ? (
                <span className="num-tabular">({threads.length})</span>
              ) : null}
            </button>
            <div className="inline-flex items-center gap-0.5">
              <button
                type="button"
                disabled={isStreaming}
                aria-label="새 대화 시작"
                onClick={() => void handleNewConversation()}
                className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-xs font-medium text-ink-muted hover:bg-hover hover:text-ink disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer transition-colors"
              >
                <Plus className="h-3 w-3" aria-hidden="true" />
                <span>새 대화</span>
              </button>
              <button
                type="button"
                aria-expanded={threadLookupOpen}
                aria-label="스레드 ID로 불러오기"
                title="스레드 ID로 불러오기"
                onClick={() => {
                  const next = !threadLookupOpen;
                  setThreadLookupOpen(next);
                  setThreadLookupError("");
                  if (next) {
                    window.requestAnimationFrame(() => threadInputRef.current?.focus());
                  }
                }}
                className={cn(
                  "inline-flex items-center justify-center w-[26px] h-[26px] rounded text-ink-subtle hover:bg-hover hover:text-ink cursor-pointer transition-colors",
                  threadLookupOpen && "bg-hover text-ink",
                )}
              >
                <Link2 className="h-3 w-3" aria-hidden="true" />
              </button>
            </div>
          </div>

          <div className="history-body flex flex-col gap-2 flex-1 min-h-0">
            {threadLookupOpen ? (
              <form
                onSubmit={handleThreadLookupSubmit}
                noValidate
                className="flex flex-col gap-1 px-0.5"
              >
                <div className="flex items-center gap-1">
                  <label htmlFor="thread-load-input" className="sr-only">
                    스레드 ID 불러오기
                  </label>
                  <Input
                    ref={threadInputRef}
                    id="thread-load-input"
                    name="thread_id"
                    type="text"
                    value={threadLookupInput}
                    onChange={(e) => {
                      setThreadLookupInput(e.target.value);
                      if (threadLookupError) setThreadLookupError("");
                    }}
                    aria-invalid={threadLookupError ? "true" : undefined}
                    placeholder="스레드 ID 입력"
                    autoComplete="off"
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    className="h-[30px] px-2 py-0.5 font-mono text-xs rounded-md"
                  />
                  <button
                    type="submit"
                    disabled={isStreaming}
                    aria-label="불러오기"
                    title="불러오기"
                    className="flex-none w-[30px] h-[30px] rounded-md border border-line bg-surface text-ink-secondary hover:bg-subtle hover:text-ink inline-flex items-center justify-center cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed"
                  >
                    <ArrowRight className="h-3 w-3" aria-hidden="true" />
                  </button>
                </div>
                {threadLookupError ? (
                  <p role="alert" className="m-0 text-[11px] text-danger-text-strong px-0.5">
                    {threadLookupError}
                  </p>
                ) : null}
              </form>
            ) : null}

            <ul
              aria-label="최근 대화 목록"
              className="list-none m-0 p-0 overflow-y-auto flex-1 flex flex-col gap-0.5"
            >
              {bootstrapStatus === "bootstrapping" || threadsQuery.isPending ? (
                <li className="m-1 text-xs text-ink-faint">최근 대화를 불러오는 중…</li>
              ) : threadsQuery.isError ? (
                <li className="m-1 text-xs text-ink-faint flex flex-col items-start gap-1.5">
                  <span>최근 대화를 불러오지 못했습니다.</span>
                  <Button
                    variant="secondary"
                    size="xs"
                    onClick={() => void threadsQuery.refetch()}
                  >
                    다시 시도
                  </Button>
                </li>
              ) : threads.length === 0 ? (
                <li className="m-1 text-xs text-ink-faint">최근 대화가 없습니다.</li>
              ) : (
                threads.map((item) => {
                  const isCurrent =
                    activeSection === "chat" && item.thread_id === activeThreadId;
                  return (
                    <li key={item.thread_id}>
                      <button
                        type="button"
                        aria-current={isCurrent ? "true" : undefined}
                        onClick={() => void handleSelectThread(item.thread_id)}
                        className={cn(
                          "w-full border-0 rounded-md px-1.5 py-1.5 text-left cursor-pointer flex flex-col gap-0.5 transition-colors",
                          isCurrent ? "bg-nav-active" : "bg-transparent hover:bg-hover",
                        )}
                      >
                        <span
                          className={cn(
                            "text-[13px] truncate",
                            isCurrent ? "text-ink font-semibold" : "text-ink-secondary font-normal",
                          )}
                        >
                          {item.title || item.thread_id}
                        </span>
                        <span className="text-[11px] num-tabular text-ink-faint truncate">
                          {formatShortTime(item.updated_at)}
                        </span>
                      </button>
                    </li>
                  );
                })
              )}
            </ul>
          </div>
        </section>

        {/* Quiet Version & API Docs Footer */}
        <div className="sidebar-footer min-h-14 h-14 border-t border-line px-3.5 flex items-center justify-between gap-2 flex-none">
          <span className="text-xs num-tabular text-ink-faint">{APP_VERSION}</span>
          <a
            href="/docs"
            target="_blank"
            rel="noopener noreferrer"
            aria-label="API 문서 새 탭에서 열기"
            className="inline-flex items-center gap-1 text-xs font-medium text-ink-subtle no-underline px-1.5 py-0.5 -mr-1.5 rounded hover:text-ink hover:bg-hover transition-colors"
          >
            <span>API 문서</span>
            <ArrowUpRight className="h-3 w-3" aria-hidden="true" />
          </a>
        </div>
      </aside>

      {/* Main Workspace Column */}
      <div className="workspace-col">
        <header className="topbar">
          <div className="flex items-center gap-2 min-w-0">
            <h1 className="m-0 text-sm font-semibold tracking-tight text-ink truncate">
              {headingTitle}
            </h1>
            {showTopbarCount ? (
              <span className="text-xs font-medium num-tabular text-ink-faint whitespace-nowrap">
                {topbarCount}
              </span>
            ) : null}
            {activeSection === "chat" && activeThreadId ? (
              <div className="inline-flex items-center gap-1 min-w-0">
                <code
                  title={activeThreadId}
                  className="thread-chip font-mono text-xs text-ink-faint max-w-44 truncate"
                >
                  {shortThreadId}
                </code>
                <button
                  type="button"
                  onClick={() => void handleCopyThreadId()}
                  aria-label="스레드 ID 복사"
                  title={copiedFeedback ? "복사됨" : "스레드 ID 복사"}
                  className="inline-flex items-center justify-center w-[26px] h-[26px] rounded text-ink-subtle hover:bg-hover hover:text-ink cursor-pointer transition-colors"
                >
                  <Copy className="h-3 w-3" aria-hidden="true" />
                </button>
              </div>
            ) : null}
          </div>

          <div className="flex items-center gap-2 flex-none">
            <button
              type="button"
              disabled={triggerDisabled}
              title={triggerTitle}
              aria-label="사용자 계정 전환"
              popoverTarget={popoverId}
              onClick={handleTriggerClick}
              className="profile-trigger-anchor inline-flex items-center gap-1.5 h-8 pl-1 pr-2.5 border border-line rounded-full bg-surface text-ink text-xs whitespace-nowrap cursor-pointer transition-colors hover:bg-subtle hover:border-line-strong disabled:opacity-55 disabled:cursor-not-allowed"
            >
              <span
                aria-hidden="true"
                className="w-[22px] h-[22px] rounded-full bg-subtle border border-line text-ink-secondary text-[11px] font-semibold grid place-items-center flex-none"
              >
                {currentUser
                  ? initialsForName(currentUser.display_name, currentUser.user_key)
                  : "사"}
              </span>
              <span className="font-medium text-ink">
                {currentUser
                  ? currentUser.display_name || currentUser.user_key
                  : bootstrapStatus === "bootstrapping"
                    ? "확인 중…"
                    : "계정 선택"}
              </span>
              {currentUser?.department_name || (currentUser && !currentUser.has_employee_profile) ? (
                <span className="profile-trigger-dept text-ink-subtle">
                  {currentUser.department_name || "직원 미연결"}
                </span>
              ) : null}
              {currentUser?.actor_role ? (
                <Badge tone={currentUser.actor_role === "OPERATOR" ? "ok" : "neutral"}>
                  {formatActorRoleLabel(currentUser.actor_role)}
                </Badge>
              ) : null}
              <ChevronDown className="h-3 w-3 text-ink-subtle" aria-hidden="true" />
            </button>
          </div>
        </header>

        {/* Native Popover: User Account Switcher (Button group, not ARIA menu) */}
        <div
          ref={popoverRef}
          id={popoverId}
          popover="auto"
          hidden={!supportsNativePopover && (triggerDisabled || !fallbackPopoverOpen)}
          className="profile-popover"
          aria-label="사용자 계정 선택"
        >
          <div className="px-3.5 pt-3 pb-2.5 border-b border-line-subtle flex flex-col gap-0.5">
            <span className="text-[13px] font-semibold text-ink">사용자 계정 전환</span>
            <span className="text-xs text-ink-subtle leading-snug">
              채팅과 운영 작업에 적용할 사용자 계정을 선택하세요.
            </span>
          </div>

          <div className="overflow-y-auto px-2 py-1.5 flex flex-col gap-0.5 flex-1 min-h-0">
            {isReadOnlySwitching && currentUser ? (
              <button
                type="button"
                aria-pressed="true"
                onClick={hidePopoverSafe}
                className="w-full rounded-lg bg-nav-active px-2 py-2 text-left grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-x-2.5 cursor-pointer"
              >
                <span
                  aria-hidden="true"
                  className="w-7 h-7 rounded-full bg-subtle border border-line text-ink-secondary text-xs font-semibold grid place-items-center"
                >
                  {initialsForName(currentUser.display_name, currentUser.user_key)}
                </span>
                <span className="flex flex-col gap-0.5 min-w-0">
                  <span className="text-[13px] font-semibold text-ink truncate">
                    {currentUser.display_name}
                  </span>
                  <span className="text-xs text-ink-subtle truncate">
                    {formatUserMeta(currentUser)}
                  </span>
                </span>
                <span className="flex flex-col items-end gap-0.5 flex-none">
                  <Badge tone={currentUser.actor_role === "OPERATOR" ? "ok" : "neutral"}>
                    {formatActorRoleLabel(currentUser.actor_role)}
                  </Badge>
                  <span className="text-xs num-tabular text-ink-faint">
                    {currentUser.user_key}
                  </span>
                </span>
              </button>
            ) : users.length === 0 ? (
              <div className="m-1 text-xs text-ink-faint leading-relaxed">
                {currentUser
                  ? "전환 가능한 사용자 목록이 없습니다."
                  : "사용자 키를 직접 입력해 인증 상태를 확인해 주세요."}
              </div>
            ) : (
              users.map((user) => {
                const selected = activeUserKey === user.user_key;
                return (
                  <button
                    key={user.user_key}
                    type="button"
                    aria-pressed={selected}
                    disabled={switchingBusy}
                    onClick={() => void handleSelectUser(user.user_key)}
                    className={cn(
                      "w-full rounded-lg px-2 py-2 text-left grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-x-2.5 cursor-pointer transition-colors disabled:opacity-55",
                      selected ? "bg-nav-active" : "bg-transparent hover:bg-subtle",
                    )}
                  >
                    <span
                      aria-hidden="true"
                      className="w-7 h-7 rounded-full bg-subtle border border-line text-ink-secondary text-xs font-semibold grid place-items-center"
                    >
                      {initialsForName(user.display_name, user.user_key)}
                    </span>
                    <span className="flex flex-col gap-0.5 min-w-0">
                      <span
                        className={cn(
                          "text-[13px] text-ink truncate",
                          selected ? "font-semibold" : "font-medium",
                        )}
                      >
                        {user.display_name}
                      </span>
                      <span className="text-xs text-ink-subtle truncate">
                        {formatUserMeta(user)}
                      </span>
                    </span>
                    <span className="flex flex-col items-end gap-0.5 flex-none">
                      <Badge tone={user.actor_role === "OPERATOR" ? "ok" : "neutral"}>
                        {formatActorRoleLabel(user.actor_role)}
                      </Badge>
                      <span className="text-xs num-tabular text-ink-faint">{user.user_key}</span>
                    </span>
                  </button>
                );
              })
            )}
          </div>

          {!isReadOnlySwitching ? (
            <details
              ref={customDetailsRef}
              open={!currentUser && users.length === 0 ? true : undefined}
              className="profile-custom-box border-t border-line-subtle px-3.5 py-2.5 bg-recessed"
            >
              <summary className="text-xs font-medium text-ink-subtle cursor-pointer list-none inline-flex items-center gap-1 hover:text-ink">
                <ChevronRight className="h-3 w-3 chevron" aria-hidden="true" />
                <span>사용자 키 입력</span>
              </summary>
              <form
                onSubmit={handleCustomUserSubmit}
                noValidate
                className="mt-2 flex items-center gap-1.5"
              >
                <label htmlFor="profile-custom-input" className="sr-only">
                  사용자 키 입력
                </label>
                <Input
                  ref={customInputRef}
                  id="profile-custom-input"
                  name="custom_user_id"
                  type="text"
                  maxLength={64}
                  value={customUserKey}
                  onChange={(e) => {
                    setCustomUserKey(e.target.value);
                    if (customKeyError) setCustomKeyError("");
                  }}
                  aria-invalid={customKeyError ? "true" : undefined}
                  placeholder="사용자 키 입력"
                  autoComplete="off"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  className="h-[30px] px-2 font-mono text-xs rounded-md"
                />
                <Button type="submit" variant="primary" size="xs" disabled={switchingBusy}>
                  적용
                </Button>
              </form>
              {customKeyError ? (
                <p
                  role="alert"
                  className="mt-1.5 mb-0 rounded-md border border-danger-border bg-danger-bg px-2.5 py-1.5 text-xs text-danger-text-strong leading-snug"
                >
                  {customKeyError}
                </p>
              ) : null}
            </details>
          ) : null}
        </div>

        <main id="main-stage" className="flex-1 flex flex-col min-h-0">
          {children}
        </main>
      </div>
    </div>
  );
}
