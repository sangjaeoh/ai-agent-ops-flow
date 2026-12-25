"use client";

import * as React from "react";
import Link from "next/link";
import { useQueryErrorResetBoundary } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { isApiProblemError } from "@/lib/errors";

export default function ConsoleError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  const { reset: resetQueryErrors } = useQueryErrorResetBoundary();
  const isApiProblem = isApiProblemError(error);

  const handleRetry = () => {
    resetQueryErrors();
    reset();
  };

  return (
    <div className="flex-1 flex items-center justify-center p-6">
      <div className="max-w-lg w-full rounded-xl border border-line bg-surface p-6 flex flex-col gap-4 shadow-xs">
        <div className="flex flex-col gap-1.5">
          <p className="m-0 text-xs font-semibold text-danger-text">오류 발생</p>
          <h2 className="m-0 text-base font-semibold text-ink">
            요청을 처리하는 중 문제가 발생했습니다
          </h2>
          <p className="m-0 text-sm text-ink-subtle leading-relaxed">
            {isApiProblem
              ? error.userMessage
              : error.message || "일시적인 오류가 발생했습니다. 다시 시도해 주세요."}
          </p>
        </div>

        <div className="rounded-md border border-line bg-recessed px-3 py-2 text-xs font-mono text-ink-muted flex flex-col gap-1">
          {isApiProblem ? (
            <>
              <span>
                status: {error.status} · code: {error.code}
              </span>
              {error.traceId ? <span>trace_id: {error.traceId}</span> : null}
            </>
          ) : error.digest ? (
            <span>digest: {error.digest}</span>
          ) : (
            <span>unexpected_client_error</span>
          )}
        </div>

        <div className="flex items-center gap-2">
          <Button variant="primary" onClick={handleRetry}>
            다시 시도
          </Button>
          <Link
            href="/chat"
            className="inline-flex items-center justify-center min-h-8 px-3 py-1.5 rounded-lg border border-line bg-surface text-ink text-[13px] font-medium no-underline hover:bg-subtle"
          >
            채팅으로 이동
          </Link>
        </div>
      </div>
    </div>
  );
}
