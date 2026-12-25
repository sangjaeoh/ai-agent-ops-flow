import { proxySsePost } from "@/lib/bff-proxy";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request: Request): Promise<Response> {
  return proxySsePost(request, "/api/v1/chat/stream");
}
