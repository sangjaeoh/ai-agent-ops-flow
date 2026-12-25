import { buildUserHeaders, extractApiError } from "../api.js";
import { openConfirmDialog } from "../components/confirm-dialog.js";
import {
  CHAT_COUNTER_VISIBLE_CHARS,
  CHAT_WARN_CHARS,
  MAX_CHAT_CHARS,
  MAX_RECENT_THREADS,
  PENDING_HITL_SESSION_PREFIX,
  formatHitlArgEntry,
  groupCitationsByDocument,
  isValidUuid,
  normalizeThreadTitle,
  sortHitlArgEntries,
} from "../config.js";
import { createIcon, formatShortTime, setIconHref, showScopedBanner } from "../dom.js";
import { renderMarkdownInto } from "../markdown.js";
import { consumeSseStream } from "../sse.js";
import { state } from "../state.js";

const threadIdDisplay = document.getElementById("thread-id-display");
const copyThreadBtn = document.getElementById("copy-thread-btn");
const resetThreadBtn = document.getElementById("reset-thread-btn");
const toggleThreadLookupBtn = document.getElementById("toggle-thread-lookup-btn");
const loadThreadForm = document.getElementById("load-thread-form");
const threadLoadInput = document.getElementById("thread-load-input");
const loadThreadBtn = document.getElementById("load-thread-btn");
const threadHistoryList = document.getElementById("thread-history-list");
const historyCountText = document.getElementById("history-count-text");

const chatScrollEl = document.getElementById("chat-scroll");
const chatBanner = document.getElementById("chat-banner");
const chatBannerDot = document.getElementById("chat-banner-dot");
const chatBannerText = document.getElementById("chat-banner-text");
const chatBannerActions = document.getElementById("chat-banner-actions");
const emptyStateEl = document.getElementById("empty-state");
const messagesEl = document.getElementById("messages");
const chatForm = document.getElementById("chat-form");
const messageInput = document.getElementById("message-input");
const composerLockNotice = document.getElementById("composer-lock-notice");
const sendBtn = document.getElementById("send-btn");
const sendBtnIcon = document.getElementById("send-btn-icon");
const streamStatusEl = document.getElementById("stream-status");
const charCounterEl = document.getElementById("char-counter");

let getUserIdFn = () => "";
let switchViewFn = () => {};
let onOpenCitationFn = () => {};
let onStreamingChangeFn = () => {};
let onCloseMobileDrawerFn = () => {};
let onHeaderUpdateFn = () => {};
let olderHistoryAbortController = null;

function abortOlderHistoryLoad() {
  if (olderHistoryAbortController) {
    olderHistoryAbortController.abort();
    olderHistoryAbortController = null;
  }
}

const NODE_STATUS_LABELS = Object.freeze({
  start: "질문을 확인하고 있습니다…",
  prepare_turn: "질문을 확인하고 있습니다…",
  agent_reasoner: "답변을 작성하고 있습니다…",
  execute_read_tools: "사내 규정과 정보를 확인하고 있습니다…",
  execute_write_tool: "승인된 작업을 실행하고 있습니다…",
  finalize_turn: "답변을 정리하고 있습니다…",
});

function formatNodeStatusLabel(node) {
  const key = String(node || "").trim();
  return NODE_STATUS_LABELS[key] || "처리 중…";
}

function showChatBanner(tone, message, buttons = []) {
  showScopedBanner(chatBanner, chatBannerDot, chatBannerText, chatBannerActions, tone, message, buttons);
}

export function formatChatHttpError(err, attemptedUserKey = "") {
  const userLabel = attemptedUserKey || getUserIdFn() || "현재 계정";
  if (err?.status === 400 && err?.code === "invalid_cursor") {
    return "페이지 커서가 유효하지 않습니다. 목록을 다시 불러와 주세요. (400)";
  }
  if (err?.status === 400 && err?.code === "bad_request" && attemptedUserKey) {
    return "사용자 키 형식이 올바르지 않습니다. 제어문자 없이 64자 이하로 입력해 주세요. (400)";
  }
  if (err?.status === 400) {
    return err?.detail || "요청 형식이 올바르지 않습니다. 입력 내용을 확인해 주세요. (400)";
  }
  if (err?.status === 401) {
    return "사용자 인증이 필요합니다. 우측 상단에서 등록된 사용자 키를 입력해 주세요. (401)";
  }
  if (err?.status === 403 && err?.code === "user_inactive") {
    return `비활성화된 계정(${userLabel})입니다. 활성 사용자 계정으로 전환해 주세요. (403)`;
  }
  if (err?.status === 422) {
    return "요청 형식이 올바르지 않습니다. 스레드 ID(UUID)와 입력 내용을 확인해 주세요. (422)";
  }
  return err instanceof Error ? err.message : String(err);
}

export function notifyChatAuthError(err, attemptedUserKey = "") {
  showChatBanner("error", formatChatHttpError(err, attemptedUserKey));
  streamStatusEl.textContent = "인증 확인 필요";
}

function clearChatError() {
  chatBannerText.textContent = "";
  chatBannerActions.replaceChildren();
  chatBanner.hidden = true;
}

function pendingHitlStorageKey(threadId) {
  return `${PENDING_HITL_SESSION_PREFIX}${getUserIdFn() || "default"}:${threadId}`;
}

function savePendingHitl(approvalData) {
  const tid = approvalData?.thread_id || state.currentThreadId;
  state.pendingHitl = approvalData ? { ...approvalData, thread_id: tid } : null;
  if (tid) {
    try {
      if (state.pendingHitl) {
        window.sessionStorage.setItem(pendingHitlStorageKey(tid), JSON.stringify(state.pendingHitl));
      } else {
        window.sessionStorage.removeItem(pendingHitlStorageKey(tid));
      }
    } catch {
      // sessionStorage를 쓸 수 없는 환경은 무시
    }
  }
  syncComposerLockUi();
}

function readCachedPendingHitl(threadId) {
  if (!threadId) {
    return null;
  }
  try {
    const raw = window.sessionStorage.getItem(pendingHitlStorageKey(threadId));
    const parsed = raw ? JSON.parse(raw) : null;
    return parsed && typeof parsed === "object" && parsed.approval_id ? parsed : null;
  } catch {
    return null;
  }
}

function clearPendingHitlForThread(threadId = state.currentThreadId) {
  state.pendingHitl = null;
  if (threadId) {
    try {
      window.sessionStorage.removeItem(pendingHitlStorageKey(threadId));
    } catch {
      // 무시
    }
  }
  syncComposerLockUi();
}

export function hasPendingHitl() {
  return Boolean(state.pendingHitl);
}

