import { extractApiError } from "../api.js";
import { renderPaginationBar } from "../components/pagination.js";
import {
  OP_RANK_DELETE,
  POLL_INTERVAL_MS,
  POLL_TIMEOUT_MS,
  formatSyncErrorLabel,
  formatSyncRowState,
} from "../config.js";
import { createIcon, formatDateTimeMin, renderErrorTableRow, showScopedBanner } from "../dom.js";
import { state } from "../state.js";

const navSyncMeta = document.getElementById("nav-sync-meta");
const navSyncDot = document.getElementById("nav-sync-dot");
const navSyncCount = document.getElementById("nav-sync-count");

const readyDot = document.getElementById("ready-dot");
const readySummary = document.getElementById("ready-summary");
const syncLastUpdated = document.getElementById("sync-last-updated");
const syncHeadline = document.getElementById("sync-headline");
const syncSubcopy = document.getElementById("sync-subcopy");
const autoPollCheckbox = document.getElementById("auto-poll-checkbox");
const autoPollLabel = document.getElementById("auto-poll-label");
const syncRefreshBtn = document.getElementById("sync-refresh-btn");

const syncBanner = document.getElementById("sync-banner");
const syncBannerDot = document.getElementById("sync-banner-dot");
const syncBannerText = document.getElementById("sync-banner-text");
const syncBannerActions = document.getElementById("sync-banner-actions");

const statWorkerSynced = document.getElementById("stat-worker-synced");
const statOutboxQueued = document.getElementById("stat-outbox-queued");
const statOutboxQueuedCaption = document.getElementById("stat-outbox-queued-caption");
const statWorkerFailed = document.getElementById("stat-worker-failed");
const statTotalDlq = document.getElementById("stat-total-dlq");

const syncTabAll = document.getElementById("sync-tab-all");
const syncTabIssues = document.getElementById("sync-tab-issues");
const syncTabIssuesDot = document.getElementById("sync-tab-issues-dot");
const syncCountAll = document.getElementById("sync-count-all");
const syncCountIssues = document.getElementById("sync-count-issues");
const syncLimitSelect = document.getElementById("sync-limit-select");
const syncTableWrap = document.getElementById("sync-table-wrap");
const syncStatesTbody = document.getElementById("sync-states-tbody");
const syncPaginationEl = document.getElementById("sync-pagination");

const sysReadyRaw = document.getElementById("sys-ready-raw");
const sysOutboxRaw = document.getElementById("sys-outbox-raw");
const sysWorkerRaw = document.getElementById("sys-worker-raw");

let resolveDocumentTitleFn = () => "";
let openDocumentFn = () => {};
let syncFetchController = null;
let syncFetchSeq = 0;

function setMetricValue(el, numOrText, tone = "") {
  const text = String(numOrText);
  el.textContent = text;
  const isZero = text === "0" || text === "-";
  el.dataset.zero = String(isZero);
  if (!isZero && tone) {
    el.dataset.tone = tone;
  } else {
    delete el.dataset.tone;
  }
}

function updateNavSyncBadge({ tone = "ok", label = "", visible = false }) {
  navSyncMeta.hidden = !visible;
  if (!visible) {
    return;
  }
  navSyncMeta.dataset.tone = tone;
  navSyncDot.className =
    tone === "danger" ? "dot dot-danger" : tone === "warn" ? "dot dot-warn" : "dot dot-ok";
  navSyncCount.textContent = label;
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
      // JSON이 아닌 응답 본문은 무시
    }

    if (data && typeof data === "object" && "status" in data) {
      state.lastReadyData = data;
      const isDraining = Boolean(data.draining);
      const isReady = data.status === "ready" && res.ok && !isDraining;
      if (isDraining) {
        readyDot.className = "dot dot-warn";
        readySummary.textContent = "서비스 종료 준비 중";
      } else if (isReady) {
        readyDot.className = "dot dot-ok";
        readySummary.textContent = "서비스 정상";
      } else {
        readyDot.className = "dot dot-danger";
        readySummary.textContent = "서비스 점검 필요";
      }
      sysReadyRaw.textContent = `status: ${data.status} · ops_db: ${data.ops_db ?? "unknown"} · draining: ${isDraining}`;
    } else {
      throw new Error(`HTTP ${res.status}`);
    }
  } catch {
    readyDot.className = "dot dot-danger";
    readySummary.textContent = "서비스 연결 오류";
    sysReadyRaw.textContent = "연결 실패 (/ready 응답 없음)";
  } finally {
    state.healthInFlight = false;
  }
}

