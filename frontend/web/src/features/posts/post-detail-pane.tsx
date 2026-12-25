"use client";

import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { DetailPaneHeader } from "@/components/patterns/detail-pane-chrome";
import { DocumentArticle } from "@/components/patterns/document-article";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBanner, type BannerAction, type BannerTone } from "@/components/ui/status-banner";
import { useUrlListParams } from "@/hooks/use-url-list-params";
import { deletePost } from "@/lib/api/client";
import { postDetailQueryOptions, queryKeys } from "@/lib/api/queries";
import {
  formatIsoDate,
  formatPostCategoryLabel,
  isValidUuid,
  shortPostCode,
} from "@/lib/config";
import { isApiProblemError, toErrorMessage } from "@/lib/errors";
import { type PostsListParams, postsListParamsSchema } from "@/lib/schemas/url-params";
import { useConfirmDialog } from "@/providers/confirm-dialog-provider";
import { useConsoleSession } from "@/providers/console-session-provider";
import { useGuardedRouter } from "@/providers/navigation-guard-provider";
import {
  POSTS_OPERATOR_TOOLTIP,
  formatPostWriteError,
} from "@/features/posts/post-errors";

const POSTS_DEFAULT_PARAMS: PostsListParams = {
  category: "",
  page: 1,
  size: 20,
};

export function PostDetailPane({ postId }: { postId: string }) {
  const queryClient = useQueryClient();
  const guardedRouter = useGuardedRouter();
  const { openConfirmDialog } = useConfirmDialog();
  const { currentUser, activeUserKey, isOperator } = useConsoleSession();

  const { buildHref } = useUrlListParams({
    schema: postsListParamsSchema,
    defaults: POSTS_DEFAULT_PARAMS,
  });

  const validId = isValidUuid(postId);
  const postQuery = useQuery(postDetailQueryOptions(postId, validId));
  const [banner, setBanner] = React.useState<{
    tone: BannerTone;
    message: string;
    actions?: BannerAction[];
  } | null>(null);

  const handleClose = () => {
    void guardedRouter.push(buildHref("/posts"));
  };

  const handleDelete = async () => {
    const post = postQuery.data;
    if (!post) return;
    if (!isOperator) {
      setBanner({ tone: "warn", message: POSTS_OPERATOR_TOOLTIP });
      return;
    }
    const actorLabel = currentUser
      ? `${currentUser.display_name} (${currentUser.user_key})`
      : activeUserKey || "현재 계정";

    const { confirmed, result } = await openConfirmDialog<{ ok: boolean; error?: unknown }>({
      title: "게시글 삭제",
      message: `"${post.title}" 게시글을 삭제할까요?`,
      sub: `실행 계정: ${actorLabel} · 삭제하면 AI 검색에서도 제외됩니다.`,
      confirmLabel: "삭제",
      tone: "danger",
      onConfirm: async () => {
        try {
          await deletePost(post.id);
          return { ok: true };
        } catch (err) {
          return { ok: false, error: err };
        }
      },
    });

    if (!confirmed || !result) return;
    if (!result.ok) {
      setBanner({
        tone: "error",
        message: `게시글 삭제 실패: ${formatPostWriteError(result.error)}`,
      });
      return;
    }

    queryClient.removeQueries({ queryKey: queryKeys.posts.detail(post.id) });
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.posts.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.sync.all }),
    ]);
    void guardedRouter.push(buildHref("/posts"));
  };

  const post = postQuery.data;
  const isMissingPost =
    !validId || (postQuery.isError && isApiProblemError(postQuery.error) && postQuery.error.isNotFound());

  return (
    <>
      <DetailPaneHeader
        closeLabel="게시글 상세 닫기"
        onClose={handleClose}
        toolbarStart={
          post ? (
            <Badge tone="pill" title={post.id} className="num-tabular">
              {formatPostCategoryLabel(post.category)} · {shortPostCode(post.id)}
            </Badge>
          ) : null
        }
        toolbarActions={
          post ? (
            <>
              <Button
                variant="secondary"
                size="xs"
                disabled={!isOperator}
                title={isOperator ? undefined : POSTS_OPERATOR_TOOLTIP}
                onClick={() => void guardedRouter.push(buildHref(`/posts/${post.id}/edit`))}
              >
                편집
              </Button>
              <Button
                variant="danger-outline"
                size="xs"
                disabled={!isOperator}
                title={isOperator ? undefined : POSTS_OPERATOR_TOOLTIP}
                onClick={() => void handleDelete()}
              >
                삭제
              </Button>
            </>
          ) : null
        }
      />

      {banner ? (
        <div className="px-5 pt-3 flex-none max-lg:px-3.5">
          <StatusBanner
            tone={banner.tone}
            message={banner.message}
            actions={banner.actions}
            onDismiss={() => setBanner(null)}
          />
        </div>
      ) : null}

      <div className="flex-1 min-h-0 overflow-y-auto px-6 pt-6 pb-8 flex flex-col gap-4 max-lg:px-3.5">
        {isMissingPost ? (
          <StatusBanner
            tone="warn"
            message={
              !validId
                ? `올바른 게시글 ID 형식이 아닙니다. (${shortPostCode(postId)})`
                : `"${shortPostCode(postId)}" 게시글을 찾을 수 없습니다. 이미 삭제된 글일 수 있습니다.`
            }
            actions={[
              {
                label: "목록으로 돌아가기",
                onClick: handleClose,
              },
            ]}
          />
        ) : postQuery.isPending ? (
          <div className="flex flex-col gap-4">
            <Skeleton className="h-7 w-2/3" />
            <Skeleton className="h-4 w-48" />
            <Skeleton className="h-32 w-full" />
          </div>
        ) : postQuery.isError ? (
          <StatusBanner
            tone="error"
            message={`게시글을 불러오지 못했습니다: ${toErrorMessage(postQuery.error)}`}
            actions={[
              { label: "다시 시도", onClick: () => void postQuery.refetch() },
            ]}
          />
        ) : post ? (
          <DocumentArticle
            title={post.title || "(제목 없음)"}
            meta={`${formatPostCategoryLabel(post.category)} · ${post.department_name || post.dept_code || "-"} · ${formatIsoDate(post.updated_at)} 수정`}
            markdown={post.content || ""}
          />
        ) : null}
      </div>
    </>
  );
}