export async function confirmLeavePendingHitl(questionText = "다른 대화로 이동할까요?") {
  if (!state.pendingHitl) {
    return true;
  }
  const { confirmed } = await openConfirmDialog({
    title: "승인 대기 중인 요청이 있습니다",
    message: questionText,
    sub: "이 탭을 닫지 않으면 나중에 이 대화로 돌아와 다시 승인할 수 있습니다.",
    confirmLabel: "이동",
    tone: "primary",
  });
  return confirmed;
}

export function abortActiveStream() {
  if (state.activeAbortController) {
    state.activeAbortController.abort();
  }
}

function syncComposerLockUi() {
  const locked = Boolean(state.pendingHitl) && !state.isStreaming;
  chatForm.dataset.locked = String(locked);
  messageInput.disabled = locked;
  messageInput.hidden = locked;
  if (composerLockNotice) {
    composerLockNotice.hidden = !locked;
  }
  if (locked) {
    sendBtn.disabled = true;
    streamStatusEl.textContent = "승인 대기 중";
  } else if (!state.isStreaming) {
    messageInput.placeholder = "무엇이든 물어보세요...";
    sendBtn.disabled = !messageInput.value.trim();
    if (streamStatusEl.textContent === "승인 대기 중") {
      streamStatusEl.textContent = "Enter로 전송";
    }
  }
}

function setComposerStreamingState(streaming, { abortable = false } = {}) {
  state.isStreaming = streaming;
  resetThreadBtn.disabled = streaming;
  loadThreadBtn.disabled = streaming;
  onStreamingChangeFn(streaming);

  if (streaming && abortable) {
    sendBtn.disabled = false;
    sendBtn.type = "button";
    sendBtn.setAttribute("aria-label", "응답 생성 중단");
    sendBtn.title = "응답 생성 중단";
    sendBtn.dataset.mode = "abort";
    setIconHref(sendBtnIcon, "ico-stop");
  } else {
    sendBtn.type = "submit";
    sendBtn.setAttribute("aria-label", "메시지 전송");
    sendBtn.title = "메시지 전송";
    delete sendBtn.dataset.mode;
    setIconHref(sendBtnIcon, "ico-arrow-up");
    sendBtn.disabled = streaming || Boolean(state.pendingHitl) || !messageInput.value.trim();
  }
  if (!streaming) {
    syncComposerLockUi();
  }
}

export function updateCharCounter() {
  const len = messageInput.value.length;
  charCounterEl.textContent = `${len.toLocaleString("ko-KR")} / ${MAX_CHAT_CHARS.toLocaleString("ko-KR")}`;
  charCounterEl.dataset.warn = String(len >= CHAT_WARN_CHARS);
  charCounterEl.hidden = len < CHAT_COUNTER_VISIBLE_CHARS;
  if (!state.isStreaming && !state.pendingHitl) {
    sendBtn.disabled = !messageInput.value.trim();
  }
}

const STICKY_SCROLL_THRESHOLD_PX = 48;
let autoScrollPinned = true;
let lastScrollTop = 0;

function scrollChatToBottom() {
  if (chatScrollEl.clientHeight <= 0) {
    return;
  }
  chatScrollEl.scrollTop = chatScrollEl.scrollHeight;
  lastScrollTop = chatScrollEl.scrollTop;
}

function hasActiveChatSelection() {
  const sel = window.getSelection?.();
  if (!sel || sel.isCollapsed) {
    return false;
  }
  return Boolean(
    (sel.anchorNode && chatScrollEl.contains(sel.anchorNode)) ||
      (sel.focusNode && chatScrollEl.contains(sel.focusNode))
  );
}

function shouldFollowChatScroll() {
  return autoScrollPinned && !hasActiveChatSelection();
}

let threadsFetchSeq = 0;
let threadsLoadState = "idle"; // "idle" | "loading" | "error"

function sanitizeThreadItems(rawItems) {
  if (!Array.isArray(rawItems)) {
    return [];
  }
  const clean = [];
  for (const item of rawItems) {
    if (!item || typeof item !== "object" || typeof item.thread_id !== "string") {
      continue;
    }
    const threadId = item.thread_id.trim();
    if (!threadId) {
      continue;
    }
    clean.push({
      thread_id: threadId,
      title: typeof item.title === "string" ? item.title : "",
      created_at: typeof item.created_at === "string" ? item.created_at : "",
      updated_at: typeof item.updated_at === "string" ? item.updated_at : "",
    });
    if (clean.length >= MAX_RECENT_THREADS) {
      break;
    }
  }
  return clean;
}

export async function loadChatThreads({ silent = false } = {}) {
  const reqSeq = ++threadsFetchSeq;
  const reqUserId = getUserIdFn();
  if (!silent) {
    state.threads = [];
    threadsLoadState = "loading";
    renderThreadHistoryList();
  }

  try {
    const response = await fetch(`/api/v1/chat/threads?limit=${MAX_RECENT_THREADS}`, {
      headers: buildUserHeaders(reqUserId),
    });
    if (!response.ok) {
      throw await extractApiError(response);
    }
    const data = await response.json();
    if (reqSeq !== threadsFetchSeq || reqUserId !== getUserIdFn()) {
      return;
    }
    state.threads = sanitizeThreadItems(data?.items);
    threadsLoadState = "idle";
    if (state.currentThreadId) {
      const matched = state.threads.find((t) => t.thread_id === state.currentThreadId);
      if (matched?.title) {
        state.currentThreadTitle = matched.title;
        state.pendingThreadTitle = matched.title;
        onHeaderUpdateFn();
      }
    }
    renderThreadHistoryList();
  } catch {
    if (reqSeq !== threadsFetchSeq || reqUserId !== getUserIdFn()) {
      return;
    }
    if (!silent) {
      threadsLoadState = "error";
      renderThreadHistoryList();
    }
  }
}

function upsertThreadHistoryEntry(threadId, titleCandidate = "", { render = true } = {}) {
  if (!threadId) {
    return;
  }
  const nowIso = new Date().toISOString();
  const existingIndex = state.threads.findIndex((t) => t.thread_id === threadId);
  const cleanTitle = normalizeThreadTitle(titleCandidate);
  threadsLoadState = "idle";
  threadsFetchSeq += 1;

  if (existingIndex >= 0) {
    const prev = state.threads[existingIndex];
    const resolvedTitle = prev.title || cleanTitle || normalizeThreadTitle(state.pendingThreadTitle) || threadId;
    const updated = {
      ...prev,
      thread_id: threadId,
      title: resolvedTitle,
      updated_at: nowIso,
    };
    state.threads.splice(existingIndex, 1);
    state.threads.unshift(updated);
    state.currentThreadTitle = resolvedTitle;
  } else {
    const resolvedTitle = cleanTitle || normalizeThreadTitle(state.pendingThreadTitle) || threadId;
    state.threads.unshift({
      thread_id: threadId,
      title: resolvedTitle,
      created_at: nowIso,
      updated_at: nowIso,
    });
    state.currentThreadTitle = resolvedTitle;
  }
  if (state.threads.length > MAX_RECENT_THREADS) {
    state.threads.length = MAX_RECENT_THREADS;
  }
  if (render) {
    renderThreadHistoryList();
  }
}