function syncFilterTabsUi() {
  syncTabAll.setAttribute("aria-pressed", String(state.syncFilter === "all"));
  syncTabIssues.setAttribute("aria-pressed", String(state.syncFilter === "issues"));
}

function renderSyncPagination({ knowledgeUnavailable = false } = {}) {
  if (knowledgeUnavailable) {
    renderPaginationBar(syncPaginationEl, { totalItems: 0 });
    return;
  }
  const pausedNotice =
    state.syncPage > 1 && state.autoPoll ? `${state.syncPage}페이지 조회 중 · 자동 갱신 일시정지` : "";
  renderPaginationBar(syncPaginationEl, {
    page: state.syncPage,
    totalItems: state.syncTotalItems,
    totalPages: state.syncTotalPages,
    hasPrev: state.syncHasPrev,
    hasNext: state.syncHasNext,
    pausedNotice,
    onGoPage: (nextPage) => {
      state.syncPage = nextPage;
      void pollRagSyncStatus(true);
    },
    onGoFirst: () => {
      state.syncPage = 1;
      void pollRagSyncStatus(true);
    },
  });
}

function renderRecentSyncStates(items, { knowledgeUnavailable = false, workerCounts = null } = {}) {
  const syncedCnt = Number(workerCounts?.synced ?? 0);
  const failedCnt = Number(workerCounts?.failed ?? 0);
  const dlqCnt = Number(workerCounts?.dead_letter ?? 0);
  const totalAllCount = workerCounts ? syncedCnt + failedCnt + dlqCnt : items.length;
  const totalIssueCount = workerCounts
    ? failedCnt + dlqCnt
    : items.filter((r) => formatSyncRowState(r).isIssue).length;

  syncCountAll.textContent = String(totalAllCount);
  syncCountIssues.textContent = String(totalIssueCount);
  syncTabIssuesDot.hidden = totalIssueCount === 0;

  syncStatesTbody.replaceChildren();

  if (knowledgeUnavailable) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty-cell";
    td.textContent = "연결이 복구되면 반영 내역이 표시됩니다.";
    tr.appendChild(td);
    syncStatesTbody.appendChild(tr);
    renderSyncPagination({ knowledgeUnavailable: true });
    return;
  }

  if (items.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty-cell";
    td.textContent =
      state.syncFilter === "issues"
        ? "실패하거나 중단된 문서가 없습니다."
        : "반영 내역이 없습니다.";
    tr.appendChild(td);
    syncStatesTbody.appendChild(tr);
    renderSyncPagination({ knowledgeUnavailable: false });
    return;
  }

  for (const row of items) {
    const tr = document.createElement("tr");
    const rowState = formatSyncRowState(row);
    const attemptOpRank = Number(row.last_attempt_op_rank ?? 0);
    const attemptVersion = Number(row.last_attempt_version ?? 0);
    const isDeleteAttempt = attemptOpRank === OP_RANK_DELETE;
    const isServingDeleted = String(row.serving_status || "").toUpperCase() === "DELETED";

    if (rowState.isIssue) {
      tr.className = "sync-row-failed";
    }

    const sourceType = String(row.source_type || "");
    const sourceKey = String(row.source_key || "");
    const typeLabel = sourceType === "POLICY_DOC" ? "규정" : "게시글";
    const displayKey = sourceType === "BOARD_POST" && sourceKey.length > 8 ? sourceKey.slice(0, 8) : sourceKey;
    const matchedTitle = String(row.title || "").trim() || resolveDocumentTitleFn(sourceType, sourceKey);

    // Col 1: Document (Title first, quiet type + code below)
    const tdDoc = document.createElement("td");
    const docWrap = document.createElement("div");
    docWrap.className = "sync-doc-cell";
    const titleSpan = document.createElement("span");
    titleSpan.className = "sync-doc-title";
    titleSpan.textContent = matchedTitle || `${typeLabel} ${displayKey}`;
    const subSpan = document.createElement("span");
    subSpan.className = "sync-doc-sub num-tabular";
    subSpan.textContent = `${typeLabel} · ${displayKey}`;
    subSpan.title = sourceKey;
    docWrap.appendChild(titleSpan);
    docWrap.appendChild(subSpan);
    tdDoc.appendChild(docWrap);

    // Col 2: Operation
    const tdOp = document.createElement("td");
    tdOp.dataset.label = "작업";
    tdOp.className = "cell-nowrap cell-muted";
    if (sourceType === "POLICY_DOC") {
      tdOp.textContent = isDeleteAttempt ? `v${attemptVersion} 비활성화` : `v${attemptVersion} 반영`;
    } else {
      tdOp.textContent = isDeleteAttempt ? `v${attemptVersion} 삭제` : `v${attemptVersion} 반영`;
    }

    // Col 3: Status (2-axis serving/attempt matrix)
    const tdStatus = document.createElement("td");
    tdStatus.dataset.label = "상태";
    const stWrap = document.createElement("span");
    stWrap.className = "status-inline";
    const dot = document.createElement("span");
    dot.setAttribute("aria-hidden", "true");
    dot.className =
      rowState.tone === "danger"
        ? "dot dot-danger"
        : rowState.tone === "warn"
          ? "dot dot-warn"
          : "dot dot-ok";
    stWrap.appendChild(dot);
    stWrap.appendChild(document.createTextNode(rowState.label));
    tdStatus.appendChild(stWrap);

    // Col 4: Human Error Hint + Actionable "문서 열기" link
    const tdAction = document.createElement("td");
    tdAction.dataset.label = "상세";
    const actionWrap = document.createElement("div");
    actionWrap.className = "sync-action-cell";

    const retries = Number(row.retry_count ?? 0);
    if (row.last_error_code) {
      const errSpan = document.createElement("span");
      errSpan.className = "sync-err-msg";
      const errLabel = formatSyncErrorLabel(row.last_error_code);
      errSpan.textContent = retries > 0 ? `${errLabel} (재시도 ${retries}회)` : errLabel;
      errSpan.title = String(row.last_error_code);
      actionWrap.appendChild(errSpan);
    }

    const canOpenDocument = !isServingDeleted && (rowState.isIssue || Boolean(matchedTitle));
    if (canOpenDocument) {
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "sync-open-btn";
      openBtn.appendChild(document.createTextNode("문서 열기"));
      openBtn.appendChild(createIcon("ico-arrow-up-right", "icon-xs"));
      openBtn.addEventListener("click", () => openDocumentFn(sourceType, sourceKey, matchedTitle));
      actionWrap.appendChild(openBtn);
    } else if (!row.last_error_code) {
      const dash = document.createElement("span");
      dash.className = "cell-faint";
      dash.textContent = "-";
      actionWrap.appendChild(dash);
    }
    tdAction.appendChild(actionWrap);

    // Col 5: Timestamp
    const tdTime = document.createElement("td");
    tdTime.dataset.label = "반영 시각";
    tdTime.className = "num-tabular cell-nowrap cell-faint";
    tdTime.textContent = formatDateTimeMin(row.updated_at);

    tr.appendChild(tdDoc);
    tr.appendChild(tdOp);
    tr.appendChild(tdStatus);
    tr.appendChild(tdAction);
    tr.appendChild(tdTime);
    syncStatesTbody.appendChild(tr);
  }
  renderSyncPagination({ knowledgeUnavailable: false });
}

