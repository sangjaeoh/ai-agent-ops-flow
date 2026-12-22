import { buildUserHeaders, extractApiError } from "../api.js";
import { MAX_CHAT_CHARS, THREADS_SESSION_PREFIX } from "../config.js";
import { createIcon, formatDateTimeSec, formatShortTime } from "../dom.js";
import { renderMarkdownInto } from "../markdown.js";
import { consumeSseStream } from "../sse.js";
import { state } from "../state.js";

const threadIdDisplay = document.getElementById("thread-id-display");
const copyThreadBtn = document.getElementById("copy-thread-btn");
const resetThreadBtn = document.getElementById("reset-thread-btn");
const loadThreadForm = document.getElementById("load-thread-form");
const threadLoadInput = document.getElementById("thread-load-input");
const loadThreadBtn = document.getElementById("load-thread-btn");
const threadHistoryList = document.getElementById("thread-history-list");

const chatScrollEl = document.getElementById("chat-scroll");
const chatBanner = document.getElementById("chat-banner");
const chatBannerText = document.getElementById("chat-banner-text");
const chatBannerClose = document.getElementById("chat-banner-close");
const emptyStateEl = document.getElementById("empty-state");
const messagesEl = document.getElementById("messages");
const chatForm = document.getElementById("chat-form");
const messageInput = document.getElementById("message-input");
const sendBtn = document.getElementById("send-btn");
const streamStatusEl = document.getElementById("stream-status");
const charCounterEl = document.getElementById("char-counter");

let getUserIdFn = () => "";
let switchViewFn = () => {};
let onCloseMobileDrawerFn = () => {};

function showChatError(message) {
  chatBannerText.textContent = message;
  chatBanner.hidden = false;
}

function clearChatError() {
  chatBannerText.textContent = "";
  chatBanner.hidden = true;
}

export function abortActiveStream() {
  if (state.activeAbortController) {
    state.activeAbortController.abort();
  }
}

function setComposerStreamingState(streaming, { abortable = false } = {}) {
  state.isStreaming = streaming;
  resetThreadBtn.disabled = streaming;
  loadThreadBtn.disabled = streaming;

  if (streaming && abortable) {
    sendBtn.disabled = false;
    sendBtn.type = "button";
    sendBtn.textContent = "중단";
    sendBtn.setAttribute("aria-label", "스트리밍 중단");
    sendBtn.className = "btn btn-danger-text btn-xs";
    sendBtn.dataset.mode = "abort";
  } else {
    sendBtn.disabled = streaming;
    sendBtn.type = "submit";
    sendBtn.textContent = "전송";
    sendBtn.setAttribute("aria-label", "메시지 전송");
    sendBtn.className = "btn btn-primary btn-xs";
    delete sendBtn.dataset.mode;
  }
}

export function updateCharCounter() {
  const len = messageInput.value.length;
  charCounterEl.textContent = `${len.toLocaleString("ko-KR")} / ${MAX_CHAT_CHARS.toLocaleString("ko-KR")}`;
  charCounterEl.dataset.warn = String(len >= 3600);
}

function scrollChatToBottom() {
  chatScrollEl.scrollTop = chatScrollEl.scrollHeight;
}

function threadStorageKey() {
  return `${THREADS_SESSION_PREFIX}${getUserIdFn() || "default"}`;
}

export function loadSessionThreads() {
  try {
    const raw = window.sessionStorage.getItem(threadStorageKey());
    const parsed = raw ? JSON.parse(raw) : [];
    state.threads = Array.isArray(parsed) ? parsed : [];
  } catch {
    state.threads = [];
  }
  renderThreadHistoryList();
}

function saveSessionThreads() {
  try {
    window.sessionStorage.setItem(threadStorageKey(), JSON.stringify(state.threads.slice(0, 20)));
  } catch {
    // Ignore storage quota errors
  }
}

function upsertThreadHistoryEntry(threadId, titleCandidate = "") {
  if (!threadId) {
    return;
  }
  const nowIso = new Date().toISOString();
  const existingIndex = state.threads.findIndex((t) => t.thread_id === threadId);
  const cleanTitle = (titleCandidate || "").trim().replace(/\s+/g, " ");

  if (existingIndex >= 0) {
    const prev = state.threads[existingIndex];
    const updated = {
      thread_id: threadId,
      title: cleanTitle || prev.title || threadId,
      updated_at: nowIso,
    };
    state.threads.splice(existingIndex, 1);
    state.threads.unshift(updated);
  } else {
    state.threads.unshift({
      thread_id: threadId,
      title: cleanTitle || state.pendingThreadTitle || threadId,
      updated_at: nowIso,
    });
  }
  saveSessionThreads();
  renderThreadHistoryList();
}

