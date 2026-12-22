export const SSE_FRAME_SEPARATOR = /\r?\n\r?\n/;

export function parseSseChunk(rawEvent) {
  let eventName = "message";
  const dataLines = [];
  for (const line of String(rawEvent || "").split(/\r?\n/)) {
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      const rawData = line.startsWith("data: ") ? line.slice(6) : line.slice(5);
      dataLines.push(rawData);
    }
  }
  if (dataLines.length === 0) {
    return null;
  }
  let parsedData;
  try {
    parsedData = JSON.parse(dataLines.join("\n"));
  } catch {
    return null;
  }
  if (!parsedData || typeof parsedData !== "object") {
    return null;
  }
  return { event: eventName, data: parsedData };
}

export async function consumeSseStream(response, onEvent) {
  if (!response?.body) {
    throw new Error("응답 스트림을 읽을 수 없습니다.");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  const emitChunk = (rawChunk) => {
    if (!rawChunk || !rawChunk.trim()) {
      return;
    }
    const parsed = parseSseChunk(rawChunk);
    if (parsed) {
      onEvent(parsed);
    }
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        buffer += decoder.decode();
        if (buffer.trim()) {
          for (const trailingChunk of buffer.split(SSE_FRAME_SEPARATOR)) {
            emitChunk(trailingChunk);
          }
        }
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split(SSE_FRAME_SEPARATOR);
      buffer = chunks.pop() ?? "";
      for (const rawChunk of chunks) {
        emitChunk(rawChunk);
      }
    }
  } finally {
    reader.releaseLock();
  }
}
