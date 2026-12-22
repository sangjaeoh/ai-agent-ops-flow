export function formatDurationSec(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) {
    return "-";
  }
  if (seconds < 1) {
    return `${Math.round(seconds * 1000)}ms`;
  }
  return `${seconds.toFixed(2)}s`;
}

export function parsePrometheusText(text) {
  const samples = [];
  for (const rawLine of String(text || "").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) {
      continue;
    }
    const match = /^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([^\s]+)/.exec(line);
    if (!match) {
      continue;
    }
    const name = match[1];
    const rawLabels = match[2] || "";
    const value = Number(match[3]);
    if (Number.isNaN(value)) {
      continue;
    }
    const labels = {};
    if (rawLabels) {
      const labelRe = /([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"/g;
      let lm;
      while ((lm = labelRe.exec(rawLabels)) !== null) {
        labels[lm[1]] = lm[2].replace(/\\"/g, '"').replace(/\\\\/g, "\\");
      }
    }
    samples.push({ name, labels, value });
  }
  return samples;
}

export function estimateQuantile(bucketsMap, totalCount, q) {
  if (!totalCount || totalCount <= 0) {
    return null;
  }
  const finiteBounds = Array.from(bucketsMap.keys())
    .filter((b) => Number.isFinite(b))
    .sort((a, b) => a - b);
  if (finiteBounds.length === 0) {
    return null;
  }

  const target = totalCount * q;
  let prevBound = 0;
  let prevCount = 0;
  for (const bound of finiteBounds) {
    const count = bucketsMap.get(bound) || 0;
    if (count >= target) {
      const delta = count - prevCount;
      const value = delta <= 0 ? bound : prevBound + ((target - prevCount) / delta) * (bound - prevBound);
      return {
        exceeded: false,
        value,
        label: formatDurationSec(value),
      };
    }
    prevBound = bound;
    prevCount = count;
  }

  const lastFiniteBound = finiteBounds[finiteBounds.length - 1];
  return {
    exceeded: true,
    bound: lastFiniteBound,
    label: `>${lastFiniteBound}s`,
  };
}

export function aggregateMetricsSamples(samples) {
  let activeSse = 0;
  let httpTotal = 0;
  let http4xx = 0;
  let http5xx = 0;
  let httpDurSum = 0;
  let httpDurCount = 0;
  let sseDurSum = 0;
  let sseDurCount = 0;
  let ttftSum = 0;
  let ttftCount = 0;
  const ttftBuckets = new Map();

  let ragUnavailable = 0;
  let dbPoolExhausted = 0;
  let lockLost = 0;
  let lockUnavailable = 0;

  for (const s of samples) {
    switch (s.name) {
      case "api_active_sse_connections":
        activeSse += s.value;
        break;
      case "api_http_requests_total":
        httpTotal += s.value;
        if (/^4\d\d$/.test(s.labels.status || "")) {
          http4xx += s.value;
        } else if (/^5\d\d$/.test(s.labels.status || "")) {
          http5xx += s.value;
        }
        break;
      case "api_http_request_duration_seconds_sum":
        httpDurSum += s.value;
        break;
      case "api_http_request_duration_seconds_count":
        httpDurCount += s.value;
        break;
      case "api_sse_stream_duration_seconds_sum":
        sseDurSum += s.value;
        break;
      case "api_sse_stream_duration_seconds_count":
        sseDurCount += s.value;
        break;
      case "api_sse_ttft_seconds_sum":
        ttftSum += s.value;
        break;
      case "api_sse_ttft_seconds_count":
        ttftCount += s.value;
        break;
      case "api_sse_ttft_seconds_bucket": {
        const le = s.labels.le === "+Inf" ? Infinity : Number(s.labels.le);
        if (!Number.isNaN(le)) {
          ttftBuckets.set(le, (ttftBuckets.get(le) || 0) + s.value);
        }
        break;
      }
      case "api_rag_unavailable_total":
        ragUnavailable += s.value;
        break;
      case "api_db_pool_exhausted_total":
        dbPoolExhausted += s.value;
        break;
      case "api_lock_lost_total":
        lockLost += s.value;
        break;
      case "api_lock_backend_unavailable_total":
        lockUnavailable += s.value;
        break;
      default:
        break;
    }
  }

  return {
    activeSse,
    httpTotal,
    http4xx,
    http5xx,
    httpDurSum,
    httpDurCount,
    sseDurSum,
    sseDurCount,
    ttftSum,
    ttftCount,
    ttftP95: ttftCount > 0 ? estimateQuantile(ttftBuckets, ttftCount, 0.95) : null,
    ragUnavailable,
    dbPoolExhausted,
    lockLost,
    lockUnavailable,
  };
}
