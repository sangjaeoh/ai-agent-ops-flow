import type { CitationItemInput } from "@/lib/config";

export interface SseStatusData {
  thread_id?: string;
  node?: string;
}

export interface SseTokenData {
  content?: string;
}

export interface SseSourcesData {
  items?: CitationItemInput[];
}

export interface SseApprovalRequiredData {
  thread_id?: string;
  approval_id: string;
  tool_name: string;
  arguments?: Record<string, unknown>;
}

export interface SseDoneData {
  thread_id?: string;
  trace_id?: string;
  stop_reason?: string;
  iterations?: number;
  latency_ms?: number;
}

export interface SseErrorData {
  code?: string;
  message?: string;
  retryable?: boolean;
  partial?: boolean;
}

export type SseEvent =
  | { event: "status"; data: SseStatusData }
  | { event: "token"; data: SseTokenData }
  | { event: "sources"; data: SseSourcesData }
  | { event: "approval_required"; data: SseApprovalRequiredData }
  | { event: "done"; data: SseDoneData }
  | { event: "error"; data: SseErrorData }
  | { event: string; data: Record<string, unknown> };
