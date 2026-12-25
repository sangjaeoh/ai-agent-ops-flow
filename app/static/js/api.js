import { estimateEventEnvelopeBytes } from "./config.js";

export { estimateEventEnvelopeBytes };

export function buildUserHeaders(userId, extra = {}) {
  const headers = { ...extra };
  const cleanUserId = (userId || "").trim();
  if (cleanUserId) {
    headers["X-User-Id"] = cleanUserId;
  }
  return headers;
}

export function formatHttpErrorDetail(detail) {
  if (typeof detail === "string") {
    return detail;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (item && typeof item === "object" && typeof item.msg === "string") {
          const loc = Array.isArray(item.loc) ? item.loc.join(".") : "";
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

export async function extractApiError(response) {
  let code = "";
  let detail = "";
  try {
    const body = await response.json();
    if (body && typeof body === "object") {
      if (typeof body.code === "string") {
        code = body.code;
      }
      detail = formatHttpErrorDetail(body.detail);
    }
  } catch {
    // JSON이 아닌 오류 응답 본문은 무시
  }

  const prefix = `HTTP ${response.status}${code ? ` (${code})` : ""}`;
  const err = new Error(detail ? `${prefix}: ${detail}` : prefix);
  err.status = response.status;
  err.code = code;
  err.detail = detail;
  return err;
}

export async function fetchUsersDirectory(userId = "") {
  const response = await fetch("/api/v1/users", {
    headers: buildUserHeaders(userId),
  });
  if (!response.ok) {
    throw await extractApiError(response);
  }
  return response.json();
}

export async function fetchDepartments(userId = "") {
  const response = await fetch("/api/v1/departments", {
    headers: buildUserHeaders(userId),
  });
  if (!response.ok) {
    throw await extractApiError(response);
  }
  return response.json();
}