export function rerenderSyncTableTitles() {
  if (!state.lastSyncData) {
    return;
  }
  const knowledgeOk = state.lastSyncData.knowledge_status === "ok";
  const items = Array.isArray(state.lastSyncData.items) ? state.lastSyncData.items : [];
  renderRecentSyncStates(items, {
    knowledgeUnavailable: !knowledgeOk,
    workerCounts: state.lastSyncData.worker_counts || null,
  });
}

export async function pollRagSyncStatus(force = false) {
  if (!force && (state.syncInFlight || document.hidden || state.syncPage > 1)) {
    return;
  }
  if (force && syncFetchController) {
    syncFetchController.abort();
  }
  const controller = new AbortController();
  syncFetchController = controller;
  const seq = ++syncFetchSeq;
  const timeoutSignal = AbortSignal.timeout(POLL_TIMEOUT_MS);
  const combinedSignal =
    typeof AbortSignal.any === "function" ? AbortSignal.any([controller.signal, timeoutSignal]) : controller.signal;

  state.syncInFlight = true;
  try {
    const params = new URLSearchParams({
      status: state.syncFilter,
      page: String(state.syncPage),
      size: String(state.syncSize),
    });
    const res = await fetch(`/api/v1/rag/sync-status?${params.toString()}`, {
      signal: combinedSignal,
      priority: "low",
    });
    if (!res.ok) {
      throw await extractApiError(res);
    }
    const data = await res.json();
    if (seq !== syncFetchSeq) {
      return;
    }
    const hadPreviousData = Boolean(state.lastSyncData);

    const pending = Number(data.outbox_pending ?? 0);
    const publishing = Number(data.outbox_publishing ?? 0);
    const outboxDlq = Number(data.outbox_dead_letter ?? 0);
    const queued = pending + publishing;
    const knowledgeStatus = String(data.knowledge_status ?? "unavailable");
    const worker = data.worker_counts;
    const serving = data.serving_counts;
    const items = Array.isArray(data.items) ? data.items : [];

    if (knowledgeStatus !== "ok" || !worker || typeof worker !== "object") {
      state.syncConsecutiveErrors += 1;
      // 배경 주기 폴링의 1회 일시 단절(keep-alive 재연결 등)은 직전 정상 스냅샷을 유지한 채 다음 주기에 재확인한다.
      if (!force && hadPreviousData && state.syncConsecutiveErrors < 2) {
        return;
      }
      state.lastSyncData = data;
      state.syncTotalItems = 0;
      state.syncTotalPages = 0;
      state.syncHasNext = false;
      state.syncHasPrev = false;
      syncTableWrap.dataset.stale = "false";

      const now = new Date();
      const hh = String(now.getHours()).padStart(2, "0");
      const mi = String(now.getMinutes()).padStart(2, "0");
      const ss = String(now.getSeconds()).padStart(2, "0");
      const timeSpan = document.createElement("span");
      timeSpan.className = "num-tabular";
      timeSpan.textContent = `${hh}:${mi}:${ss}`;
      syncLastUpdated.replaceChildren(document.createTextNode("· 마지막 확인 "), timeSpan);

      setMetricValue(statOutboxQueued, queued, queued > 0 ? "warn" : "");
      statOutboxQueuedCaption.hidden = queued === 0;
      statOutboxQueuedCaption.textContent = queued > 0 ? `대기 ${pending} · 전송 중 ${publishing}` : "";
      sysOutboxRaw.textContent = `PENDING ${pending} · PUBLISHING ${publishing} · DEAD_LETTER ${outboxDlq}`;

      setMetricValue(statWorkerSynced, "-");
      setMetricValue(statWorkerFailed, "-");
      setMetricValue(statTotalDlq, outboxDlq, outboxDlq > 0 ? "danger" : "");
      sysWorkerRaw.textContent = `knowledge_status: ${knowledgeStatus}`;

      syncHeadline.textContent = "AI 검색 저장소에 연결할 수 없습니다";
      syncSubcopy.hidden = false;
      syncSubcopy.textContent = "저장한 문서는 대기 중이며, 연결이 복구되면 반영됩니다.";
      showScopedBanner(
        syncBanner,
        syncBannerDot,
        syncBannerText,
        syncBannerActions,
        "warn",
        "현재 대기 건수만 확인할 수 있습니다.",
        [{ label: "다시 확인", className: "btn btn-secondary btn-xs", onClick: () => void refreshAllTelemetry(true) }]
      );
      renderRecentSyncStates([], { knowledgeUnavailable: true });
      updateNavSyncBadge({ tone: "danger", label: "오류", visible: true });
      return;
    }

    const totalPages = Number(data.total_pages ?? 0);
    if (state.syncPage > 1 && totalPages > 0 && state.syncPage > totalPages) {
      state.syncPage = totalPages;
      state.syncInFlight = false;
      await pollRagSyncStatus(true);
      return;
    }

    state.lastSyncData = data;
    state.syncPage = totalPages === 0 ? 1 : Number(data.page ?? state.syncPage);
    state.syncSize = Number(data.size ?? state.syncSize);
    state.syncTotalItems = Number(data.total_items ?? items.length);
    state.syncTotalPages = totalPages;
    state.syncHasNext = Boolean(data.has_next);
    state.syncHasPrev = Boolean(data.has_prev);
    syncTableWrap.dataset.stale = "false";

    const now = new Date();
    const hh = String(now.getHours()).padStart(2, "0");
    const mi = String(now.getMinutes()).padStart(2, "0");
    const ss = String(now.getSeconds()).padStart(2, "0");
    const timeSpan = document.createElement("span");
    timeSpan.className = "num-tabular";
    timeSpan.textContent = `${hh}:${mi}:${ss}`;
    syncLastUpdated.replaceChildren(document.createTextNode("· 마지막 확인 "), timeSpan);

    setMetricValue(statOutboxQueued, queued, queued > 0 ? "warn" : "");
    statOutboxQueuedCaption.hidden = queued === 0;
    statOutboxQueuedCaption.textContent = queued > 0 ? `대기 ${pending} · 전송 중 ${publishing}` : "";
    sysOutboxRaw.textContent = `PENDING ${pending} · PUBLISHING ${publishing} · DEAD_LETTER ${outboxDlq}`;

    state.syncConsecutiveErrors = 0;
    syncBanner.hidden = true;
    const synced = Number(worker.synced ?? 0);
    const failed = Number(worker.failed ?? 0);
    const workerDlq = Number(worker.dead_letter ?? 0);
    const servingActive = Number(serving?.active ?? 0);
    const servingDeleted = Number(serving?.deleted ?? 0);
    const servingNone = Number(serving?.none ?? 0);
    const totalDlq = outboxDlq + workerDlq;
    const totalIssues = failed + totalDlq;

    setMetricValue(statWorkerSynced, servingActive);
    setMetricValue(statWorkerFailed, failed, failed > 0 ? "warn" : "");
    setMetricValue(statTotalDlq, totalDlq, totalDlq > 0 ? "danger" : "");
    sysWorkerRaw.textContent =
      `serving: ACTIVE ${servingActive} · DELETED ${servingDeleted} · NONE ${servingNone} | ` +
      `worker: SYNCED ${synced} · FAILED ${failed} · DEAD_LETTER ${workerDlq}`;

    if (totalIssues > 0) {
      syncHeadline.textContent = `AI 검색에 반영되지 않은 문서가 ${totalIssues}건 있습니다`;
      syncSubcopy.hidden = false;
      syncSubcopy.textContent = "실패한 문서를 열어 다시 저장하면 검색에 반영됩니다.";
      updateNavSyncBadge({
        tone: totalDlq > 0 ? "danger" : "warn",
        label: String(totalIssues),
        visible: true,
      });
    } else if (queued > 0) {
      syncHeadline.textContent = `문서 ${queued}건을 AI 검색에 반영하고 있습니다`;
      syncSubcopy.hidden = false;
      syncSubcopy.textContent = "반영이 끝나면 AI 채팅에서 바로 검색됩니다.";
      updateNavSyncBadge({ tone: "warn", label: String(queued), visible: true });
    } else {
      syncHeadline.textContent = "모든 문서가 AI 검색에 반영되었습니다";
      syncSubcopy.hidden = true;
      syncSubcopy.textContent = "";
      updateNavSyncBadge({ visible: false });
    }

    renderRecentSyncStates(items, { knowledgeUnavailable: false, workerCounts: worker });
  } catch (err) {
    if (err?.name === "AbortError" && seq !== syncFetchSeq) {
      return;
    }
    state.syncConsecutiveErrors += 1;
    if (!force && state.lastSyncData && state.syncConsecutiveErrors < 2) {
      return;
    }
    const errText = err instanceof Error ? err.message : String(err);
    updateNavSyncBadge({ tone: "danger", label: "오류", visible: true });
    showScopedBanner(
      syncBanner,
      syncBannerDot,
      syncBannerText,
      syncBannerActions,
      "error",
      `동기화 상태를 불러오지 못했습니다 (${errText}).`,
      [{ label: "다시 시도", className: "btn btn-secondary btn-xs", onClick: () => void refreshAllTelemetry(true) }]
    );
    if (state.lastSyncData) {
      syncTableWrap.dataset.stale = "true";
    } else {
      syncHeadline.textContent = "동기화 상태를 확인할 수 없습니다";
      renderErrorTableRow(syncStatesTbody, 5, `조회 실패: ${errText}`, () => void pollRagSyncStatus(true));
    }
  } finally {
    if (seq === syncFetchSeq) {
      state.syncInFlight = false;
    }
  }
}