function renderThreadHistoryList() {
  if (historyCountText) {
    historyCountText.textContent = state.threads.length > 0 ? `(${state.threads.length})` : "";
  }
  threadHistoryList.replaceChildren();
  if (state.threads.length === 0) {
    const li = document.createElement("li");
    li.className = "thread-empty-note";
    if (threadsLoadState === "loading") {
      li.textContent = "최근 대화를 불러오는 중…";
    } else if (threadsLoadState === "error") {
      const msg = document.createElement("div");
      msg.textContent = "최근 대화를 불러오지 못했습니다.";
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.className = "btn btn-secondary btn-xs";
      retryBtn.textContent = "다시 시도";
      retryBtn.addEventListener("click", () => void loadChatThreads());
      li.appendChild(msg);
      li.appendChild(retryBtn);
    } else {
      li.textContent = "최근 대화가 없습니다.";
    }
    threadHistoryList.appendChild(li);
    return;
  }

  for (const item of state.threads) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "thread-item-btn";
    if (item.thread_id === state.currentThreadId) {
      btn.setAttribute("aria-current", "true");
    }

    const titleEl = document.createElement("span");
    titleEl.className = "thread-item-title";
    titleEl.textContent = item.title || item.thread_id;

    const metaEl = document.createElement("span");
    metaEl.className = "thread-item-meta";
    metaEl.textContent = formatShortTime(item.updated_at);

    btn.appendChild(titleEl);
    btn.appendChild(metaEl);
    btn.addEventListener("click", async () => {
      if (state.isStreaming) {
        return;
      }
      if (item.thread_id !== state.currentThreadId) {
        const ok = await confirmLeavePendingHitl("다른 대화로 이동할까요?");
        if (!ok) {
          return;
        }
      }
      switchViewFn("chat");
      onCloseMobileDrawerFn();
      if (item.thread_id !== state.currentThreadId || messagesEl.childElementCount === 0) {
        void loadThreadHistoryById(item.thread_id);
      }
    });
    li.appendChild(btn);
    threadHistoryList.appendChild(li);
  }
}

export function updateThreadDisplay() {
  if (state.currentThreadId) {
    const shortId =
      state.currentThreadId.length > 14 ? state.currentThreadId.slice(0, 12) : state.currentThreadId;
    threadIdDisplay.textContent = shortId;
    threadIdDisplay.title = state.currentThreadId;
    copyThreadBtn.hidden = false;
    renderThreadHistoryList();
  } else {
    state.currentThreadTitle = "";
    threadIdDisplay.textContent = "";
    threadIdDisplay.title = "";
    copyThreadBtn.hidden = true;
    renderThreadHistoryList();
  }
  onHeaderUpdateFn();
}

export function resetChatStage({ focusComposer = false, statusText = "Enter로 전송" } = {}) {
  abortOlderHistoryLoad();
  state.currentThreadId = null;
  state.currentThreadTitle = "";
  state.pendingThreadTitle = "";
  state.historyNextCursor = null;
  state.historyHasMore = false;
  state.pendingHitl = null;
  autoScrollPinned = true;
  lastScrollTop = 0;
  updateThreadDisplay();
  clearChatError();
  messagesEl.replaceChildren();
  emptyStateEl.hidden = false;
  streamStatusEl.textContent = statusText;
  syncComposerLockUi();
  if (focusComposer) {
    messageInput.focus();
  }
}

function appendUserMessage(text, { followScroll = true } = {}) {
  emptyStateEl.hidden = true;
  const turn = document.createElement("article");
  turn.className = "msg-turn user";

  const bubble = document.createElement("div");
  bubble.className = "msg-user-bubble";
  bubble.textContent = text;

  turn.appendChild(bubble);
  messagesEl.appendChild(turn);
  if (followScroll) {
    scrollChatToBottom();
  }
  return turn;
}

function appendAssistantMessage(initialText = "", { followScroll = true } = {}) {
  emptyStateEl.hidden = true;
  const turn = document.createElement("article");
  turn.className = "msg-turn assistant";

  const head = document.createElement("div");
  head.className = "msg-assistant-head";
  head.hidden = true;

  const liveStatus = document.createElement("span");
  liveStatus.className = "msg-live-status";
  head.appendChild(liveStatus);

  const body = document.createElement("div");
  body.className = "msg-assistant-body md-body";

  const extras = document.createElement("div");
  extras.className = "msg-extras";

  turn.appendChild(head);
  turn.appendChild(body);
  turn.appendChild(extras);
  messagesEl.appendChild(turn);

  const card = {
    turn,
    head,
    liveStatus,
    body,
    extras,
    rawText: initialText || "",
    renderFrameId: null,
  };

  if (card.rawText) {
    renderMarkdownInto(card.body, card.rawText);
  }
  if (followScroll && shouldFollowChatScroll()) {
    scrollChatToBottom();
  }
  return card;
}

function cancelPendingCardRender(card) {
  if (!card || card.renderFrameId === null) {
    return;
  }
  window.cancelAnimationFrame(card.renderFrameId);
  card.renderFrameId = null;
}

function applyCardMarkdown(card, textToRender, { followScroll = true } = {}) {
  renderMarkdownInto(card.body, textToRender);
  if (followScroll && shouldFollowChatScroll()) {
    scrollChatToBottom();
  }
}

function scheduleCardMarkdownRender(card) {
  if (card.renderFrameId !== null) {
    return;
  }
  card.renderFrameId = window.requestAnimationFrame(() => {
    card.renderFrameId = null;
    if (!card.body.isConnected) {
      return;
    }
    applyCardMarkdown(card, card.rawText);
  });
}

function flushCardMarkdown(card, fallbackText = "", { followScroll = true } = {}) {
  cancelPendingCardRender(card);
  applyCardMarkdown(card, card.rawText || fallbackText, { followScroll });
}

function setAssistantLiveStatus(card, text, dotClass = "") {
  if (!text) {
    card.head.hidden = true;
    card.liveStatus.replaceChildren();
    return;
  }
  card.head.hidden = false;
  card.liveStatus.replaceChildren();
  if (dotClass) {
    const d = document.createElement("span");
    d.className = `dot ${dotClass}`;
    d.setAttribute("aria-hidden", "true");
    card.liveStatus.appendChild(d);
  }
  card.liveStatus.appendChild(document.createTextNode(text));
}

