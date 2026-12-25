export interface FieldValidationError {
  field: string;
  reason: string;
  message: string;
}

export type AppErrorKind = "api_problem" | "network" | "validation" | "unexpected";

export class AppError extends Error {
  readonly kind: AppErrorKind;
  readonly code: string;
  readonly userMessage: string;
  readonly retryable: boolean;

  constructor(
    message: string,
    options: {
      kind: AppErrorKind;
      code: string;
      userMessage?: string;
      retryable?: boolean;
      cause?: unknown;
    },
  ) {
    super(message, { cause: options.cause });
    this.name = "AppError";
    this.kind = options.kind;
    this.code = options.code;
    this.userMessage = options.userMessage ?? message;
    this.retryable = options.retryable ?? false;
  }
}

export class ApiProblemError extends AppError {
  readonly status: number;
  readonly detail: string;
  readonly traceId: string;
  readonly instance: string;
  readonly retryAfterSec: number | null;
  readonly fieldErrors: readonly FieldValidationError[];

  constructor(options: {
    status: number;
    code?: string;
    detail?: string;
    traceId?: string;
    instance?: string;
    retryAfterSec?: number | null;
    fieldErrors?: readonly FieldValidationError[];
    cause?: unknown;
  }) {
    const code = options.code ?? "";
    const detail = options.detail ?? "";
    const prefix = `HTTP ${options.status}${code ? ` (${code})` : ""}`;
    const message = detail ? `${prefix}: ${detail}` : prefix;
    super(message, {
      kind: "api_problem",
      code: code || `http_${options.status}`,
      userMessage: detail || message,
      retryable: options.status === 429 || options.status >= 500,
      cause: options.cause,
    });
    this.name = "ApiProblemError";
    this.status = options.status;
    this.detail = detail;
    this.traceId = options.traceId ?? "";
    this.instance = options.instance ?? "";
    this.retryAfterSec = options.retryAfterSec ?? null;
    this.fieldErrors = options.fieldErrors ?? [];
  }

  isAuthError(): boolean {
    return this.status === 401 || (this.status === 403 && this.code === "user_inactive");
  }

  isConflict(): boolean {
    return this.status === 409;
  }

  isNotFound(): boolean {
    return this.status === 404;
  }

  isValidationError(): boolean {
    return this.status === 422;
  }
}

export function isAbortError(err: unknown): boolean {
  if (!err || typeof err !== "object") {
    return false;
  }
  const name = "name" in err ? String((err as { name?: unknown }).name) : "";
  return name === "AbortError";
}

export function isApiProblemError(err: unknown): err is ApiProblemError {
  return err instanceof ApiProblemError;
}

export function formatHttpErrorDetail(detail: unknown): string {
  if (typeof detail === "string") {
    return detail;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (item && typeof item === "object" && "msg" in item && typeof item.msg === "string") {
          const loc =
            "loc" in item && Array.isArray(item.loc)
              ? item.loc.map((part: unknown) => String(part)).join(".")
              : "";
          return loc ? `${loc}: ${item.msg}` : item.msg;
        }
        return typeof item === "string" ? item : JSON.stringify(item);
      })
      .filter(Boolean)
      .join("; ");
  }
  if (detail && typeof detail === "object") {
    return JSON.stringify(detail);
  }
  return "";
}

function parseRetryAfter(headerValue: string | null): number | null {
  if (!headerValue) {
    return null;
  }
  const numeric = Number(headerValue.trim());
  if (Number.isFinite(numeric) && numeric >= 0) {
    return numeric;
  }
  return null;
}

function parseFieldErrors(rawErrors: unknown): FieldValidationError[] {
  if (!Array.isArray(rawErrors)) {
    return [];
  }
  const parsed: FieldValidationError[] = [];
  for (const entry of rawErrors) {
    if (!entry || typeof entry !== "object") {
      continue;
    }
    const obj = entry as Record<string, unknown>;
    if (typeof obj.field === "string" && typeof obj.message === "string") {
      parsed.push({
        field: obj.field,
        reason: typeof obj.reason === "string" ? obj.reason : "validation_error",
        message: obj.message,
      });
    }
  }
  return parsed;
}

/**
 * Converts an already-parsed openapi-fetch error payload + Response into ApiProblemError
 * without re-reading response.body (prevents bodyUsed TypeError).
 */
export function parseProblemDetail(parsedError: unknown, response: Response): ApiProblemError {
  let code = "";
  let detail = "";
  let traceId = response.headers?.get?.("X-Trace-Id")?.trim() ?? "";
  let instance = "";
  let fieldErrors: FieldValidationError[] = [];

  if (parsedError && typeof parsedError === "object") {
    const body = parsedError as Record<string, unknown>;
    if (typeof body.code === "string") {
      code = body.code;
    }
    if (typeof body.trace_id === "string" && body.trace_id.trim()) {
      traceId = body.trace_id.trim();
    }
    if (typeof body.instance === "string") {
      instance = body.instance;
    }
    fieldErrors = parseFieldErrors(body.errors);
    detail = formatHttpErrorDetail(body.detail);
  } else if (typeof parsedError === "string" && parsedError.trim()) {
    detail = parsedError.trim();
  }

  return new ApiProblemError({
    status: response.status,
    code,
    detail,
    traceId,
    instance,
    retryAfterSec: parseRetryAfter(response.headers?.get?.("Retry-After") ?? null),
    fieldErrors,
  });
}

/**
 * Reads a raw fetch Response error body once and returns ApiProblemError.
 * Use for raw fetch paths (SSE stream / resume) where openapi-fetch has not consumed the body.
 */
export async function extractApiErrorFromResponse(response: Response): Promise<ApiProblemError> {
  let parsedBody: unknown = null;
  if (!response.bodyUsed) {
    try {
      parsedBody = await response.json();
    } catch {
      // Non-JSON error bodies are ignored; status & headers still populate ApiProblemError.
    }
  }
  return parseProblemDetail(parsedBody, response);
}

export function toErrorMessage(err: unknown, fallback = "요청 처리 중 오류가 발생했습니다."): string {
  if (err instanceof ApiProblemError) {
    return err.message;
  }
  if (err instanceof Error && err.message) {
    return err.message;
  }
  if (typeof err === "string" && err.trim()) {
    return err;
  }
  return fallback;
}
