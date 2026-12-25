"use client";

import * as React from "react";
import { useParams, useRouter } from "next/navigation";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { MarkdownView } from "@/components/ui/markdown-view";
import { Skeleton } from "@/components/ui/skeleton";
import {
  StatusBanner,
  type BannerAction,
  type BannerTone,
} from "@/components/ui/status-banner";
import {
  openChatResumeResponse,
  openChatStreamResponse,
} from "@/lib/api/client";
import type { ChatThreadItem } from "@/lib/api/contracts";
import {
  chatHistoryInfiniteQueryOptions,
  queryKeys,
} from "@/lib/api/queries";
import type { SseApprovalRequiredData, SseEvent } from "@/lib/api/sse-types";
import {
  type CitationItemInput,
  MAX_RECENT_THREADS,
  PENDING_HITL_SESSION_PREFIX,
  formatNodeStatusLabel,
  isValidUuid,
  normalizeThreadTitle,
  normalizeUuid,
} from "@/lib/config";
import { isAbortError, isApiProblemError } from "@/lib/errors";
import { chatMessageSchema } from "@/lib/schemas/forms";
import { consumeSseStream } from "@/lib/sse";
import { useSessionStorageValue } from "@/lib/storage";
import { useConsoleSession } from "@/providers/console-session-provider";
import { ChatComposer } from "@/features/chat/chat-composer";
import { formatChatHttpError } from "@/features/chat/chat-errors";
import {
  HitlApprovalCard,
  type HitlResolutionState,
} from "@/features/chat/hitl-approval-card";
import { CitationDisclosure } from "@/features/chat/citation-disclosure";

const STICKY_SCROLL_THRESHOLD_PX = 48;

const EXAMPLE_PROMPTS = [
  "여기서 어떤 걸 물어볼 수 있나요?",
  "이번 달 팀 회식비 한도가 얼마인가요?",
  "내 남은 연차 확인하고 총무팀에 휴가 알림 보내주세요",
] as const;

interface ChatMessageItem {
  id: string;
  role: "user" | "assistant";
  content: string;
  liveStatus?: { text: string; tone: "ok" | "warn" | "danger" } | null;
  sources?: CitationItemInput[];
  approval?: SseApprovalRequiredData;
  approvalResolution?: HitlResolutionState;
  retryPrompt?: string;
}

interface BannerState {
  tone: BannerTone;
  message: string;
  actions?: BannerAction[];
}

function parseCachedHitl(
  raw: string | null,
  fallbackThreadId: string,
): SseApprovalRequiredData | null {
  if (!raw) {
    return null;
  }
  try {
    const parsed = JSON.parse(raw) as Partial<SseApprovalRequiredData> | null;
    if (
      parsed &&
      typeof parsed === "object" &&
      typeof parsed.approval_id === "string" &&
      parsed.approval_id
    ) {
      return {
        thread_id: parsed.thread_id ?? fallbackThreadId,
        approval_id: parsed.approval_id,
        tool_name: typeof parsed.tool_name === "string" ? parsed.tool_name : "unknown",
        arguments:
          parsed.arguments && typeof parsed.arguments === "object" ? parsed.arguments : {},
      };
    }
  } catch {
    // Corrupted HITL cache ignored safely
  }
  return null;
}