function renderThreadHistoryList() {
  threadHistoryList.replaceChildren();
  if (state.threads.length === 0) {
    const li = document.createElement("li");
    li.className = "thread-empty-note";
    li.textContent = "대화를 시작하거나 thread_id를 불러오면 여기에 기록됩니다.";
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
    const shortId = item.thread_id.length > 14 ? `${item.thread_id.slice(0, 14)}...` : item.thread_id;
    metaEl.textContent = `${shortId} · ${formatShortTime(item.updated_at)}`;

    btn.appendChild(titleEl);
    btn.appendChild(metaEl);
    btn.addEventListener("click", () => {
      if (state.isStreaming) {
        return;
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
    threadIdDisplay.textContent = state.currentThreadId;
    threadIdDisplay.title = state.currentThreadId;
    copyThreadBtn.hidden = false;
    upsertThreadHistoryEntry(state.currentThreadId);
  } else {
    threadIdDisplay.textContent = "새 대화";
    threadIdDisplay.title = "";
    copyThreadBtn.hidden = true;
    renderThreadHistoryList();
  }
}

export function resetChatStage({ focusComposer = false, statusText = "새 대화가 준비되었습니다." } = {}) {
  state.currentThreadId = null;
  state.pendingThreadTitle = "";
  updateThreadDisplay();
  clearChatError();
  messagesEl.replaceChildren();
  emptyStateEl.hidden = false;
  streamStatusEl.textContent = statusText;
  if (focusComposer) {
    messageInput.focus();
  }
}

function appendUserMessage(text) {
  emptyStateEl.hidden = true;
  const turn = document.createElement("article");
  turn.className = "msg-turn user";

  const bubble = document.createElement("div");
  bubble.className = "msg-user-bubble";
  bubble.textContent = text;

  turn.appendChild(bubble);
  messagesEl.appendChild(turn);
  scrollChatToBottom();
  return turn;
}

function appendAssistantMessage(initialText = "") {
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

  const footer = document.createElement("div");

  turn.appendChild(head);
  turn.appendChild(body);
  turn.appendChild(extras);
  turn.appendChild(footer);
  messagesEl.appendChild(turn);

  const card = {
    turn,
    head,
    liveStatus,
    body,
    extras,
    footer,
    steps: [],
    rawText: initialText || "",
    renderTimer: null,
  };

  if (card.rawText) {
    renderMarkdownInto(card.body, card.rawText);
  }
  scrollChatToBottom();
  return card;
}

function scheduleCardMarkdownRender(card) {
  if (card.renderTimer !== null) {
    return;
  }
  card.renderTimer = window.setTimeout(() => {
    card.renderTimer = null;
    renderMarkdownInto(card.body, card.rawText);
    scrollChatToBottom();
  }, 60);
}

function flushCardMarkdown(card, fallbackText = "") {
  if (card.renderTimer !== null) {
    window.clearTimeout(card.renderTimer);
    card.renderTimer = null;
  }
  const textToRender = card.rawText || fallbackText;
  if (textToRender) {
    renderMarkdownInto(card.body, textToRender);
  } else {
    card.body.replaceChildren();
  }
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

function renderSources(card, items) {
  if (!Array.isArray(items) || items.length === 0) {
    return;
  }
  const prev = card.extras.querySelector(".citations-box");
  if (prev) {
    prev.remove();
  }

  const box = document.createElement("div");
  box.className = "citations-box";

  const head = document.createElement("div");
  head.className = "citations-head";
  const headLeft = document.createElement("span");
  headLeft.textContent = `참조 출처 (${items.length}건)`;
  const headRight = document.createElement("span");
  headRight.className = "mono";
  headRight.textContent = "score";
  head.appendChild(headLeft);
  head.appendChild(headRight);

  const list = document.createElement("ul");
  list.className = "citations-list";

  for (const item of items) {
    if (!item || typeof item !== "object") {
      continue;
    }
    const li = document.createElement("li");
    li.className = "citation-row";

    const left = document.createElement("div");
    left.className = "citation-left";

    const idTag = document.createElement("code");
    idTag.className = "mono-tag";
    idTag.textContent = String(item.source_id ?? "");

    const titleSpan = document.createElement("span");
    titleSpan.className = "citation-title";
    titleSpan.textContent = String(item.title ?? "(제목 없음)");

    const typeSpan = document.createElement("span");
    typeSpan.className = "citation-type";
    typeSpan.textContent = String(item.source_type ?? "");

    left.appendChild(idTag);
    left.appendChild(titleSpan);
    left.appendChild(typeSpan);

    const scoreSpan = document.createElement("span");
    scoreSpan.className = "citation-score";
    scoreSpan.textContent = typeof item.score === "number" ? item.score.toFixed(3) : String(item.score ?? "-");

    li.appendChild(left);
    li.appendChild(scoreSpan);
    list.appendChild(li);
  }

  box.appendChild(head);
  box.appendChild(list);
  card.extras.appendChild(box);
  scrollChatToBottom();
}

function renderExecutionDetails(card, meta) {
  card.footer.replaceChildren();
  const details = document.createElement("details");
  details.className = "exec-details";

  const summary = document.createElement("summary");
  summary.appendChild(createIcon("ico-chevron", "icon-xs chevron"));
  const parts = ["실행 정보"];
  if (meta.route) {
    parts.push(String(meta.route));
  }
  if (typeof meta.latency_ms === "number") {
    parts.push(`${meta.latency_ms}ms`);
  }
  summary.appendChild(document.createTextNode(parts.join(" · ")));

  const dl = document.createElement("dl");
  dl.className = "exec-dl";

  const rows = [
    ["route", meta.route],
    ["stop_reason", meta.stop_reason],
    ["iterations", meta.iterations !== undefined && meta.iterations !== null ? String(meta.iterations) : null],
    ["latency_ms", typeof meta.latency_ms === "number" ? `${meta.latency_ms} ms` : null],
    ["trace_id", meta.trace_id],
    ["thread_id", meta.thread_id || state.currentThreadId],
    ["turn_id", meta.turn_id],
    ["created_at", meta.created_at ? formatDateTimeSec(meta.created_at) : null],
    ["steps", Array.isArray(meta.steps) && meta.steps.length > 0 ? meta.steps.join(" -> ") : null],
  ];

  for (const [label, val] of rows) {
    if (val === null || val === undefined || val === "") {
      continue;
    }
    const cell = document.createElement("div");
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = String(val);
    cell.appendChild(dt);
    cell.appendChild(dd);
    dl.appendChild(cell);
  }

  details.appendChild(summary);
  details.appendChild(dl);
  card.footer.appendChild(details);
}

function handleSseEvent(parsed, card, streamState) {
  const { event: evt, data } = parsed;

  if (evt === "status") {
    if (data.thread_id) {
      state.currentThreadId = data.thread_id;
      updateThreadDisplay();
    }
    const nodeName = String(data.node || "processing");
    const tier = data.tier || null;
    card.steps.push(tier ? `${nodeName}[${tier}]` : nodeName);
    setAssistantLiveStatus(card, tier ? `${nodeName} · ${tier}` : nodeName, "dot-ok");
    streamStatusEl.textContent = `진행 중: ${nodeName}${tier ? ` (${tier})` : ""}`;
  } else if (evt === "token") {
    card.rawText += data.content || "";
    scheduleCardMarkdownRender(card);
  } else if (evt === "sources") {
    renderSources(card, data.items);
  } else if (evt === "approval_required") {
    streamState.receivedApprovalRequired = true;
    if (data.thread_id) {
      state.currentThreadId = data.thread_id;
      updateThreadDisplay();
    }
    setAssistantLiveStatus(card, `승인 대기 · ${data.tool_name || "tool"}`, "dot-warn");
    if (!card.rawText) {
      card.rawText = "쓰기 작업 실행 전 사용자 승인이 필요합니다.";
    }
    flushCardMarkdown(card);
    renderHitlApprovalPanel(card, data);
    streamStatusEl.textContent = `승인 대기 중: ${data.tool_name}`;
  } else if (evt === "done") {
    streamState.receivedDone = true;
    if (data.thread_id) {
      state.currentThreadId = data.thread_id;
      updateThreadDisplay();
    }
    flushCardMarkdown(card);
    setAssistantLiveStatus(card, "");
    renderExecutionDetails(card, {
      route: data.route,
      stop_reason: data.stop_reason,
      iterations: data.iterations ?? 0,
      latency_ms: data.latency_ms,
      trace_id: data.trace_id,
      thread_id: data.thread_id || state.currentThreadId,
      steps: card.steps,
    });
    streamStatusEl.textContent = `완료 (${data.route}, ${data.latency_ms}ms)`;
  } else if (evt === "error") {
    streamState.receivedError = true;
    streamState.retryableError = Boolean(data.retryable);
    setAssistantLiveStatus(card, `오류 · ${data.code}`, "dot-danger");
    showChatError(`스트림 오류 (${data.code}): ${data.message}`);
    streamStatusEl.textContent = `오류: ${data.code}`;
    flushCardMarkdown(card, `(오류: ${data.code})`);
  }
}

function renderHitlApprovalPanel(card, approvalData) {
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
  heading.appendChild(createIcon("ico-alert", "hitl-warn-icon"));
  heading.appendChild(document.createTextNode(`승인 필요 · ${approvalData.tool_name || "write_tool"}`));

  const idMeta = document.createElement("span");
  idMeta.className = "hitl-id";
  idMeta.textContent = String(approvalData.approval_id || "");

  head.appendChild(heading);
  head.appendChild(idMeta);

  const argsPre = document.createElement("pre");
  argsPre.className = "hitl-args";
  argsPre.textContent = JSON.stringify(approvalData.arguments || {}, null, 2);

  const actionRow = document.createElement("div");
  actionRow.className = "hitl-action-row";

  const commentLabel = document.createElement("label");
  commentLabel.setAttribute("for", commentId);
  commentLabel.className = "visually-hidden";
  commentLabel.textContent = "검토 메모 (선택)";

  const commentInput = document.createElement("input");
  commentInput.id = commentId;
  commentInput.name = "comment";
  commentInput.type = "text";
  commentInput.maxLength = 500;
  commentInput.placeholder = "검토 메모 (선택, 최대 500자)";

  const rejectBtn = document.createElement("button");
  rejectBtn.type = "button";
  rejectBtn.className = "btn btn-danger-text";
  rejectBtn.dataset.action = "reject";
  rejectBtn.textContent = "거절";

  const approveBtn = document.createElement("button");
  approveBtn.type = "button";
  approveBtn.className = "btn btn-primary";
  approveBtn.dataset.action = "approve";
  approveBtn.textContent = "승인";

  const noteEl = document.createElement("div");
  noteEl.className = "hitl-note";
  noteEl.setAttribute("role", "status");
  noteEl.setAttribute("aria-live", "polite");

  actionRow.appendChild(commentLabel);
  actionRow.appendChild(commentInput);
  actionRow.appendChild(rejectBtn);
  actionRow.appendChild(approveBtn);

  box.appendChild(head);
  box.appendChild(argsPre);
  box.appendChild(actionRow);
  box.appendChild(noteEl);

  card.extras.appendChild(box);
  scrollChatToBottom();

  const handleDecision = async (decision) => {
    if (state.isStreaming || box.dataset.resolved === "true") {
      return;
    }
    clearChatError();
    const clickedBtn = decision === "approve" ? approveBtn : rejectBtn;
    approveBtn.disabled = true;
    rejectBtn.disabled = true;
    commentInput.disabled = true;

    const controller = new AbortController();
    state.activeAbortController = controller;
    setComposerStreamingState(true, { abortable: true });

    noteEl.textContent = decision === "approve" ? "승인 요청을 처리 중입니다..." : "거절 요청을 처리 중입니다...";
    streamStatusEl.textContent = decision === "approve" ? "HITL 승인 처리 중..." : "HITL 거절 처리 중...";

    const targetThreadId = approvalData.thread_id || state.currentThreadId;
    let resumedCard = null;
    const streamState = {
      receivedDone: false,
      receivedError: false,
      receivedApprovalRequired: false,
      retryableError: false,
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
          comment: commentInput.value.trim() || null,
        }),
        signal: controller.signal,
      });

      if (!response.ok) {
        shouldReenable = true;
        throw await extractApiError(response);
      }

      resumedCard = appendAssistantMessage("");
      await consumeSseStream(response, (parsed) => handleSseEvent(parsed, resumedCard, streamState));

      if (streamState.receivedError && streamState.retryableError) {
        shouldReenable = true;
        noteEl.textContent = "일시 오류로 중단되었습니다. 다시 시도할 수 있습니다.";
      } else if (streamState.receivedError) {
        shouldReenable = true;
        noteEl.textContent = "오류가 발생했습니다. 다시 시도할 수 있습니다.";
      } else if (streamState.receivedDone || streamState.receivedApprovalRequired) {
        box.dataset.resolved = "true";
        noteEl.textContent = decision === "approve" ? "승인이 반영되었습니다." : "거절이 반영되었습니다.";
      } else {
        shouldReenable = true;
        showChatError("재개 스트림이 완료 이벤트 없이 조기 종료되었습니다.");
        streamStatusEl.textContent = "스트림 조기 종료";
        noteEl.textContent = "재시도 필요";
      }
    } catch (err) {
      shouldReenable = true;
      if (err instanceof Error && err.name === "AbortError") {
        if (resumedCard) {
          flushCardMarkdown(resumedCard);
          setAssistantLiveStatus(resumedCard, "응답 중단됨", "dot-warn");
        }
        streamStatusEl.textContent = "응답 중단됨";
        noteEl.textContent = "스트리밍이 중단되었습니다. 다시 시도할 수 있습니다.";
      } else {
        showChatError(`HITL 처리 실패: ${err instanceof Error ? err.message : String(err)}`);
        streamStatusEl.textContent = "HITL 오류 발생";
        noteEl.textContent = "실패했습니다. 버튼이 재활성화되었습니다.";
        if (resumedCard) {
          flushCardMarkdown(resumedCard, "(HITL 처리 실패, 재시도 가능)");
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
    }
  };

  approveBtn.addEventListener("click", () => void handleDecision("approve"));
  rejectBtn.addEventListener("click", () => void handleDecision("reject"));
}

async function loadThreadHistoryById(targetId) {
  if (!targetId || state.isStreaming) {
    return;
  }
  switchViewFn("chat");
  clearChatError();
  setComposerStreamingState(true, { abortable: false });
  streamStatusEl.textContent = "스레드 이력 불러오는 중...";

  try {
    const response = await fetch(`/api/v1/chat/history/${encodeURIComponent(targetId)}`, {
      headers: buildUserHeaders(getUserIdFn()),
    });
    if (!response.ok) {
      const err = await extractApiError(response);
      if (err.status === 403) {
        throw new Error(
          `권한 없음 (403): 현재 X-User-Id(${getUserIdFn() || "기본 사용자"})는 이 스레드에 접근할 수 없습니다.`
        );
      }
      if (err.status === 404) {
        throw new Error(`스레드를 찾을 수 없습니다 (404): ${targetId}`);
      }
      throw err;
    }

    const data = await response.json();
    const items = Array.isArray(data.items) ? data.items : [];
    const firstUser = items.find((i) => i.role === "user");
    state.currentThreadId = data.thread_id || targetId;
    state.pendingThreadTitle = firstUser ? String(firstUser.content || "").slice(0, 60) : "";
    upsertThreadHistoryEntry(state.currentThreadId, state.pendingThreadTitle);
    updateThreadDisplay();

    messagesEl.replaceChildren();
    if (items.length === 0) {
      emptyStateEl.hidden = true;
      const note = document.createElement("p");
      note.className = "empty-cell";
      note.textContent = `스레드 ${state.currentThreadId}에 기록된 감사 대화 이력이 없습니다. 이어서 메시지를 입력할 수 있습니다.`;
      messagesEl.appendChild(note);
    } else {
      emptyStateEl.hidden = true;
      for (const item of items) {
        if (item.role === "user") {
          appendUserMessage(String(item.content ?? ""));
        } else {
          const card = appendAssistantMessage(String(item.content ?? ""));
          if (Array.isArray(item.sources_json) && item.sources_json.length > 0) {
            renderSources(card, item.sources_json);
          }
          renderExecutionDetails(card, {
            route: item.route,
            latency_ms: item.latency_ms,
            trace_id: item.trace_id,
            thread_id: state.currentThreadId,
            turn_id: item.turn_id,
            created_at: item.created_at,
          });
        }
      }
    }
    threadLoadInput.value = "";
    streamStatusEl.textContent = `스레드 이력 ${items.length}건을 불러왔습니다.`;
  } catch (err) {
    showChatError(err instanceof Error ? err.message : String(err));
    streamStatusEl.textContent = "스레드 불러오기 실패";
  } finally {
    setComposerStreamingState(false);
  }
}

export function focusChatInput() {
  messageInput.focus();
}

export function initChatView({ getUserId, switchView, onCloseMobileDrawer }) {
  getUserIdFn = getUserId;
  switchViewFn = switchView;
  onCloseMobileDrawerFn = onCloseMobileDrawer;

  chatBannerClose.addEventListener("click", clearChatError);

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
      streamStatusEl.textContent = "thread_id가 복사되었습니다.";
      window.setTimeout(() => {
        copyThreadBtn.title = "스레드 ID 복사";
      }, 1500);
    } catch {
      threadLoadInput.value = state.currentThreadId;
      threadLoadInput.select();
    }
  });

  document.querySelectorAll(".scenario-tile[data-example]").forEach((tile) => {
    tile.addEventListener("click", () => {
      if (state.isStreaming) {
        return;
      }
      messageInput.value = tile.dataset.example || "";
      updateCharCounter();
      chatForm.requestSubmit();
    });
  });

  resetThreadBtn.addEventListener("click", () => {
    if (state.isStreaming) {
      return;
    }
    switchViewFn("chat");
    resetChatStage({ focusComposer: true });
  });

  loadThreadForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const targetId = threadLoadInput.value.trim();
    if (!targetId) {
      threadLoadInput.setAttribute("aria-invalid", "true");
      threadLoadInput.focus();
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
      if (!state.isStreaming) {
        chatForm.requestSubmit();
      }
    }
  });

  messageInput.addEventListener("input", () => {
    messageInput.removeAttribute("aria-invalid");
    updateCharCounter();
  });

  chatForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.isStreaming) {
      return;
    }

    clearChatError();
    const message = messageInput.value.trim();
    if (!message) {
      messageInput.setAttribute("aria-invalid", "true");
      showChatError("메시지를 입력해 주세요.");
      messageInput.focus();
      return;
    }
    if (message.length > MAX_CHAT_CHARS) {
      messageInput.setAttribute("aria-invalid", "true");
      showChatError(`메시지는 최대 ${MAX_CHAT_CHARS}자까지 입력할 수 있습니다.`);
      messageInput.focus();
      return;
    }

    if (!state.currentThreadId) {
      state.pendingThreadTitle = message.slice(0, 60);
    }

    const controller = new AbortController();
    state.activeAbortController = controller;
    setComposerStreamingState(true, { abortable: true });
    streamStatusEl.textContent = "스트림 연결 중...";

    appendUserMessage(message);
    messageInput.value = "";
    updateCharCounter();
    const assistantCard = appendAssistantMessage("");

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
        const recoverable = response.status === 409 || response.status === 503;
        if (recoverable) {
          messageInput.value = message;
          updateCharCounter();
        }
        const httpErr = await extractApiError(response);
        httpErr.recoverable = recoverable;
        throw httpErr;
      }

      const streamState = {
        receivedDone: false,
        receivedError: false,
        receivedApprovalRequired: false,
        retryableError: false,
      };
      await consumeSseStream(response, (parsed) => handleSseEvent(parsed, assistantCard, streamState));

      if (streamState.retryableError && !messageInput.value) {
        messageInput.value = message;
        updateCharCounter();
      }

      if (!streamState.receivedDone && !streamState.receivedError && !streamState.receivedApprovalRequired) {
        flushCardMarkdown(assistantCard, "(응답이 완료되지 않았습니다)");
        showChatError("스트림이 완료 이벤트 없이 조기 종료되었습니다.");
        streamStatusEl.textContent = "스트림 조기 종료";
      }
    } catch (err) {
      if (err instanceof Error && err.name === "AbortError") {
        flushCardMarkdown(assistantCard);
        setAssistantLiveStatus(assistantCard, "응답 중단됨", "dot-warn");
        streamStatusEl.textContent = "응답 중단됨";
      } else {
        const text = err instanceof Error ? err.message : String(err);
        const recoverable = !(err instanceof Error) || err.recoverable === true || err.name === "TypeError";
        if (recoverable && !messageInput.value) {
          messageInput.value = message;
          updateCharCounter();
        }
        showChatError(`요청 실패: ${text}`);
        streamStatusEl.textContent = "오류 발생";
        flushCardMarkdown(assistantCard, "(응답 생성 실패)");
      }
    } finally {
      state.activeAbortController = null;
      setComposerStreamingState(false);
      messageInput.focus();
    }
  });
}
