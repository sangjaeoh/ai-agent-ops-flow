import assert from "node:assert/strict";
import test from "node:test";

function makeUuid(seq) {
  return `019b76da-a800-7000-8000-${String(seq).padStart(12, "0")}`;
}

function createChatDomEnvironment() {
  const elementsById = new Map();

  class FakeNode {
    constructor(nodeType, nodeName) {
      this.nodeType = nodeType;
      this.nodeName = nodeName;
      this.children = [];
      this.parentNode = null;
      this.isConnected = true;
    }
    get childNodes() {
      return this.children;
    }
    get childElementCount() {
      return this.children.filter((c) => c.nodeType === 1).length;
    }
    get lastChild() {
      return this.children.length > 0 ? this.children[this.children.length - 1] : null;
    }
    appendChild(child) {
      if (child.nodeType === 11) {
        for (const grand of child.children) {
          this.appendChild(grand);
        }
        child.children = [];
      } else {
        child.parentNode = this;
        this.children.push(child);
      }
      return child;
    }
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) {
        this.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }
    replaceChildren(...nodes) {
      for (const old of this.children) {
        old.parentNode = null;
      }
      this.children = [];
      for (const node of nodes) {
        this.appendChild(node);
      }
    }
    remove() {
      if (this.parentNode) {
        this.parentNode.removeChild(this);
      }
    }
    contains(other) {
      if (other === this) {
        return true;
      }
      return this.children.some((c) => typeof c.contains === "function" && c.contains(other));
    }
    get textContent() {
      return this.children.map((c) => c.textContent).join("");
    }
  }

  class FakeTextNode extends FakeNode {
    constructor(text) {
      super(3, "#text");
      this.data = String(text);
    }
    get textContent() {
      return this.data;
    }
    set textContent(val) {
      this.data = String(val);
    }
  }

  class FakeElement extends FakeNode {
    constructor(tagName, id = "") {
      super(1, tagName.toLowerCase());
      this.tagName = tagName.toLowerCase();
      this.id = id;
      this.attrs = {};
      this.dataset = {};
      this.className = "";
      this.hidden = false;
      this.disabled = false;
      this.value = "";
      this.checked = false;
      this.type = "";
      this.title = "";
      this.placeholder = "";
      this.open = false;
      this.returnValue = "";
      this.clientHeight = 600;
      this.scrollHeight = 600;
      this.scrollTop = 0;
      this._listeners = new Map();
      if (id) {
        elementsById.set(id, this);
      }
    }
    addEventListener(type, fn) {
      const list = this._listeners.get(type) || [];
      list.push(fn);
      this._listeners.set(type, list);
    }
    dispatchEvent(event) {
      const list = this._listeners.get(event.type) || [];
      for (const fn of list) {
        fn(event);
      }
    }
    click() {
      this.dispatchEvent({ type: "click", preventDefault() {} });
    }
    requestSubmit() {
      this.dispatchEvent({ type: "submit", preventDefault() {} });
    }
    focus() {}
    select() {}
    showModal() {
      this.open = true;
    }
    close() {
      this.open = false;
      this.dispatchEvent({ type: "close", preventDefault() {} });
    }
    setAttribute(name, value) {
      this.attrs[name] = String(value);
      if (name === "class") {
        this.className = String(value);
      }
    }
    getAttribute(name) {
      return this.attrs[name] ?? null;
    }
    removeAttribute(name) {
      delete this.attrs[name];
    }
    querySelector(selector) {
      const matches = this.querySelectorAll(selector);
      return matches[0] || null;
    }
    querySelectorAll(selector) {
      const out = [];
      const walk = (node) => {
        for (const child of node.children) {
          if (child.nodeType === 1) {
            if (matchesSimpleSelector(child, selector)) {
              out.push(child);
            }
            walk(child);
          }
        }
      };
      walk(this);
      return out;
    }
    get textContent() {
      return this.children.map((c) => c.textContent).join("");
    }
    set textContent(val) {
      this.children = [new FakeTextNode(val)];
    }
  }

  function matchesSimpleSelector(el, selector) {
    if (selector.startsWith(".")) {
      const cls = selector.slice(1);
      return el.className.split(/\s+/).includes(cls);
    }
    if (selector.startsWith("[data-action=")) {
      const val = selector.slice('[data-action="'.length, -2);
      return el.dataset.action === val;
    }
    return el.tagName === selector.toLowerCase();
  }

  class FakeFragment extends FakeNode {
    constructor() {
      super(11, "#document-fragment");
    }
  }

  const requiredIds = [
    ["code", "thread-id-display"],
    ["button", "copy-thread-btn"],
    ["button", "reset-thread-btn"],
    ["button", "toggle-thread-lookup-btn"],
    ["form", "load-thread-form"],
    ["input", "thread-load-input"],
    ["button", "load-thread-btn"],
    ["ul", "thread-history-list"],
    ["span", "history-count-text"],
    ["div", "chat-scroll"],
    ["div", "chat-banner"],
    ["span", "chat-banner-dot"],
    ["span", "chat-banner-text"],
    ["div", "chat-banner-actions"],
    ["div", "empty-state"],
    ["div", "messages"],
    ["form", "chat-form"],
    ["textarea", "message-input"],
    ["div", "composer-lock-notice"],
    ["button", "send-btn"],
    ["svg", "send-btn-icon"],
    ["span", "stream-status"],
    ["span", "char-counter"],
    ["dialog", "confirm-dialog"],
    ["form", "confirm-dialog-form"],
    ["h2", "confirm-dialog-title"],
    ["p", "confirm-dialog-message"],
    ["p", "confirm-dialog-sub"],
    ["div", "confirm-dialog-error"],
    ["button", "confirm-dialog-cancel"],
    ["button", "confirm-dialog-ok"],
  ];
  for (const [tag, id] of requiredIds) {
    new FakeElement(tag, id);
  }
  const sendIconUse = new FakeElement("use");
  elementsById.get("send-btn-icon").appendChild(sendIconUse);

  const storageMap = new Map();
  const fakeStorage = {
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v)),
    removeItem: (k) => storageMap.delete(k),
    clear: () => storageMap.clear(),
  };

  let rafId = 0;
  const fakeWindow = {
    sessionStorage: fakeStorage,
    getSelection: () => null,
    requestAnimationFrame: (cb) => {
      rafId += 1;
      cb();
      return rafId;
    },
    cancelAnimationFrame: () => {},
    setTimeout: () => 1,
  };

  const fakeDocument = {
    getElementById: (id) => elementsById.get(id) || null,
    createElement: (tag) => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createTextNode: (text) => new FakeTextNode(text),
    createDocumentFragment: () => new FakeFragment(),
    querySelectorAll: () => [],
  };

  return { elementsById, fakeDocument, fakeWindow, fakeStorage };
}

function makeJsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return body;
    },
  };
}

function makeSseResponse(frames) {
  const encoder = new TextEncoder();
  let index = 0;
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
        return {
          async read() {
            if (index >= frames.length) {
              return { done: true, value: undefined };
            }
            const chunk = encoder.encode(frames[index]);
            index += 1;
            return { done: false, value: chunk };
          },
          releaseLock() {},
        };
      },
    },
  };
}

function formatSseFrame(eventName, payload) {
  return `event: ${eventName}\ndata: ${JSON.stringify(payload)}\n\n`;
}

function flushMicrotasks() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

const env = createChatDomEnvironment();
globalThis.document = env.fakeDocument;
globalThis.window = env.fakeWindow;

let activeUserId = "EMP-001";
let fetchImpl = async () => makeJsonResponse(200, { items: [] });
globalThis.fetch = (url, opts) => fetchImpl(url, opts);

const { state } = await import("../../app/static/js/state.js");
const chat = await import("../../app/static/js/views/chat.js");

let headerUpdateCount = 0;
chat.initChatView({
  getUserId: () => activeUserId,
  switchView: () => {},
  onOpenCitation: () => {},
  onStreamingChange: () => {},
  onCloseMobileDrawer: () => {},
  onHeaderUpdate: () => {
    headerUpdateCount += 1;
  },
});

function resetTestHarness(userId = "EMP-001") {
  activeUserId = userId;
  headerUpdateCount = 0;
  env.fakeStorage.clear();
  chat.resetChatStage();
  state.threads = [];
}

