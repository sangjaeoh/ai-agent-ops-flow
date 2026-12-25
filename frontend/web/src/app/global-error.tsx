"use client";

import "./globals.css";

export default function GlobalError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <html lang="ko">
      <body className="min-h-dvh bg-surface text-ink flex items-center justify-center p-6">
        <main className="max-w-md w-full rounded-xl border border-line bg-surface p-6 flex flex-col gap-4 shadow-sm">
          <div className="flex flex-col gap-1.5">
            <p className="m-0 text-xs font-semibold text-danger-text uppercase tracking-wider">
              치명적 오류
            </p>
            <h1 className="m-0 text-lg font-semibold text-ink">
              화면을 표시하는 중 문제가 발생했습니다
            </h1>
            <p className="m-0 text-sm text-ink-subtle leading-relaxed">
              예상하지 못한 클라이언트 오류가 발생했습니다. 다시 시도하거나 페이지를 새로고침해 주세요.
            </p>
          </div>

          {error?.digest ? (
            <div className="rounded-md border border-line bg-recessed px-3 py-2 text-xs font-mono text-ink-muted">
              오류 식별자: {error.digest}
            </div>
          ) : null}

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => reset()}
              className="px-3.5 py-2 rounded-lg bg-ink text-white text-[13px] font-medium cursor-pointer hover:bg-ink-hover"
            >
              다시 시도
            </button>
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="px-3.5 py-2 rounded-lg border border-line bg-surface text-ink text-[13px] font-medium cursor-pointer hover:bg-subtle"
            >
              페이지 새로고침
            </button>
          </div>
        </main>
      </body>
    </html>
  );
}