function renderSources(card, items, { followScroll = true } = {}) {
  const docs = groupCitationsByDocument(items);
  if (docs.length === 0) {
    return;
  }
  const prev = card.extras.querySelector(".citations-box");
  if (prev) {
    prev.remove();
  }

  const box = document.createElement("details");
  box.className = "citations-box";
  box.open = true;

  const head = document.createElement("summary");
  head.className = "citations-head";
  head.appendChild(createIcon("ico-policy", "icon-xs"));
  head.appendChild(document.createTextNode(`참조 문서 ${docs.length}건`));
  head.appendChild(createIcon("ico-chevron", "icon-xs chevron"));

  const list = document.createElement("ul");
  list.className = "citations-list";

  for (const doc of docs) {
    const li = document.createElement("li");
    li.className = "citation-item";

    const kindLabel = doc.sourceType === "POLICY_DOC" ? "규정" : "게시글";

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "citation-link-btn";
    btn.title = "문서 열기";

    const kindSpan = document.createElement("span");
    kindSpan.className = "citation-kind";
    kindSpan.textContent = kindLabel;

    const sep1 = document.createElement("span");
    sep1.className = "citation-sep";
    sep1.setAttribute("aria-hidden", "true");
    sep1.textContent = "·";

    const titleSpan = document.createElement("span");
    titleSpan.className = "citation-title";
    titleSpan.textContent = doc.title;

    btn.appendChild(kindSpan);
    btn.appendChild(sep1);
    btn.appendChild(titleSpan);

    if (doc.displayCode) {
      const sep2 = document.createElement("span");
      sep2.className = "citation-sep";
      sep2.setAttribute("aria-hidden", "true");
      sep2.textContent = "·";
      const codeSpan = document.createElement("span");
      codeSpan.className = "citation-code";
      codeSpan.textContent =
        doc.chunkCount > 1 ? `${doc.displayCode} (${doc.chunkCount}곳)` : doc.displayCode;
      btn.appendChild(sep2);
      btn.appendChild(codeSpan);
    }

    btn.appendChild(createIcon("ico-arrow-up-right", "icon-xs"));
    btn.addEventListener("click", () => {
      if (doc.target) {
        onOpenCitationFn(doc.target);
      }
    });

    const scoreSpan = document.createElement("span");
    scoreSpan.className = "citation-score";
    scoreSpan.textContent = typeof doc.score === "number" ? doc.score.toFixed(2) : "";

    li.appendChild(btn);
    if (scoreSpan.textContent) {
      li.appendChild(scoreSpan);
    }
    list.appendChild(li);
  }

  box.appendChild(head);
  box.appendChild(list);
  card.extras.appendChild(box);
  if (followScroll && shouldFollowChatScroll()) {
    scrollChatToBottom();
  }
}

function handleSseEvent(parsed, card, streamState) {
  const { event: evt, data } = parsed;

  if (evt === "status") {
    if (data.thread_id && streamState.syncedThreadId !== data.thread_id) {
      streamState.syncedThreadId = data.thread_id;
      state.currentThreadId = data.thread_id;
      upsertThreadHistoryEntry(data.thread_id, "", { render: false });
      updateThreadDisplay();
    }
    const statusLabel = formatNodeStatusLabel(data.node);
    setAssistantLiveStatus(card, statusLabel, "dot-ok");
    streamStatusEl.textContent = statusLabel;
  } else if (evt === "token") {
    card.rawText += data.content || "";
    scheduleCardMarkdownRender(card);
  } else if (evt === "sources") {
    renderSources(card, data.items);
  } else if (evt === "approval_required") {
    streamState.receivedApprovalRequired = true;
    if (data.thread_id) {
      streamState.syncedThreadId = data.thread_id;
      state.currentThreadId = data.thread_id;
      upsertThreadHistoryEntry(data.thread_id, "", { render: false });
      updateThreadDisplay();
    }
    setAssistantLiveStatus(card, "");
    if (!card.rawText) {
      card.rawText = "아래 작업을 진행하기 전에 확인이 필요합니다.";
    }
    flushCardMarkdown(card);
    savePendingHitl(data);
    renderHitlApprovalPanel(card, data);
  } else if (evt === "done") {
    streamState.receivedDone = true;
    if (data.thread_id) {
      streamState.syncedThreadId = data.thread_id;
      state.currentThreadId = data.thread_id;
      upsertThreadHistoryEntry(data.thread_id, "", { render: false });
      updateThreadDisplay();
    }
    flushCardMarkdown(card);
    setAssistantLiveStatus(card, "");
    streamStatusEl.textContent = "Enter로 전송";
  } else if (evt === "error") {
    streamState.receivedError = true;
    streamState.retryableError = Boolean(data.retryable);
    setAssistantLiveStatus(card, `오류 (${data.code})`, "dot-danger");
    showChatBanner("error", `응답 생성 중 오류가 발생했습니다 (${data.code}): ${data.message}`);
    streamStatusEl.textContent = "오류 발생";
    flushCardMarkdown(card, "(응답을 완료하지 못했습니다)");
  }
}

function formatHitlTitle(toolName) {
  if (toolName === "send_team_webhook") {
    return "알림 발송 승인";
  }
  return "작업 실행 승인";
}

