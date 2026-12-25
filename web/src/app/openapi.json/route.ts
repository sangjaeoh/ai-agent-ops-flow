import { proxyFixedGet } from "@/lib/bff-proxy";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request): Promise<Response> {
  return proxyFixedGet(request, "/openapi.json", { timeoutMs: 10_000 });
}
