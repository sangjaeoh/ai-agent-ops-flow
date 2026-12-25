import { infiniteQueryOptions, keepPreviousData, queryOptions } from "@tanstack/react-query";
import {
  fetchChatHistoryPage,
  fetchChatThreads,
  fetchCurrentUser,
  fetchDepartments,
  fetchPoliciesPage,
  fetchPolicyByCode,
  fetchPostById,
  fetchPostsPage,
  fetchRagSyncStatus,
  fetchReady,
  fetchUsersList,
} from "@/lib/api/client";
import type { ChatHistoryItem } from "@/lib/api/contracts";
import { MAX_RECENT_THREADS } from "@/lib/config";

export const queryKeys = {
  directory: {
    all: ["directory"] as const,
    me: (userKey: string) => ["directory", "me", userKey] as const,
    users: (userKey: string) => ["directory", "users", userKey] as const,
    departments: (userKey: string) => ["directory", "departments", userKey] as const,
  },
  chat: {
    all: ["chat"] as const,
    threads: (userKey: string) => ["chat", "threads", userKey] as const,
    history: (userKey: string, threadId: string) => ["chat", "history", userKey, threadId] as const,
  },
  posts: {
    all: ["posts"] as const,
    list: (params: { category: string; page: number; size: number }) =>
      ["posts", "list", params] as const,
    detail: (postId: string) => ["posts", "detail", postId] as const,
  },
  policies: {
    all: ["policies"] as const,
    list: (params: { page: number; size: number }) => ["policies", "list", params] as const,
    detail: (docCode: string) => ["policies", "detail", docCode] as const,
  },
  sync: {
    all: ["sync"] as const,
    status: (params: { status: "all" | "issues"; page: number; size: number }) =>
      ["sync", "status", params] as const,
    badge: () => ["sync", "badge"] as const,
    ready: () => ["sync", "ready"] as const,
  },
} as const;

export function currentUserQueryOptions(userKey: string) {
  return queryOptions({
    queryKey: queryKeys.directory.me(userKey),
    queryFn: ({ signal }) => fetchCurrentUser({ userIdOverride: userKey || "", signal }),
  });
}

export function usersListQueryOptions(userKey: string, enabled: boolean) {
  return queryOptions({
    queryKey: queryKeys.directory.users(userKey),
    queryFn: ({ signal }) => fetchUsersList({ userIdOverride: userKey || "", signal }),
    enabled,
  });
}

export function departmentsQueryOptions(userKey: string, enabled: boolean) {
  return queryOptions({
    queryKey: queryKeys.directory.departments(userKey),
    queryFn: ({ signal }) => fetchDepartments({ userIdOverride: userKey || "", signal }),
    enabled,
  });
}

export function chatThreadsQueryOptions(userKey: string, enabled: boolean) {
  return queryOptions({
    queryKey: queryKeys.chat.threads(userKey),
    queryFn: ({ signal }) =>
      fetchChatThreads({ limit: MAX_RECENT_THREADS, userIdOverride: userKey || "", signal }),
    enabled,
  });
}

export function chatHistoryInfiniteQueryOptions(
  userKey: string,
  threadId: string,
  enabled: boolean,
) {
  return infiniteQueryOptions({
    queryKey: queryKeys.chat.history(userKey, threadId),
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      fetchChatHistoryPage(threadId, {
        limit: 100,
        cursor: pageParam,
        userIdOverride: userKey || "",
        signal,
      }),
    getNextPageParam: (lastPage) => (lastPage.has_more ? lastPage.next_cursor : undefined),
    select: (data) => {
      // Pages are fetched newest-first via keyset cursor; reverse pages to reconstruct chronological order.
      const chronologicalItems: ChatHistoryItem[] = [...data.pages]
        .reverse()
        .flatMap((page) => page.items);
      const latestPage = data.pages[0];
      const oldestLoadedPage = data.pages[data.pages.length - 1];
      return {
        threadId: latestPage?.thread_id ?? threadId,
        items: chronologicalItems,
        hasMore: Boolean(oldestLoadedPage?.has_more && oldestLoadedPage?.next_cursor),
        pageCount: data.pages.length,
      };
    },
    refetchOnReconnect: false,
    enabled,
  });
}

export function postsListQueryOptions(params: { category: string; page: number; size: number }) {
  return queryOptions({
    queryKey: queryKeys.posts.list(params),
    queryFn: ({ signal }) => fetchPostsPage(params, signal),
    placeholderData: keepPreviousData,
  });
}

export function postDetailQueryOptions(postId: string, enabled = true) {
  return queryOptions({
    queryKey: queryKeys.posts.detail(postId),
    queryFn: ({ signal }) => fetchPostById(postId, signal),
    enabled: enabled && Boolean(postId),
  });
}

export function policiesListQueryOptions(params: { page: number; size: number }) {
  return queryOptions({
    queryKey: queryKeys.policies.list(params),
    queryFn: ({ signal }) => fetchPoliciesPage(params, signal),
    placeholderData: keepPreviousData,
  });
}

export function policyDetailQueryOptions(docCode: string, enabled = true) {
  return queryOptions({
    queryKey: queryKeys.policies.detail(docCode),
    queryFn: ({ signal }) => fetchPolicyByCode(docCode, signal),
    enabled: enabled && Boolean(docCode),
  });
}

export function syncStatusQueryOptions(params: {
  status: "all" | "issues";
  page: number;
  size: number;
}) {
  return queryOptions({
    queryKey: queryKeys.sync.status(params),
    queryFn: ({ signal }) => fetchRagSyncStatus(params, signal),
    placeholderData: keepPreviousData,
  });
}

export function syncBadgeQueryOptions() {
  return queryOptions({
    queryKey: queryKeys.sync.badge(),
    queryFn: ({ signal }) => fetchRagSyncStatus({ status: "all", page: 1, size: 1 }, signal),
    staleTime: 30_000,
  });
}

export function readyProbeQueryOptions() {
  return queryOptions({
    queryKey: queryKeys.sync.ready(),
    queryFn: ({ signal }) => fetchReady(signal),
    staleTime: 0,
  });
}