function renderHitlApprovalPanel(card, approvalData, { followScroll = true } = {}) {
  state.hitlCounter += 1;
  const panelId = `hitl-${state.hitlCounter}`;
  const titleId = `${panelId}-title`;
  const commentId = `${panelId}-comment`;

  const box = document.createElement("section");
  box.className = "hitl-box";
  box.dataset.approvalId = String(approvalData.approval_id || "");
  box.setAttribute("aria-labelledby", titleId);

  const head = document.createElement("div");
  head.className = "hitl-head";

  const heading = document.createElement("h3");
  heading.id = titleId;
  heading.className = "hitl-title";
  heading.appendChild(createIcon("ico-shield", "icon-sm"));
  heading.appendChild(document.createTextNode(formatHitlTitle(approvalData.tool_name)));

  const stateBadge = document.createElement("span");
  stateBadge.className = "hitl-state-badge";
  stateBadge.dataset.state = "pending";
  const badgeDot = document.createElement("span");
  badgeDot.className = "dot dot-warn";
  badgeDot.setAttribute("aria-hidden", "true");
  const badgeText = document.createElement("span");
  badgeText.textContent = "승인 대기";
  stateBadge.appendChild(badgeDot);
  stateBadge.appendChild(badgeText);

  head.appendChild(heading);
  head.appendChild(stateBadge);

  // Structured human-readable Key-Value summary (channel_key -> title -> message)
  const dl = document.createElement("dl");
  dl.className = "hitl-kv-list";
  const argsObj =
    approvalData.arguments && typeof approvalData.arguments === "object" ? approvalData.arguments : {};
  const argEntries = sortHitlArgEntries(argsObj);
  if (argEntries.length === 0) {
    const row = document.createElement("div");
    row.className = "hitl-kv-row";
    const dt = document.createElement("dt");
    dt.className = "hitl-kv-label";
    dt.textContent = "요청 내용";
    const dd = document.createElement("dd");
    dd.className = "hitl-kv-value";
    dd.textContent = "(없음)";
    row.appendChild(dt);
    row.appendChild(dd);
    dl.appendChild(row);
  } else {
    for (const [k, v] of argEntries) {
      const formatted = formatHitlArgEntry(k, v);
      const row = document.createElement("div");
      row.className = "hitl-kv-row";
      const dt = document.createElement("dt");
      dt.className = "hitl-kv-label";
      dt.textContent = formatted.label;
      const dd = document.createElement("dd");
      dd.className = "hitl-kv-value";
      dd.textContent = formatted.value;
      row.appendChild(dt);
      row.appendChild(dd);
      dl.appendChild(row);
    }
  }

  // Collapsible Raw JSON & Technical Metadata
  const rawDetails = document.createElement("details");
  rawDetails.className = "hitl-raw-details";
  const rawSummary = document.createElement("summary");
  rawSummary.appendChild(document.createTextNode("요청 데이터 보기"));
  rawSummary.appendChild(createIcon("ico-chevron", "icon-xs"));
  const rawMeta = document.createElement("div");
  rawMeta.className = "hitl-raw-meta";
  rawMeta.textContent = `도구: ${approvalData.tool_name || "unknown"} · ID: ${approvalData.approval_id || "-"}`;
  const argsPre = document.createElement("pre");
  argsPre.className = "hitl-args";
  argsPre.textContent = JSON.stringify(argsObj, null, 2);
  rawDetails.appendChild(rawSummary);
  rawDetails.appendChild(rawMeta);
  rawDetails.appendChild(argsPre);

  const foot = document.createElement("div");
  foot.className = "hitl-foot";

  const actionRow = document.createElement("div");
  actionRow.className = "hitl-action-row";

  const commentLabel = document.createElement("label");
  commentLabel.setAttribute("for", commentId);
  commentLabel.className = "visually-hidden";
  commentLabel.textContent = "사유 메모 (선택)";

  const commentInput = document.createElement("input");
  commentInput.id = commentId;
  commentInput.name = "comment";
  commentInput.type = "text";
  commentInput.maxLength = 500;
  commentInput.placeholder = "사유 메모 (선택, 알림 내용에는 포함되지 않음)";

  const btnGroup = document.createElement("div");
  btnGroup.className = "hitl-btn-group";

  const rejectBtn = document.createElement("button");
  rejectBtn.type = "button";
  rejectBtn.className = "btn btn-secondary";
  rejectBtn.dataset.action = "reject";
  rejectBtn.textContent = "거절";

  const approveBtn = document.createElement("button");
  approveBtn.type = "button";
  approveBtn.className = "btn btn-primary";
  approveBtn.dataset.action = "approve";
  approveBtn.textContent = "승인";

  btnGroup.appendChild(rejectBtn);
  btnGroup.appendChild(approveBtn);

  actionRow.appendChild(commentLabel);
  actionRow.appendChild(commentInput);
  actionRow.appendChild(btnGroup);

  const noteEl = document.createElement("div");
  noteEl.className = "hitl-note";
  noteEl.setAttribute("role", "status");
  noteEl.setAttribute("aria-live", "polite");

  foot.appendChild(actionRow);
  foot.appendChild(noteEl);

  box.appendChild(head);
  box.appendChild(dl);
  box.appendChild(rawDetails);
  box.appendChild(foot);

  card.extras.appendChild(box);
  if (followScroll && shouldFollowChatScroll()) {
    scrollChatToBottom();
  }

  const markResolved = (decision, memoText) => {
    box.dataset.resolved = "true";
    actionRow.hidden = true;
    stateBadge.dataset.state = decision === "approve" ? "approved" : "rejected";
    badgeDot.className = decision === "approve" ? "dot dot-ok" : "dot";
    badgeText.textContent = decision === "approve" ? "승인 완료" : "거절됨";
    const summaryText = decision === "approve" ? "승인하고 실행했습니다." : "요청을 거절했습니다.";
    noteEl.textContent = memoText ? `${summaryText} (메모: ${memoText})` : summaryText;
  };

  const showHistoryReloadOption = (message) => {
    noteEl.replaceChildren();
    const span = document.createElement("span");
    span.textContent = message;
    const reloadBtn = document.createElement("button");
    reloadBtn.type = "button";
    reloadBtn.className = "btn btn-secondary btn-xs";
    reloadBtn.textContent = "대화 다시 불러오기";
    reloadBtn.addEventListener("click", () => {
      const tid = approvalData.thread_id || state.currentThreadId;
      clearPendingHitlForThread(tid);
      if (tid) {
        void loadThreadHistoryById(tid);
      }
    });
    noteEl.appendChild(span);
    noteEl.appendChild(reloadBtn);
  };

  const handleDecision = async (decision) => {
    if (state.isStreaming || box.dataset.resolved === "true") {
      return;
    }
    abortOlderHistoryLoad();
    autoScrollPinned = true;
    clearChatError();
    const memoText = commentInput.value.trim();
    const clickedBtn = decision === "approve" ? approveBtn : rejectBtn;
    approveBtn.disabled = true;
    rejectBtn.disabled = true;
    commentInput.disabled = true;

    const controller = new AbortController();
    state.activeAbortController = controller;
    setComposerStreamingState(true, { abortable: true });

    noteEl.textContent = decision === "approve" ? "승인을 처리하고 있습니다…" : "거절을 처리하고 있습니다…";
    streamStatusEl.textContent = decision === "approve" ? "승인 처리 중…" : "거절 처리 중…";

    const targetThreadId = approvalData.thread_id || state.currentThreadId;
    let resumedCard = null;
    let enteredSseStream = false;
    let wasAborted = false;
    const streamState = {
      receivedDone: false,
      receivedError: false,
      receivedApprovalRequired: false,
      retryableError: false,
      syncedThreadId: null,
    };
    let shouldReenable = false;

    try {
      const response = await fetch("/api/v1/chat/resume", {
        method: "POST",
        headers: buildUserHeaders(getUserIdFn(), { "Content-Type": "application/json" }),
        body: JSON.stringify({
          thread_id: targetThreadId,
          approval_id: approvalData.approval_id,
          decision,
          comment: memoText || null,
        }),
        signal: controller.signal,
      });

      if (!response.ok) {
        const err = await extractApiError(response);
        if (err.status === 409 && err.code === "hitl_state_conflict") {
          clearPendingHitlForThread(targetThreadId);
          showHistoryReloadOption("이미 처리되었거나 만료된 승인 요청입니다.");
          return;
        }
        shouldReenable = true;
        throw err;
      }

      enteredSseStream = true;
      clearPendingHitlForThread(targetThreadId);
      resumedCard = appendAssistantMessage("");
      await consumeSseStream(response, (parsed) => handleSseEvent(parsed, resumedCard, streamState));

      if (streamState.receivedDone || streamState.receivedApprovalRequired) {
        markResolved(decision, memoText);
      } else if (streamState.receivedError) {
        showHistoryReloadOption("처리 중 오류가 발생했습니다. 대화를 다시 불러와 실행 여부를 확인해 주세요.");
      } else {
        flushCardMarkdown(resumedCard, "(답변이 완료되지 않았습니다)");
        showChatBanner("error", "답변이 중간에 끊겼습니다.");
        showHistoryReloadOption("답변이 중단되었습니다. 대화를 다시 불러와 상태를 확인해 주세요.");
      }
    } catch (err) {
      if (err instanceof Error && err.name === "AbortError") {
        wasAborted = true;
        if (resumedCard) {
          flushCardMarkdown(resumedCard, "", { followScroll: false });
          setAssistantLiveStatus(resumedCard, "응답 중단됨", "dot-warn");
        }
        streamStatusEl.textContent = "응답 중단됨";
        if (enteredSseStream) {
          showHistoryReloadOption("요청이 이미 전달되었습니다. 대화를 다시 불러와 실행 여부를 확인해 주세요.");
        } else {
          shouldReenable = true;
          noteEl.textContent = "취소되었습니다. 다시 선택해 주세요.";
        }
      } else {
        const msg = formatChatHttpError(err);
        showChatBanner("error", `승인 처리 실패: ${msg}`);
        if (err?.status === 401 || (err?.status === 403 && err?.code === "user_inactive")) {
          streamStatusEl.textContent = "인증 오류";
        } else if (err?.status === 422) {
          streamStatusEl.textContent = "요청 형식 오류";
        } else {
          streamStatusEl.textContent = "오류 발생";
        }
        if (enteredSseStream) {
          showHistoryReloadOption("요청 전달 중 오류가 발생했습니다. 대화를 다시 불러와 실행 여부를 확인해 주세요.");
        } else {
          shouldReenable = true;
          noteEl.textContent = "전송하지 못했습니다. 다시 시도해 주세요.";
        }
        if (resumedCard) {
          flushCardMarkdown(resumedCard, "(처리 결과를 확인하지 못했습니다)");
        }
      }
    } finally {
      state.activeAbortController = null;
      setComposerStreamingState(false);
      if (shouldReenable && box.dataset.resolved !== "true") {
        approveBtn.disabled = false;
        rejectBtn.disabled = false;
        commentInput.disabled = false;
        clickedBtn.focus();
      }
      if (enteredSseStream || wasAborted || targetThreadId || state.currentThreadId) {
        void loadChatThreads({ silent: true });
      }
    }
  };

  approveBtn.addEventListener("click", () => void handleDecision("approve"));
  rejectBtn.addEventListener("click", () => void handleDecision("reject"));
}

