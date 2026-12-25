"use client";

import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight, ChevronRight, RefreshCw } from "lucide-react";
import { PaginationBar } from "@/components/patterns/pagination-bar";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBanner } from "@/components/ui/status-banner";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableMessageRow,
  TableRow,
} from "@/components/ui/table";
import { HairlineTabs } from "@/components/ui/tabs";
import { useClampListPage, useUrlListParams } from "@/hooks/use-url-list-params";
import type {
  NormalizedPageResult,
  NormalizedRagSyncStatus,
  PolicyResponse,
  PostResponse,
} from "@/lib/api/contracts";
import {
  policiesListQueryOptions,
  postsListQueryOptions,
  queryKeys,
  readyProbeQueryOptions,
  syncStatusQueryOptions,
} from "@/lib/api/queries";
import {
  OP_RANK_DELETE,
  POLL_INTERVAL_MS,
  formatDateTimeMin,
  formatSyncErrorLabel,
  formatSyncRowState,
} from "@/lib/config";
import { cn } from "@/lib/cn";
import { isAbortError, toErrorMessage } from "@/lib/errors";
import {
  PAGE_SIZES,
  type SyncListParams,
  syncListParamsSchema,
} from "@/lib/schemas/url-params";
import { GuardedLink } from "@/providers/navigation-guard-provider";

const SYNC_DEFAULT_PARAMS: SyncListParams = {
  status: "all",
  page: 1,
  size: 20,
};

function formatClockTime(timestampMs: number): string {
  if (!timestampMs) return "";
  const d = new Date(timestampMs);
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `${hh}:${mi}:${ss}`;
}

