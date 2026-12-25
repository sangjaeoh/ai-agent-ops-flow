"use client";

import * as React from "react";
import { usePathname, useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  fetchCurrentUser,
  setApiUserIdProvider,
} from "@/lib/api/client";
import type {
  CurrentUser,
  DepartmentItem,
  UserDirectoryItem,
} from "@/lib/api/contracts";
import {
  departmentsQueryOptions,
  queryKeys,
  usersListQueryOptions,
} from "@/lib/api/queries";
import type { SseApprovalRequiredData } from "@/lib/api/sse-types";
import {
  PENDING_HITL_SESSION_PREFIX,
  USER_SESSION_STORAGE_KEY,
  formatActorRoleLabel,
} from "@/lib/config";
import { isAbortError, isApiProblemError } from "@/lib/errors";
import {
  readSessionStorage,
  removeSessionStorage,
  useIsHydrated,
  useSessionStorageValue,
  writeSessionStorage,
} from "@/lib/storage";
import { useConfirmDialog } from "@/providers/confirm-dialog-provider";

export type BootstrapStatus = "bootstrapping" | "ready" | "error";

export interface SwitchUserOutcome {
  ok: boolean;
  user?: CurrentUser;
  error?: unknown;
}

export interface ConsoleSessionContextValue {
  isHydrated: boolean;
  bootstrapStatus: BootstrapStatus;
  bootstrapError: unknown;
  currentUser: CurrentUser | null;
  activeUserKey: string;
  switchingEnabled: boolean;
  isOperator: boolean;
  users: UserDirectoryItem[];
  departments: DepartmentItem[];
  switchUser: (nextUserKey: string) => Promise<SwitchUserOutcome>;
  retryBootstrap: () => void;

  // Chat runtime coordination shared between shell & workspace
  isStreaming: boolean;
  setIsStreaming: (streaming: boolean) => void;
  activeAbortControllerRef: React.MutableRefObject<AbortController | null>;
  abortActiveStream: () => void;

  activeThreadId: string | null;
  activeThreadTitle: string;
  setActiveThreadMeta: (meta: { threadId: string | null; title?: string }) => void;

  pendingHitl: SseApprovalRequiredData | null;
  savePendingHitl: (approval: SseApprovalRequiredData | null, threadId?: string | null) => void;
  readCachedPendingHitl: (threadId: string | null | undefined) => SseApprovalRequiredData | null;
  clearPendingHitlForThread: (threadId?: string | null) => void;
  clearInMemoryPendingHitl: () => void;
  confirmLeavePendingHitl: (questionText?: string) => Promise<boolean>;
  confirmAbortStream: (questionText?: string) => Promise<boolean>;

  chatResetSignal: { seq: number; statusText: string; focusComposer: boolean };
  triggerChatReset: (options?: { statusText?: string; focusComposer?: boolean }) => void;

  topbarCount: number | null;
  setTopbarCount: (count: number | null) => void;
}

const ConsoleSessionContext = React.createContext<ConsoleSessionContextValue | null>(null);

function isRecoverableStoredUserError(err: unknown): boolean {
  return isApiProblemError(err) && (err.status === 400 || err.status === 401 || err.status === 403);
}