async function loadThreadHistoryById(targetId) {
  if (!targetId || state.isStreaming) {
    return;
  }
  abortOlderHistoryLoad();
  switchViewFn("chat");
  clearChatError();
  setComposerStreamingState(true, { abortable: false });
  streamStatusEl.textContent = "대화를 불러오는 중…";

  try {
    const response = await fetch(`/api/v1/chat/history/${encodeURIComponent(targetId)}?limit=100`, {
      headers: buildUserHeaders(getUserIdFn()),
    });
    if (!response.ok) {
      const err = await extractApiError(response);
      if (err.status === 401 || (err.status === 403 && err.code === "user_inactive")) {
        showChatBanner("error", formatChatHttpError(err));
        streamStatusEl.textContent = "인증 오류";
        return;
      }
      if (err.status === 403) {
        showChatBanner(
          "error",
          `현재 계정(${getUserIdFn() || "현재 사용자"})에서는 이 대화를 볼 수 없습니다. (403)`,
          [{ label: "새 대화 시작", className: "btn btn-secondary btn-xs", onClick: () => resetChatStage({ focusComposer: true }) }]
        );
        streamStatusEl.textContent = "접근 권한 없음";
        return;
      }
      if (err.status === 404) {
        showChatBanner("error", `해당 대화를 찾을 수 없습니다. (${targetId})`);
        streamStatusEl.textContent = "대화 없음";
        return;
      }
      if (err.status === 422) {
        showChatBanner("error", formatChatHttpError(err));
        streamStatusEl.textContent = "잘못된 스레드 ID";
        return;
      }
      throw err;
    }

    const data = await response.json();
    const items = Array.isArray(data.items) ? data.items : [];
    state.historyNextCursor = typeof data.next_cursor === "string" ? data.next_cursor : null;
    state.historyHasMore = Boolean(data.has_more && state.historyNextCursor);
    const firstNonBlankUser = items.find((i) => i && i.role === "user" && normalizeThreadTitle(i.content));
    const firstNonBlankItem = firstNonBlankUser || items.find((i) => i && normalizeThreadTitle(i.content));
    state.currentThreadId = data.thread_id || targetId;
    const matched = state.threads.find((t) => t.thread_id === state.currentThreadId);
    const resolvedTitle =
      matched?.title || normalizeThreadTitle(firstNonBlankItem?.content) || state.currentThreadId;
    state.currentThreadTitle = resolvedTitle;
    state.pendingThreadTitle = resolvedTitle;
    state.pendingHitl = null;
    updateThreadDisplay();

    messagesEl.replaceChildren();
    let lastAssistantCard = null;
    if (state.historyHasMore && state.historyNextCursor) {
      const loadOlderWrap = document.createElement("div");
      loadOlderWrap.className = "empty-error-wrap";
      const loadOlderBtn = document.createElement("button");
      loadOlderBtn.type = "button";
      loadOlderBtn.className = "btn btn-secondary btn-xs";
      loadOlderBtn.textContent = "이전 대화 더 불러오기";
      loadOlderBtn.addEventListener("click", async () => {
        const requestedThreadId = state.currentThreadId;
        const requestedUserId = getUserIdFn();
        const requestedCursor = state.historyNextCursor;
        if (!requestedThreadId || !requestedCursor || state.isStreaming) {
          return;
        }
        abortOlderHistoryLoad();
        const controller = new AbortController();
        olderHistoryAbortController = controller;
        loadOlderBtn.disabled = true;
        try {
          const olderRes = await fetch(
            `/api/v1/chat/history/${encodeURIComponent(requestedThreadId)}?limit=100&cursor=${encodeURIComponent(requestedCursor)}`,
            { headers: buildUserHeaders(requestedUserId), signal: controller.signal }
          );
          if (!olderRes.ok) {
            throw await extractApiError(olderRes);
          }
          const olderData = await olderRes.json();
          if (
            controller.signal.aborted ||
            !loadOlderWrap.isConnected ||
            state.currentThreadId !== requestedThreadId ||
            getUserIdFn() !== requestedUserId
          ) {
            return;
          }
          const olderItems = Array.isArray(olderData.items) ? olderData.items : [];
          state.historyNextCursor = typeof olderData.next_cursor === "string" ? olderData.next_cursor : null;
          state.historyHasMore = Boolean(olderData.has_more && state.historyNextCursor);

          const anchor = loadOlderWrap.nextSibling;
          const prevHeight = chatScrollEl.scrollHeight;
          const frag = document.createDocumentFragment();
          for (const item of olderItems) {
            if (item.role === "user") {
              const turnEl = appendUserMessage(String(item.content ?? ""), { followScroll: false });
              frag.appendChild(turnEl);
            } else {
              const card = appendAssistantMessage(String(item.content ?? ""), { followScroll: false });
              if (Array.isArray(item.sources_json) && item.sources_json.length > 0) {
                renderSources(card, item.sources_json, { followScroll: false });
              }
              frag.appendChild(card.turn);
            }
          }
          messagesEl.insertBefore(frag, anchor);
          chatScrollEl.scrollTop += chatScrollEl.scrollHeight - prevHeight;
          if (!state.historyHasMore) {
            loadOlderWrap.remove();
          }
        } catch (err) {
          if (
            err?.name === "AbortError" ||
            controller.signal.aborted ||
            !loadOlderWrap.isConnected ||
            state.currentThreadId !== requestedThreadId ||
            getUserIdFn() !== requestedUserId
          ) {
            return;
          }
          showChatBanner("error", formatChatHttpError(err));
        } finally {
          if (olderHistoryAbortController === controller) {
            olderHistoryAbortController = null;
          }
          if (loadOlderWrap.isConnected) {
            loadOlderBtn.disabled = false;
          }
        }
      });
      loadOlderWrap.appendChild(loadOlderBtn);
      messagesEl.appendChild(loadOlderWrap);
    }
    if (items.length === 0) {
      emptyStateEl.hidden = true;
      const note = document.createElement("p");
      note.className = "empty-cell";
      note.textContent = "아직 대화 내용이 없습니다.";
      messagesEl.appendChild(note);
    } else {
      emptyStateEl.hidden = true;
      for (const item of items) {
        if (item.role === "user") {
          appendUserMessage(String(item.content ?? ""), { followScroll: false });
        } else {
          lastAssistantCard = appendAssistantMessage(String(item.content ?? ""), { followScroll: false });
          if (Array.isArray(item.sources_json) && item.sources_json.length > 0) {
            renderSources(lastAssistantCard, item.sources_json, { followScroll: false });
          }
        }
      }
    }

    // 같은 세션 내 승인 대기 중인 interrupt가 캐시되어 있으면 복원
    const cachedHitl = readCachedPendingHitl(state.currentThreadId);
    if (cachedHitl) {
      const hostCard =
        lastAssistantCard ||
        appendAssistantMessage("처리 대기 중인 승인 요청이 있습니다.", { followScroll: false });
      state.pendingHitl = cachedHitl;
      renderHitlApprovalPanel(hostCard, cachedHitl, { followScroll: false });
    }

    autoScrollPinned = true;
    scrollChatToBottom();

    threadLoadInput.value = "";
    loadThreadForm.hidden = true;
    toggleThreadLookupBtn.setAttribute("aria-expanded", "false");
    streamStatusEl.textContent = "Enter로 전송";
    syncComposerLockUi();
  } catch (err) {
    showChatBanner("error", err instanceof Error ? err.message : String(err));
    streamStatusEl.textContent = "불러오기 실패";
  } finally {
    setComposerStreamingState(false);
  }
}

