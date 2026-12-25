"use client";

import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { z } from "zod";
import {
  DetailPaneHeader,
  EditorFooter,
} from "@/components/patterns/detail-pane-chrome";
import { DocumentArticle } from "@/components/patterns/document-article";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBanner, type BannerAction, type BannerTone } from "@/components/ui/status-banner";
import { SegmentedSwitch } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { Button } from "@/components/ui/button";
import { useDraftPersistence } from "@/hooks/use-draft-persistence";
import { useUrlListParams } from "@/hooks/use-url-list-params";
import { useZodForm } from "@/hooks/use-zod-form";
import { createPost, deletePost, fetchPostById, updatePost } from "@/lib/api/client";
import type { PostResponse } from "@/lib/api/contracts";
import { postDetailQueryOptions, queryKeys } from "@/lib/api/queries";
import {
  DEFAULT_DEPT_CODE,
  MAX_PAYLOAD_BYTES,
  estimateEventEnvelopeBytes,
  formatPostCategoryLabel,
  isValidUuid,
  shortPostCode,
} from "@/lib/config";
import { isApiProblemError, toErrorMessage } from "@/lib/errors";
import { type PostFormValues, postFormSchema } from "@/lib/schemas/forms";
import { type PostsListParams, postsListParamsSchema } from "@/lib/schemas/url-params";
import {
  removeSessionStorage,
  useSessionStorageValue,
  writeSessionStorage,
} from "@/lib/storage";
import { useConfirmDialog } from "@/providers/confirm-dialog-provider";
import { useConsoleSession } from "@/providers/console-session-provider";
import {
  useGuardedRouter,
  useRegisterDirtyGuard,
} from "@/providers/navigation-guard-provider";
import {
  POSTS_OPERATOR_TOOLTIP,
  POST_CREATE_DRAFT_KEY,
  formatPostWriteError,
  postEditDraftKey,
} from "@/features/posts/post-errors";

const POSTS_DEFAULT_PARAMS: PostsListParams = {
  category: "",
  page: 1,
  size: 20,
};

const postDraftSchema = z.object({
  title: z.string(),
  category: z.enum(["NOTICE", "QNA", "OPS"]),
  dept_code: z.string(),
  content: z.string(),
});

const EDITOR_TABS = [
  { value: "write", label: "작성" },
  { value: "preview", label: "미리보기" },
] as const;

const POST_CATEGORIES: readonly { value: "NOTICE" | "QNA" | "OPS"; label: string }[] = [
  { value: "NOTICE", label: "공지" },
  { value: "QNA", label: "Q&A" },
  { value: "OPS", label: "운영" },
];

export interface PostEditorFormProps {
  mode: "create" | "edit";
  postId?: string;
}

export function PostEditorForm({ mode, postId }: PostEditorFormProps) {
  const validId = mode === "edit" && Boolean(postId) && isValidUuid(postId);
  const postQuery = useQuery(postDetailQueryOptions(postId ?? "", validId));

  if (mode === "edit") {
    if (!validId) {
      return <InvalidEditPostFallback postId={postId ?? ""} isInvalidFormat />;
    }
    if (postQuery.isPending) {
      return (
        <div className="flex-1 p-6 flex flex-col gap-4">
          <Skeleton className="h-8 w-56" />
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-48 w-full" />
        </div>
      );
    }
    if (postQuery.isError) {
      const notFound = isApiProblemError(postQuery.error) && postQuery.error.isNotFound();
      return (
        <InvalidEditPostFallback
          postId={postId ?? ""}
          isInvalidFormat={false}
          errorMessage={notFound ? undefined : toErrorMessage(postQuery.error)}
          onRetry={notFound ? undefined : () => void postQuery.refetch()}
        />
      );
    }
  }

  return (
    <PostEditorFormInner
      key={mode === "edit" ? `edit-${postQuery.data?.id ?? postId}` : "create"}
      mode={mode}
      post={mode === "edit" ? postQuery.data : undefined}
    />
  );
}

