export type LogLevel = "INFO" | "WARN" | "ERROR";

interface StructuredLogPayload {
  event: string;
  traceId: string;
  message: string;
  meta?: Record<string, string | number | boolean | null>;
}

function emit(level: LogLevel, payload: StructuredLogPayload): void {
  const record: Record<string, unknown> = {
    timestamp: new Date().toISOString(),
    level,
    service: "web",
    event: payload.event,
    trace_id: payload.traceId,
    message: payload.message,
  };
  if (payload.meta) {
    for (const [k, v] of Object.entries(payload.meta)) {
      if (v !== undefined) {
        record[k] = v;
      }
    }
  }
  const line = JSON.stringify(record);
  if (level === "ERROR") {
    console.error(line);
  } else if (level === "WARN") {
    console.warn(line);
  } else {
    console.info(line);
  }
}

export const bffLogger = {
  info: (payload: StructuredLogPayload) => emit("INFO", payload),
  warn: (payload: StructuredLogPayload) => emit("WARN", payload),
  error: (payload: StructuredLogPayload) => emit("ERROR", payload),
};
