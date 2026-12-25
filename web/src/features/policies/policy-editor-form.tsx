"use client";

import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Lock } from "lucide-react";
import { z } from "zod";
import {
  DetailPaneHeader,
  EditorFooter,
} from "@/components/patterns/detail-pane-chrome";
import { DocumentArticle } from "@/components/patterns/document-article";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBanner, type BannerAction, type BannerTone } from "@/components/ui/status-banner";
import { SegmentedSwitch } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { useDraftPersistence } from "@/hooks/use-draft-persistence";
import { useUrlListParams } from "@/hooks/use-url-list-params";
import { useZodForm } from "@/hooks/use-zod-form";
import {
  deactivatePolicy,
  fetchPolicyByCode,
  upsertPolicy,
} from "@/lib/api/client";
import type { PolicyResponse } from "@/lib/api/contracts";
import { policyDetailQueryOptions, queryKeys } from "@/lib/api/queries";
import {
  DOC_CODE_URL_SAFE_RE,
  MAX_PAYLOAD_BYTES,
  estimateEventEnvelopeBytes,
  formatIsoDate,
} from "@/lib/config";
import { isAbortError, isApiProblemError, toErrorMessage } from "@/lib/errors";
import { type PolicyFormValues, policyFormSchema } from "@/lib/schemas/forms";
import {
  type PoliciesListParams,
  policiesListParamsSchema,
} from "@/lib/schemas/url-params";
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
  POLICIES_OPERATOR_TOOLTIP,
  POLICY_CREATE_DRAFT_KEY,
  formatPolicyWriteError,
  policyEditDraftKey,
} from "@/features/policies/policy-errors";

const POLICIES_DEFAULT_PARAMS: PoliciesListParams = {
  page: 1,
  size: 20,
};

const policyDraftSchema = z.object({
  doc_code: z.string(),
  effective_date: z.string(),
  title: z.string(),
  content_md: z.string(),
});

const EDITOR_TABS = [
  { value: "write", label: "작성" },
  { value: "preview", label: "미리보기" },
] as const;

export interface PolicyEditorFormProps {
  mode: "create" | "edit";
  docCode?: string;
}

export function PolicyEditorForm({ mode, docCode }: PolicyEditorFormProps) {
  const validCode =
    mode === "edit" &&
    Boolean(docCode) &&
    !docCode!.includes("..") &&
    DOC_CODE_URL_SAFE_RE.test(docCode!);

  const policyQuery = useQuery(policyDetailQueryOptions(docCode ?? "", validCode));

  if (mode === "edit") {
    if (!validCode) {
      return <InvalidEditPolicyFallback docCode={docCode ?? ""} isInvalidFormat />;
    }
    if (policyQuery.isPending) {
      return (
        <div className="flex-1 p-6 flex flex-col gap-4">
          <Skeleton className="h-8 w-56" />
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-48 w-full" />
        </div>
      );
    }
    if (policyQuery.isError) {
      const notFound =
        isApiProblemError(policyQuery.error) && policyQuery.error.isNotFound();
      return (
        <InvalidEditPolicyFallback
          docCode={docCode ?? ""}
          isInvalidFormat={false}
          errorMessage={notFound ? undefined : toErrorMessage(policyQuery.error)}
          onRetry={notFound ? undefined : () => void policyQuery.refetch()}
        />
      );
    }
  }

  return (
    <PolicyEditorFormInner
      key={mode === "edit" ? `edit-${policyQuery.data?.doc_code ?? docCode}` : "create"}
      mode={mode}
      policy={mode === "edit" ? policyQuery.data : undefined}
    />
  );
}