export function ChatWorkspace() {
  const params = useParams<{ threadId?: string }>();
  const router = useRouter();
  const queryClient = useQueryClient();

  const {
    bootstrapStatus,
    bootstrapError,
    retryBootstrap,
    activeUserKey,
    isStreaming,
    setIsStreaming,
    activeAbortControllerRef,
    abortActiveStream,
    setActiveThreadMeta,
    pendingHitl,
    savePendingHitl,
    clearPendingHitlForThread,
    clearInMemoryPendingHitl,
    chatResetSignal,
    triggerChatReset,
  } = useConsoleSession();

  const rawRouteThreadId = typeof params?.threadId === "string" ? params.threadId : null;
  const routeThreadInvalid = Boolean(rawRouteThreadId && !isValidUuid(rawRouteThreadId));
  const routeThreadId =
    rawRouteThreadId && !routeThreadInvalid ? normalizeUuid(rawRouteThreadId) : null;
  const routeLocationKey: string | null = routeThreadInvalid
    ? `invalid:${rawRouteThreadId ?? ""}`
    : routeThreadId;

  const [composerValue, setComposerValue] = React.useState("");
  const [composerInvalid, setComposerInvalid] = React.useState(false);
  const [isAbortable, setIsAbortable] = React.useState(false);
  const [seamlessThread, setSeamlessThread] = React.useState<{
    seq: number;
    threadId: string;
  } | null>(null);
  const [routeTracking, setRouteTracking] = React.useState<{
    routeKey: string | null;
    resetSeq: number;
    visitEpoch: number;
  }>({
    routeKey: routeLocationKey,
    resetSeq: chatResetSignal.seq,
    visitEpoch: 0,
  });

  // Preserve seamlessThread and visitEpoch only for the single initial null -> threadId handoff.
  // Any other route change (T1 -> T2 -> T1, Browser Back T1 -> /chat) or reset clears seamlessThread
  // and increments visitEpoch so scoped live/banner/status/HITL state never leaks across visits.
  let effectiveVisitEpoch = routeTracking.visitEpoch;
  let effectiveSeamlessThread = seamlessThread;
  if (
    routeLocationKey !== routeTracking.routeKey ||
    chatResetSignal.seq !== routeTracking.resetSeq
  ) {
    const isInitialSeamlessHandoff =
      chatResetSignal.seq === routeTracking.resetSeq &&
      routeTracking.routeKey === null &&
      routeLocationKey !== null &&
      seamlessThread !== null &&
      seamlessThread.seq === chatResetSignal.seq &&
      seamlessThread.threadId === routeLocationKey;

    if (isInitialSeamlessHandoff) {
      setRouteTracking({
        routeKey: routeLocationKey,
        resetSeq: chatResetSignal.seq,
        visitEpoch: routeTracking.visitEpoch,
      });
    } else {
      effectiveVisitEpoch = routeTracking.visitEpoch + 1;
      effectiveSeamlessThread = null;
      setSeamlessThread(null);
      setRouteTracking({
        routeKey: routeLocationKey,
        resetSeq: chatResetSignal.seq,
        visitEpoch: effectiveVisitEpoch,
      });
    }
  }

  const activeSeamlessThreadId =
    effectiveSeamlessThread?.seq === chatResetSignal.seq ? effectiveSeamlessThread.threadId : null;
  const effectiveScopeThreadId = routeThreadId ?? activeSeamlessThreadId ?? "new";
  const currentScope = `${chatResetSignal.seq}:${effectiveVisitEpoch}:${effectiveScopeThreadId}`;

  // Scoped state avoids synchronous setState-in-useEffect when routes or reset signals change.
  const [liveBucket, setLiveBucket] = React.useState<{
    scope: string;
    items: ChatMessageItem[];
  }>({ scope: currentScope, items: [] });

  const [bannerBucket, setBannerBucket] = React.useState<{
    scope: string;
    banner: BannerState | null;
  }>({ scope: currentScope, banner: null });

  const [statusBucket, setStatusBucket] = React.useState<{
    scope: string;
    text: string;
  }>({ scope: currentScope, text: chatResetSignal.statusText });

  const [historyHitlResolutionBucket, setHistoryHitlResolutionBucket] = React.useState<{
    scope: string;
    threadId: string;
    key: string;
    approval: SseApprovalRequiredData;
    resolution: HitlResolutionState;
  } | null>(null);

  const liveMessages = liveBucket.scope === currentScope ? liveBucket.items : [];
  const runtimeBanner = bannerBucket.scope === currentScope ? bannerBucket.banner : null;
  const streamStatus =
    statusBucket.scope === currentScope ? statusBucket.text : chatResetSignal.statusText;

  const chatScrollRef = React.useRef<HTMLDivElement | null>(null);
  const composerInputRef = React.useRef<HTMLTextAreaElement | null>(null);
  const autoScrollPinnedRef = React.useRef(true);
  const lastScrollTopRef = React.useRef(0);
  const pendingTitleRef = React.useRef("");
  const msgSeqRef = React.useRef(0);
  const prevHistoryScrollHeightRef = React.useRef<number | null>(null);
  const activeScopeRef = React.useRef(currentScope);
  const prevAbortEpochRef = React.useRef(effectiveVisitEpoch);
  const mountedRef = React.useRef(true);

  const setBanner = React.useCallback(
    (next: BannerState | null, targetScope?: string) => {
      const scope = targetScope ?? activeScopeRef.current;
      if (scope !== activeScopeRef.current) {
        return;
      }
      setBannerBucket({ scope, banner: next });
    },
    [],
  );

  const setStreamStatus = React.useCallback(
    (text: string, targetScope?: string) => {
      const scope = targetScope ?? activeScopeRef.current;
      if (scope !== activeScopeRef.current) {
        return;
      }
      setStatusBucket({ scope, text });
    },
    [],
  );

  React.useLayoutEffect(() => {
    activeScopeRef.current = currentScope;
  }, [currentScope]);

  // Abort any in-flight SSE stream on non-handoff route changes (e.g. Browser Back)
  // and immediately detach the streaming lock so the new route is usable right away.
  React.useEffect(() => {
    if (prevAbortEpochRef.current !== effectiveVisitEpoch) {
      prevAbortEpochRef.current = effectiveVisitEpoch;
      if (activeAbortControllerRef.current) {
        activeAbortControllerRef.current.abort();
        activeAbortControllerRef.current = null;
        setIsStreaming(false);
        setIsAbortable(false);
      }
    }
  }, [effectiveVisitEpoch, activeAbortControllerRef, setIsStreaming]);

  // Abort any in-flight SSE stream and clear in-memory HITL lock when leaving /chat/*
  React.useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeAbortControllerRef.current?.abort();
      activeAbortControllerRef.current = null;
      setIsStreaming(false);
      clearInMemoryPendingHitl();
    };
  }, [activeAbortControllerRef, setIsStreaming, clearInMemoryPendingHitl]);

  const nextMsgId = () => {
    msgSeqRef.current += 1;
    return `msg-${msgSeqRef.current}`;
  };

  // Reactive sessionStorage read for pending HITL card restored across F5 reload (SSR-safe)
  const hitlStorageKey =
    routeThreadId && activeUserKey
      ? `${PENDING_HITL_SESSION_PREFIX}${activeUserKey}:${routeThreadId}`
      : "__hitl_none__";
  const rawStoredHitl = useSessionStorageValue(hitlStorageKey);
  const cachedHitlForRoute = React.useMemo(
    () => (routeThreadId ? parseCachedHitl(rawStoredHitl.value, routeThreadId) : null),
    [routeThreadId, rawStoredHitl.value],
  );

  // Scope pending HITL strictly to the active thread so navigating to /chat or another thread never soft-locks composer
  const currentThreadScopeId = routeThreadId ?? activeSeamlessThreadId;
  const scopedPendingHitl =
    pendingHitl && currentThreadScopeId && pendingHitl.thread_id === currentThreadScopeId
      ? pendingHitl
      : null;
  const activePendingHitl = scopedPendingHitl ?? cachedHitlForRoute;

  const shouldSkipHistory =
    Boolean(routeThreadId) && activeSeamlessThreadId === routeThreadId;

  const historyEnabled =
    bootstrapStatus === "ready" &&
    Boolean(activeUserKey) &&
    Boolean(routeThreadId) &&
    !routeThreadInvalid &&
    !shouldSkipHistory;

  const historyQuery = useInfiniteQuery(
    chatHistoryInfiniteQueryOptions(
      activeUserKey,
      routeThreadId ?? "",
      historyEnabled,
    ),
  );

  const hasActiveSelection = React.useCallback(() => {
    const el = chatScrollRef.current;
    if (!el) return false;
    const sel = window.getSelection?.();
    if (!sel || sel.isCollapsed) return false;
    return Boolean(
      (sel.anchorNode && el.contains(sel.anchorNode)) ||
        (sel.focusNode && el.contains(sel.focusNode)),
    );
  }, []);

  const scrollToBottom = React.useCallback(
    (force = false) => {
      const el = chatScrollRef.current;
      if (!el || el.clientHeight <= 0) return;
      if (!force && (!autoScrollPinnedRef.current || hasActiveSelection())) {
        return;
      }
      el.scrollTop = el.scrollHeight;
      lastScrollTopRef.current = el.scrollTop;
    },
    [hasActiveSelection],
  );

  // Preserve scroll position when prepending older history pages via useInfiniteQuery.
  const historyPageCount = historyQuery.data?.pageCount ?? 0;
  React.useLayoutEffect(() => {
    const el = chatScrollRef.current;
    const prevHeight = prevHistoryScrollHeightRef.current;
    if (el && prevHeight !== null) {
      el.scrollTop += el.scrollHeight - prevHeight;
      prevHistoryScrollHeightRef.current = null;
    }
  }, [historyPageCount]);

  // Focus composer when requested by "새 대화"
  React.useEffect(() => {
    if (chatResetSignal.focusComposer && chatResetSignal.seq > 0) {
      window.requestAnimationFrame(() => composerInputRef.current?.focus());
    }
  }, [chatResetSignal.seq, chatResetSignal.focusComposer]);

  // Sync topbar active thread meta when navigating between threads
  const historyData = historyQuery.data;
  React.useEffect(() => {
    if (!routeThreadId) {
      if (!isStreaming && !activeSeamlessThreadId) {
        setActiveThreadMeta({ threadId: null, title: "" });
      }
      return;
    }
    if (shouldSkipHistory) {
      return;
    }
    const threadsCache = queryClient.getQueryData<{ items: ChatThreadItem[] }>(
      queryKeys.chat.threads(activeUserKey),
    );
    const matched = threadsCache?.items.find((t) => t.thread_id === routeThreadId);
    if (historyData) {
      const firstUser = historyData.items.find(
        (i) => i.role === "user" && normalizeThreadTitle(i.content),
      );
      const firstAny =
        firstUser ?? historyData.items.find((i) => normalizeThreadTitle(i.content));
      const resolvedTitle =
        matched?.title || normalizeThreadTitle(firstAny?.content) || routeThreadId;
      pendingTitleRef.current = resolvedTitle;
      setActiveThreadMeta({ threadId: routeThreadId, title: resolvedTitle });
      window.requestAnimationFrame(() => scrollToBottom(true));
    } else {
      setActiveThreadMeta({ threadId: routeThreadId, title: matched?.title ?? "" });
    }
  }, [
    routeThreadId,
    isStreaming,
    activeSeamlessThreadId,
    shouldSkipHistory,
    historyData,
    activeUserKey,
    queryClient,
    setActiveThreadMeta,
    scrollToBottom,
  ]);

  // Keep ConsoleSession pendingHitl synced to current route thread (restore on F5, drop stale cross-thread lock)
  React.useEffect(() => {
    if (isStreaming) {
      return;
    }
    if (pendingHitl && pendingHitl.thread_id !== currentThreadScopeId) {
      clearInMemoryPendingHitl();
      return;
    }
    if (cachedHitlForRoute && !pendingHitl) {
      savePendingHitl(cachedHitlForRoute, routeThreadId);
    }
  }, [
    cachedHitlForRoute,
    pendingHitl,
    isStreaming,
    currentThreadScopeId,
    routeThreadId,
    savePendingHitl,
    clearInMemoryPendingHitl,
  ]);

  const updateScopedMessages = React.useCallback(
    (updater: (prev: ChatMessageItem[]) => ChatMessageItem[], scopeOverride?: string) => {
      const scope = scopeOverride ?? activeScopeRef.current;
      if (scope !== activeScopeRef.current) {
        return;
      }
      setLiveBucket((prev) => ({
        scope,
        items: updater(prev.scope === scope ? prev.items : []),
      }));
    },
    [],
  );

  const upsertThreadInCache = React.useCallback(
    (threadId: string, titleCandidate = "", updateActiveMeta = true) => {
      if (!activeUserKey || !threadId) return;
      const nowIso = new Date().toISOString();
      const cleanTitle = normalizeThreadTitle(titleCandidate);
      queryClient.setQueryData<{
        items: ChatThreadItem[];
        next_cursor: string | null;
        has_more: boolean;
      }>(queryKeys.chat.threads(activeUserKey), (prev) => {
        const list = prev?.items ? [...prev.items] : [];
        const existingIdx = list.findIndex((t) => t.thread_id === threadId);
        let resolvedTitle: string;
        if (existingIdx >= 0) {
          const existing = list[existingIdx]!;
          resolvedTitle =
            existing.title ||
            cleanTitle ||
            normalizeThreadTitle(pendingTitleRef.current) ||
            threadId;
          list.splice(existingIdx, 1);
          list.unshift({
            ...existing,
            title: resolvedTitle,
            updated_at: nowIso,
          });
        } else {
          resolvedTitle =
            cleanTitle || normalizeThreadTitle(pendingTitleRef.current) || threadId;
          list.unshift({
            thread_id: threadId,
            title: resolvedTitle,
            created_at: nowIso,
            updated_at: nowIso,
          });
        }
        if (list.length > MAX_RECENT_THREADS) {
          list.length = MAX_RECENT_THREADS;
        }
        if (updateActiveMeta) {
          setActiveThreadMeta({ threadId, title: resolvedTitle });
        }
        return {
          items: list,
          next_cursor: prev?.next_cursor ?? null,
          has_more: prev?.has_more ?? false,
        };
      });
    },
    [activeUserKey, queryClient, setActiveThreadMeta],
  );

  const syncThreadIdFromStream = React.useCallback(
    (
      emittedThreadId: string | undefined,
      syncedRef: { current: string | null },
      streamScopeRef: { current: string },
    ) => {
      if (!emittedThreadId) {
        return;
      }
      const normalized = normalizeUuid(emittedThreadId);
      if (syncedRef.current === normalized) {
        return;
      }
      syncedRef.current = normalized;
      const stillOnStreamScope = streamScopeRef.current === activeScopeRef.current;
      upsertThreadInCache(normalized, "", stillOnStreamScope);

      if (routeThreadId !== normalized && mountedRef.current && stillOnStreamScope) {
        const nextScope = `${chatResetSignal.seq}:${effectiveVisitEpoch}:${normalized}`;
        const prevScope = streamScopeRef.current;
        streamScopeRef.current = nextScope;
        activeScopeRef.current = nextScope;
        setSeamlessThread({ seq: chatResetSignal.seq, threadId: normalized });
        // Migrate live message/status/banner buckets atomically to the new URL scope before router.replace
        setLiveBucket((prev) =>
          prev.scope === prevScope ? { scope: nextScope, items: prev.items } : prev,
        );
        setStatusBucket((prev) =>
          prev.scope === prevScope ? { scope: nextScope, text: prev.text } : prev,
        );
        setBannerBucket((prev) =>
          prev.scope === prevScope ? { scope: nextScope, banner: prev.banner } : prev,
        );
        router.replace(`/chat/${normalized}`, { scroll: false });
      }
    },
    [
      upsertThreadInCache,
      routeThreadId,
      chatResetSignal.seq,
      effectiveVisitEpoch,
      router,
    ],
  );

  const handleLoadOlderHistory = async () => {
    if (isStreaming || !historyQuery.hasNextPage || historyQuery.isFetchingNextPage) {
      return;
    }
    const el = chatScrollRef.current;
    if (el) {
      prevHistoryScrollHeightRef.current = el.scrollHeight;
    }
    try {
      await historyQuery.fetchNextPage();
    } catch (err) {
      prevHistoryScrollHeightRef.current = null;
      if (!isAbortError(err)) {
        setBanner({
          tone: "error",
          message: formatChatHttpError(err, activeUserKey),
        });
      }
    }
  };

  const applySseEventToMessage = React.useCallback(
    (
      parsed: SseEvent,
      assistantMsgId: string,
      streamState: {
        receivedDone: boolean;
        receivedError: boolean;
        receivedApprovalRequired: boolean;
        retryableError: boolean;
        syncedThreadId: { current: string | null };
        scopeRef: { current: string };
      },
    ) => {
      if (parsed.event === "status") {
        const data = parsed.data as { thread_id?: string; node?: string };
        syncThreadIdFromStream(data.thread_id, streamState.syncedThreadId, streamState.scopeRef);
        const label = formatNodeStatusLabel(data.node);
        setStreamStatus(label, streamState.scopeRef.current);
        updateScopedMessages(
          (prev) =>
            prev.map((m) =>
              m.id === assistantMsgId ? { ...m, liveStatus: { text: label, tone: "ok" } } : m,
            ),
          streamState.scopeRef.current,
        );
      } else if (parsed.event === "token") {
        const data = parsed.data as { content?: string };
        const chunk = data.content ?? "";
        if (!chunk) return;
        updateScopedMessages(
          (prev) =>
            prev.map((m) =>
              m.id === assistantMsgId ? { ...m, content: m.content + chunk } : m,
            ),
          streamState.scopeRef.current,
        );
        window.requestAnimationFrame(() => scrollToBottom(false));
      } else if (parsed.event === "sources") {
        const data = parsed.data as { items?: CitationItemInput[] };
        if (!Array.isArray(data.items) || data.items.length === 0) return;
        updateScopedMessages(
          (prev) =>
            prev.map((m) => (m.id === assistantMsgId ? { ...m, sources: data.items } : m)),
          streamState.scopeRef.current,
        );
        window.requestAnimationFrame(() => scrollToBottom(false));
      } else if (parsed.event === "approval_required") {
        const data = parsed.data as SseApprovalRequiredData;
        streamState.receivedApprovalRequired = true;
        syncThreadIdFromStream(data.thread_id, streamState.syncedThreadId, streamState.scopeRef);
        const resolvedTid =
          (data.thread_id ? normalizeUuid(data.thread_id) : null) ??
          streamState.syncedThreadId.current ??
          currentThreadScopeId;
        const approvalPayload: SseApprovalRequiredData = {
          ...data,
          thread_id: resolvedTid ?? undefined,
        };
        if (streamState.scopeRef.current === activeScopeRef.current) {
          savePendingHitl(approvalPayload, resolvedTid);
        }
        setStreamStatus("승인 대기 중", streamState.scopeRef.current);
        updateScopedMessages(
          (prev) =>
            prev.map((m) =>
              m.id === assistantMsgId
                ? {
                    ...m,
                    liveStatus: null,
                    content: m.content || "아래 작업을 진행하기 전에 확인이 필요합니다.",
                    approval: approvalPayload,
                    approvalResolution: { status: "pending" },
                  }
                : m,
            ),
          streamState.scopeRef.current,
        );
        window.requestAnimationFrame(() => scrollToBottom(false));
      } else if (parsed.event === "done") {
        const data = parsed.data as { thread_id?: string };
        streamState.receivedDone = true;
        syncThreadIdFromStream(data.thread_id, streamState.syncedThreadId, streamState.scopeRef);
        setStreamStatus("Enter로 전송", streamState.scopeRef.current);
        updateScopedMessages(
          (prev) =>
            prev.map((m) => (m.id === assistantMsgId ? { ...m, liveStatus: null } : m)),
          streamState.scopeRef.current,
        );
      } else if (parsed.event === "error") {
        const data = parsed.data as { code?: string; message?: string; retryable?: boolean };
        streamState.receivedError = true;
        streamState.retryableError = Boolean(data.retryable);
        const code = data.code ?? "stream_error";
        const msg = data.message ?? "알 수 없는 오류";
        setStreamStatus("오류 발생", streamState.scopeRef.current);
        setBanner(
          {
            tone: "error",
            message: `응답 생성 중 오류가 발생했습니다 (${code}): ${msg}`,
          },
          streamState.scopeRef.current,
        );
        updateScopedMessages(
          (prev) =>
            prev.map((m) =>
              m.id === assistantMsgId
                ? {
                    ...m,
                    liveStatus: { text: `오류 (${code})`, tone: "danger" },
                    content: m.content || "(응답을 완료하지 못했습니다)",
                  }
                : m,
            ),
          streamState.scopeRef.current,
        );
      }
    },
    [
      syncThreadIdFromStream,
      currentThreadScopeId,
      savePendingHitl,
      scrollToBottom,
      setStreamStatus,
      setBanner,
      updateScopedMessages,
    ],
  );

  const composerBlocked =
    bootstrapStatus !== "ready" ||
    routeThreadInvalid ||
    (historyEnabled && historyQuery.isError);

  const sendMessage = React.useCallback(
    async (rawMessage: string, retryMode?: { removeAssistantId: string }) => {
      if (isStreaming || activePendingHitl || composerBlocked) {
        return;
      }
      const parsedMsg = chatMessageSchema.safeParse(rawMessage);
      if (!parsedMsg.success) {
        setComposerInvalid(true);
        const errMsg = parsedMsg.error.issues[0]?.message ?? "메시지를 입력해 주세요.";
        if (rawMessage.trim().length > 0) {
          setBanner({ tone: "error", message: errMsg });
        }
        composerInputRef.current?.focus();
        return;
      }

      const message = parsedMsg.data;
      const currentTid = currentThreadScopeId;
      if (!currentTid) {
        pendingTitleRef.current = normalizeThreadTitle(message);
      }

      const streamScopeRef = { current: activeScopeRef.current };
      autoScrollPinnedRef.current = true;
      setComposerInvalid(false);
      setBanner(null, streamScopeRef.current);

      const userMsgId = nextMsgId();
      const assistantMsgId = nextMsgId();

      if (retryMode) {
        updateScopedMessages(
          (prev) => [
            ...prev.filter((m) => m.id !== retryMode.removeAssistantId),
            { id: assistantMsgId, role: "assistant", content: "" },
          ],
          streamScopeRef.current,
        );
      } else {
        setComposerValue("");
        updateScopedMessages(
          (prev) => [
            ...prev,
            { id: userMsgId, role: "user", content: message },
            { id: assistantMsgId, role: "assistant", content: "" },
          ],
          streamScopeRef.current,
        );
      }
      window.requestAnimationFrame(() => scrollToBottom(true));

      const controller = new AbortController();
      activeAbortControllerRef.current = controller;
      setIsStreaming(true);
      setIsAbortable(true);
      setStreamStatus("연결 중…", streamScopeRef.current);

      let enteredSseStream = false;
      let wasAborted = false;
      const streamState = {
        receivedDone: false,
        receivedError: false,
        receivedApprovalRequired: false,
        retryableError: false,
        syncedThreadId: { current: currentTid },
        scopeRef: streamScopeRef,
      };

      const rollbackOptimisticTurn = () => {
        updateScopedMessages(
          (prev) =>
            prev.filter(
              (m) => m.id !== assistantMsgId && (retryMode ? true : m.id !== userMsgId),
            ),
          streamScopeRef.current,
        );
        if (!retryMode && streamScopeRef.current === activeScopeRef.current) {
          setComposerValue(message);
        }
      };

      try {
        const response = await openChatStreamResponse(
          { thread_id: currentTid, message },
          { userId: activeUserKey, signal: controller.signal },
        );

        enteredSseStream = true;
        await consumeSseStream(response, (evt) =>
          applySseEventToMessage(evt, assistantMsgId, streamState),
        );

        if (streamState.receivedError && streamState.retryableError) {
          updateScopedMessages(
            (prev) =>
              prev.map((m) => (m.id === assistantMsgId ? { ...m, retryPrompt: message } : m)),
            streamScopeRef.current,
          );
        } else if (
          !streamState.receivedDone &&
          !streamState.receivedError &&
          !streamState.receivedApprovalRequired
        ) {
          updateScopedMessages(
            (prev) =>
              prev.map((m) =>
                m.id === assistantMsgId
                  ? {
                      ...m,
                      content: m.content || "(답변이 완료되지 않았습니다)",
                      retryPrompt: message,
                    }
                  : m,
              ),
            streamScopeRef.current,
          );
          setBanner({ tone: "error", message: "답변이 중간에 끊겼습니다." }, streamScopeRef.current);
          setStreamStatus("연결 종료", streamScopeRef.current);
        }
      } catch (err) {
        if (isAbortError(err)) {
          wasAborted = true;
          updateScopedMessages(
            (prev) =>
              prev.map((m) =>
                m.id === assistantMsgId
                  ? { ...m, liveStatus: { text: "응답 중단됨", tone: "warn" } }
                  : m,
              ),
            streamScopeRef.current,
          );
          setStreamStatus("응답 중단됨", streamScopeRef.current);
        } else if (!enteredSseStream && isApiProblemError(err)) {
          if (err.status === 409 && err.code === "hitl_state_conflict") {
            rollbackOptimisticTurn();
            setBanner(
              {
                tone: "warn",
                message:
                  "아직 처리하지 않은 승인 요청이 있어 새 메시지를 보낼 수 없습니다. 새 대화를 시작해 주세요.",
                actions: [
                  {
                    label: "새 대화 시작",
                    variant: "primary",
                    onClick: () => {
                      router.push("/chat");
                      triggerChatReset({ focusComposer: true });
                    },
                  },
                ],
              },
              streamScopeRef.current,
            );
            setStreamStatus("승인 대기 중 (전송 불가)", streamScopeRef.current);
          } else if (err.status === 409 && err.code === "thread_locked") {
            rollbackOptimisticTurn();
            setBanner(
              {
                tone: "warn",
                message: "이전 요청을 정리하고 있습니다. 잠시 후 다시 시도해 주세요.",
              },
              streamScopeRef.current,
            );
            setStreamStatus("잠시 후 재시도", streamScopeRef.current);
          } else if (
            err.status === 401 ||
            (err.status === 403 && err.code === "user_inactive") ||
            err.status === 422
          ) {
            rollbackOptimisticTurn();
            setBanner(
              {
                tone: "error",
                message: formatChatHttpError(err, activeUserKey),
              },
              streamScopeRef.current,
            );
            setStreamStatus(
              err.status === 422 ? "요청 형식 오류" : "인증 오류",
              streamScopeRef.current,
            );
          } else {
            setBanner(
              { tone: "error", message: `요청 실패: ${err.message}` },
              streamScopeRef.current,
            );
            setStreamStatus("오류 발생", streamScopeRef.current);
            updateScopedMessages(
              (prev) =>
                prev.map((m) =>
                  m.id === assistantMsgId
                    ? {
                        ...m,
                        content: m.content || "(응답을 생성하지 못했습니다)",
                        retryPrompt: message,
                      }
                    : m,
                ),
              streamScopeRef.current,
            );
          }
        } else {
          const text = err instanceof Error ? err.message : String(err);
          setBanner({ tone: "error", message: `요청 실패: ${text}` }, streamScopeRef.current);
          setStreamStatus("오류 발생", streamScopeRef.current);
          updateScopedMessages(
            (prev) =>
              prev.map((m) =>
                m.id === assistantMsgId
                  ? {
                      ...m,
                      content: m.content || "(응답을 생성하지 못했습니다)",
                      retryPrompt: message,
                    }
                  : m,
              ),
            streamScopeRef.current,
          );
        }
      } finally {
        if (activeAbortControllerRef.current === controller) {
          activeAbortControllerRef.current = null;
          setIsStreaming(false);
          setIsAbortable(false);
        }
        const resolvedTid = streamState.syncedThreadId.current;
        if (enteredSseStream || wasAborted || resolvedTid) {
          void queryClient.invalidateQueries({
            queryKey: queryKeys.chat.threads(activeUserKey),
          });
          if (resolvedTid) {
            // Mark history stale without refetching while mounted (prevents live duplicate render yet guarantees fresh history on return)
            void queryClient.invalidateQueries({
              queryKey: queryKeys.chat.history(activeUserKey, resolvedTid),
              refetchType: "none",
            });
          }
        }
      }
    },
    [
      isStreaming,
      activePendingHitl,
      composerBlocked,
      currentThreadScopeId,
      activeUserKey,
      activeAbortControllerRef,
      setIsStreaming,
      setBanner,
      setStreamStatus,
      updateScopedMessages,
      scrollToBottom,
      applySseEventToMessage,
      router,
      triggerChatReset,
      queryClient,
    ],
  );

  const handleHitlDecision = React.useCallback(
    async (
      target: { source: "live"; messageId: string } | { source: "history"; approvalKey: string },
      approval: SseApprovalRequiredData,
      decision: "approve" | "reject",
      memoText: string,
    ) => {
      if (isStreaming) {
        return;
      }
      const targetThreadId = approval.thread_id ?? currentThreadScopeId;
      if (!targetThreadId) {
        return;
      }

      const streamScopeRef = { current: activeScopeRef.current };
      const updateResolution = (nextRes: HitlResolutionState) => {
        if (target.source === "live") {
          updateScopedMessages(
            (prev) =>
              prev.map((m) =>
                m.id === target.messageId ? { ...m, approvalResolution: nextRes } : m,
              ),
            streamScopeRef.current,
          );
        } else {
          if (streamScopeRef.current !== activeScopeRef.current) {
            return;
          }
          setHistoryHitlResolutionBucket({
            scope: streamScopeRef.current,
            threadId: targetThreadId,
            key: target.approvalKey,
            approval,
            resolution: nextRes,
          });
        }
      };

      autoScrollPinnedRef.current = true;
      setBanner(null, streamScopeRef.current);
      updateResolution({
        status: "submitting",
        note: decision === "approve" ? "승인을 처리하고 있습니다…" : "거절을 처리하고 있습니다…",
      });

      const controller = new AbortController();
      activeAbortControllerRef.current = controller;
      setIsStreaming(true);
      setIsAbortable(true);
      setStreamStatus(
        decision === "approve" ? "승인 처리 중…" : "거절 처리 중…",
        streamScopeRef.current,
      );

      const resumedMsgId = nextMsgId();
      let enteredSseStream = false;
      let wasAborted = false;
      const streamState = {
        receivedDone: false,
        receivedError: false,
        receivedApprovalRequired: false,
        retryableError: false,
        syncedThreadId: { current: targetThreadId },
        scopeRef: streamScopeRef,
      };

      try {
        const response = await openChatResumeResponse(
          {
            thread_id: targetThreadId,
            approval_id: approval.approval_id,
            decision,
            comment: memoText || null,
          },
          { userId: activeUserKey, signal: controller.signal },
        );

        enteredSseStream = true;
        clearPendingHitlForThread(targetThreadId);
        updateScopedMessages(
          (prev) => [...prev, { id: resumedMsgId, role: "assistant", content: "" }],
          streamScopeRef.current,
        );
        window.requestAnimationFrame(() => scrollToBottom(true));

        await consumeSseStream(response, (evt) =>
          applySseEventToMessage(evt, resumedMsgId, streamState),
        );

        if (streamState.receivedDone || streamState.receivedApprovalRequired) {
          const summary =
            decision === "approve" ? "승인하고 실행했습니다." : "요청을 거절했습니다.";
          updateResolution({
            status: decision === "approve" ? "approved" : "rejected",
            note: memoText ? `${summary} (메모: ${memoText})` : summary,
          });
        } else if (streamState.receivedError) {
          updateResolution({
            status: "reload_required",
            note: "처리 중 오류가 발생했습니다. 대화를 다시 불러와 실행 여부를 확인해 주세요.",
          });
        } else {
          updateScopedMessages(
            (prev) =>
              prev.map((m) =>
                m.id === resumedMsgId
                  ? { ...m, content: m.content || "(답변이 완료되지 않았습니다)" }
                  : m,
              ),
            streamScopeRef.current,
          );
          setBanner({ tone: "error", message: "답변이 중간에 끊겼습니다." }, streamScopeRef.current);
          updateResolution({
            status: "reload_required",
            note: "답변이 중단되었습니다. 대화를 다시 불러와 상태를 확인해 주세요.",
          });
        }
      } catch (err) {
        if (isAbortError(err)) {
          wasAborted = true;
          if (enteredSseStream) {
            updateScopedMessages(
              (prev) =>
                prev.map((m) =>
                  m.id === resumedMsgId
                    ? { ...m, liveStatus: { text: "응답 중단됨", tone: "warn" } }
                    : m,
                ),
              streamScopeRef.current,
            );
            updateResolution({
              status: "reload_required",
              note: "요청이 이미 전달되었습니다. 대화를 다시 불러와 실행 여부를 확인해 주세요.",
            });
          } else {
            updateResolution({
              status: "pending",
              note: "취소되었습니다. 다시 선택해 주세요.",
            });
          }
          setStreamStatus("응답 중단됨", streamScopeRef.current);
        } else if (
          !enteredSseStream &&
          isApiProblemError(err) &&
          err.status === 409 &&
          err.code === "hitl_state_conflict"
        ) {
          clearPendingHitlForThread(targetThreadId);
          updateResolution({
            status: "reload_required",
            note: "이미 처리되었거나 만료된 승인 요청입니다.",
          });
          setStreamStatus("승인 만료", streamScopeRef.current);
        } else {
          const msg = formatChatHttpError(err, activeUserKey);
          setBanner({ tone: "error", message: `승인 처리 실패: ${msg}` }, streamScopeRef.current);
          if (
            isApiProblemError(err) &&
            (err.status === 401 || (err.status === 403 && err.code === "user_inactive"))
          ) {
            setStreamStatus("인증 오류", streamScopeRef.current);
          } else if (isApiProblemError(err) && err.status === 422) {
            setStreamStatus("요청 형식 오류", streamScopeRef.current);
          } else {
            setStreamStatus("오류 발생", streamScopeRef.current);
          }
          if (enteredSseStream) {
            updateScopedMessages(
              (prev) =>
                prev.map((m) =>
                  m.id === resumedMsgId
                    ? { ...m, content: m.content || "(처리 결과를 확인하지 못했습니다)" }
                    : m,
                ),
              streamScopeRef.current,
            );
            updateResolution({
              status: "reload_required",
              note: "요청 전달 중 오류가 발생했습니다. 대화를 다시 불러와 실행 여부를 확인해 주세요.",
            });
          } else {
            updateResolution({
              status: "pending",
              note: "전송하지 못했습니다. 다시 시도해 주세요.",
            });
          }
        }
      } finally {
        if (activeAbortControllerRef.current === controller) {
          activeAbortControllerRef.current = null;
          setIsStreaming(false);
          setIsAbortable(false);
        }
        if (enteredSseStream || wasAborted || targetThreadId) {
          void queryClient.invalidateQueries({
            queryKey: queryKeys.chat.threads(activeUserKey),
          });
          if (targetThreadId) {
            void queryClient.invalidateQueries({
              queryKey: queryKeys.chat.history(activeUserKey, targetThreadId),
              refetchType: "none",
            });
          }
        }
      }
    },
    [
      isStreaming,
      currentThreadScopeId,
      activeUserKey,
      activeAbortControllerRef,
      setIsStreaming,
      setBanner,
      setStreamStatus,
      updateScopedMessages,
      clearPendingHitlForThread,
      scrollToBottom,
      applySseEventToMessage,
      queryClient,
    ],
  );

  const handleReloadHistory = React.useCallback(
    (tid: string | null) => {
      if (!tid) return;
      clearPendingHitlForThread(tid);
      setSeamlessThread(null);
      setLiveBucket({ scope: currentScope, items: [] });
      setHistoryHitlResolutionBucket(null);
      setBanner(null);
      void queryClient.invalidateQueries({
        queryKey: queryKeys.chat.history(activeUserKey, tid),
      });
    },
    [
      clearPendingHitlForThread,
      currentScope,
      setBanner,
      queryClient,
      activeUserKey,
    ],
  );

  const handleScroll = () => {
    const el = chatScrollRef.current;
    if (!el || el.clientHeight <= 0) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (el.scrollTop < lastScrollTopRef.current && distanceFromBottom > 4) {
      autoScrollPinnedRef.current = false;
    } else if (distanceFromBottom <= STICKY_SCROLL_THRESHOLD_PX) {
      autoScrollPinnedRef.current = true;
    }
    lastScrollTopRef.current = el.scrollTop;
  };

  const effectiveBanner: BannerState | null = React.useMemo(() => {
    if (routeThreadInvalid) {
      return {
        tone: "error",
        message: `올바른 UUID 형식의 스레드 ID가 아닙니다. (${rawRouteThreadId ?? ""})`,
        actions: [
          {
            label: "새 대화 시작",
            variant: "primary",
            onClick: () => {
              router.push("/chat");
              triggerChatReset({ focusComposer: true });
            },
          },
        ],
      };
    }
    if (bootstrapStatus === "error" && bootstrapError) {
      return {
        tone: "error",
        message: formatChatHttpError(bootstrapError, activeUserKey),
        actions: [
          {
            label: "다시 시도",
            variant: "secondary",
            onClick: retryBootstrap,
          },
        ],
      };
    }
    if (historyEnabled && historyQuery.isError) {
      const err = historyQuery.error;
      if (isApiProblemError(err) && err.status === 403 && err.code !== "user_inactive") {
        return {
          tone: "error",
          message: `현재 계정(${activeUserKey || "현재 사용자"})에서는 이 대화를 볼 수 없습니다. (403)`,
          actions: [
            {
              label: "새 대화 시작",
              variant: "secondary",
              onClick: () => {
                router.push("/chat");
                triggerChatReset({ focusComposer: true });
              },
            },
          ],
        };
      }
      if (isApiProblemError(err) && err.status === 404) {
        return {
          tone: "error",
          message: `해당 대화를 찾을 수 없습니다. (${routeThreadId ?? ""})`,
          actions: [
            {
              label: "새 대화 시작",
              variant: "secondary",
              onClick: () => {
                router.push("/chat");
                triggerChatReset({ focusComposer: true });
              },
            },
          ],
        };
      }
      return {
        tone: "error",
        message: formatChatHttpError(err, activeUserKey),
      };
    }
    return runtimeBanner;
  }, [
    routeThreadInvalid,
    rawRouteThreadId,
    bootstrapStatus,
    bootstrapError,
    retryBootstrap,
    activeUserKey,
    historyEnabled,
    historyQuery.isError,
    historyQuery.error,
    routeThreadId,
    runtimeBanner,
    router,
    triggerChatReset,
  ]);

  const historyItems = historyEnabled && historyData ? historyData.items : [];
  const scopedHistoryHitlBucket =
    historyHitlResolutionBucket?.scope === currentScope ? historyHitlResolutionBucket : null;
  const restoredHitlApproval =
    cachedHitlForRoute ??
    (routeThreadId && scopedHistoryHitlBucket?.threadId === routeThreadId
      ? scopedHistoryHitlBucket.approval
      : null);
  const historyApprovalKey = restoredHitlApproval
    ? `${routeThreadId}:${restoredHitlApproval.approval_id}`
    : "";
  const showHistoryRestoredCard =
    Boolean(restoredHitlApproval) &&
    !liveMessages.some(
      (m) => m.approval?.approval_id === restoredHitlApproval?.approval_id,
    );
  const historyHitlResolution: HitlResolutionState =
    scopedHistoryHitlBucket?.key === historyApprovalKey
      ? scopedHistoryHitlBucket.resolution
      : { status: "pending" };

  const hasAnyMessages =
    historyItems.length > 0 || liveMessages.length > 0 || showHistoryRestoredCard;
  const showEmptyIntro = !routeThreadId && !routeThreadInvalid && !hasAnyMessages;

  return (
    <section className="flex-1 flex flex-col min-h-0" aria-label="AI 채팅">
      <div className="chat-layout">
        <div
          ref={chatScrollRef}
          onScroll={handleScroll}
          className="flex-1 min-h-0 overflow-y-auto px-6 pt-7 pb-9 max-md:px-3.5 max-md:pt-4 max-md:pb-8"
        >
          <div className="max-w-[720px] mx-auto flex flex-col gap-6">
            {effectiveBanner ? (
              <StatusBanner
                tone={effectiveBanner.tone}
                message={effectiveBanner.message}
                actions={effectiveBanner.actions}
                onDismiss={
                  effectiveBanner === runtimeBanner ? () => setBanner(null) : undefined
                }
              />
            ) : null}

            {showEmptyIntro ? (
              <div className="py-16 pb-4 flex flex-col items-center text-center gap-7 max-md:py-7 max-md:pb-2">
                <div className="flex flex-col gap-1.5 max-w-[34rem]">
                  <h2 className="m-0 text-[22px] font-semibold tracking-tight text-ink">
                    무엇을 도와드릴까요?
                  </h2>
                  <p className="m-0 text-sm text-ink-subtle leading-relaxed">
                    사내 규정 검색, 연차 조회, 팀 알림 발송을 도와드립니다.
                  </p>
                </div>

                <div className="w-full max-w-[36rem] flex flex-col gap-2">
                  {EXAMPLE_PROMPTS.map((example) => (
                    <button
                      key={example}
                      type="button"
                      disabled={isStreaming || Boolean(activePendingHitl) || composerBlocked}
                      onClick={() => void sendMessage(example)}
                      className="group w-full border border-line rounded-xl bg-surface px-4 py-3 text-left cursor-pointer flex items-center justify-between gap-3 transition-colors hover:bg-recessed hover:border-line-strong disabled:opacity-50"
                    >
                      <span className="text-sm font-medium text-ink">{example}</span>
                      <ArrowRight
                        className="h-4 w-4 text-ink-zero transition-transform group-hover:text-ink group-hover:translate-x-0.5 flex-none"
                        aria-hidden="true"
                      />
                    </button>
                  ))}
                </div>
              </div>
            ) : null}

            {historyEnabled && historyQuery.isPending ? (
              <div className="flex flex-col gap-4" aria-label="대화 이력 불러오는 중">
                <Skeleton className="h-10 w-64 self-end rounded-2xl" />
                <Skeleton className="h-24 w-full rounded-xl" />
              </div>
            ) : null}

            <div className="flex flex-col gap-7" aria-label="대화 기록">
              {historyEnabled && historyQuery.hasNextPage ? (
                <div className="flex justify-center">
                  <Button
                    variant="secondary"
                    size="xs"
                    disabled={historyQuery.isFetchingNextPage || isStreaming}
                    onClick={() => void handleLoadOlderHistory()}
                  >
                    {historyQuery.isFetchingNextPage
                      ? "불러오는 중…"
                      : "이전 대화 더 불러오기"}
                  </Button>
                </div>
              ) : null}

              {historyEnabled &&
              !historyQuery.isPending &&
              !historyQuery.isError &&
              historyItems.length === 0 &&
              liveMessages.length === 0 &&
              !showHistoryRestoredCard ? (
                <p className="py-12 text-center text-[13px] text-ink-subtle m-0">
                  아직 대화 내용이 없습니다.
                </p>
              ) : null}

              {historyItems.map((item, idx) =>
                item.role === "user" ? (
                  <article
                    key={`hist-${item.turn_id}-${idx}`}
                    className="flex flex-col gap-2.5 items-end"
                  >
                    <div className="bg-subtle text-ink rounded-2xl px-4 py-2.5 max-w-[min(82%,52ch)] whitespace-pre-wrap leading-relaxed text-sm">
                      {item.content}
                    </div>
                  </article>
                ) : (
                  <article
                    key={`hist-${item.turn_id}-${idx}`}
                    className="flex flex-col gap-2.5"
                  >
                    <MarkdownView
                      markdown={item.content}
                      className="text-[14.5px] leading-[1.75]"
                    />
                    {Array.isArray(item.sources_json) && item.sources_json.length > 0 ? (
                      <div className="flex flex-col gap-3.5">
                        <CitationDisclosure items={item.sources_json} />
                      </div>
                    ) : null}
                  </article>
                ),
              )}

              {showHistoryRestoredCard && restoredHitlApproval ? (
                <article className="flex flex-col gap-2.5">
                  {historyItems.length === 0 ? (
                    <MarkdownView
                      markdown="처리 대기 중인 승인 요청이 있습니다."
                      className="text-[14.5px] leading-[1.75]"
                    />
                  ) : null}
                  <HitlApprovalCard
                    approval={restoredHitlApproval}
                    resolution={historyHitlResolution}
                    disabled={isStreaming}
                    onDecision={(decision, comment) =>
                      void handleHitlDecision(
                        { source: "history", approvalKey: historyApprovalKey },
                        restoredHitlApproval,
                        decision,
                        comment,
                      )
                    }
                    onReloadHistory={() =>
                      handleReloadHistory(restoredHitlApproval.thread_id ?? routeThreadId)
                    }
                  />
                </article>
              ) : null}

              {liveMessages.map((msg) =>
                msg.role === "user" ? (
                  <article key={msg.id} className="flex flex-col gap-2.5 items-end">
                    <div className="bg-subtle text-ink rounded-2xl px-4 py-2.5 max-w-[min(82%,52ch)] whitespace-pre-wrap leading-relaxed text-sm">
                      {msg.content}
                    </div>
                  </article>
                ) : (
                  <article key={msg.id} className="flex flex-col gap-2.5">
                    {msg.liveStatus ? (
                      <div className="flex items-center gap-2">
                        <span className="text-xs text-ink-subtle inline-flex items-center gap-1.5">
                          <span
                            aria-hidden="true"
                            className={
                              msg.liveStatus.tone === "danger"
                                ? "dot dot-danger"
                                : msg.liveStatus.tone === "warn"
                                  ? "dot dot-warn"
                                  : "dot dot-ok"
                            }
                          />
                          <span>{msg.liveStatus.text}</span>
                        </span>
                      </div>
                    ) : null}

                    {msg.content ? (
                      <MarkdownView
                        markdown={msg.content}
                        className="text-[14.5px] leading-[1.75]"
                      />
                    ) : null}

                    {(msg.sources && msg.sources.length > 0) ||
                    msg.approval ||
                    msg.retryPrompt ? (
                      <div className="flex flex-col gap-3.5">
                        {msg.sources && msg.sources.length > 0 ? (
                          <CitationDisclosure items={msg.sources} />
                        ) : null}

                        {msg.approval ? (
                          <HitlApprovalCard
                            approval={msg.approval}
                            resolution={msg.approvalResolution ?? { status: "pending" }}
                            disabled={isStreaming}
                            onDecision={(decision, comment) =>
                              void handleHitlDecision(
                                { source: "live", messageId: msg.id },
                                msg.approval!,
                                decision,
                                comment,
                              )
                            }
                            onReloadHistory={() =>
                              handleReloadHistory(
                                msg.approval?.thread_id ?? currentThreadScopeId,
                              )
                            }
                          />
                        ) : null}

                        {msg.retryPrompt ? (
                          <div className="flex items-center gap-2 mt-1">
                            <Button
                              variant="secondary"
                              size="xs"
                              disabled={isStreaming}
                              onClick={() =>
                                void sendMessage(msg.retryPrompt!, {
                                  removeAssistantId: msg.id,
                                })
                              }
                            >
                              다시 시도
                            </Button>
                          </div>
                        ) : null}
                      </div>
                    ) : null}
                  </article>
                ),
              )}
            </div>
          </div>
        </div>

        <ChatComposer
          value={composerValue}
          onChange={(val) => {
            setComposerValue(val);
            if (composerInvalid) setComposerInvalid(false);
          }}
          onSubmit={() => void sendMessage(composerValue)}
          onAbort={abortActiveStream}
          isStreaming={isStreaming}
          isAbortable={isAbortable}
          isLockedByHitl={Boolean(activePendingHitl)}
          isDisabled={composerBlocked}
          statusText={
            bootstrapStatus === "bootstrapping"
              ? "사용자 세션 확인 중…"
              : activePendingHitl && !isStreaming
                ? "승인 대기 중"
                : streamStatus
          }
          inputInvalid={composerInvalid}
          inputRef={composerInputRef}
        />
      </div>
    </section>
  );
}
