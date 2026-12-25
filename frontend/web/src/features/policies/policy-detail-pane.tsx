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
import { deactivatePolicy } from "@/lib/api/client";
import { policyDetailQueryOptions, queryKeys } from "@/lib/api/queries";
import { DOC_CODE_URL_SAFE_RE, formatIsoDate } from "@/lib/config";
import { isApiProblemError, toErrorMessage } from "@/lib/errors";
import {
  type PoliciesListParams,
  policiesListParamsSchema,
} from "@/lib/schemas/url-params";
import { useConfirmDialog } from "@/providers/confirm-dialog-provider";
import { useConsoleSession } from "@/providers/console-session-provider";
import { useGuardedRouter } from "@/providers/navigation-guard-provider";
import {
  POLICIES_OPERATOR_TOOLTIP,
  formatPolicyWriteError,
} from "@/features/policies/policy-errors";

const POLICIES_DEFAULT_PARAMS: PoliciesListParams = {
  page: 1,
  size: 20,
};

export function PolicyDetailPane({ docCode }: { docCode: string }) {
  const queryClient = useQueryClient();
  const guardedRouter = useGuardedRouter();
  const { openConfirmDialog } = useConfirmDialog();
  const { currentUser, activeUserKey, isOperator } = useConsoleSession();

  const { buildHref } = useUrlListParams({
    schema: policiesListParamsSchema,
    defaults: POLICIES_DEFAULT_PARAMS,
  });

  const validCode = Boolean(docCode) && !docCode.includes("..") && DOC_CODE_URL_SAFE_RE.test(docCode);
  const policyQuery = useQuery(policyDetailQueryOptions(docCode, validCode));
  const [banner, setBanner] = React.useState<{
    tone: BannerTone;
    message: string;
    actions?: BannerAction[];
  } | null>(null);

  const handleClose = () => {
    void guardedRouter.push(buildHref("/policies"));
  };

  const handleDeactivate = async () => {
    const policy = policyQuery.data;
    if (!policy) return;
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

    queryClient.removeQueries({ queryKey: queryKeys.policies.detail(policy.doc_code) });
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.policies.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.sync.all }),
    ]);
    void guardedRouter.push(buildHref("/policies"));
  };

  const policy = policyQuery.data;
  const isMissingPolicy =
    !validCode ||
    (policyQuery.isError && isApiProblemError(policyQuery.error) && policyQuery.error.isNotFound());

  return (
    <>
      <DetailPaneHeader
        closeLabel="사내 규정 상세 닫기"
        onClose={handleClose}
        toolbarStart={
          policy ? (
            <Badge
              tone="pill"
              title={policy.revision_id ? `revision: ${policy.revision_id}` : undefined}
              className="num-tabular"
            >
              {policy.doc_code} · v{policy.version}
            </Badge>
          ) : null
        }
        toolbarActions={
          policy ? (
            <>
              <Button
                variant="secondary"
                size="xs"
                disabled={!isOperator}
                title={isOperator ? undefined : POLICIES_OPERATOR_TOOLTIP}
                onClick={() =>
                  void guardedRouter.push(
                    buildHref(`/policies/doc/${encodeURIComponent(policy.doc_code)}/edit`),
                  )
                }
              >
                편집
              </Button>
              <Button
                variant="danger-outline"
                size="xs"
                disabled={!isOperator}
                title={isOperator ? undefined : POLICIES_OPERATOR_TOOLTIP}
                onClick={() => void handleDeactivate()}
              >
                비활성화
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
        {isMissingPolicy ? (
          <StatusBanner
            tone="warn"
            message={
              !validCode
                ? `올바른 문서 코드 형식이 아닙니다. (${docCode})`
                : `'${docCode}' 규정을 찾을 수 없습니다. 이미 비활성화되었을 수 있습니다.`
            }
            actions={[{ label: "목록으로 돌아가기", onClick: handleClose }]}
          />
        ) : policyQuery.isPending ? (
          <div className="flex flex-col gap-4">
            <Skeleton className="h-7 w-2/3" />
            <Skeleton className="h-4 w-48" />
            <Skeleton className="h-32 w-full" />
          </div>
        ) : policyQuery.isError ? (
          <StatusBanner
            tone="error"
            message={`사내 규정을 불러오지 못했습니다: ${toErrorMessage(policyQuery.error)}`}
            actions={[
              { label: "다시 시도", onClick: () => void policyQuery.refetch() },
            ]}
          />
        ) : policy ? (
          <DocumentArticle
            title={policy.title || "(규정명 없음)"}
            meta={`시행일 ${formatIsoDate(policy.effective_date)} · 버전 v${policy.version}${policy.revision_id ? ` · 리비전 ${policy.revision_id.slice(0, 8)}` : ""}`}
            markdown={policy.content_md || ""}
          />
        ) : null}
      </div>
    </>
  );
}