test("loadChatThreads guards against rapid profile-switch ABA race conditions", async () => {
  resetTestHarness("EMP-001");
  const pendingResolvers = [];

  fetchImpl = (url, opts) =>
    new Promise((resolve) => {
      pendingResolvers.push({ url, userId: opts?.headers?.["X-User-Id"], resolve });
    });

  // 1. Start slow fetch for EMP-001
  const p1 = chat.loadChatThreads();
  assert.equal(env.elementsById.get("thread-history-list").textContent, "최근 대화를 불러오는 중…");

  // 2. Rapidly switch to EMP-002 then back to EMP-001 (ABA)
  activeUserId = "EMP-002";
  const p2 = chat.loadChatThreads();
  activeUserId = "EMP-001";
  const p3 = chat.loadChatThreads();

  assert.equal(pendingResolvers.length, 3);
  assert.equal(pendingResolvers[0].url, "/api/v1/chat/threads?limit=20");
  assert.equal(pendingResolvers[0].userId, "EMP-001");
  assert.equal(pendingResolvers[1].userId, "EMP-002");
  assert.equal(pendingResolvers[2].userId, "EMP-001");

  const freshId = makeUuid(101);
  const emp2Id = makeUuid(102);
  const staleId = makeUuid(103);

  // Resolve latest (p3) first, then stale p2 and stale p1 (same userId as active!)
  pendingResolvers[2].resolve(
    makeJsonResponse(200, {
      items: [{ thread_id: freshId, title: "최신 스레드", created_at: "2026-12-24T01:00:00Z", updated_at: "2026-12-24T01:00:00Z" }],
    })
  );
  await p3;
  assert.deepEqual(
    state.threads.map((t) => t.thread_id),
    [freshId]
  );

  pendingResolvers[1].resolve(
    makeJsonResponse(200, {
      items: [{ thread_id: emp2Id, title: "타인 스레드", created_at: "2026-12-24T01:00:00Z", updated_at: "2026-12-24T01:00:00Z" }],
    })
  );
  pendingResolvers[0].resolve(
    makeJsonResponse(200, {
      items: [{ thread_id: staleId, title: "구버전 스레드", created_at: "2026-12-24T00:00:00Z", updated_at: "2026-12-24T00:00:00Z" }],
    })
  );
  await Promise.all([p1, p2]);

  // Stale responses must not overwrite latest state
  assert.deepEqual(
    state.threads.map((t) => t.thread_id),
    [freshId]
  );
});

test("loadChatThreads sanitizes malformed items and handles non-silent error retry vs silent error", async () => {
  resetTestHarness("EMP-001");
  const okId = makeUuid(201);
  const recoveredId = makeUuid(202);

  // 1. Malformed items (null, non-object, blank thread_id) do not crash or poison state.threads
  fetchImpl = async () =>
    makeJsonResponse(200, {
      items: [
        null,
        "broken",
        { thread_id: "   ", title: "blank id" },
        { thread_id: okId, title: "정상 제목", created_at: "2026-12-24T00:00:00Z", updated_at: "2026-12-24T00:00:00Z" },
      ],
    });
  await chat.loadChatThreads();
  assert.deepEqual(
    state.threads.map((t) => t.thread_id),
    [okId]
  );

  // 2. Silent refresh failure preserves existing items without rendering error state
  fetchImpl = async () => makeJsonResponse(503, { code: "service_unavailable", detail: "db down" });
  await chat.loadChatThreads({ silent: true });
  assert.deepEqual(
    state.threads.map((t) => t.thread_id),
    [okId]
  );

  // 3. Non-silent failure clears list and renders error + retry button; clicking retry recovers
  await chat.loadChatThreads({ silent: false });
  const listEl = env.elementsById.get("thread-history-list");
  assert.equal(state.threads.length, 0);
  assert.match(listEl.textContent, /최근 대화를 불러오지 못했습니다/);
  const retryBtn = listEl.querySelector("button");
  assert.ok(retryBtn, "Expected retry button in error state");

  fetchImpl = async () =>
    makeJsonResponse(200, {
      items: [{ thread_id: recoveredId, title: "복구된 대화", created_at: "2026-12-24T02:00:00Z", updated_at: "2026-12-24T02:00:00Z" }],
    });
  retryBtn.click();
  await flushMicrotasks();
  assert.deepEqual(
    state.threads.map((t) => t.thread_id),
    [recoveredId]
  );
});

