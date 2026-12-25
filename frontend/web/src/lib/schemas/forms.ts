import { z } from "zod";
import { DOC_CODE_URL_SAFE_RE, MAX_CHAT_CHARS, isValidUuid } from "@/lib/config";

const NO_CONTROL_CHARS_RE = /^[^\u0000-\u001F\u007F]+$/;
const NO_NUL_RE = /^[^\u0000]*$/;

export const userKeySchema = z
  .string()
  .trim()
  .min(1, "사용자 키를 입력해 주세요.")
  .max(64, "사용자 키는 64자 이하로 입력해 주세요.")
  .regex(NO_CONTROL_CHARS_RE, "사용자 키에 제어문자를 포함할 수 없습니다.");

export const uuidStringSchema = z
  .string()
  .trim()
  .min(1, "스레드 ID를 입력해 주세요.")
  .refine((val) => isValidUuid(val), "올바른 UUID 형식의 스레드 ID를 입력해 주세요.");

export const chatMessageSchema = z
  .string()
  .refine((val) => val.trim().length > 0, "메시지를 입력해 주세요.")
  .refine(
    (val) => val.length <= MAX_CHAT_CHARS,
    `메시지는 최대 ${MAX_CHAT_CHARS.toLocaleString("ko-KR")}자까지 입력할 수 있습니다.`,
  )
  .regex(NO_NUL_RE, "메시지에 NUL 문자를 포함할 수 없습니다.");

export const postFormSchema = z.object({
  title: z
    .string()
    .trim()
    .min(1, "게시글 제목을 입력해 주세요.")
    .max(200, "게시글 제목은 200자 이하로 입력해 주세요.")
    .regex(NO_NUL_RE, "제목에 NUL 문자를 포함할 수 없습니다."),
  category: z.enum(["NOTICE", "QNA", "OPS"]),
  dept_code: z
    .string()
    .trim()
    .min(1, "작성 부서를 선택해 주세요.")
    .transform((v) => v.toUpperCase()),
  content: z
    .string()
    .trim()
    .min(1, "게시글 본문을 입력해 주세요.")
    .regex(NO_NUL_RE, "본문에 NUL 문자를 포함할 수 없습니다."),
});

export type PostFormValues = z.input<typeof postFormSchema>;

export const policyFormSchema = z.object({
  doc_code: z
    .string()
    .trim()
    .min(1, "문서 코드를 입력해 주세요.")
    .max(32, "문서 코드는 32자 이하로 입력해 주세요.")
    .refine(
      (v) => !v.includes("..") && DOC_CODE_URL_SAFE_RE.test(v),
      "문서 코드는 영문·숫자로 시작하며 '.', '_', '-'만 사용할 수 있습니다 ('..' 불가).",
    ),
  effective_date: z
    .string()
    .trim()
    .refine((v) => v === "" || /^\d{4}-\d{2}-\d{2}$/.test(v), "시행일은 YYYY-MM-DD 형식이어야 합니다."),
  title: z
    .string()
    .trim()
    .min(1, "규정명을 입력해 주세요.")
    .max(200, "규정명은 200자 이하로 입력해 주세요.")
    .regex(NO_NUL_RE, "규정명에 NUL 문자를 포함할 수 없습니다."),
  content_md: z
    .string()
    .trim()
    .min(1, "규정 본문을 입력해 주세요.")
    .regex(NO_NUL_RE, "규정 본문에 NUL 문자를 포함할 수 없습니다."),
});

export type PolicyFormValues = z.input<typeof policyFormSchema>;
