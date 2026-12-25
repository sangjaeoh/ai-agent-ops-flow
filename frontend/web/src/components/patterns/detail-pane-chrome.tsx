"use client";

import * as React from "react";
import { ArrowLeft, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { MAX_PAYLOAD_BYTES, formatPayloadBytesLabel } from "@/lib/config";
import { cn } from "@/lib/cn";

export interface DetailPaneHeaderProps {
  toolbarStart?: React.ReactNode;
  toolbarActions?: React.ReactNode;
  closeLabel: string;
  onClose: () => void;
}

export function DetailPaneHeader({
  toolbarStart,
  toolbarActions,
  closeLabel,
  onClose,
}: DetailPaneHeaderProps) {
  return (
    <div className="pane-toolbar">
      <div className="inline-flex items-center gap-3 min-w-0">
        <Button
          variant="ghost"
          size="xs"
          className="mobile-back-btn"
          onClick={onClose}
        >
          <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
          <span>목록</span>
        </Button>
        {toolbarStart}
      </div>
      <div className="inline-flex items-center gap-1.5 flex-none">
        {toolbarActions}
        <button
          type="button"
          onClick={onClose}
          aria-label={closeLabel}
          title="닫기"
          className="detail-close-btn inline-flex items-center justify-center w-[30px] h-[30px] -mr-1.5 rounded text-ink-subtle hover:bg-hover hover:text-ink cursor-pointer transition-colors"
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}

export interface EditorFooterProps {
  bytesCountId: string;
  estimatedBytes: number;
  submitLabel: string;
  submitting: boolean;
  onCancel: () => void;
}

export function EditorFooter({
  bytesCountId,
  estimatedBytes,
  submitLabel,
  submitting,
  onCancel,
}: EditorFooterProps) {
  const isOverLimit = estimatedBytes > MAX_PAYLOAD_BYTES;

  return (
    <div className="min-h-14 px-6 py-2.5 border-t border-line bg-surface flex items-center justify-between gap-3 flex-none max-lg:px-3.5">
      <div className="text-xs text-ink-subtle inline-flex items-center gap-2 flex-wrap">
        <span>저장하면 잠시 후 AI 검색에 반영됩니다</span>
        <span
          id={bytesCountId}
          className={cn("num-tabular", isOverLimit && "text-danger-text font-semibold")}
        >
          {formatPayloadBytesLabel(estimatedBytes)}
        </span>
      </div>
      <div className="inline-flex items-center gap-2 flex-none">
        <Button variant="secondary" disabled={submitting} onClick={onCancel}>
          취소
        </Button>
        <Button type="submit" variant="primary" disabled={submitting}>
          {submitting ? "저장 중…" : submitLabel}
        </Button>
      </div>
    </div>
  );
}
