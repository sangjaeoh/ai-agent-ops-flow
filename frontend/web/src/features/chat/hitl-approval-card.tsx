"use client";

import * as React from "react";
import { ChevronRight, Shield } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { SseApprovalRequiredData } from "@/lib/api/sse-types";
import { formatHitlArgEntry, sortHitlArgEntries } from "@/lib/config";
import { cn } from "@/lib/cn";

export interface HitlResolutionState {
  status: "pending" | "submitting" | "approved" | "rejected" | "reload_required";
  note?: string;
}

export interface HitlApprovalCardProps {
  approval: SseApprovalRequiredData;
  resolution: HitlResolutionState;
  disabled: boolean;
  onDecision: (decision: "approve" | "reject", comment: string) => void;
  onReloadHistory: () => void;
}

function formatHitlTitle(toolName: string): string {
  if (toolName === "send_team_webhook") {
    return "알림 발송 승인";
  }
  return "작업 실행 승인";
}

export function HitlApprovalCard({
  approval,
  resolution,
  disabled,
  onDecision,
  onReloadHistory,
}: HitlApprovalCardProps) {
  const titleId = React.useId();
  const commentId = React.useId();
  const [comment, setComment] = React.useState("");

  const argsObj = React.useMemo(
    () =>
      approval.arguments && typeof approval.arguments === "object"
        ? approval.arguments
        : {},
    [approval.arguments],
  );
  const sortedArgs = React.useMemo(() => sortHitlArgEntries(argsObj), [argsObj]);

  const isResolved =
    resolution.status === "approved" || resolution.status === "rejected";
  const isActionDisabled =
    disabled || resolution.status === "submitting" || isResolved;

  const badgeLabel =
    resolution.status === "approved"
      ? "승인 완료"
      : resolution.status === "rejected"
        ? "거절됨"
        : "승인 대기";

  return (
    <section
      aria-labelledby={titleId}
      data-approval-id={approval.approval_id}
      data-resolved={isResolved ? "true" : "false"}
      className={cn(
        "border border-line rounded-xl overflow-hidden flex flex-col",
        isResolved ? "bg-recessed shadow-none" : "bg-surface shadow-sm",
      )}
    >
      <div className="px-4 py-3 border-b border-line-subtle flex items-center justify-between gap-2 flex-wrap">
        <h3
          id={titleId}
          className="m-0 text-sm font-semibold text-ink inline-flex items-center gap-2"
        >
          <Shield className="h-4 w-4 flex-none" aria-hidden="true" />
          <span>{formatHitlTitle(approval.tool_name)}</span>
        </h3>
        <span
          className={cn(
            "inline-flex items-center gap-1.5 text-xs font-medium",
            resolution.status === "approved"
              ? "text-ok-text"
              : resolution.status === "rejected"
                ? "text-ink-subtle"
                : "text-warn-text",
          )}
        >
          <span
            aria-hidden="true"
            className={cn(
              "dot",
              resolution.status === "approved"
                ? "dot-ok"
                : resolution.status === "rejected"
                  ? ""
                  : "dot-warn",
            )}
          />
          <span>{badgeLabel}</span>
        </span>
      </div>

      <dl className="m-0 px-4 py-1 flex flex-col">
        {sortedArgs.length === 0 ? (
          <div className="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-3 py-2 text-[13px] items-baseline max-sm:grid-cols-1 max-sm:gap-0.5">
            <dt className="text-ink-subtle font-medium m-0">요청 내용</dt>
            <dd className="text-ink m-0">(없음)</dd>
          </div>
        ) : (
          sortedArgs.map(([key, val]) => {
            const formatted = formatHitlArgEntry(key, val);
            return (
              <div
                key={key}
                className="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-3 py-2 border-b border-line-subtle last:border-b-0 text-[13px] items-baseline max-sm:grid-cols-1 max-sm:gap-0.5"
              >
                <dt className="text-ink-subtle font-medium m-0">{formatted.label}</dt>
                <dd className="text-ink m-0 whitespace-pre-wrap leading-normal">
                  {formatted.value}
                </dd>
              </div>
            );
          })
        )}
      </dl>

      <details className="hitl-raw-details px-4 pt-1.5 pb-2.5">
        <summary className="text-xs font-medium text-ink-subtle cursor-pointer list-none inline-flex items-center gap-1 hover:text-ink">
          <span>요청 데이터 보기</span>
          <ChevronRight className="h-3 w-3 chevron" aria-hidden="true" />
        </summary>
        <div className="mt-2 mb-1.5 font-mono text-xs text-ink-faint">
          도구: {approval.tool_name || "unknown"} · ID: {approval.approval_id || "-"}
        </div>
        <pre className="m-0 p-2.5 rounded-md bg-rail border border-line-subtle font-mono text-xs leading-relaxed text-ink-secondary whitespace-pre-wrap break-words overflow-x-auto">
          {JSON.stringify(argsObj, null, 2)}
        </pre>
      </details>

      <div className="px-4 py-2.5 border-t border-line-subtle bg-recessed flex flex-col gap-2">
        {!isResolved ? (
          <div className="flex items-center gap-2 flex-wrap max-sm:flex-col max-sm:items-stretch">
            <label htmlFor={commentId} className="sr-only">
              사유 메모 (선택)
            </label>
            <Input
              id={commentId}
              name="comment"
              type="text"
              maxLength={500}
              disabled={isActionDisabled}
              value={comment}
              onChange={(e) => setComment(e.target.value)}
              placeholder="사유 메모 (선택, 알림 내용에는 포함되지 않음)"
              className="flex-1 min-w-44 h-8 px-2.5 text-[13px] rounded-md bg-surface"
            />
            <div className="inline-flex items-center gap-2 flex-none max-sm:justify-end">
              <Button
                variant="secondary"
                disabled={isActionDisabled}
                onClick={() => onDecision("reject", comment.trim())}
                className="h-8 rounded-md"
              >
                거절
              </Button>
              <Button
                variant="primary"
                disabled={isActionDisabled}
                onClick={() => onDecision("approve", comment.trim())}
                className="h-8 rounded-md"
              >
                승인
              </Button>
            </div>
          </div>
        ) : null}

        {resolution.note ? (
          <div
            role="status"
            aria-live="polite"
            className="text-xs text-ink-subtle flex items-center justify-between gap-2 flex-wrap"
          >
            <span>{resolution.note}</span>
            {resolution.status === "reload_required" ? (
              <Button variant="secondary" size="xs" onClick={onReloadHistory}>
                대화 다시 불러오기
              </Button>
            ) : null}
          </div>
        ) : null}
      </div>
    </section>
  );
}