function InvalidEditPolicyFallback({
  docCode,
  isInvalidFormat,
  errorMessage,
  onRetry,
}: {
  docCode: string;
  isInvalidFormat: boolean;
  errorMessage?: string;
  onRetry?: () => void;
}) {
  const guardedRouter = useGuardedRouter();
  const { activeUserKey } = useConsoleSession();
  const { buildHref } = useUrlListParams({
    schema: policiesListParamsSchema,
    defaults: POLICIES_DEFAULT_PARAMS,
  });
  const editKey = !isInvalidFormat && docCode ? policyEditDraftKey(docCode) : "__draft_none__";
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
      const valid = policyDraftSchema.safeParse(parsed.data);
      return valid.success ? valid.data : null;
    } catch {
      return null;
    }
  }, [isInvalidFormat, errorMessage, rawStored.value, activeUserKey]);

  const handleClose = () => void guardedRouter.push(buildHref("/policies"));

  const handleRecoverAsNew = () => {
    if (!recoverableDraft) return;
    writeSessionStorage(
      POLICY_CREATE_DRAFT_KEY,
      JSON.stringify({
        userKey: activeUserKey,
        baseVersion: null,
        updatedAt: new Date().toISOString(),
        data: recoverableDraft,
      }),
    );
    removeSessionStorage(editKey);
    void guardedRouter.push(buildHref("/policies/new"), { skipGuard: true });
  };

  return (
    <>
      <DetailPaneHeader closeLabel="사내 규정 편집 닫기" onClose={handleClose} />
      <div className="p-6 max-lg:px-3.5">
        <StatusBanner
          tone={errorMessage ? "error" : "warn"}
          message={
            errorMessage
              ? `사내 규정을 불러오지 못했습니다: ${errorMessage}`
              : isInvalidFormat
                ? `올바른 문서 코드 형식이 아닙니다. (${docCode})`
                : recoverableDraft
                  ? `'${docCode}' 규정이 비활성화되었습니다. 저장된 편집 초안을 신규 등록으로 옮겨 계속 작성할 수 있습니다.`
                  : `'${docCode}' 규정을 찾을 수 없습니다. 이미 비활성화되었을 수 있습니다.`
          }
          actions={[
            ...(onRetry ? [{ label: "다시 시도", onClick: onRetry }] : []),
            ...(recoverableDraft
              ? [{ label: "신규 등록으로 전환", variant: "primary" as const, onClick: handleRecoverAsNew }]
              : []),
            { label: "목록으로 돌아가기", onClick: handleClose },
          ]}
        />
      </div>
    </>
  );
}

