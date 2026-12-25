const HEX_32_RE = /^[0-9a-fA-F]{32}$/;

export function isValidTraceId(value: string | null | undefined): boolean {
  if (!value) {
    return false;
  }
  return HEX_32_RE.test(value.trim());
}

export function generateTraceId(): string {
  const bytes = new Uint8Array(16);
  globalThis.crypto.getRandomValues(bytes);
  let hex = "";
  for (const b of bytes) {
    hex += b.toString(16).padStart(2, "0");
  }
  return hex;
}

export function resolveTraceId(headerValue: string | null | undefined): string {
  const incoming = (headerValue ?? "").trim();
  if (incoming && HEX_32_RE.test(incoming)) {
    return incoming.toLowerCase();
  }
  return generateTraceId();
}
