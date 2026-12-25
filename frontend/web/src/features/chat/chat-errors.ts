import { isApiProblemError } from "@/lib/errors";

export function formatChatHttpError(
  err: unknown,
  currentUserKey = "",
  attemptedUserKey = "",
): string {
  const userLabel = attemptedUserKey || currentUserKey || "현재 계정";
  if (isApiProblemError(err)) {
    if (err.status === 400 && err.code === "invalid_cursor") {
      return "페이지 커서가 유효하지 않습니다. 목록을 다시 불러와 주세요. (400)";
    }
    if (err.status === 400 && err.code === "bad_request" && attemptedUserKey) {
      return "사용자 키 형식이 올바르지 않습니다. 제어문자 없이 64자 이하로 입력해 주세요. (400)";
    }
    if (err.status === 400) {
      return err.detail || "요청 형식이 올바르지 않습니다. 입력 내용을 확인해 주세요. (400)";
    }
    if (err.status === 401) {
      return "사용자 인증이 필요합니다. 우측 상단에서 등록된 사용자 키를 입력해 주세요. (401)";
    }
    if (err.status === 403 && err.code === "user_inactive") {
      return `비활성화된 계정(${userLabel})입니다. 활성 사용자 계정으로 전환해 주세요. (403)`;
    }
    if (err.status === 422) {
      return "요청 형식이 올바르지 않습니다. 스레드 ID(UUID)와 입력 내용을 확인해 주세요. (422)";
    }
    return err.message;
  }
  return err instanceof Error ? err.message : String(err);
}