function PolicyEditorFormInner({
  mode,
  policy,
}: {
  mode: "create" | "edit";
  policy?: PolicyResponse;
}) {
  const queryClient = useQueryClient();
  const guardedRouter = useGuardedRouter();
  const { openConfirmDialog } = useConfirmDialog();
  const { currentUser, activeUserKey, isOperator } = useConsoleSession();

  const { buildHref } = useUrlListParams({
    schema: policiesListParamsSchema,
    defaults: POLICIES_DEFAULT_PARAMS,
  });

  const initialValue: PolicyFormValues = React.useMemo(
    () =>
      mode === "edit" && policy
        ? {
            doc_code: policy.doc_code || "",
            effective_date: policy.effective_date ? formatIsoDate(policy.effective_date) : "",
            title: policy.title || "",
            content_md: policy.content_md || "",
          }
        : {
            doc_code: "",
            effective_date: "",
            title: "",
            content_md: "",
          },
    [mode, policy],
  );

  const storageKey =
    mode === "edit" && policy
      ? policyEditDraftKey(policy.doc_code)
      : POLICY_CREATE_DRAFT_KEY;

  const {
    values,
    dirty,
    effectiveVersion,
    hasVersionConflict,
    updateValues,
    clearDraft,
    transferDraft,
  } = useDraftPersistence<PolicyFormValues>({
    storageKey,
    userKey: activeUserKey,
    serverVersion: mode === "edit" && policy ? policy.version : null,
    initialValue,
    dataSchema: policyDraftSchema,
  });

  const [draftTab, setDraftTab] = React.useState<"write" | "preview">("write");
  const [submitting, setSubmitting] = React.useState(false);
  const [collisionPolicy, setCollisionPolicy] = React.useState<PolicyResponse | null>(null);
  const [banner, setBanner] = React.useState<{
    tone: BannerTone;
    message: string;
    actions?: BannerAction[];
  } | null>(null);

  const collisionTimerRef = React.useRef<number | null>(null);
  const collisionAbortRef = React.useRef<AbortController | null>(null);
  const collisionSeqRef = React.useRef(0);

  const form = useZodForm(policyFormSchema, {
    onBeforeFocusField: () => setDraftTab("write"),
  });

  useRegisterDirtyGuard(`policy-editor:${storageKey}`, {
    isDirty: dirty,
    title: "작성 중인 규정이 있습니다",
    message: "저장하지 않고 이동하면 작성한 내용이 사라집니다.",
    confirmLabel: "버리고 이동",
    onDiscard: clearDraft,
  });

  // Cleanup debounced collision check timer/request on unmount
  React.useEffect(() => {
    return () => {
      if (collisionTimerRef.current !== null) {
        window.clearTimeout(collisionTimerRef.current);
      }
      collisionAbortRef.current?.abort();
    };
  }, []);

  const runCollisionCheck = React.useCallback(
    (rawCode: string, immediate: boolean) => {
      if (collisionTimerRef.current !== null) {
        window.clearTimeout(collisionTimerRef.current);
        collisionTimerRef.current = null;
      }
      collisionAbortRef.current?.abort();
      collisionAbortRef.current = null;

      if (mode !== "create") {
        setCollisionPolicy(null);
        return;
      }

      const code = rawCode.trim();
      if (!code || code.includes("..") || !DOC_CODE_URL_SAFE_RE.test(code)) {
        setCollisionPolicy(null);
        return;
      }

      const execute = async () => {
        const controller = new AbortController();
        collisionAbortRef.current = controller;
        const seq = ++collisionSeqRef.current;
        try {
          const existing = await fetchPolicyByCode(code, controller.signal);
          if (seq !== collisionSeqRef.current) return;
          setCollisionPolicy(existing);
        } catch (err) {
          if (isAbortError(err) || seq !== collisionSeqRef.current) return;
          setCollisionPolicy(null);
        }
      };

      if (immediate) {
        void execute();
      } else {
        collisionTimerRef.current = window.setTimeout(() => {
          collisionTimerRef.current = null;
          void execute();
        }, 300);
      }
    },
    [mode],
  );

  const activeCollision =
    mode === "create" && collisionPolicy?.doc_code === values.doc_code.trim()
      ? collisionPolicy
      : null;

  const estimatedBytes = React.useMemo(
    () =>
      estimateEventEnvelopeBytes({
        sourceType: "POLICY_DOC",
        title: values.title,
        body: values.content_md,
        docCode: values.doc_code.trim() || "POL-NEW-01",
        effectiveDate: values.effective_date.trim() || "2026-01-01",
        sourceKey: values.doc_code.trim() || "POL-NEW-01",
        sourceVersion:
          mode === "edit" && effectiveVersion !== null
            ? effectiveVersion + 1
            : activeCollision
              ? activeCollision.version + 1
              : 1,
      }),
    [
      values.title,
      values.content_md,
      values.doc_code,
      values.effective_date,
      mode,
      effectiveVersion,
      activeCollision,
    ],
  );

  const handleLoadLatest = React.useCallback(
    async (targetDocCode: string) => {
      try {
        const latest = await fetchPolicyByCode(targetDocCode);
        queryClient.setQueryData(queryKeys.policies.detail(latest.doc_code), latest);
        await queryClient.invalidateQueries({ queryKey: queryKeys.policies.all });
        clearDraft();
        // Also clear any stale edit draft for targetDocCode so loading existing content shows the latest revision.
        removeSessionStorage(policyEditDraftKey(latest.doc_code));
        form.clearAllErrors();
        setBanner(null);
        if (mode === "create") {
          void guardedRouter.push(
            buildHref(`/policies/doc/${encodeURIComponent(latest.doc_code)}/edit`),
            { skipGuard: true },
          );
        }
      } catch {
        await queryClient.invalidateQueries({ queryKey: queryKeys.policies.all });
        clearDraft();
        void guardedRouter.push(buildHref("/policies"), { skipGuard: true });
      }
    },
    [queryClient, clearDraft, form, mode, guardedRouter, buildHref],
  );

  const handleClose = () => {
    void guardedRouter.push(buildHref("/policies"));
  };

  const handleCancel = () => {
    if (mode === "edit" && policy) {
      void guardedRouter.push(
        buildHref(`/policies/doc/${encodeURIComponent(policy.doc_code)}`),
      );
    } else {
      void guardedRouter.push(buildHref("/policies"));
    }
  };

  const handleDeactivateInEdit = async () => {
    if (mode !== "edit" || !policy) return;
    if (!isOperator) {
      setBanner({ tone: "warn", message: POLICIES_OPERATOR_TOOLTIP });
      return;
    }

    const actorLabel = currentUser
      ? `${currentUser.display_name} (${currentUser.user_key})`
      : activeUserKey || "현재 계정";

    const { confirmed, result } = await openConfirmDialog<{ ok: boolean; error?: unknown }>({
      title: "사내 규정 비활성화",
      message: `${policy.doc_code} "${policy.title}" (v${policy.version}) 규정을 비활성화할까요?`,
      sub: `실행 계정: ${actorLabel} · 비활성화하면 AI 검색에서도 제외됩니다.`,
      confirmLabel: "비활성화",
      tone: "danger",
      onConfirm: async () => {
        try {
          await deactivatePolicy(policy.doc_code);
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
        message: `사내 규정 비활성화 실패: ${formatPolicyWriteError(result.error)}`,
      });
      return;
    }

    clearDraft();
    queryClient.removeQueries({ queryKey: queryKeys.policies.detail(policy.doc_code) });
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.policies.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.sync.all }),
    ]);
    void guardedRouter.push(buildHref("/policies"), { skipGuard: true });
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

    const validated = form.validate(values);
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

    const expectedVersion =
      mode === "edit" && policy ? Number(effectiveVersion ?? policy.version) : 0;

    setSubmitting(true);
    try {
      const saved = await upsertPolicy({
        doc_code: validated.data.doc_code,
        title: validated.data.title,
        content_md: validated.data.content_md,
        effective_date: validated.data.effective_date || null,
        expected_version: expectedVersion,
      });

      clearDraft();
      queryClient.setQueryData(queryKeys.policies.detail(saved.doc_code), saved);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.policies.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.sync.all }),
      ]);

      const nextHref =
        mode === "create"
          ? buildHref(`/policies/doc/${encodeURIComponent(saved.doc_code)}`, { page: 1 })
          : buildHref(`/policies/doc/${encodeURIComponent(saved.doc_code)}`);
      void guardedRouter.push(nextHref, { skipGuard: true });
    } catch (err) {
      if (isApiProblemError(err)) {
        if (err.status === 409) {
          setBanner({
            tone: "warn",
            message:
              mode === "edit"
                ? "다른 사용자가 먼저 개정해 저장하지 못했습니다(version_conflict). 최신 버전을 불러온 뒤 다시 저장해 주세요."
                : "이미 같은 코드의 활성 규정이 존재합니다(version_conflict). 기존 내용을 불러와 개정해 주세요.",
            actions: [
              {
                label: "최신 내용 불러오기",
                onClick: () => void handleLoadLatest(validated.data.doc_code),
              },
            ],
          });
          return;
        }
        if (err.status === 404 && mode === "edit") {
          void queryClient.invalidateQueries({ queryKey: queryKeys.policies.all });
          setBanner({
            tone: "warn",
            message:
              "이 규정은 이미 비활성화되었습니다. 작성 중인 내용은 유지되어 신규 등록으로 재활성화할 수 있습니다.",
            actions: [
              {
                label: "신규 등록으로 전환",
                onClick: () => {
                  transferDraft(POLICY_CREATE_DRAFT_KEY, null, values);
                  void guardedRouter.push(buildHref("/policies/new"), { skipGuard: true });
                },
              },
            ],
          });
          return;
        }
        form.applyApiProblemError(err);
      }
      setBanner({
        tone: "error",
        message: `사내 규정 저장 실패: ${formatPolicyWriteError(err)}`,
      });
    } finally {
      setSubmitting(false);
    }
  };

  const isRevision = mode === "edit" && Boolean(policy);

  return (
    <>
      <DetailPaneHeader
        closeLabel="사내 규정 편집 닫기"
        onClose={handleClose}
        toolbarStart={
          <>
            <SegmentedSwitch
              ariaLabel="규정 편집기 보기 전환"
              options={EDITOR_TABS}
              value={draftTab}
              onChange={setDraftTab}
            />
            <span className="text-[13px] font-semibold text-ink whitespace-nowrap">
              {isRevision && policy
                ? `${policy.doc_code} · v${policy.version} 개정`
                : "신규 규정 등록"}
            </span>
          </>
        }
        toolbarActions={
          isRevision ? (
            <Button
              variant="danger-outline"
              size="xs"
              disabled={!isOperator}
              title={isOperator ? undefined : POLICIES_OPERATOR_TOOLTIP}
              onClick={() => void handleDeactivateInEdit()}
            >
              비활성화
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
          {hasVersionConflict && policy ? (
            <StatusBanner
              tone="warn"
              message={`복원된 초안(v${effectiveVersion}) 이후 서버 버전(v${policy.version})이 개정되었습니다. 최신 내용을 불러온 뒤 다시 개정해 주세요.`}
              actions={[
                {
                  label: "최신 내용 불러오기",
                  onClick: () => void handleLoadLatest(policy.doc_code),
                },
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
            <div className="grid grid-cols-2 gap-3 items-start max-sm:grid-cols-1">
              <div className="flex flex-col gap-1.5">
                <label htmlFor="policy-code-input" className="text-xs font-medium text-ink-subtle">
                  문서 코드
                </label>
                <div className="relative flex items-center">
                  <Input
                    ref={form.registerFieldRef("doc_code")}
                    id="policy-code-input"
                    name="doc_code"
                    type="text"
                    maxLength={32}
                    required
                    readOnly={isRevision}
                    value={values.doc_code}
                    aria-invalid={form.getAriaInvalid("doc_code")}
                    aria-describedby={form.getDescribedBy("doc_code", "policy-code-error")}
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    placeholder="예: POL-EXP-01"
                    onChange={(e) => {
                      form.clearFieldError("doc_code");
                      const nextCode = e.target.value;
                      updateValues((prev) => ({ ...prev, doc_code: nextCode }));
                      runCollisionCheck(nextCode, false);
                    }}
                    onBlur={() => runCollisionCheck(values.doc_code, true)}
                    className="h-[38px] pr-8"
                  />
                  {isRevision ? (
                    <Lock
                      className="h-3.5 w-3.5 text-ink-faint absolute right-2.5 pointer-events-none"
                      aria-hidden="true"
                    />
                  ) : null}
                </div>
                {form.fieldErrors.doc_code ? (
                  <p id="policy-code-error" className="m-0 text-xs text-danger-text-strong">
                    {form.fieldErrors.doc_code}
                  </p>
                ) : null}
              </div>

              <div className="flex flex-col gap-1.5">
                <label htmlFor="policy-date-input" className="text-xs font-medium text-ink-subtle">
                  시행일 (선택)
                </label>
                <Input
                  ref={form.registerFieldRef("effective_date")}
                  id="policy-date-input"
                  name="effective_date"
                  type="date"
                  value={values.effective_date}
                  aria-invalid={form.getAriaInvalid("effective_date")}
                  aria-describedby={form.getDescribedBy("effective_date", "policy-date-error")}
                  onChange={(e) => {
                    form.clearFieldError("effective_date");
                    updateValues((prev) => ({ ...prev, effective_date: e.target.value }));
                  }}
                  className="h-[38px]"
                />
                {form.fieldErrors.effective_date ? (
                  <p id="policy-date-error" className="m-0 text-xs text-danger-text-strong">
                    {form.fieldErrors.effective_date}
                  </p>
                ) : null}
              </div>
            </div>

            {activeCollision ? (
              <div
                role="alert"
                className="px-3 py-2 rounded-lg border border-warn-border bg-warn-bg text-warn-text text-xs flex items-center justify-between gap-2 flex-wrap"
              >
                <span>
                  이미 사용 중인 코드({activeCollision.doc_code}, v{activeCollision.version})입니다. 기존 내용을 불러와 개정해 주세요.
                </span>
                <Button
                  variant="secondary"
                  size="xs"
                  onClick={() => void handleLoadLatest(activeCollision.doc_code)}
                >
                  기존 내용 불러오기
                </Button>
              </div>
            ) : null}

            <div className="flex flex-col gap-1.5">
              <label htmlFor="policy-title-input" className="text-xs font-medium text-ink-subtle">
                규정명
              </label>
              <Input
                ref={form.registerFieldRef("title")}
                id="policy-title-input"
                name="title"
                type="text"
                maxLength={200}
                required
                value={values.title}
                aria-invalid={form.getAriaInvalid("title")}
                aria-describedby={form.getDescribedBy("title", "policy-title-error")}
                onChange={(e) => {
                  form.clearFieldError("title");
                  updateValues((prev) => ({ ...prev, title: e.target.value }));
                }}
                placeholder="예: 출장 및 경비 집행 규정"
                className="h-[38px]"
              />
              {form.fieldErrors.title ? (
                <p id="policy-title-error" className="m-0 text-xs text-danger-text-strong">
                  {form.fieldErrors.title}
                </p>
              ) : null}
            </div>

            <div className="flex flex-col gap-1.5 flex-1 min-h-52">
              <label htmlFor="policy-content-input" className="text-xs font-medium text-ink-subtle">
                본문 (Markdown)
              </label>
              <Textarea
                ref={form.registerFieldRef("content_md")}
                id="policy-content-input"
                name="content_md"
                required
                aria-invalid={form.getAriaInvalid("content_md")}
                aria-describedby={form.getDescribedBy(
                  "content_md",
                  "policy-content-error",
                  "policy-bytes-count",
                )}
                value={values.content_md}
                onChange={(e) => {
                  form.clearFieldError("content_md");
                  updateValues((prev) => ({ ...prev, content_md: e.target.value }));
                }}
                placeholder={"## 제1조 (목적)\n사내 운영 기준을 규정합니다."}
                className="flex-1 min-h-48 resize-none font-mono text-[13px]"
              />
              {form.fieldErrors.content_md ? (
                <p id="policy-content-error" className="m-0 text-xs text-danger-text-strong">
                  {form.fieldErrors.content_md}
                </p>
              ) : null}
            </div>
          </div>
        ) : (
          <div className="flex-1 min-h-0 overflow-y-auto px-6 py-5 max-lg:px-3.5">
            <DocumentArticle
              title={values.title.trim() || "(규정명 없음)"}
              meta={`${values.doc_code.trim() || "신규 코드"} · 시행일 ${values.effective_date.trim() || "-"} · 작성 중 미리보기`}
              markdown={values.content_md || "(본문 없음)"}
            />
          </div>
        )}

        <EditorFooter
          bytesCountId="policy-bytes-count"
          estimatedBytes={estimatedBytes}
          submitLabel={isRevision ? "개정 저장" : "등록"}
          submitting={submitting}
          onCancel={handleCancel}
        />
      </form>
    </>
  );
}