export function ConsoleSessionProvider({ children }: { children: React.ReactNode }) {
  const isHydrated = useIsHydrated();
  const { value: storedUserKey, setValue: setStoredUserKey } =
    useSessionStorageValue(USER_SESSION_STORAGE_KEY);
  const queryClient = useQueryClient();
  const router = useRouter();
  const pathname = usePathname();
  const { openConfirmDialog } = useConfirmDialog();

  const [bootstrapStatus, setBootstrapStatus] = React.useState<BootstrapStatus>("bootstrapping");
  const [bootstrapError, setBootstrapError] = React.useState<unknown>(null);
  const [bootstrapAttempt, setBootstrapAttempt] = React.useState(0);
  const [currentUser, setCurrentUser] = React.useState<CurrentUser | null>(null);
  const [isStreaming, setIsStreaming] = React.useState(false);
  const [activeThreadId, setActiveThreadId] = React.useState<string | null>(null);
  const [activeThreadTitle, setActiveThreadTitle] = React.useState("");
  const [pendingHitl, setPendingHitl] = React.useState<SseApprovalRequiredData | null>(null);
  const [topbarCount, setTopbarCount] = React.useState<number | null>(null);
  const [chatResetSignal, setChatResetSignal] = React.useState({
    seq: 0,
    statusText: "Enter로 전송",
    focusComposer: false,
  });

  const activeAbortControllerRef = React.useRef<AbortController | null>(null);
  const activeUserKeyRef = React.useRef<string>("");
  const switchingInFlightRef = React.useRef(false);

  const activeUserKey = currentUser?.user_key ?? "";
  const switchingEnabled = currentUser ? Boolean(currentUser.switching_enabled) : true;
  const isOperator = currentUser?.actor_role === "OPERATOR";

  React.useEffect(() => {
    activeUserKeyRef.current = activeUserKey;
    setApiUserIdProvider(() => activeUserKeyRef.current);
  }, [activeUserKey]);

  // Initial session bootstrap with automatic 1-shot recovery for stale/invalid sessionStorage user keys.
  React.useEffect(() => {
    if (!isHydrated) {
      return;
    }

    const controller = new AbortController();
    let cancelled = false;

    const runBootstrap = async () => {
      const candidateKey = (readSessionStorage(USER_SESSION_STORAGE_KEY) ?? "").trim();
      try {
        const me = await fetchCurrentUser({
          userIdOverride: candidateKey,
          signal: controller.signal,
        });
        if (cancelled) {
          return;
        }
        activeUserKeyRef.current = me.user_key;
        setApiUserIdProvider(() => activeUserKeyRef.current);
        setCurrentUser(me);
        setBootstrapError(null);
        setBootstrapStatus("ready");
        queryClient.setQueryData(queryKeys.directory.me(me.user_key), me);
      } catch (err) {
        if (cancelled || isAbortError(err)) {
          return;
        }
        if (candidateKey && isRecoverableStoredUserError(err)) {
          removeSessionStorage(USER_SESSION_STORAGE_KEY);
          try {
            const fallbackUser = await fetchCurrentUser({
              userIdOverride: "",
              signal: controller.signal,
            });
            if (cancelled) {
              return;
            }
            activeUserKeyRef.current = fallbackUser.user_key;
            setApiUserIdProvider(() => activeUserKeyRef.current);
            setCurrentUser(fallbackUser);
            setBootstrapError(null);
            setBootstrapStatus("ready");
            queryClient.setQueryData(queryKeys.directory.me(fallbackUser.user_key), fallbackUser);
            return;
          } catch (fallbackErr) {
            if (cancelled || isAbortError(fallbackErr)) {
              return;
            }
            setCurrentUser(null);
            setBootstrapError(fallbackErr);
            setBootstrapStatus("error");
            return;
          }
        }
        setCurrentUser(null);
        setBootstrapError(err);
        setBootstrapStatus("error");
      }
    };

    void runBootstrap();
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [isHydrated, bootstrapAttempt, queryClient]);

  const directoryReady = bootstrapStatus === "ready" && Boolean(activeUserKey);

  const departmentsQuery = useQuery(departmentsQueryOptions(activeUserKey, directoryReady));
  const usersQuery = useQuery(
    usersListQueryOptions(activeUserKey, directoryReady && switchingEnabled),
  );

  const pendingHitlStorageKey = React.useCallback(
    (threadId: string) =>
      `${PENDING_HITL_SESSION_PREFIX}${activeUserKey || activeUserKeyRef.current || storedUserKey || "default"}:${threadId}`,
    [activeUserKey, storedUserKey],
  );

  const savePendingHitl = React.useCallback(
    (approval: SseApprovalRequiredData | null, threadId?: string | null) => {
      const tid = approval?.thread_id ?? threadId ?? activeThreadId;
      const normalized = approval ? { ...approval, thread_id: tid ?? undefined } : null;
      setPendingHitl(normalized);
      if (tid) {
        const key = pendingHitlStorageKey(tid);
        if (normalized) {
          writeSessionStorage(key, JSON.stringify(normalized));
        } else {
          removeSessionStorage(key);
        }
      }
    },
    [activeThreadId, pendingHitlStorageKey],
  );

  const readCachedPendingHitl = React.useCallback(
    (threadId: string | null | undefined): SseApprovalRequiredData | null => {
      if (!threadId) {
        return null;
      }
      const raw = readSessionStorage(pendingHitlStorageKey(threadId));
      if (!raw) {
        return null;
      }
      try {
        const parsed = JSON.parse(raw) as Partial<SseApprovalRequiredData> | null;
        if (parsed && typeof parsed === "object" && typeof parsed.approval_id === "string" && parsed.approval_id) {
          return {
            thread_id: parsed.thread_id ?? threadId,
            approval_id: parsed.approval_id,
            tool_name: typeof parsed.tool_name === "string" ? parsed.tool_name : "unknown",
            arguments:
              parsed.arguments && typeof parsed.arguments === "object" ? parsed.arguments : {},
          };
        }
      } catch {
        // Corrupted HITL cache ignored
      }
      return null;
    },
    [pendingHitlStorageKey],
  );

  const clearPendingHitlForThread = React.useCallback(
    (threadId?: string | null) => {
      setPendingHitl(null);
      const tid = threadId ?? activeThreadId;
      if (tid) {
        removeSessionStorage(pendingHitlStorageKey(tid));
      }
    },
    [activeThreadId, pendingHitlStorageKey],
  );

  // Clears React state only while retaining sessionStorage cache so returning to the thread restores it.
  const clearInMemoryPendingHitl = React.useCallback(() => {
    setPendingHitl(null);
  }, []);

  const confirmLeavePendingHitl = React.useCallback(
    async (questionText = "다른 대화로 이동할까요?"): Promise<boolean> => {
      if (!pendingHitl) {
        return true;
      }
      const { confirmed } = await openConfirmDialog({
        title: "승인 대기 중인 요청이 있습니다",
        message: questionText,
        sub: "이 탭을 닫지 않으면 나중에 이 대화로 돌아와 다시 승인할 수 있습니다.",
        confirmLabel: "이동",
        tone: "primary",
      });
      return confirmed;
    },
    [pendingHitl, openConfirmDialog],
  );

  const confirmAbortStream = React.useCallback(
    async (questionText = "다른 화면으로 이동할까요?"): Promise<boolean> => {
      if (!isStreaming) {
        return true;
      }
      const { confirmed } = await openConfirmDialog({
        title: "답변을 생성 중입니다",
        message: questionText,
        sub: "이동하면 현재 응답 생성이 중단됩니다.",
        confirmLabel: "중단하고 이동",
        tone: "danger",
      });
      if (confirmed) {
        activeAbortControllerRef.current?.abort();
      }
      return confirmed;
    },
    [isStreaming, openConfirmDialog],
  );

  const triggerChatReset = React.useCallback(
    (options?: { statusText?: string; focusComposer?: boolean }) => {
      setActiveThreadId(null);
      setActiveThreadTitle("");
      setPendingHitl(null);
      setChatResetSignal((prev) => ({
        seq: prev.seq + 1,
        statusText: options?.statusText ?? "Enter로 전송",
        focusComposer: options?.focusComposer ?? false,
      }));
    },
    [],
  );

  const switchUser = React.useCallback(
    async (nextUserKey: string): Promise<SwitchUserOutcome> => {
      const cleanId = nextUserKey.trim();
      if (!cleanId) {
        return { ok: false };
      }
      if (isStreaming || switchingInFlightRef.current) {
        return { ok: false };
      }
      switchingInFlightRef.current = true;
      try {
        const hitlOk = await confirmLeavePendingHitl("사용자 계정을 바꿀까요?");
        if (!hitlOk) {
          return { ok: false };
        }

        // Pre-validate candidate account BEFORE mutating global state or evicting chat caches.
        let validatedUser: CurrentUser;
        try {
          validatedUser = await fetchCurrentUser({ userIdOverride: cleanId });
        } catch (err) {
          return { ok: false, error: err };
        }

        await queryClient.cancelQueries({ queryKey: queryKeys.chat.all });
        queryClient.removeQueries({ queryKey: queryKeys.chat.all });

        activeUserKeyRef.current = validatedUser.user_key;
        setApiUserIdProvider(() => activeUserKeyRef.current);
        setStoredUserKey(validatedUser.user_key);
        setCurrentUser(validatedUser);
        setBootstrapError(null);
        setBootstrapStatus("ready");
        queryClient.setQueryData(queryKeys.directory.me(validatedUser.user_key), validatedUser);

        const roleText = validatedUser.actor_role
          ? formatActorRoleLabel(validatedUser.actor_role)
          : "";
        const deptText =
          validatedUser.department_name ||
          (!validatedUser.has_employee_profile ? "직원 미연결" : "");
        const metaSummary = [deptText, roleText].filter(Boolean).join(" · ");
        const statusText = `${validatedUser.display_name}${metaSummary ? ` (${metaSummary})` : ""} 계정으로 전환했습니다`;

        triggerChatReset({ focusComposer: false, statusText });

        if (pathname.startsWith("/chat/")) {
          router.replace("/chat", { scroll: false });
        }

        return { ok: true, user: validatedUser };
      } finally {
        switchingInFlightRef.current = false;
      }
    },
    [
      isStreaming,
      confirmLeavePendingHitl,
      queryClient,
      setStoredUserKey,
      triggerChatReset,
      pathname,
      router,
    ],
  );

  const retryBootstrap = React.useCallback(() => {
    setBootstrapStatus("bootstrapping");
    setBootstrapError(null);
    setBootstrapAttempt((n) => n + 1);
  }, []);

  const abortActiveStream = React.useCallback(() => {
    activeAbortControllerRef.current?.abort();
  }, []);

  const setActiveThreadMeta = React.useCallback(
    (meta: { threadId: string | null; title?: string }) => {
      setActiveThreadId(meta.threadId);
      if (meta.title !== undefined) {
        setActiveThreadTitle(meta.title);
      } else if (meta.threadId === null) {
        setActiveThreadTitle("");
      }
    },
    [],
  );

  const value = React.useMemo<ConsoleSessionContextValue>(
    () => ({
      isHydrated,
      bootstrapStatus,
      bootstrapError,
      currentUser,
      activeUserKey,
      switchingEnabled,
      isOperator,
      users: usersQuery.data ?? [],
      departments: departmentsQuery.data ?? [],
      switchUser,
      retryBootstrap,
      isStreaming,
      setIsStreaming,
      activeAbortControllerRef,
      abortActiveStream,
      activeThreadId,
      activeThreadTitle,
      setActiveThreadMeta,
      pendingHitl,
      savePendingHitl,
      readCachedPendingHitl,
      clearPendingHitlForThread,
      clearInMemoryPendingHitl,
      confirmLeavePendingHitl,
      confirmAbortStream,
      chatResetSignal,
      triggerChatReset,
      topbarCount,
      setTopbarCount,
    }),
    [
      isHydrated,
      bootstrapStatus,
      bootstrapError,
      currentUser,
      activeUserKey,
      switchingEnabled,
      isOperator,
      usersQuery.data,
      departmentsQuery.data,
      switchUser,
      retryBootstrap,
      isStreaming,
      abortActiveStream,
      activeThreadId,
      activeThreadTitle,
      setActiveThreadMeta,
      pendingHitl,
      savePendingHitl,
      readCachedPendingHitl,
      clearPendingHitlForThread,
      clearInMemoryPendingHitl,
      confirmLeavePendingHitl,
      confirmAbortStream,
      chatResetSignal,
      triggerChatReset,
      topbarCount,
    ],
  );

  return (
    <ConsoleSessionContext.Provider value={value}>
      {children}
    </ConsoleSessionContext.Provider>
  );
}

export function useConsoleSession(): ConsoleSessionContextValue {
  const ctx = React.useContext(ConsoleSessionContext);
  if (!ctx) {
    throw new Error("useConsoleSession must be used inside ConsoleSessionProvider");
  }
  return ctx;
}