function InvalidEditPostFallback({
  postId,
  isInvalidFormat,
  errorMessage,
  onRetry,
}: {
  postId: string;
  isInvalidFormat: boolean;
  errorMessage?: string;
  onRetry?: () => void;
}) {
  const guardedRouter = useGuardedRouter();
  const { activeUserKey } = useConsoleSession();
  const { buildHref } = useUrlListParams({
    schema: postsListParamsSchema,
    defaults: POSTS_DEFAULT_PARAMS,
  });
  const editKey = !isInvalidFormat && postId ? postEditDraftKey(postId) : "__draft_none__";
  const rawStored = useSessionStorageValue(editKey);

  const recoverableDraft = React.useMemo(() => {
    if (isInvalidFormat || errorMessage || !rawStored.value) {
      return null;
    }
    try {
      const parsed = JSON.parse(rawStored.value) as {
        userKey?: string;
        data?: unknown;
      };
      if (parsed.userKey && activeUserKey && parsed.userKey !== activeUserKey) {
        return null;
      }
      const valid = postDraftSchema.safeParse(parsed.data);
      return valid.success ? valid.data : null;
    } catch {
      return null;
    }
  }, [isInvalidFormat, errorMessage, rawStored.value, activeUserKey]);

  const handleClose = () => void guardedRouter.push(buildHref("/posts"));

  const handleRecoverAsNew = () => {
    if (!recoverableDraft) return;
    writeSessionStorage(
      POST_CREATE_DRAFT_KEY,
      JSON.stringify({
        userKey: activeUserKey,
        baseVersion: null,
        updatedAt: new Date().toISOString(),
        data: recoverableDraft,
      }),
    );
    removeSessionStorage(editKey);
    void guardedRouter.push(buildHref("/posts/new"), { skipGuard: true });
  };

  return (
    <>
      <DetailPaneHeader closeLabel="게시글 편집 닫기" onClose={handleClose} />
      <div className="p-6 max-lg:px-3.5">
        <StatusBanner
          tone={errorMessage ? "error" : "warn"}
          message={
            errorMessage
              ? `게시글을 불러오지 못했습니다: ${errorMessage}`
              : isInvalidFormat
                ? `올바른 게시글 ID 형식이 아닙니다. (${shortPostCode(postId)})`
                : recoverableDraft
                  ? `"${shortPostCode(postId)}" 게시글이 삭제되었습니다. 저장된 편집 초안을 새 글로 옮겨 계속 작성할 수 있습니다.`
                  : `"${shortPostCode(postId)}" 게시글을 찾을 수 없습니다. 이미 삭제된 글일 수 있습니다.`
          }
          actions={[
            ...(onRetry ? [{ label: "다시 시도", onClick: onRetry }] : []),
            ...(recoverableDraft
              ? [{ label: "새 글로 전환", variant: "primary" as const, onClick: handleRecoverAsNew }]
              : []),
            { label: "목록으로 돌아가기", onClick: handleClose },
          ]}
        />
      </div>
    </>
  );
}