test("loadThreadForm rejects non-UUID thread IDs client-side without calling fetch", async () => {
  resetTestHarness("EMP-001");
  let fetchCalled = false;
  fetchImpl = async () => {
    fetchCalled = true;
    return makeJsonResponse(200, { items: [] });
  };

  const loadInput = env.elementsById.get("thread-load-input");
  const loadForm = env.elementsById.get("load-thread-form");
  const banner = env.elementsById.get("chat-banner");
  const bannerText = env.elementsById.get("chat-banner-text");

  loadInput.value = "not-a-valid-uuid";
  loadForm.requestSubmit();
  await flushMicrotasks();

  assert.equal(fetchCalled, false);
  assert.equal(loadInput.getAttribute("aria-invalid"), "true");
  assert.equal(banner.hidden, false);
  assert.match(bannerText.textContent, /UUID/);
});

test("streaming avoids double sidebar renders, caps at 20, and silently syncs after completion and pre-header abort", async () => {
  resetTestHarness("EMP-001");

  // Seed 20 existing threads with valid UUIDs
  const existing20 = Array.from({ length: 20 }, (_, i) => ({
    thread_id: makeUuid(300 + (20 - i)),
    title: `기존 대화 ${20 - i}`,
    created_at: "2026-12-24T00:00:00Z",
    updated_at: "2026-12-24T00:00:00Z",
  }));
  const newThreadId = makeUuid(401);
  const abortedThreadId = makeUuid(402);

  fetchImpl = async () => makeJsonResponse(200, { items: existing20 });
  await chat.loadChatThreads();
  assert.equal(state.threads.length, 20);

  // Spy on threadHistoryList.replaceChildren to verify no double-renders during SSE status spam
  const listEl = env.elementsById.get("thread-history-list");
  let listRenderCount = 0;
  const origReplace = listEl.replaceChildren.bind(listEl);
  listEl.replaceChildren = (...nodes) => {
    listRenderCount += 1;
    return origReplace(...nodes);
  };

  let threadsSyncCalls = 0;
  fetchImpl = async (url) => {
    if (url === "/api/v1/chat/stream") {
      return makeSseResponse([
        formatSseFrame("status", { thread_id: newThreadId, node: "start" }),
        formatSseFrame("status", { thread_id: newThreadId, node: "prepare_turn" }),
        formatSseFrame("status", { thread_id: newThreadId, node: "agent_reasoner" }),
        formatSseFrame("token", { content: "답변" }),
        formatSseFrame("done", { thread_id: newThreadId, trace_id: "t", stop_reason: "completed", iterations: 1, latency_ms: 10 }),
      ]);
    }
    if (url.startsWith("/api/v1/chat/threads")) {
      threadsSyncCalls += 1;
      return makeJsonResponse(200, {
        items: [
          { thread_id: newThreadId, title: "새 질문 제목", created_at: "2026-12-24T03:00:00Z", updated_at: "2026-12-24T03:00:00Z" },
          ...existing20.slice(0, 19),
        ],
      });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const msgInput = env.elementsById.get("message-input");
  const chatForm = env.elementsById.get("chat-form");
  msgInput.value = "  새 질문   제목  ";
  chatForm.requestSubmit();
  await flushMicrotasks();

  // Expect 3 renders total: first status (1) + done (1) + silent server sync (1) — never 2x per event
  assert.equal(listRenderCount, 3);
  assert.equal(threadsSyncCalls, 1);
  assert.equal(state.threads.length, 20);
  assert.equal(state.threads[0].thread_id, newThreadId);
  assert.equal(state.threads[0].title, "새 질문 제목");

  // Restore spy
  listEl.replaceChildren = origReplace;

  // Now verify AbortError before HTTP headers on a brand-new thread STILL triggers silent sync
  chat.resetChatStage();
  let abortSyncCalls = 0;
  fetchImpl = async (url, opts) => {
    if (url === "/api/v1/chat/stream") {
      return new Promise((_resolve, reject) => {
        opts.signal.addEventListener("abort", () => {
          const err = new Error("aborted");
          err.name = "AbortError";
          reject(err);
        });
      });
    }
    if (url.startsWith("/api/v1/chat/threads")) {
      abortSyncCalls += 1;
      return makeJsonResponse(200, {
        items: [{ thread_id: abortedThreadId, title: "중단된 새 질문", created_at: "2026-12-24T04:00:00Z", updated_at: "2026-12-24T04:00:00Z" }],
      });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  msgInput.value = "중단된 새 질문";
  chatForm.requestSubmit();
  chat.abortActiveStream();
  await flushMicrotasks();

  assert.equal(abortSyncCalls, 1);
  assert.equal(state.threads[0].thread_id, abortedThreadId);
});

test("loadThreadHistoryById does not reorder list, skips blank user messages, and follow-up + resume sync server list", async () => {
  resetTestHarness("EMP-001");
  const topId = makeUuid(501);
  const secondId = makeUuid(502);
  const olderId = makeUuid(503);

  const initialThreads = [
    { thread_id: topId, title: "최신 대화", created_at: "2026-12-24T02:00:00Z", updated_at: "2026-12-24T02:00:00Z" },
    { thread_id: secondId, title: "두번째 대화", created_at: "2026-12-24T01:00:00Z", updated_at: "2026-12-24T01:00:00Z" },
  ];
  fetchImpl = async (url) => {
    if (url.startsWith("/api/v1/chat/threads")) {
      return makeJsonResponse(200, { items: initialThreads });
    }
    if (url === `/api/v1/chat/history/${olderId}?limit=100`) {
      return makeJsonResponse(200, {
        thread_id: olderId,
        items: [
          { role: "user", content: "   \n\t  " },
          { role: "assistant", content: "  오래된   보조 제목  " },
        ],
        next_cursor: null,
        has_more: false,
      });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  await chat.loadChatThreads();
  const loadInput = env.elementsById.get("thread-load-input");
  const loadForm = env.elementsById.get("load-thread-form");
  loadInput.value = olderId;
  loadForm.requestSubmit();
  await flushMicrotasks();

  // Order of state.threads MUST remain unchanged when loading history
  assert.deepEqual(
    state.threads.map((t) => t.thread_id),
    [topId, secondId]
  );
  assert.equal(state.currentThreadId, olderId);
  assert.equal(state.currentThreadTitle, "오래된 보조 제목");

  // Follow-up triggers approval_required, then clicking approve triggers /resume + silent sync
  let resumeCalls = 0;
  let syncCallsAfterResume = 0;
  fetchImpl = async (url) => {
    if (url === "/api/v1/chat/stream") {
      return makeSseResponse([
        formatSseFrame("status", { thread_id: olderId, node: "start" }),
        formatSseFrame("approval_required", {
          thread_id: olderId,
          approval_id: `${olderId}:abcd`,
          tool_name: "send_team_webhook",
          arguments: { channel_key: "general_affairs", title: "알림", message: "내용" },
        }),
      ]);
    }
    if (url === "/api/v1/chat/resume") {
      resumeCalls += 1;
      return makeSseResponse([
        formatSseFrame("status", { thread_id: olderId, node: "execute_write_tool" }),
        formatSseFrame("token", { content: "발송 완료" }),
        formatSseFrame("done", { thread_id: olderId, trace_id: "t2", stop_reason: "completed", iterations: 2, latency_ms: 20 }),
      ]);
    }
    if (url.startsWith("/api/v1/chat/threads")) {
      if (resumeCalls > 0) {
        syncCallsAfterResume += 1;
      }
      return makeJsonResponse(200, {
        items: [
          { thread_id: olderId, title: "오래된 보조 제목", created_at: "2026-12-20T00:00:00Z", updated_at: "2026-12-24T05:00:00Z" },
          ...initialThreads,
        ],
      });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const msgInput = env.elementsById.get("message-input");
  const chatForm = env.elementsById.get("chat-form");
  msgInput.value = "총무팀에 알림 보내줘";
  chatForm.requestSubmit();
  await flushMicrotasks();

  assert.equal(state.threads[0].thread_id, olderId);
  assert.equal(state.threads[0].title, "오래된 보조 제목");
  assert.ok(state.pendingHitl, "Expected pendingHitl after approval_required");

  const approveBtn = env.elementsById.get("messages").querySelector('[data-action="approve"]');
  assert.ok(approveBtn, "Expected HITL approve button");
  approveBtn.click();
  await flushMicrotasks();

  assert.equal(resumeCalls, 1);
  assert.equal(syncCallsAfterResume, 1);
  assert.equal(state.pendingHitl, null);
  assert.equal(state.threads[0].thread_id, olderId);
});
