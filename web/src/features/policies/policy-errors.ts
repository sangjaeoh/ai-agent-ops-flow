import { isApiProblemError } from "@/lib/errors";

export const POLICIES_OPERATOR_TOOLTIP =
  "운영자(OPERATOR) 계정으로 전환해야 사내 규정을 등록·개정·비활성화할 수 있습니다.";

export const POLICY_CREATE_DRAFT_KEY = "ops_hub_draft_policy_new_v1";

export function policyEditDraftKey(docCode: string): string {
  return `ops_hub_draft_policy_edit_v1:${docCode}`;
}

export function formatPolicyWriteError(err: unknown): string {
  if (isApiProblemError(err)) {
    if (err.status === 403 && err.code === "operator_required") {
      return "운영자(OPERATOR) 권한이 필요합니다. 우측 상단에서 운영자 계정으로 전환해 주세요.";
    }
    if (err.status === 403 && err.code === "user_inactive") {
      return "비활성화된 계정으로는 작업할 수 없습니다.";
    }
    if (err.status === 401) {
      return "인증된 사용자 계정이 필요합니다. 우측 상단에서 계정을 확인해 주세요.";
    }
    return err.message;
  }
  return err instanceof Error ? err.message : "요청 오류";
}