async function sendChatMessage(message, reuseUserTurn = null) {
  if (state.isStreaming || state.pendingHitl) {
    return;
  }
  abortOlderHistoryLoad();
  autoScrollPinned = true;
  clearChatError();

  if (!state.currentThreadId) {
    state.pendingThreadTitle = normalizeThreadTitle(message);
  }

  let enteredSseStream = false;
  let wasAborted = false;
  const controller = new AbortController();
  state.activeAbortController = controller;
  setComposerStreamingState(true, { abortable: true });
  streamStatusEl.textContent = "연결 중…";

  const userTurn = reuseUserTurn || appendUserMessage(message);
  if (!reuseUserTurn) {
    messageInput.value = "";
    updateCharCounter();
  }
  const assistantCard = appendAssistantMessage("");

  const attachRetryAction = () => {
    const row = document.createElement("div");
    row.className = "msg-retry-row";
    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn btn-secondary btn-xs";
    retryBtn.textContent = "다시 시도";
    retryBtn.addEventListener("click", () => {
      assistantCard.turn.remove();
      void sendChatMessage(message, userTurn);
    });
    row.appendChild(retryBtn);
    assistantCard.extras.appendChild(row);
  };

  try {
    const response = await fetch("/api/v1/chat/stream", {
      method: "POST",
      headers: buildUserHeaders(getUserIdFn(), { "Content-Type": "application/json" }),
      body: JSON.stringify({
        thread_id: state.currentThreadId,
        message,
      }),
      signal: controller.signal,
    });

    if (!response.ok) {
      const httpErr = await extractApiError(response);
      if (httpErr.status === 409 && httpErr.code === "hitl_state_conflict") {
        assistantCard.turn.remove();
        if (!reuseUserTurn) {
          userTurn.remove();
          messageInput.value = message;
          updateCharCounter();
        }
        showChatBanner(
          "warn",
          "아직 처리하지 않은 승인 요청이 있어 새 메시지를 보낼 수 없습니다. 새 대화를 시작해 주세요.",
          [{ label: "새 대화 시작", className: "btn btn-primary btn-xs", onClick: () => resetChatStage({ focusComposer: true }) }]
        );
        streamStatusEl.textContent = "승인 대기 중 (전송 불가)";
        return;
      }
      if (httpErr.status === 409 && httpErr.code === "thread_locked") {
        assistantCard.turn.remove();
        if (!reuseUserTurn) {
          userTurn.remove();
          messageInput.value = message;
          updateCharCounter();
        }
        showChatBanner("warn", "이전 요청을 정리하고 있습니다. 잠시 후 다시 시도해 주세요.");
        streamStatusEl.textContent = "잠시 후 재시도";
        return;
      }
      if (httpErr.status === 401 || (httpErr.status === 403 && httpErr.code === "user_inactive") || httpErr.status === 422) {
        assistantCard.turn.remove();
        if (!reuseUserTurn) {
          userTurn.remove();
          messageInput.value = message;
          updateCharCounter();
        }
        showChatBanner("error", formatChatHttpError(httpErr));
        streamStatusEl.textContent = httpErr.status === 422 ? "요청 형식 오류" : "인증 오류";
        return;
      }
      throw httpErr;
    }

    enteredSseStream = true;
    const streamState = {
      receivedDone: false,
      receivedError: false,
      receivedApprovalRequired: false,
      retryableError: false,
      syncedThreadId: null,
    };
    await consumeSseStream(response, (parsed) => handleSseEvent(parsed, assistantCard, streamState));

    if (streamState.receivedError && streamState.retryableError) {
      attachRetryAction();
    } else if (!streamState.receivedDone && !streamState.receivedError && !streamState.receivedApprovalRequired) {
      flushCardMarkdown(assistantCard, "(답변이 완료되지 않았습니다)");
      showChatBanner("error", "답변이 중간에 끊겼습니다.");
      attachRetryAction();
      streamStatusEl.textContent = "연결 종료";
    }
  } catch (err) {
    if (err instanceof Error && err.name === "AbortError") {
      wasAborted = true;
      flushCardMarkdown(assistantCard, "", { followScroll: false });
      setAssistantLiveStatus(assistantCard, "응답 중단됨", "dot-warn");
      streamStatusEl.textContent = "응답 중단됨";
    } else {
      const text = err instanceof Error ? err.message : String(err);
      showChatBanner("error", `요청 실패: ${text}`);
      streamStatusEl.textContent = "오류 발생";
      flushCardMarkdown(assistantCard, "(응답을 생성하지 못했습니다)");
      attachRetryAction();
    }
  } finally {
    state.activeAbortController = null;
    setComposerStreamingState(false);
    if (enteredSseStream || wasAborted || state.currentThreadId) {
      void loadChatThreads({ silent: true });
    }
  }
}

