import { OP_RANK_DELETE, POLL_INTERVAL_MS, POLL_TIMEOUT_MS } from "../config.js";
import { formatDateTimeSec, renderErrorTableRow } from "../dom.js";
import { aggregateMetricsSamples, formatDurationSec, parsePrometheusText } from "../metrics.js";
import { state } from "../state.js";

const navSyncDot = document.getElementById("nav-sync-dot");
const navSyncCount = document.getElementById("nav-sync-count");

const readyDot = document.getElementById("ready-dot");
const readySummary = document.getElementById("ready-summary");
const syncLastUpdated = document.getElementById("sync-last-updated");
const autoPollCheckbox = document.getElementById("auto-poll-checkbox");
const autoPollLabel = document.getElementById("auto-poll-label");
const syncLimitSelect = document.getElementById("sync-limit-select");
const syncRefreshBtn = document.getElementById("sync-refresh-btn");
const syncGoChatBtn = document.getElementById("sync-go-chat-btn");
const syncBanner = document.getElementById("sync-banner");
const syncBannerText = document.getElementById("sync-banner-text");

const statOutboxPending = document.getElementById("stat-outbox-pending");
const statOutboxPublishing = document.getElementById("stat-outbox-publishing");
const statOutboxDlq = document.getElementById("stat-outbox-dlq");
const knowledgeDot = document.getElementById("knowledge-dot");
const knowledgeStatusText = document.getElementById("knowledge-status-text");
const statWorkerSynced = document.getElementById("stat-worker-synced");
const statWorkerFailed = document.getElementById("stat-worker-failed");
const statWorkerDlq = document.getElementById("stat-worker-dlq");

const metricsFetchState = document.getElementById("metrics-fetch-state");
const metricActiveSse = document.getElementById("metric-active-sse");
const metricHttpTotal = document.getElementById("metric-http-total");
const metricSseTtft = document.getElementById("metric-sse-ttft");
const metricLatencies = document.getElementById("metric-latencies");
const metricGuardRag = document.getElementById("metric-guard-rag");
const metricGuardDb = document.getElementById("metric-guard-db");
const metricGuardLockLost = document.getElementById("metric-guard-lock-lost");
const metricGuardLockDown = document.getElementById("metric-guard-lock-down");

const recentStatesCount = document.getElementById("recent-states-count");
const syncStatesTbody = document.getElementById("sync-states-tbody");

let switchViewFn = () => {};
let focusChatInputFn = () => {};

function setCounterValue(el, value, tone = "") {
  el.textContent = value;
  if (tone) {
    el.dataset.tone = tone;
  } else {
    delete el.dataset.tone;
  }
}

function setGuardNum(el, count) {
  const n = Math.round(count || 0);
  el.textContent = String(n);
  el.dataset.nonzero = String(n > 0);
}

function renderMetricsSummary(samples) {
  const summary = aggregateMetricsSamples(samples);

  metricActiveSse.textContent = String(Math.round(summary.activeSse));

  metricHttpTotal.replaceChildren();
  metricHttpTotal.appendChild(document.createTextNode(Math.round(summary.httpTotal).toLocaleString("ko-KR")));
  const sub = document.createElement("span");
  sub.className = "sub-note";
  sub.textContent = `(4xx ${Math.round(summary.http4xx)} / 5xx ${Math.round(summary.http5xx)})`;
  metricHttpTotal.appendChild(sub);

  if (summary.ttftCount > 0) {
    const avgText = formatDurationSec(summary.ttftSum / summary.ttftCount);
    const p95Text = summary.ttftP95 ? summary.ttftP95.label : "-";
    metricSseTtft.textContent = `평균 ${avgText} · p95 ${p95Text}`;
  } else {
    metricSseTtft.textContent = "샘플 없음";
  }

  const sseAvg = summary.sseDurCount > 0 ? formatDurationSec(summary.sseDurSum / summary.sseDurCount) : "-";
  const restAvg = summary.httpDurCount > 0 ? formatDurationSec(summary.httpDurSum / summary.httpDurCount) : "-";
  metricLatencies.textContent = `SSE ${sseAvg} · REST ${restAvg}`;

  setGuardNum(metricGuardRag, summary.ragUnavailable);
  setGuardNum(metricGuardDb, summary.dbPoolExhausted);
  setGuardNum(metricGuardLockLost, summary.lockLost);
  setGuardNum(metricGuardLockDown, summary.lockUnavailable);
}

