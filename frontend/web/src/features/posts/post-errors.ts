import { isApiProblemError } from "@/lib/errors";

export const POSTS_OPERATOR_TOOLTIP =
  "운영자(OPERATOR) 계정으로 전환해야 게시글을 작성·수정·삭제할 수 있습니다.";

export const POST_CREATE_DRAFT_KEY = "ops_hub_draft_post_new_v1";

export function postEditDraftKey(postId: string): string {
  return `ops_hub_draft_post_edit_v1:${postId}`;
}

export function formatPostWriteError(err: unknown): string {
  if (isApiProblemError(err)) {
    if (err.status === 422 && err.code === "invalid_department") {
      return "유효하지 않거나 비활성화된 부서입니다. 활성 부서를 다시 선택해 주세요.";
    }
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
