"use client";

import * as React from "react";
import { useSelectedLayoutSegments } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { Plus, Search } from "lucide-react";
import { PaginationBar } from "@/components/patterns/pagination-bar";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBanner } from "@/components/ui/status-banner";
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableMessageRow,
  TableRow,
} from "@/components/ui/table";
import { useClampListPage, useUrlListParams } from "@/hooks/use-url-list-params";
import { policiesListQueryOptions } from "@/lib/api/queries";
import { formatIsoDate } from "@/lib/config";
import { toErrorMessage } from "@/lib/errors";
import {
  PAGE_SIZES,
  type PoliciesListParams,
  policiesListParamsSchema,
} from "@/lib/schemas/url-params";
import { useConsoleSession } from "@/providers/console-session-provider";
import { useGuardedRouter } from "@/providers/navigation-guard-provider";
import { POLICIES_OPERATOR_TOOLTIP } from "@/features/policies/policy-errors";

const POLICIES_DEFAULT_PARAMS: PoliciesListParams = {
  page: 1,
  size: 20,
};

export function PoliciesListPane() {
  const segments = useSelectedLayoutSegments();
  const guardedRouter = useGuardedRouter();
  const { isOperator, setTopbarCount } = useConsoleSession();

  const { params, setParams, buildHref } = useUrlListParams({
    schema: policiesListParamsSchema,
    defaults: POLICIES_DEFAULT_PARAMS,
  });

  const [localSearch, setLocalSearch] = React.useState("");
  const [warnBanner, setWarnBanner] = React.useState("");

  const policiesQuery = useQuery(policiesListQueryOptions(params));
  useClampListPage(
    policiesQuery.isPlaceholderData ? undefined : policiesQuery.data?.total_pages,
    params.page,
    setParams,
  );

  React.useEffect(() => {
    if (policiesQuery.data) {
      setTopbarCount(policiesQuery.data.total_items);
    }
    return () => setTopbarCount(null);
  }, [policiesQuery.data, setTopbarCount]);

  const selectedDocCode = React.useMemo(() => {
    if (segments[0] !== "doc" || !segments[1]) {
      return null;
    }
    try {
      return decodeURIComponent(segments[1]);
    } catch {
      return segments[1];
    }
  }, [segments]);

  const items = React.useMemo(
    () => policiesQuery.data?.items ?? [],
    [policiesQuery.data?.items],
  );
  const filteredRows = React.useMemo(() => {
    const q = localSearch.trim().toLowerCase();
    if (!q) return items;
    return items.filter(
      (p) =>
        p.doc_code.toLowerCase().includes(q) || p.title.toLowerCase().includes(q),
    );
  }, [items, localSearch]);

  const handleOpenCreate = () => {
    if (!isOperator) {
      setWarnBanner(POLICIES_OPERATOR_TOOLTIP);
      return;
    }
    setWarnBanner("");
    void guardedRouter.push(buildHref("/policies/new"));
  };

  return (
    <>
      <div className="pane-toolbar">
        <div className="inline-flex items-center gap-3 min-w-0" />

        <div className="inline-flex items-center gap-1.5 flex-none max-md:w-full">
          <div className="relative inline-flex items-center w-46 max-w-56 flex-1 min-w-0">
            <Search
              className="h-3.5 w-3.5 text-ink-faint absolute left-2.5 pointer-events-none"
              aria-hidden="true"
            />
            <label htmlFor="policies-search-input" className="sr-only">
              현재 페이지 내 규정 검색
            </label>
            <Input
              id="policies-search-input"
              type="search"
              value={localSearch}
              onChange={(e) => setLocalSearch(e.target.value)}
              placeholder="현재 페이지 검색"
              autoComplete="off"
              className="h-[30px] pl-7 pr-2.5 text-xs rounded-md"
            />
          </div>

          <label htmlFor="policies-limit-select" className="sr-only">
            페이지당 건수
          </label>
          <Select
            id="policies-limit-select"
            compact
            aria-label="페이지당 건수"
            value={String(params.size)}
            onChange={(e) =>
              setParams({
                size: Number(e.target.value) as PoliciesListParams["size"],
                page: 1,
              })
            }
          >
            {PAGE_SIZES.map((sz) => (
              <option key={sz} value={sz}>
                {sz}건
              </option>
            ))}
          </Select>

          <Button
            variant="secondary"
            size="xs"
            disabled={!isOperator}
            title={isOperator ? undefined : POLICIES_OPERATOR_TOOLTIP}
            onClick={handleOpenCreate}
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>신규 규정</span>
          </Button>
        </div>
      </div>

      {warnBanner || policiesQuery.isError ? (
        <div className="px-5 pt-3 flex-none max-lg:px-3.5">
          {policiesQuery.isError ? (
            <StatusBanner
              tone="error"
              message={`사내 규정 목록을 불러오지 못했습니다: ${toErrorMessage(policiesQuery.error)}`}
              actions={[
                { label: "다시 시도", onClick: () => void policiesQuery.refetch() },
              ]}
            />
          ) : (
            <StatusBanner
              tone="warn"
              message={warnBanner}
              onDismiss={() => setWarnBanner("")}
            />
          )}
        </div>
      ) : null}

      <TableContainer ariaLabel="활성 사내 규정 목록">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="min-w-32">문서 코드</TableHead>
              <TableHead>규정명</TableHead>
              <TableHead className="min-w-16">버전</TableHead>
              <TableHead>시행일</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {policiesQuery.isPending ? (
              <tr>
                <td colSpan={4} className="py-6 px-5">
                  <div className="flex flex-col gap-3">
                    <Skeleton className="h-6 w-full" />
                    <Skeleton className="h-6 w-full" />
                    <Skeleton className="h-6 w-3/4" />
                  </div>
                </td>
              </tr>
            ) : policiesQuery.isError ? (
              <TableMessageRow
                colSpan={4}
                tone="error"
                message="목록을 불러오지 못했습니다."
                action={
                  <Button
                    variant="secondary"
                    size="xs"
                    onClick={() => void policiesQuery.refetch()}
                  >
                    다시 시도
                  </Button>
                }
              />
            ) : filteredRows.length === 0 ? (
              <TableMessageRow
                colSpan={4}
                message={
                  localSearch.trim()
                    ? `현재 페이지에서 '${localSearch.trim()}' 검색 결과가 없습니다.`
                    : "등록된 사내 규정이 없습니다."
                }
                action={
                  localSearch.trim() ? (
                    <Button
                      variant="secondary"
                      size="xs"
                      onClick={() => setLocalSearch("")}
                    >
                      검색어 지우기
                    </Button>
                  ) : undefined
                }
              />
            ) : (
              filteredRows.map((policy) => {
                const isSelected = selectedDocCode === policy.doc_code;
                return (
                  <TableRow
                    key={policy.doc_code}
                    selected={isSelected}
                    clickable
                    onClick={() =>
                      void guardedRouter.push(
                        buildHref(`/policies/doc/${encodeURIComponent(policy.doc_code)}`),
                      )
                    }
                  >
                    <TableCell className="text-xs font-medium num-tabular whitespace-nowrap text-ink">
                      {policy.doc_code}
                    </TableCell>
                    <TableCell className="cell-title">
                      {policy.title || "(규정명 없음)"}
                    </TableCell>
                    <TableCell
                      mobileLabel="버전"
                      className="num-tabular text-xs whitespace-nowrap text-ink-muted"
                    >
                      v{policy.version}
                    </TableCell>
                    <TableCell
                      mobileLabel="시행일"
                      className="num-tabular text-xs whitespace-nowrap text-ink-subtle"
                    >
                      {formatIsoDate(policy.effective_date)}
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <PaginationBar
        ariaLabel="사내 규정 페이지 이동"
        page={policiesQuery.data?.page ?? params.page}
        totalItems={policiesQuery.data?.total_items ?? 0}
        totalPages={policiesQuery.data?.total_pages ?? 0}
        hasPrev={policiesQuery.data?.has_prev ?? false}
        hasNext={policiesQuery.data?.has_next ?? false}
        onGoPage={(nextPage) => setParams({ page: nextPage })}
      />
    </>
  );
}