export async function pollReady(force = false) {
  if (state.healthInFlight || (!force && document.hidden)) {
    return;
  }
  state.healthInFlight = true;
  try {
    const res = await fetch("/ready", {
      signal: AbortSignal.timeout(POLL_TIMEOUT_MS),
      priority: "low",
    });
    let data = null;
    try {
      data = await res.json();
    } catch {
      // Ignore invalid JSON body
    }

    if (data && typeof data === "object" && "status" in data) {
      const isReady = data.status === "ready" && res.ok;
      readyDot.className = isReady ? "dot dot-ok" : "dot dot-danger";
      readySummary.textContent = `${data.status} · ops_db ${data.ops_db ?? "unknown"} · draining ${Boolean(data.draining)}`;
    } else {
      throw new Error(`HTTP ${res.status}`);
    }
  } catch {
    readyDot.className = "dot dot-danger";
    readySummary.textContent = "연결 실패";
  } finally {
    state.healthInFlight = false;
  }
}

function renderRecentSyncStates(items) {
  recentStatesCount.textContent = `${items.length}건`;
  syncStatesTbody.replaceChildren();

  if (items.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 7;
    td.className = "empty-cell";
    td.textContent = "최근 지식 동기화 이력이 없습니다.";
    tr.appendChild(td);
    syncStatesTbody.appendChild(tr);
    return;
  }

  for (const row of items) {
    const tr = document.createElement("tr");

    const tdType = document.createElement("td");
    tdType.className = "mono cell-nowrap cell-code-strong";
    tdType.textContent = String(row.source_type ?? "");

    const tdKey = document.createElement("td");
    tdKey.dataset.label = "소스 키";
    tdKey.className = "mono cell-nowrap cell-muted";
    tdKey.textContent = String(row.source_key ?? "");

    const tdVer = document.createElement("td");
    tdVer.dataset.label = "버전 · Op";
    tdVer.className = "mono cell-nowrap cell-muted";
    const op = row.last_op_rank === OP_RANK_DELETE ? "DEL" : "UPSERT";
    tdVer.textContent = `v${row.last_source_version ?? 0} · ${op}`;

    const tdStatus = document.createElement("td");
    tdStatus.dataset.label = "상태";
    const stWrap = document.createElement("span");
    stWrap.className = "status-inline";
    const st = String(row.last_status ?? "");
    const dot = document.createElement("span");
    dot.className = st === "SYNCED" ? "dot dot-ok" : st === "FAILED" ? "dot dot-warn" : "dot dot-danger";
    dot.setAttribute("aria-hidden", "true");
    stWrap.appendChild(dot);
    stWrap.appendChild(document.createTextNode(st));
    tdStatus.appendChild(stWrap);

    const tdRetry = document.createElement("td");
    tdRetry.dataset.label = "재시도";
    tdRetry.className = "mono cell-nowrap cell-muted";
    tdRetry.textContent = String(row.retry_count ?? 0);

    const tdErr = document.createElement("td");
    tdErr.dataset.label = "오류 코드";
    tdErr.className = row.last_error_code ? "mono cell-err" : "mono cell-faint";
    tdErr.textContent = row.last_error_code || "-";

    const tdTime = document.createElement("td");
    tdTime.dataset.label = "갱신 시각";
    tdTime.className = "mono cell-nowrap cell-faint";
    tdTime.textContent = formatDateTimeSec(row.updated_at);

    tr.appendChild(tdType);
    tr.appendChild(tdKey);
    tr.appendChild(tdVer);
    tr.appendChild(tdStatus);
    tr.appendChild(tdRetry);
    tr.appendChild(tdErr);
    tr.appendChild(tdTime);
    syncStatesTbody.appendChild(tr);
  }
}