function PostEditorFormInner({
  mode,
  post,
}: {
  mode: "create" | "edit";
  post?: PostResponse;
}) {
  const queryClient = useQueryClient();
  const guardedRouter = useGuardedRouter();
  const { openConfirmDialog } = useConfirmDialog();
  const { currentUser, activeUserKey, isOperator, departments } = useConsoleSession();

  const { buildHref } = useUrlListParams({
    schema: postsListParamsSchema,
    defaults: POSTS_DEFAULT_PARAMS,
  });

  const defaultDeptCode = React.useMemo(() => {
    if (departments.some((d) => d.dept_code === DEFAULT_DEPT_CODE)) {
      return DEFAULT_DEPT_CODE;
    }
    return departments[0]?.dept_code ?? "";
  }, [departments]);

  const initialValue: PostFormValues = React.useMemo(
    () =>
      mode === "edit" && post
        ? {
            title: post.title || "",
            category: post.category || "NOTICE",
            dept_code: post.dept_code || defaultDeptCode,
            content: post.content || "",
          }
        : {
            title: "",
            category: "NOTICE",
            dept_code: defaultDeptCode,
            content: "",
          },
    [mode, post, defaultDeptCode],
  );

  const storageKey =
    mode === "edit" && post ? postEditDraftKey(post.id) : POST_CREATE_DRAFT_KEY;

  const {
    values,
    dirty,
    effectiveVersion,
    hasVersionConflict,
    updateValues,
    clearDraft,
    transferDraft,
  } = useDraftPersistence<PostFormValues>({
    storageKey,
    userKey: activeUserKey,
    serverVersion: mode === "edit" && post ? post.version : null,
    initialValue,
    dataSchema: postDraftSchema,
  });

  const [draftTab, setDraftTab] = React.useState<"write" | "preview">("write");
  const [submitting, setSubmitting] = React.useState(false);
  const [banner, setBanner] = React.useState<{
    tone: BannerTone;
    message: string;
    actions?: BannerAction[];
  } | null>(null);

  const form = useZodForm(postFormSchema, {
    onBeforeFocusField: () => setDraftTab("write"),
  });

  useRegisterDirtyGuard(`post-editor:${storageKey}`, {
    isDirty: dirty,
    title: "작성 중인 글이 있습니다",
    message: "저장하지 않고 이동하면 작성한 내용이 사라집니다.",
    confirmLabel: "버리고 이동",
    onDiscard: clearDraft,
  });

  const resolvedDeptCode = values.dept_code || (mode === "create" ? defaultDeptCode : "");
  const matchedDept = departments.find((d) => d.dept_code === resolvedDeptCode);

  const estimatedBytes = React.useMemo(
    () =>
      estimateEventEnvelopeBytes({
        sourceType: "BOARD_POST",
        title: values.title,
        body: values.content,
        deptCode: resolvedDeptCode || DEFAULT_DEPT_CODE,
        departmentName: matchedDept?.name || resolvedDeptCode || DEFAULT_DEPT_CODE,
        category: values.category,
        sourceKey: post?.id ?? "00000000-0000-7000-8000-000000000000",
        sourceVersion: effectiveVersion !== null ? effectiveVersion + 1 : 1,
      }),
    [
      values.title,
      values.content,
      values.category,
      resolvedDeptCode,
      matchedDept?.name,
      post?.id,
      effectiveVersion,
    ],
  );

  const handleLoadLatest = React.useCallback(async () => {
    if (!post) return;
    try {
      const latest = await fetchPostById(post.id);
      queryClient.setQueryData(queryKeys.posts.detail(post.id), latest);
      await queryClient.invalidateQueries({ queryKey: queryKeys.posts.all });
      clearDraft();
      form.clearAllErrors();
      setBanner(null);
    } catch {
      await queryClient.invalidateQueries({ queryKey: queryKeys.posts.all });
      clearDraft();
      void guardedRouter.push(buildHref("/posts"), { skipGuard: true });
    }
  }, [post, queryClient, clearDraft, form, guardedRouter, buildHref]);

  const handleClose = () => {
    void guardedRouter.push(buildHref("/posts"));
  };

  const handleCancel = () => {
    if (mode === "edit" && post) {
      void guardedRouter.push(buildHref(`/posts/${post.id}`));
    } else {
      void guardedRouter.push(buildHref("/posts"));
    }
  };

  const handleDeleteInEdit = async () => {
    if (mode !== "edit" || !post) return;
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
    clearDraft();
    queryClient.removeQueries({ queryKey: queryKeys.posts.detail(post.id) });
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.posts.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.sync.all }),
    ]);
    void guardedRouter.push(buildHref("/posts"), { skipGuard: true });
  };

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBanner(null);

    if (!isOperator) {
      setBanner({
        tone: "error",
        message:
          "현재 계정은 운영자(OPERATOR) 권한이 없어 저장할 수 없습니다. 우측 상단에서 운영자 계정으로 전환해 주세요.",
      });
      return;
    }

    const validated = form.validate({
      ...values,
      dept_code: resolvedDeptCode,
    });
    if (!validated.ok) {
      setBanner({ tone: "error", message: validated.firstMessage });
      return;
    }

    if (estimatedBytes > MAX_PAYLOAD_BYTES) {
      setBanner({
        tone: "error",
        message: "최대 용량(200 KiB)을 초과했습니다. 본문을 줄인 뒤 다시 저장해 주세요.",
      });
      return;
    }

    setSubmitting(true);
    try {
      let saved: PostResponse;
      if (mode === "edit" && post) {
        saved = await updatePost(post.id, {
          title: validated.data.title,
          content: validated.data.content,
          category: validated.data.category,
          dept_code: validated.data.dept_code,
          version: Number(effectiveVersion ?? post.version),
        });
      } else {
        saved = await createPost({
          title: validated.data.title,
          content: validated.data.content,
          category: validated.data.category,
          dept_code: validated.data.dept_code,
        });
      }

      clearDraft();
      queryClient.setQueryData(queryKeys.posts.detail(saved.id), saved);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.posts.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.sync.all }),
      ]);

      const nextHref =
        mode === "create"
          ? buildHref(`/posts/${saved.id}`, { page: 1 })
          : buildHref(`/posts/${saved.id}`);
      void guardedRouter.push(nextHref, { skipGuard: true });
    } catch (err) {
      if (isApiProblemError(err)) {
        if (err.status === 409) {
          setBanner({
            tone: "warn",
            message:
              "다른 사용자가 먼저 수정해 저장하지 못했습니다. 작성 중인 내용은 그대로 남아 있습니다.",
            actions: [
              {
                label: "최신 내용 불러오기",
                onClick: () => void handleLoadLatest(),
              },
            ],
          });
          return;
        }
        if (err.status === 404 && mode === "edit") {
          void queryClient.invalidateQueries({ queryKey: queryKeys.posts.all });
          setBanner({
            tone: "warn",
            message:
              "이 게시글은 이미 삭제되었습니다. 작성 중인 내용은 그대로 남아 있어 새 글로 등록할 수 있습니다.",
            actions: [
              {
                label: "새 글로 전환",
                onClick: () => {
                  transferDraft(POST_CREATE_DRAFT_KEY, null, {
                    ...values,
                    dept_code: resolvedDeptCode,
                  });
                  void guardedRouter.push(buildHref("/posts/new"), { skipGuard: true });
                },
              },
            ],
          });
          return;
        }
        form.applyApiProblemError(err, {
          invalid_department: {
            field: "dept_code",
            message: "유효하지 않거나 비활성화된 부서입니다. 활성 부서를 다시 선택해 주세요.",
          },
        });
      }
      setBanner({
        tone: "error",
        message: `게시글 저장 실패: ${formatPostWriteError(err)}`,
      });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <>
      <DetailPaneHeader
        closeLabel="게시글 편집 닫기"
        onClose={handleClose}
        toolbarStart={
          <>
            <SegmentedSwitch
              ariaLabel="편집기 보기 전환"
              options={EDITOR_TABS}
              value={draftTab}
              onChange={setDraftTab}
            />
            <span className="text-[13px] font-semibold text-ink whitespace-nowrap">
              {mode === "edit" && post
                ? `게시글 수정 · ${shortPostCode(post.id)}`
                : "새 게시글 작성"}
            </span>
          </>
        }
        toolbarActions={
          mode === "edit" && post ? (
            <Button
              variant="danger-outline"
              size="xs"
              disabled={!isOperator}
              title={isOperator ? undefined : POSTS_OPERATOR_TOOLTIP}
              onClick={() => void handleDeleteInEdit()}
            >
              삭제
            </Button>
          ) : null
        }
      />

      {!isOperator || hasVersionConflict || banner ? (
        <div className="px-5 pt-3 flex flex-col gap-2 flex-none max-lg:px-3.5">
          {!isOperator ? (
            <StatusBanner
              tone="warn"
              message="현재 계정은 운영자(OPERATOR) 권한이 없어 저장할 수 없습니다. 우측 상단에서 운영자 계정으로 전환해 주세요."
            />
          ) : null}
          {hasVersionConflict && post ? (
            <StatusBanner
              tone="warn"
              message={`복원된 초안(v${effectiveVersion}) 이후 서버 버전(v${post.version})이 갱신되었습니다. 충돌 없이 저장하려면 최신 내용을 불러온 뒤 다시 반영해 주세요.`}
              actions={[
                { label: "최신 내용 불러오기", onClick: () => void handleLoadLatest() },
              ]}
            />
          ) : null}
          {banner ? (
            <StatusBanner
              tone={banner.tone}
              message={banner.message}
              actions={banner.actions}
              onDismiss={() => setBanner(null)}
            />
          ) : null}
        </div>
      ) : null}

      <form onSubmit={handleSubmit} noValidate className="flex-1 min-h-0 flex flex-col">
        {draftTab === "write" ? (
          <div className="flex-1 min-h-0 overflow-y-auto px-6 py-5 flex flex-col gap-4 max-lg:px-3.5">
            <div className="flex flex-col gap-1.5">
              <label htmlFor="post-title-input" className="text-xs font-medium text-ink-subtle">
                제목
              </label>
              <Input
                ref={form.registerFieldRef("title")}
                id="post-title-input"
                name="title"
                type="text"
                maxLength={200}
                required
                value={values.title}
                aria-invalid={form.getAriaInvalid("title")}
                aria-describedby={form.getDescribedBy("title", "post-title-error")}
                onChange={(e) => {
                  form.clearFieldError("title");
                  updateValues((prev) => ({ ...prev, title: e.target.value }));
                }}
                placeholder="게시글 제목"
                className="h-[38px]"
              />
              {form.fieldErrors.title ? (
                <p id="post-title-error" className="m-0 text-xs text-danger-text-strong">
                  {form.fieldErrors.title}
                </p>
              ) : null}
            </div>

            <div className="grid grid-cols-2 gap-3 items-start max-sm:grid-cols-1">
              <div className="flex flex-col gap-1.5" role="radiogroup" aria-labelledby="post-cat-label">
                <span id="post-cat-label" className="text-xs font-medium text-ink-subtle">
                  분류
                </span>
                <div className="grid grid-cols-3 gap-0.5 h-[38px] p-0.5 rounded-lg bg-subtle border border-line-subtle">
                  {POST_CATEGORIES.map((cat) => {
                    const checked = values.category === cat.value;
                    return (
                      <label
                        key={cat.value}
                        className={
                          checked
                            ? "flex items-center justify-center h-full rounded-md bg-surface text-ink text-xs font-semibold shadow-xs cursor-pointer"
                            : "flex items-center justify-center h-full rounded-md text-ink-subtle text-xs font-medium cursor-pointer hover:text-ink"
                        }
                      >
                        <input
                          type="radio"
                          name="post_category"
                          value={cat.value}
                          checked={checked}
                          onChange={() =>
                            updateValues((prev) => ({ ...prev, category: cat.value }))
                          }
                          className="sr-only"
                        />
                        <span>{cat.label}</span>
                      </label>
                    );
                  })}
                </div>
              </div>

              <div className="flex flex-col gap-1.5">
                <label htmlFor="post-dept-input" className="text-xs font-medium text-ink-subtle">
                  작성 부서
                </label>
                <Select
                  ref={form.registerFieldRef("dept_code")}
                  id="post-dept-input"
                  name="dept_code"
                  required
                  value={resolvedDeptCode}
                  aria-invalid={form.getAriaInvalid("dept_code")}
                  aria-describedby={form.getDescribedBy("dept_code", "post-dept-error")}
                  onChange={(e) => {
                    form.clearFieldError("dept_code");
                    updateValues((prev) => ({ ...prev, dept_code: e.target.value }));
                  }}
                >
                  <option value="" disabled>
                    {departments.length > 0 ? "부서를 선택하세요" : "부서 목록을 불러오는 중…"}
                  </option>
                  {departments.map((dept) => (
                    <option key={dept.dept_code} value={dept.dept_code}>
                      {dept.name} ({dept.dept_code})
                    </option>
                  ))}
                </Select>
                {form.fieldErrors.dept_code ? (
                  <p id="post-dept-error" className="m-0 text-xs text-danger-text-strong">
                    {form.fieldErrors.dept_code}
                  </p>
                ) : null}
              </div>
            </div>

            <div className="flex flex-col gap-1.5 flex-1 min-h-52">
              <label htmlFor="post-content-input" className="text-xs font-medium text-ink-subtle">
                본문
              </label>
              <Textarea
                ref={form.registerFieldRef("content")}
                id="post-content-input"
                name="content"
                required
                aria-invalid={form.getAriaInvalid("content")}
                aria-describedby={form.getDescribedBy(
                  "content",
                  "post-content-error",
                  "post-bytes-count",
                )}
                value={values.content}
                onChange={(e) => {
                  form.clearFieldError("content");
                  updateValues((prev) => ({ ...prev, content: e.target.value }));
                }}
                placeholder="게시글 본문을 입력하세요…"
                className="flex-1 min-h-48 resize-none"
              />
              {form.fieldErrors.content ? (
                <p id="post-content-error" className="m-0 text-xs text-danger-text-strong">
                  {form.fieldErrors.content}
                </p>
              ) : null}
            </div>
          </div>
        ) : (
          <div className="flex-1 min-h-0 overflow-y-auto px-6 py-5 max-lg:px-3.5">
            <DocumentArticle
              title={values.title.trim() || "(제목 없음)"}
              meta={`${formatPostCategoryLabel(values.category)} · ${matchedDept?.name || resolvedDeptCode || "-"} · 작성 중 미리보기`}
              markdown={values.content || "(본문 없음)"}
            />
          </div>
        )}

        <EditorFooter
          bytesCountId="post-bytes-count"
          estimatedBytes={estimatedBytes}
          submitLabel={mode === "edit" ? "저장" : "등록"}
          submitting={submitting}
          onCancel={handleCancel}
        />
      </form>
    </>
  );
}
