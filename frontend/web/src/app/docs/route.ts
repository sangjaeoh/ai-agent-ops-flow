import { proxyFixedGet } from "@/lib/bff-proxy";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request): Promise<Response> {
  return proxyFixedGet(request, "/docs", { timeoutMs: 10_000 });
}