export function focusChatInput() {
  if (!messageInput.disabled) {
    messageInput.focus();
  }
}

export function initChatView({
  getUserId,
  switchView,
  onOpenCitation,
  onStreamingChange,
  onCloseMobileDrawer,
  onHeaderUpdate,
}) {
  getUserIdFn = getUserId;
  switchViewFn = switchView;
  onOpenCitationFn = onOpenCitation;
  onStreamingChangeFn = onStreamingChange;
  onCloseMobileDrawerFn = onCloseMobileDrawer;
  onHeaderUpdateFn = onHeaderUpdate;

  chatScrollEl.addEventListener(
    "scroll",
    () => {
      if (chatScrollEl.clientHeight <= 0) {
        return;
      }
      const distanceFromBottom =
        chatScrollEl.scrollHeight - chatScrollEl.scrollTop - chatScrollEl.clientHeight;
      if (chatScrollEl.scrollTop < lastScrollTop && distanceFromBottom > 4) {
        autoScrollPinned = false;
      } else if (distanceFromBottom <= STICKY_SCROLL_THRESHOLD_PX) {
        autoScrollPinned = true;
      }
      lastScrollTop = chatScrollEl.scrollTop;
    },
    { passive: true }
  );

  sendBtn.addEventListener("click", (event) => {
    if (state.isStreaming && state.activeAbortController) {
      event.preventDefault();
      abortActiveStream();
    }
  });

  copyThreadBtn.addEventListener("click", async () => {
    if (!state.currentThreadId) {
      return;
    }
    try {
      await navigator.clipboard.writeText(state.currentThreadId);
      copyThreadBtn.title = "복사됨";
      streamStatusEl.textContent = "스레드 ID를 복사했습니다.";
      window.setTimeout(() => {
        copyThreadBtn.title = "스레드 ID 복사";
        if (!state.isStreaming && !state.pendingHitl) {
          streamStatusEl.textContent = "Enter로 전송";
        }
      }, 1500);
    } catch {
      loadThreadForm.hidden = false;
      toggleThreadLookupBtn.setAttribute("aria-expanded", "true");
      threadLoadInput.value = state.currentThreadId;
      threadLoadInput.select();
    }
  });

  toggleThreadLookupBtn.addEventListener("click", () => {
    const nextOpen = loadThreadForm.hidden;
    loadThreadForm.hidden = !nextOpen;
    toggleThreadLookupBtn.setAttribute("aria-expanded", String(nextOpen));
    if (nextOpen) {
      threadLoadInput.focus();
    }
  });

  document.querySelectorAll(".scenario-row[data-example]").forEach((tile) => {
    tile.addEventListener("click", () => {
      if (state.isStreaming || state.pendingHitl) {
        return;
      }
      messageInput.value = tile.dataset.example || "";
      updateCharCounter();
      chatForm.requestSubmit();
    });
  });

  resetThreadBtn.addEventListener("click", async () => {
    if (state.isStreaming) {
      return;
    }
    const ok = await confirmLeavePendingHitl("새 대화를 시작할까요?");
    if (!ok) {
      return;
    }
    switchViewFn("chat");
    onCloseMobileDrawerFn();
    resetChatStage({ focusComposer: true });
  });

  loadThreadForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const targetId = threadLoadInput.value.trim();
    if (!targetId) {
      threadLoadInput.setAttribute("aria-invalid", "true");
      threadLoadInput.focus();
      return;
    }
    if (!isValidUuid(targetId)) {
      threadLoadInput.setAttribute("aria-invalid", "true");
      showChatBanner("error", "올바른 UUID 형식의 스레드 ID를 입력해 주세요.");
      streamStatusEl.textContent = "잘못된 스레드 ID";
      threadLoadInput.focus();
      return;
    }
    const ok = await confirmLeavePendingHitl("다른 대화를 불러올까요?");
    if (!ok) {
      return;
    }
    threadLoadInput.removeAttribute("aria-invalid");
    void loadThreadHistoryById(targetId);
  });

  threadLoadInput.addEventListener("input", () => {
    threadLoadInput.removeAttribute("aria-invalid");
  });

  messageInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      if (event.isComposing || event.keyCode === 229) {
        return;
      }
      if (!state.isStreaming && !state.pendingHitl && messageInput.value.trim()) {
        chatForm.requestSubmit();
      }
    }
  });

  messageInput.addEventListener("input", () => {
    messageInput.removeAttribute("aria-invalid");
    updateCharCounter();
  });

  chatForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (state.isStreaming || state.pendingHitl) {
      return;
    }
    const message = messageInput.value.trim();
    if (!message) {
      messageInput.setAttribute("aria-invalid", "true");
      messageInput.focus();
      return;
    }
    if (message.length > MAX_CHAT_CHARS) {
      messageInput.setAttribute("aria-invalid", "true");
      showChatBanner("error", `메시지는 최대 ${MAX_CHAT_CHARS.toLocaleString("ko-KR")}자까지 입력할 수 있습니다.`);
      messageInput.focus();
      return;
    }
    void sendChatMessage(message);
  });

  updateCharCounter();
  syncComposerLockUi();
}
