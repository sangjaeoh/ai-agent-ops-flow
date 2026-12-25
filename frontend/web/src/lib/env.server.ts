import "server-only";

export interface ServerRuntimeEnv {
  readonly apiInternalUrl: string;
  readonly apiInternalOrigin: string;
}

const DEFAULT_API_INTERNAL_URL = "http://127.0.0.1:8000";

export function getServerEnv(): ServerRuntimeEnv {
  const raw = (process.env.API_INTERNAL_URL ?? DEFAULT_API_INTERNAL_URL).trim();
  if (!raw) {
    throw new Error("API_INTERNAL_URL must not be empty.");
  }
  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch (err) {
    throw new Error(`Invalid API_INTERNAL_URL: ${raw}`, { cause: err });
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`API_INTERNAL_URL must use http: or https: protocol (got ${parsed.protocol})`);
  }
  if (!parsed.host) {
    throw new Error("API_INTERNAL_URL must include a valid host.");
  }
  const normalized = parsed.href.replace(/\/+$/, "");
  return {
    apiInternalUrl: normalized,
    apiInternalOrigin: parsed.origin,
  };
}
