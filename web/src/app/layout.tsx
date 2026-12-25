import type { Metadata } from "next";
import { connection } from "next/server";
import { QueryProvider } from "@/providers/query-provider";
import "./globals.css";

const FAVICON_DATA_URL =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='6' fill='%2318181b'/%3E%3Ctext x='16' y='21' text-anchor='middle' font-family='monospace' font-size='14' font-weight='700' fill='%23ffffff'%3Eai%3C/text%3E%3C/svg%3E";

export const metadata: Metadata = {
  title: "Ops Flow · 사내 운영 AI 콘솔",
  description: "사내 운영 AI 에이전트, 게시글·사규 관리 및 RAG 동기화 콘솔",
  icons: {
    icon: [{ url: FAVICON_DATA_URL, type: "image/svg+xml" }],
  },
};

export default async function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  // Force dynamic per-request rendering so proxy.ts CSP nonce is applied to rendered scripts.
  await connection();

  return (
    <html lang="ko">
      <body>
        <QueryProvider>{children}</QueryProvider>
      </body>
    </html>
  );
}