export async function pollRagSyncStatus(force = false) {
  if (state.syncInFlight || (!force && document.hidden)) {
    return;
  }
  state.syncInFlight = true;
  try {
    const res = await fetch(`/api/v1/rag/sync-status?limit=${state.syncLimit}`, {
      signal: AbortSignal.timeout(POLL_TIMEOUT_MS),
      priority: "low",
    });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json();
    const pending = Number(data.outbox_pending ?? 0);
    const publishing = Number(data.outbox_publishing ?? 0);
    const outboxDlq = Number(data.outbox_dead_letter ?? 0);
    const knowledgeStatus = String(data.knowledge_status ?? "unavailable");
    const worker = data.worker_counts;
    const recentStates = Array.isArray(data.recent_states) ? data.recent_states : [];

    setCounterValue(statOutboxPending, String(pending), pending > 0 ? "warn" : "");
    setCounterValue(statOutboxPublishing, String(publishing), publishing > 0 ? "warn" : "");
    setCounterValue(statOutboxDlq, String(outboxDlq), outboxDlq > 0 ? "danger" : "");

    syncLastUpdated.textContent = new Date().toLocaleTimeString("ko-KR", { hour12: false });

    if (knowledgeStatus !== "ok" || !worker || typeof worker !== "object") {
      knowledgeDot.className = "dot dot-danger";
      knowledgeStatusText.textContent = `knowledge: ${knowledgeStatus}`;
      setCounterValue(statWorkerSynced, "-");
      setCounterValue(statWorkerFailed, "-");
      setCounterValue(statWorkerDlq, "-");
      renderRecentSyncStates([]);

      navSyncDot.className = "dot dot-danger";
      navSyncCount.textContent = "지연";
      syncBanner.hidden = false;
      syncBannerText.textContent =
        "지식 동기화 저장소(knowledge_status=unavailable)에 연결할 수 없습니다. Outbox 대기 건수만 표시합니다.";
      return;
    }

    syncBanner.hidden = true;
    knowledgeDot.className = "dot dot-ok";
    knowledgeStatusText.textContent = "knowledge: ok";

    const synced = Number(worker.synced ?? 0);
    const failed = Number(worker.failed ?? 0);
    const workerDlq = Number(worker.dead_letter ?? 0);
    const totalDlq = outboxDlq + workerDlq;

    setCounterValue(statWorkerSynced, String(synced));
    setCounterValue(statWorkerFailed, String(failed), failed > 0 ? "warn" : "");
    setCounterValue(statWorkerDlq, String(workerDlq), workerDlq > 0 ? "danger" : "");
    renderRecentSyncStates(recentStates);

    if (totalDlq > 0 || failed > 0) {
      navSyncDot.className = "dot dot-danger";
      navSyncCount.textContent = `!${failed + totalDlq}`;
    } else if (pending > 0 || publishing > 0) {
      navSyncDot.className = "dot dot-warn";
      navSyncCount.textContent = `${pending + publishing}`;
    } else {
      navSyncDot.className = "dot dot-ok";
      navSyncCount.textContent = String(synced);
    }
  } catch (err) {
    const errText = err instanceof Error ? err.message : String(err);
    navSyncDot.className = "dot dot-danger";
    navSyncCount.textContent = "off";
    syncBanner.hidden = false;
    syncBannerText.textContent = "동기화 상태 API(/api/v1/rag/sync-status) 연결에 실패했습니다.";
    renderErrorTableRow(syncStatesTbody, 7, `조회 실패: ${errText}`, () => void pollRagSyncStatus(true));
  } finally {
    state.syncInFlight = false;
  }
}

export async function pollMetrics(force = false) {
  if (state.metricsInFlight || (!force && document.hidden)) {
    return;
  }
  state.metricsInFlight = true;
  try {
    const res = await fetch("/metrics", {
      signal: AbortSignal.timeout(POLL_TIMEOUT_MS),
      priority: "low",
    });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const text = await res.text();
    renderMetricsSummary(parsePrometheusText(text));
    metricsFetchState.textContent = `GET /metrics · ${new Date().toLocaleTimeString("ko-KR", { hour12: false })}`;
  } catch {
    metricsFetchState.textContent = "GET /metrics · 조회 실패";
  } finally {
    state.metricsInFlight = false;
  }
}

export async function refreshAllTelemetry(force = false) {
  syncRefreshBtn.disabled = true;
  try {
    const tasks = [pollReady(force), pollRagSyncStatus(force)];
    if (state.activeView === "sync" || force) {
      tasks.push(pollMetrics(force));
    }
    await Promise.all(tasks);
  } finally {
    syncRefreshBtn.disabled = false;
  }
}

export function restartPollingLoop() {
  if (state.pollTimer !== null) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (!state.autoPoll || state.activeView !== "sync") {
    return;
  }
  state.pollTimer = window.setInterval(() => {
    if (!document.hidden && state.activeView === "sync") {
      void pollReady(false);
      void pollRagSyncStatus(false);
      void pollMetrics(false);
    }
  }, POLL_INTERVAL_MS);
}

export function initSyncView({ switchView, focusChatInput }) {
  switchViewFn = switchView;
  focusChatInputFn = focusChatInput;

  if (autoPollLabel) {
    autoPollLabel.textContent = `자동 폴링 (${POLL_INTERVAL_MS / 1000}초)`;
  }

  autoPollCheckbox.addEventListener("change", () => {
    state.autoPoll = autoPollCheckbox.checked;
    restartPollingLoop();
  });

  syncLimitSelect.addEventListener("change", () => {
    state.syncLimit = Number(syncLimitSelect.value) || 20;
    void pollRagSyncStatus(true);
  });

  syncRefreshBtn.addEventListener("click", () => void refreshAllTelemetry(true));
  syncGoChatBtn.addEventListener("click", () => {
    switchViewFn("chat");
    focusChatInputFn();
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.autoPoll && state.activeView === "sync") {
      void pollReady(false);
      void pollRagSyncStatus(false);
      void pollMetrics(false);
    }
  });
}
