import Link from "next/link";

export default function NotFoundPage() {
  return (
    <main className="min-h-dvh bg-surface text-ink flex items-center justify-center p-6">
      <div className="max-w-md w-full rounded-xl border border-line bg-surface p-6 flex flex-col gap-4 shadow-sm">
        <div className="flex flex-col gap-1.5">
          <p className="m-0 text-xs font-mono font-semibold text-ink-faint">404</p>
          <h1 className="m-0 text-lg font-semibold text-ink">페이지를 찾을 수 없습니다</h1>
          <p className="m-0 text-sm text-ink-subtle leading-relaxed">
            요청하신 경로가 존재하지 않거나 이동되었습니다. 주소를 다시 확인하거나 콘솔 홈으로 돌아가세요.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <Link
            href="/chat"
            className="inline-flex items-center justify-center px-3.5 py-2 rounded-lg bg-ink text-white text-[13px] font-medium no-underline hover:bg-ink-hover"
          >
            채팅으로 돌아가기
          </Link>
          <Link
            href="/posts"
            className="inline-flex items-center justify-center px-3.5 py-2 rounded-lg border border-line bg-surface text-ink text-[13px] font-medium no-underline hover:bg-subtle"
          >
            게시글 목록
          </Link>
        </div>
      </div>
    </main>
  );
}