export async function refreshAllTelemetry(force = false) {
  syncRefreshBtn.disabled = true;
  try {
    await Promise.all([pollReady(force), pollRagSyncStatus(force)]);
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
      if (state.syncPage === 1) {
        void pollRagSyncStatus(false);
      }
    }
  }, POLL_INTERVAL_MS);
}

export function initSyncView({ resolveDocumentTitle, openDocument }) {
  resolveDocumentTitleFn = resolveDocumentTitle;
  openDocumentFn = openDocument;

  if (autoPollLabel) {
    autoPollLabel.textContent = `자동 갱신 (${POLL_INTERVAL_MS / 1000}초)`;
  }

  autoPollCheckbox.addEventListener("change", () => {
    state.autoPoll = autoPollCheckbox.checked;
    restartPollingLoop();
    renderSyncPagination({ knowledgeUnavailable: state.lastSyncData?.knowledge_status !== "ok" });
  });

  syncLimitSelect.addEventListener("change", () => {
    state.syncSize = Number(syncLimitSelect.value) || 20;
    state.syncPage = 1;
    void pollRagSyncStatus(true);
  });

  syncRefreshBtn.addEventListener("click", () => void refreshAllTelemetry(true));

  for (const btn of [syncTabAll, syncTabIssues]) {
    btn.addEventListener("click", () => {
      state.syncFilter = btn.dataset.syncTab || "all";
      state.syncPage = 1;
      syncFilterTabsUi();
      void pollRagSyncStatus(true);
    });
  }

  document.querySelectorAll("[data-sync-filter-card]").forEach((cardBtn) => {
    cardBtn.addEventListener("click", () => {
      state.syncFilter = cardBtn.dataset.syncFilterCard || "all";
      state.syncPage = 1;
      syncFilterTabsUi();
      void pollRagSyncStatus(true);
    });
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.autoPoll && state.activeView === "sync") {
      void pollReady(false);
      if (state.syncPage === 1) {
        void pollRagSyncStatus(false);
      }
    }
  });
}
