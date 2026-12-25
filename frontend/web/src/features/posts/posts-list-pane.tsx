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
import { HairlineTabs } from "@/components/ui/tabs";
import { useClampListPage, useUrlListParams } from "@/hooks/use-url-list-params";
import { postsListQueryOptions } from "@/lib/api/queries";
import { formatIsoDate, formatPostCategoryLabel } from "@/lib/config";
import { toErrorMessage } from "@/lib/errors";
import {
  PAGE_SIZES,
  type PostsListParams,
  postsListParamsSchema,
} from "@/lib/schemas/url-params";
import { useConsoleSession } from "@/providers/console-session-provider";
import { useGuardedRouter } from "@/providers/navigation-guard-provider";
import { POSTS_OPERATOR_TOOLTIP } from "@/features/posts/post-errors";

const POSTS_DEFAULT_PARAMS: PostsListParams = {
  category: "",
  page: 1,
  size: 20,
};

const CATEGORY_TABS = [
  { value: "", label: "전체" },
  { value: "NOTICE", label: "공지" },
  { value: "QNA", label: "Q&A" },
  { value: "OPS", label: "운영" },
] as const;

export function PostsListPane() {
  const segments = useSelectedLayoutSegments();
  const guardedRouter = useGuardedRouter();
  const { isOperator, setTopbarCount } = useConsoleSession();

  const { params, setParams, buildHref } = useUrlListParams({
    schema: postsListParamsSchema,
    defaults: POSTS_DEFAULT_PARAMS,
  });

  const [localSearch, setLocalSearch] = React.useState("");
  const [warnBanner, setWarnBanner] = React.useState("");

  const postsQuery = useQuery(postsListQueryOptions(params));
  useClampListPage(
    postsQuery.isPlaceholderData ? undefined : postsQuery.data?.total_pages,
    params.page,
    setParams,
  );

  React.useEffect(() => {
    if (postsQuery.data) {
      setTopbarCount(postsQuery.data.total_items);
    }
    return () => setTopbarCount(null);
  }, [postsQuery.data, setTopbarCount]);

  const selectedPostId =
    segments.length > 0 && segments[0] !== "new" ? segments[0] : null;

  const items = React.useMemo(() => postsQuery.data?.items ?? [], [postsQuery.data?.items]);
  const filteredRows = React.useMemo(() => {
    const q = localSearch.trim().toLowerCase();
    if (!q) return items;
    return items.filter((p) => {
      return (
        p.title.toLowerCase().includes(q) ||
        (p.department_name || "").toLowerCase().includes(q) ||
        (p.dept_code || "").toLowerCase().includes(q) ||
        p.id.toLowerCase().includes(q)
      );
    });
  }, [items, localSearch]);

  const handleOpenCreate = () => {
    if (!isOperator) {
      setWarnBanner(POSTS_OPERATOR_TOOLTIP);
      return;
    }
    setWarnBanner("");
    void guardedRouter.push(buildHref("/posts/new"));
  };

  return (
    <>
      <div className="pane-toolbar">
        <div className="inline-flex items-stretch self-stretch gap-3 min-w-0">
          <HairlineTabs
            ariaLabel="분류 필터"
            options={CATEGORY_TABS}
            value={params.category}
            onChange={(nextCat) => setParams({ category: nextCat, page: 1 })}
          />
        </div>

        <div className="inline-flex items-center gap-1.5 flex-none max-md:w-full">
          <div className="relative inline-flex items-center w-46 max-w-56 flex-1 min-w-0">
            <Search
              className="h-3.5 w-3.5 text-ink-faint absolute left-2.5 pointer-events-none"
              aria-hidden="true"
            />
            <label htmlFor="posts-search-input" className="sr-only">
              현재 페이지 내 게시글 검색
            </label>
            <Input
              id="posts-search-input"
              type="search"
              value={localSearch}
              onChange={(e) => setLocalSearch(e.target.value)}
              placeholder="현재 페이지 검색"
              autoComplete="off"
              className="h-[30px] pl-7 pr-2.5 text-xs rounded-md"
            />
          </div>

          <label htmlFor="posts-limit-select" className="sr-only">
            페이지당 건수
          </label>
          <Select
            id="posts-limit-select"
            compact
            aria-label="페이지당 건수"
            value={String(params.size)}
            onChange={(e) =>
              setParams({
                size: Number(e.target.value) as PostsListParams["size"],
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
            title={isOperator ? undefined : POSTS_OPERATOR_TOOLTIP}
            onClick={handleOpenCreate}
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>새 글</span>
          </Button>
        </div>
      </div>

      {warnBanner || postsQuery.isError ? (
        <div className="px-5 pt-3 flex-none max-lg:px-3.5">
          {postsQuery.isError ? (
            <StatusBanner
              tone="error"
              message={`게시글 목록을 불러오지 못했습니다: ${toErrorMessage(postsQuery.error)}`}
              actions={[
                { label: "다시 시도", onClick: () => void postsQuery.refetch() },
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

      <TableContainer ariaLabel="게시글 목록">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>제목</TableHead>
              <TableHead className="min-w-19">분류</TableHead>
              <TableHead className="min-w-22">부서</TableHead>
              <TableHead className="min-w-24">수정일</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {postsQuery.isPending ? (
              <tr>
                <td colSpan={4} className="py-6 px-5">
                  <div className="flex flex-col gap-3">
                    <Skeleton className="h-6 w-full" />
                    <Skeleton className="h-6 w-full" />
                    <Skeleton className="h-6 w-3/4" />
                  </div>
                </td>
              </tr>
            ) : postsQuery.isError ? (
              <TableMessageRow
                colSpan={4}
                tone="error"
                message="목록을 불러오지 못했습니다."
                action={
                  <Button
                    variant="secondary"
                    size="xs"
                    onClick={() => void postsQuery.refetch()}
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
                    : params.category
                      ? `${formatPostCategoryLabel(params.category)} 게시글이 없습니다.`
                      : "등록된 게시글이 없습니다."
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
              filteredRows.map((post) => {
                const isSelected = selectedPostId === post.id;
                return (
                  <TableRow
                    key={post.id}
                    selected={isSelected}
                    clickable
                    onClick={() =>
                      void guardedRouter.push(buildHref(`/posts/${post.id}`))
                    }
                  >
                    <TableCell className="cell-title">
                      {post.title || "(제목 없음)"}
                    </TableCell>
                    <TableCell mobileLabel="분류">
                      <span className="inline-flex items-center px-1.5 py-0.5 rounded bg-subtle text-ink-muted text-xs font-medium whitespace-nowrap">
                        {formatPostCategoryLabel(post.category)}
                      </span>
                    </TableCell>
                    <TableCell
                      mobileLabel="부서"
                      className="whitespace-nowrap text-ink-muted"
                    >
                      {post.department_name || post.dept_code || "-"}
                    </TableCell>
                    <TableCell
                      mobileLabel="수정일"
                      className="num-tabular text-xs whitespace-nowrap text-ink-subtle"
                    >
                      {formatIsoDate(post.updated_at)}
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <PaginationBar
        ariaLabel="게시글 페이지 이동"
        page={postsQuery.data?.page ?? params.page}
        totalItems={postsQuery.data?.total_items ?? 0}
        totalPages={postsQuery.data?.total_pages ?? 0}
        hasPrev={postsQuery.data?.has_prev ?? false}
        hasNext={postsQuery.data?.has_next ?? false}
        onGoPage={(nextPage) => setParams({ page: nextPage })}
      />
    </>
  );
}