export function SyncDashboard() {
  const queryClient = useQueryClient();
  const { params, setParams } = useUrlListParams({
    schema: syncListParamsSchema,
    defaults: SYNC_DEFAULT_PARAMS,
  });

  const [autoPoll, setAutoPoll] = React.useState(true);
  const [manualRefreshing, setManualRefreshing] = React.useState(false);

  const paramsKey = `${params.status}:${params.page}:${params.size}`;

  // Track last healthy snapshot & consecutive errors scoped to current filter/page (avoids cross-filter leakage & AbortError false strikes)
  const [healthySnapshotBucket, setHealthySnapshotBucket] = React.useState<{
    key: string;
    data: NormalizedRagSyncStatus;
  } | null>(null);
  const [errorBucket, setErrorBucket] = React.useState<{
    key: string;
    count: number;
    forceDegraded: boolean;
  }>({ key: paramsKey, count: 0, forceDegraded: false });

  const healthySnapshot =
    healthySnapshotBucket?.key === paramsKey ? healthySnapshotBucket.data : null;
  const consecutiveErrors = errorBucket.key === paramsKey ? errorBucket.count : 0;
  const forceShowDegraded = errorBucket.key === paramsKey ? errorBucket.forceDegraded : false;

  const shouldAutoPollSync = autoPoll && params.page === 1;

  const readyQuery = useQuery({
    ...readyProbeQueryOptions(),
    refetchInterval: autoPoll ? POLL_INTERVAL_MS : false,
    refetchIntervalInBackground: false,
  });

  const baseSyncOptions = syncStatusQueryOptions(params);
  const syncQuery = useQuery({
    ...baseSyncOptions,
    queryFn: async (ctx) => {
      try {
        const data = await baseSyncOptions.queryFn!(ctx);
        if (data.knowledge_status === "ok" && data.worker_counts) {
          setHealthySnapshotBucket({ key: paramsKey, data });
          setErrorBucket({ key: paramsKey, count: 0, forceDegraded: false });
          queryClient.setQueryData(queryKeys.sync.badge(), data);
        } else {
          setErrorBucket((prev) => ({
            key: paramsKey,
            count: prev.key === paramsKey ? prev.count + 1 : 1,
            forceDegraded: prev.key === paramsKey ? prev.forceDegraded : false,
          }));
        }
        return data;
      } catch (err) {
        if (!isAbortError(err)) {
          setErrorBucket((prev) => ({
            key: paramsKey,
            count: prev.key === paramsKey ? prev.count + 1 : 1,
            forceDegraded: prev.key === paramsKey ? prev.forceDegraded : false,
          }));
        }
        throw err;
      }
    },
    refetchInterval: shouldAutoPollSync ? POLL_INTERVAL_MS : false,
    refetchIntervalInBackground: false,
  });

  // Background title enrichment: fetch posts/policies page 1 lazily if any row lacks title
  const rawItems = syncQuery.data?.items ?? [];
  const hasUntitledPost = rawItems.some(
    (r) => r.source_type === "BOARD_POST" && !String(r.title ?? "").trim(),
  );
  const hasUntitledPolicy = rawItems.some(
    (r) => r.source_type === "POLICY_DOC" && !String(r.title ?? "").trim(),
  );

  const postsTitleQuery = useQuery({
    ...postsListQueryOptions({ category: "", page: 1, size: 100 }),
    enabled: hasUntitledPost,
    staleTime: 60_000,
  });
  const policiesTitleQuery = useQuery({
    ...policiesListQueryOptions({ page: 1, size: 100 }),
    enabled: hasUntitledPolicy,
    staleTime: 60_000,
  });

  const titleLookup = React.useMemo(() => {
    const postTitles = new Map<string, string>();
    const policyTitles = new Map<string, string>();

    for (const [, data] of queryClient.getQueriesData<NormalizedPageResult<PostResponse>>({
      queryKey: queryKeys.posts.all,
    })) {
      if (data && Array.isArray(data.items)) {
        for (const p of data.items) {
          postTitles.set(p.id, p.title);
        }
      }
    }
    if (postsTitleQuery.data) {
      for (const p of postsTitleQuery.data.items) {
        postTitles.set(p.id, p.title);
      }
    }

    for (const [, data] of queryClient.getQueriesData<NormalizedPageResult<PolicyResponse>>({
      queryKey: queryKeys.policies.all,
    })) {
      if (data && Array.isArray(data.items)) {
        for (const p of data.items) {
          policyTitles.set(p.doc_code, p.title);
        }
      }
    }
    if (policiesTitleQuery.data) {
      for (const p of policiesTitleQuery.data.items) {
        policyTitles.set(p.doc_code, p.title);
      }
    }

    return { postTitles, policyTitles };
  }, [queryClient, postsTitleQuery.data, policiesTitleQuery.data]);

  const handleManualRefresh = async () => {
    setManualRefreshing(true);
    setErrorBucket((prev) => ({
      key: paramsKey,
      count: prev.key === paramsKey ? prev.count : 0,
      forceDegraded: true,
    }));
    try {
      await Promise.all([readyQuery.refetch(), syncQuery.refetch()]);
    } finally {
      setManualRefreshing(false);
    }
  };

  // Determine displayed data with 2-strike debounce protection
  const isTransientDebounced =
    !forceShowDegraded && Boolean(healthySnapshot) && consecutiveErrors < 2;

  const isFetchHardError = syncQuery.isError && !isTransientDebounced;
  const effectiveData: NormalizedRagSyncStatus | null = (() => {
    if (syncQuery.data) {
      if (syncQuery.data.knowledge_status === "ok" && syncQuery.data.worker_counts) {
        return syncQuery.data;
      }
      if (isTransientDebounced && healthySnapshot) {
        return healthySnapshot;
      }
      return syncQuery.data;
    }
    return healthySnapshot;
  })();

  useClampListPage(
    !syncQuery.isPlaceholderData && effectiveData?.knowledge_status === "ok"
      ? effectiveData.total_pages
      : undefined,
    params.page,
    setParams,
  );

  // Ready status derivation
  const readyState = (() => {
    if (readyQuery.isError) {
      return {
        dotClass: "dot dot-danger",
        summary: "서비스 연결 오류",
        raw: "연결 실패 (/ready 응답 없음)",
      };
    }
    const probe = readyQuery.data;
    const d = probe?.data;
    if (!probe || !d) {
      return {
        dotClass: "dot",
        summary: "서비스 상태 확인 중…",
        raw: "-",
      };
    }
    const draining = Boolean(d.draining);
    const ok = d.status === "ready" && probe.ok && !draining;
    return {
      dotClass: draining ? "dot dot-warn" : ok ? "dot dot-ok" : "dot dot-danger",
      summary: draining
        ? "서비스 종료 준비 중"
        : ok
          ? "서비스 정상"
          : "서비스 점검 필요",
      raw: `status: ${d.status} · ops_db: ${d.ops_db ?? "unknown"} · draining: ${draining}`,
    };
  })();

  const knowledgeOk =
    Boolean(effectiveData) &&
    effectiveData?.knowledge_status === "ok" &&
    Boolean(effectiveData.worker_counts);

  const pending = Number(effectiveData?.outbox_pending ?? 0);
  const publishing = Number(effectiveData?.outbox_publishing ?? 0);
  const outboxDlq = Number(effectiveData?.outbox_dead_letter ?? 0);
  const queued = pending + publishing;

  const worker = effectiveData?.worker_counts ?? null;
  const serving = effectiveData?.serving_counts ?? null;
  const synced = Number(worker?.synced ?? 0);
  const failed = Number(worker?.failed ?? 0);
  const workerDlq = Number(worker?.dead_letter ?? 0);
  const servingActive = Number(serving?.active ?? 0);
  const servingDeleted = Number(serving?.deleted ?? 0);
  const servingNone = Number(serving?.none ?? 0);
  const totalDlq = knowledgeOk ? outboxDlq + workerDlq : outboxDlq;
  const totalIssues = knowledgeOk ? failed + totalDlq : 0;

  const totalAllCount = worker ? synced + failed + workerDlq : (effectiveData?.items.length ?? 0);
  const totalIssueTabCount = worker ? failed + workerDlq : 0;

  const headline = (() => {
    if (!effectiveData && isFetchHardError) {
      return "동기화 상태를 확인할 수 없습니다";
    }
    if (!effectiveData) {
      return "반영 상태를 불러오는 중입니다";
    }
    if (!knowledgeOk) {
      return "AI 검색 저장소에 연결할 수 없습니다";
    }
    if (totalIssues > 0) {
      return `AI 검색에 반영되지 않은 문서가 ${totalIssues}건 있습니다`;
    }
    if (queued > 0) {
      return `문서 ${queued}건을 AI 검색에 반영하고 있습니다`;
    }
    return "모든 문서가 AI 검색에 반영되었습니다";
  })();

  const subcopy = (() => {
    if (!effectiveData) return "";
    if (!knowledgeOk) {
      return "저장한 문서는 대기 중이며, 연결이 복구되면 반영됩니다.";
    }
    if (totalIssues > 0) {
      return "실패한 문서를 열어 다시 저장하면 검색에 반영됩니다.";
    }
    if (queued > 0) {
      return "반영이 끝나면 AI 채팅에서 바로 검색됩니다.";
    }
    return "";
  })();

  const lastCheckedClock = formatClockTime(syncQuery.dataUpdatedAt);
  const displayedItems = knowledgeOk ? (effectiveData?.items ?? []) : [];

  const pausedNotice =
    knowledgeOk && params.page > 1 && autoPoll
      ? `${params.page}페이지 조회 중 · 자동 갱신 일시정지`
      : "";

  return (
    <section className="flex-1 overflow-y-auto" aria-label="동기화 상태">
      <div className="px-7 pt-8 pb-12 max-w-[1000px] w-full mx-auto flex flex-col gap-6 max-md:px-3.5 max-md:pt-5 max-md:pb-8">
        {/* Hero */}
        <div className="flex items-start justify-between gap-4 flex-wrap">
          <div className="flex flex-col gap-1.5 min-w-0">
            <div className="inline-flex items-center gap-1.5 text-xs text-ink-subtle">
              <span className={readyState.dotClass} aria-hidden="true" />
              <span>{readyState.summary}</span>
              {lastCheckedClock ? (
                <span>
                  · 마지막 확인 <span className="num-tabular">{lastCheckedClock}</span>
                </span>
              ) : null}
            </div>
            <h2 className="m-0 text-xl font-semibold tracking-tight text-ink leading-snug">
              {headline}
            </h2>
            {subcopy ? (
              <p className="m-0 text-[13px] text-ink-subtle max-w-[62ch]">{subcopy}</p>
            ) : null}
          </div>

          <div className="inline-flex items-center gap-2.5 flex-wrap flex-none pt-1">
            <label className="inline-flex items-center gap-1.5 text-xs font-medium text-ink-muted cursor-pointer whitespace-nowrap">
              <input
                type="checkbox"
                checked={autoPoll}
                onChange={(e) => setAutoPoll(e.target.checked)}
                className="w-3.5 h-3.5 m-0 cursor-pointer"
              />
              <span>자동 갱신 ({POLL_INTERVAL_MS / 1000}초)</span>
            </label>
            <Button
              variant="secondary"
              size="xs"
              disabled={manualRefreshing}
              onClick={() => void handleManualRefresh()}
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>새로고침</span>
            </Button>
          </div>
        </div>

        {/* Degraded / Error Banner */}
        {isFetchHardError ? (
          <StatusBanner
            tone="error"
            message={`동기화 상태를 불러오지 못했습니다 (${toErrorMessage(syncQuery.error)}).`}
            actions={[{ label: "다시 시도", onClick: () => void handleManualRefresh() }]}
          />
        ) : effectiveData && !knowledgeOk ? (
          <StatusBanner
            tone="warn"
            message="현재 대기 건수만 확인할 수 있습니다."
            actions={[{ label: "다시 확인", onClick: () => void handleManualRefresh() }]}
          />
        ) : null}

        {/* Unified 4-Column Metric Strip */}
        <div
          role="region"
          aria-label="검색 반영 요약"
          className="grid grid-cols-4 border border-line rounded-xl bg-surface overflow-hidden max-md:grid-cols-2"
        >
          <button
            type="button"
            onClick={() => setParams({ status: "all", page: 1 })}
            className="border-0 border-r border-line-subtle bg-transparent px-5 py-4 text-left flex flex-col justify-start gap-1 cursor-pointer transition-colors hover:bg-recessed max-md:border-b"
          >
            <span className="text-xs font-medium text-ink-subtle">검색 반영 완료</span>
            <span
              className={cn(
                "num-tabular text-[28px] leading-tight tracking-tight",
                !knowledgeOk || servingActive === 0
                  ? "text-ink-zero font-medium"
                  : "text-ink font-bold",
              )}
            >
              {knowledgeOk ? servingActive : "-"}
            </span>
          </button>

          <div className="border-r border-line-subtle px-5 py-4 flex flex-col justify-start gap-1 max-md:border-r-0 max-md:border-b">
            <span className="text-xs font-medium text-ink-subtle">반영 대기</span>
            <span
              className={cn(
                "num-tabular text-[28px] leading-tight tracking-tight",
                !effectiveData || queued === 0
                  ? "text-ink-zero font-medium"
                  : "text-warn-text font-bold",
              )}
            >
              {effectiveData ? queued : "-"}
            </span>
            {queued > 0 ? (
              <span className="text-xs text-ink-faint">
                대기 {pending} · 전송 중 {publishing}
              </span>
            ) : null}
          </div>

          <button
            type="button"
            onClick={() => setParams({ status: "issues", page: 1 })}
            className="border-0 border-r border-line-subtle bg-transparent px-5 py-4 text-left flex flex-col justify-start gap-1 cursor-pointer transition-colors hover:bg-recessed"
          >
            <span className="text-xs font-medium text-ink-subtle">반영 실패</span>
            <span
              className={cn(
                "num-tabular text-[28px] leading-tight tracking-tight",
                !knowledgeOk || failed === 0
                  ? "text-ink-zero font-medium"
                  : "text-warn-text font-bold",
              )}
            >
              {knowledgeOk ? failed : "-"}
            </span>
            <span className="text-xs text-ink-faint">잠시 후 자동 재시도</span>
          </button>

          <button
            type="button"
            onClick={() => setParams({ status: "issues", page: 1 })}
            className="border-0 bg-transparent px-5 py-4 text-left flex flex-col justify-start gap-1 cursor-pointer transition-colors hover:bg-recessed"
          >
            <span className="text-xs font-medium text-ink-subtle">반영 중단</span>
            <span
              className={cn(
                "num-tabular text-[28px] leading-tight tracking-tight",
                !effectiveData || totalDlq === 0
                  ? "text-ink-zero font-medium"
                  : "text-danger-text font-bold",
              )}
            >
              {effectiveData ? totalDlq : "-"}
            </span>
            <span className="text-xs text-ink-faint">다시 저장 필요</span>
          </button>
        </div>

        {/* Actionable Sync History Ledger */}
        <div className="flex flex-col">
          <div className="flex items-end justify-between gap-3 flex-wrap border-b border-line">
            <HairlineTabs
              ariaLabel="반영 내역 필터"
              value={params.status}
              onChange={(nextStatus) => setParams({ status: nextStatus, page: 1 })}
              options={[
                { value: "all", label: "전체", count: totalAllCount },
                {
                  value: "issues",
                  label: "실패·중단",
                  count: totalIssueTabCount,
                  dotTone: totalIssueTabCount > 0 ? "warn" : null,
                },
              ]}
            />
            <div className="pb-1.5">
              <label htmlFor="sync-limit-select" className="sr-only">
                조회 건수
              </label>
              <Select
                id="sync-limit-select"
                compact
                aria-label="조회 건수"
                value={String(params.size)}
                onChange={(e) =>
                  setParams({
                    size: Number(e.target.value) as SyncListParams["size"],
                    page: 1,
                  })
                }
              >
                {PAGE_SIZES.map((sz) => (
                  <option key={sz} value={sz}>
                    최근 {sz}건
                  </option>
                ))}
              </Select>
            </div>
          </div>

          <div
            tabIndex={0}
            role="region"
            aria-label="최근 문서 반영 내역"
            data-stale={String(isFetchHardError && Boolean(effectiveData))}
            className="sync-table-wrap"
          >
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>문서</TableHead>
                  <TableHead className="min-w-20">작업</TableHead>
                  <TableHead className="min-w-28">상태</TableHead>
                  <TableHead className="min-w-26">상세</TableHead>
                  <TableHead>반영 시각</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {syncQuery.isPending && !effectiveData ? (
                  <tr>
                    <td colSpan={5} className="py-6">
                      <div className="flex flex-col gap-3">
                        <Skeleton className="h-6 w-full" />
                        <Skeleton className="h-6 w-full" />
                        <Skeleton className="h-6 w-3/4" />
                      </div>
                    </td>
                  </tr>
                ) : isFetchHardError && !effectiveData ? (
                  <TableMessageRow
                    colSpan={5}
                    tone="error"
                    message={`조회 실패: ${toErrorMessage(syncQuery.error)}`}
                    action={
                      <Button
                        variant="secondary"
                        size="xs"
                        onClick={() => void handleManualRefresh()}
                      >
                        다시 시도
                      </Button>
                    }
                  />
                ) : effectiveData && !knowledgeOk ? (
                  <TableMessageRow
                    colSpan={5}
                    message="연결이 복구되면 반영 내역이 표시됩니다."
                  />
                ) : displayedItems.length === 0 ? (
                  <TableMessageRow
                    colSpan={5}
                    message={
                      params.status === "issues"
                        ? "실패하거나 중단된 문서가 없습니다."
                        : "반영 내역이 없습니다."
                    }
                  />
                ) : (
                  displayedItems.map((row) => {
                    const rowState = formatSyncRowState(row);
                    const attemptOpRank = Number(row.last_attempt_op_rank ?? 0);
                    const attemptVersion = Number(row.last_attempt_version ?? 0);
                    const isDeleteAttempt = attemptOpRank === OP_RANK_DELETE;
                    const isServingDeleted =
                      String(row.serving_status || "").toUpperCase() === "DELETED";

                    const sourceType = String(row.source_type || "");
                    const sourceKey = String(row.source_key || "");
                    const typeLabel = sourceType === "POLICY_DOC" ? "규정" : "게시글";
                    const displayKey =
                      sourceType === "BOARD_POST" && sourceKey.length > 8
                        ? sourceKey.slice(0, 8)
                        : sourceKey;

                    const matchedTitle =
                      String(row.title ?? "").trim() ||
                      (sourceType === "POLICY_DOC"
                        ? titleLookup.policyTitles.get(sourceKey) ?? ""
                        : titleLookup.postTitles.get(sourceKey) ?? "");

                    const docHref =
                      sourceType === "POLICY_DOC"
                        ? `/policies/doc/${encodeURIComponent(sourceKey)}`
                        : `/posts/${encodeURIComponent(sourceKey)}`;

                    const canOpenDocument =
                      !isServingDeleted && (rowState.isIssue || Boolean(matchedTitle));
                    const retries = Number(row.retry_count ?? 0);

                    return (
                      <TableRow
                        key={`${sourceType}:${sourceKey}`}
                        className={rowState.isIssue ? "sync-row-failed" : undefined}
                      >
                        <TableCell>
                          <div className="flex flex-col gap-0.5 text-left">
                            <span className="font-medium text-ink">
                              {matchedTitle || `${typeLabel} ${displayKey}`}
                            </span>
                            <span
                              title={sourceKey}
                              className="text-xs num-tabular text-ink-faint"
                            >
                              {typeLabel} · {displayKey}
                            </span>
                          </div>
                        </TableCell>

                        <TableCell
                          mobileLabel="작업"
                          className="whitespace-nowrap text-ink-muted"
                        >
                          {sourceType === "POLICY_DOC"
                            ? isDeleteAttempt
                              ? `v${attemptVersion} 비활성화`
                              : `v${attemptVersion} 반영`
                            : isDeleteAttempt
                              ? `v${attemptVersion} 삭제`
                              : `v${attemptVersion} 반영`}
                        </TableCell>

                        <TableCell mobileLabel="상태">
                          <span className="inline-flex items-center gap-1.5 text-[13px] text-ink-secondary whitespace-nowrap">
                            <span
                              aria-hidden="true"
                              className={cn(
                                "dot",
                                rowState.tone === "danger"
                                  ? "dot-danger"
                                  : rowState.tone === "warn"
                                    ? "dot-warn"
                                    : "dot-ok",
                              )}
                            />
                            <span>{rowState.label}</span>
                          </span>
                        </TableCell>

                        <TableCell mobileLabel="상세">
                          <div className="inline-flex items-center justify-center gap-2 flex-wrap">
                            {row.last_error_code ? (
                              <span
                                title={row.last_error_code}
                                className="text-[13px] text-danger-text font-medium"
                              >
                                {retries > 0
                                  ? `${formatSyncErrorLabel(row.last_error_code)} (재시도 ${retries}회)`
                                  : formatSyncErrorLabel(row.last_error_code)}
                              </span>
                            ) : null}

                            {canOpenDocument ? (
                              <GuardedLink
                                href={docHref}
                                className={cn(
                                  "inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-xs font-medium no-underline whitespace-nowrap border transition-colors",
                                  rowState.isIssue
                                    ? "border-line bg-surface text-ink hover:bg-subtle hover:border-line-strong"
                                    : "border-transparent text-ink-muted hover:bg-subtle hover:border-line hover:text-ink",
                                )}
                              >
                                <span>문서 열기</span>
                                <ArrowUpRight className="h-3 w-3" aria-hidden="true" />
                              </GuardedLink>
                            ) : !row.last_error_code ? (
                              <span className="text-ink-subtle">-</span>
                            ) : null}
                          </div>
                        </TableCell>

                        <TableCell
                          mobileLabel="반영 시각"
                          className="num-tabular text-xs whitespace-nowrap text-ink-subtle"
                        >
                          {formatDateTimeMin(row.updated_at)}
                        </TableCell>
                      </TableRow>
                    );
                  })
                )}
              </TableBody>
            </Table>
          </div>

          {knowledgeOk && effectiveData ? (
            <PaginationBar
              ariaLabel="동기화 내역 페이지 이동"
              page={effectiveData.page}
              totalItems={effectiveData.total_items}
              totalPages={effectiveData.total_pages}
              hasPrev={effectiveData.has_prev}
              hasNext={effectiveData.has_next}
              pausedNotice={pausedNotice}
              onGoPage={(nextPage) => setParams({ page: nextPage })}
              onGoFirst={() => setParams({ page: 1 })}
              className="px-0"
            />
          ) : null}
        </div>

        {/* Collapsible Technical System Details */}
        <details className="system-details border-t border-line-subtle pt-3.5">
          <summary className="text-xs font-medium text-ink-subtle cursor-pointer list-none inline-flex items-center gap-1.5 hover:text-ink">
            <ChevronRight className="h-3 w-3 chevron" aria-hidden="true" />
            <span>시스템 세부 상태</span>
          </summary>
          <div className="mt-3 grid grid-cols-3 gap-3 max-md:grid-cols-1">
            <div className="border border-line rounded-lg bg-recessed px-3.5 py-3 flex flex-col gap-1.5">
              <span className="text-xs font-semibold text-ink-secondary">
                API · DB 준비 상태 (/ready)
              </span>
              <span className="font-mono text-xs text-ink-subtle leading-normal">
                {readyState.raw}
              </span>
            </div>
            <div className="border border-line rounded-lg bg-recessed px-3.5 py-3 flex flex-col gap-1.5">
              <span className="text-xs font-semibold text-ink-secondary">
                Ops Outbox 대기열
              </span>
              <span className="font-mono text-xs text-ink-subtle leading-normal">
                {effectiveData
                  ? `PENDING ${pending} · PUBLISHING ${publishing} · DEAD_LETTER ${outboxDlq}`
                  : "-"}
              </span>
            </div>
            <div className="border border-line rounded-lg bg-recessed px-3.5 py-3 flex flex-col gap-1.5">
              <span className="text-xs font-semibold text-ink-secondary">
                RAG Worker 집계
              </span>
              <span className="font-mono text-xs text-ink-subtle leading-normal">
                {!effectiveData
                  ? "-"
                  : knowledgeOk
                    ? `serving: ACTIVE ${servingActive} · DELETED ${servingDeleted} · NONE ${servingNone} | worker: SYNCED ${synced} · FAILED ${failed} · DEAD_LETTER ${workerDlq}`
                    : `knowledge_status: ${effectiveData.knowledge_status}`}
              </span>
            </div>
          </div>
        </details>
      </div>
    </section>
  );
}
