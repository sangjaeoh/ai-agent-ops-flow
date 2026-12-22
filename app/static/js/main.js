import { initMemoryDrawer, isMemoryDrawerOpen, loadUserMemory, openMemoryDrawer } from "./components/memory-drawer.js";
import { ADMIN_KEY_SESSION, APP_VERSION, VIEW_TITLES } from "./config.js";
import { installLightDismissFallback, setIconHref } from "./dom.js";
import { state } from "./state.js";
import {
  focusChatInput,
  initChatView,
  loadSessionThreads,
  resetChatStage,
  updateCharCounter,
  updateThreadDisplay,
} from "./views/chat.js";
import { fetchPolicies, initPoliciesView, syncPoliciesAuthUi } from "./views/policies.js";
import { fetchPosts, initPostsView, syncPostsAuthUi } from "./views/posts.js";
import {
  initSyncView,
  pollRagSyncStatus,
  pollReady,
  refreshAllTelemetry,
  restartPollingLoop,
} from "./views/sync.js";

const brandVerEl = document.getElementById("brand-ver");
const sidebarEl = document.getElementById("sidebar");
const navButtons = Array.from(document.querySelectorAll(".nav-btn[data-view]"));
const viewPanels = {
  chat: document.getElementById("view-chat"),
  posts: document.getElementById("view-posts"),
  policies: document.getElementById("view-policies"),
  sync: document.getElementById("view-sync"),
};
const activeViewHeading = document.getElementById("active-view-heading");
const topbarThreadCrumb = document.getElementById("topbar-thread-crumb");

const userIdInput = document.getElementById("user-id-input");
const openMemoryBtn = document.getElementById("open-memory-btn");
const mobileHistoryBtn = document.getElementById("mobile-history-btn");
const mobileKeyBtn = document.getElementById("mobile-key-btn");
const mobileKeyLabel = document.getElementById("mobile-key-label");

const adminKeyInput = document.getElementById("admin-key-input");
const adminKeyStatus = document.getElementById("admin-key-status");
const adminKeyPersistCheckbox = document.getElementById("admin-key-persist");
const toggleAdminKeyBtn = document.getElementById("toggle-admin-key-btn");
const toggleAdminKeyIcon = document.getElementById("toggle-admin-key-icon");
const clearAdminKeyBtn = document.getElementById("clear-admin-key-btn");

const postsKeyNotice = document.getElementById("posts-key-notice");
const policiesKeyNotice = document.getElementById("policies-key-notice");

function getCurrentUserId() {
  return userIdInput.value.trim();
}

function getAdminKey() {
  return state.adminKeyMemory || adminKeyInput.value.trim();
}

function readOptInSessionAdminKey() {
  try {
    return window.sessionStorage.getItem(ADMIN_KEY_SESSION) || "";
  } catch {
    return "";
  }
}

function syncAdminKeyPersistence(value) {
  state.adminKeyMemory = value;
  try {
    if (state.persistAdminKeySession && value) {
      window.sessionStorage.setItem(ADMIN_KEY_SESSION, value);
    } else {
      window.sessionStorage.removeItem(ADMIN_KEY_SESSION);
    }
  } catch {
    // Ignore storage unavailability
  }
}

function syncAdminKeyUi() {
  const hasKey = Boolean(getAdminKey());
  adminKeyStatus.dataset.set = hasKey ? "true" : "false";
  adminKeyStatus.textContent = hasKey ? "설정됨" : "미설정";
  clearAdminKeyBtn.hidden = !hasKey;
  mobileKeyLabel.textContent = hasKey ? "키 설정됨" : "키";
  postsKeyNotice.hidden = hasKey;
  policiesKeyNotice.hidden = hasKey;
  syncPostsAuthUi();
  syncPoliciesAuthUi();
}

function setMobileDrawer(mode) {
  const next = sidebarEl.dataset.mobileDrawer === mode ? "" : mode;
  sidebarEl.dataset.mobileDrawer = next;
  mobileHistoryBtn.setAttribute("aria-expanded", String(next === "history"));
  mobileKeyBtn.setAttribute("aria-expanded", String(next === "key"));
}

function closeMobileDrawer() {
  if (window.matchMedia("(max-width: 960px)").matches) {
    sidebarEl.dataset.mobileDrawer = "";
    mobileHistoryBtn.setAttribute("aria-expanded", "false");
    mobileKeyBtn.setAttribute("aria-expanded", "false");
  }
}

function focusAdminKeyInput() {
  if (window.matchMedia("(max-width: 960px)").matches) {
    sidebarEl.dataset.mobileDrawer = "key";
    mobileKeyBtn.setAttribute("aria-expanded", "true");
    mobileHistoryBtn.setAttribute("aria-expanded", "false");
  }
  adminKeyInput.scrollIntoView({ block: "nearest", behavior: "smooth" });
  adminKeyInput.focus();
}

function switchView(viewName) {
  if (!viewPanels[viewName]) {
    return;
  }
  state.activeView = viewName;
  activeViewHeading.textContent = VIEW_TITLES[viewName];
  topbarThreadCrumb.hidden = viewName !== "chat";

  for (const btn of navButtons) {
    if (btn.dataset.view === viewName) {
      btn.setAttribute("aria-current", "page");
      btn.scrollIntoView({ block: "nearest", inline: "nearest" });
    } else {
      btn.removeAttribute("aria-current");
    }
  }

  for (const [key, panel] of Object.entries(viewPanels)) {
    panel.hidden = key !== viewName;
  }

  restartPollingLoop();

  if (viewName === "posts" && !state.postsLoadedOnce) {
    void fetchPosts();
  } else if (viewName === "policies" && !state.policiesLoadedOnce) {
    void fetchPolicies();
  } else if (viewName === "sync") {
    void refreshAllTelemetry(true);
  }
}

let lastAppliedUserId = "";
let userIdDebounceTimer = null;

function handleUserIdChanged(force = false) {
  const nextUserId = getCurrentUserId();
  if (!force && nextUserId === lastAppliedUserId) {
    return;
  }
  if (state.isStreaming) {
    return;
  }
  lastAppliedUserId = nextUserId;
  resetChatStage({
    focusComposer: false,
    statusText: nextUserId ? `사용자 전환됨 (${nextUserId})` : "기본 사용자로 전환됨",
  });
  loadSessionThreads();
  if (isMemoryDrawerOpen()) {
    void loadUserMemory();
  }
}

function setUserIdFromDrawer(nextUserId) {
  userIdInput.value = nextUserId;
  handleUserIdChanged(true);
}

for (const btn of navButtons) {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
}

document.querySelectorAll(".js-focus-admin-key").forEach((btn) => {
  btn.addEventListener("click", focusAdminKeyInput);
});

mobileHistoryBtn.addEventListener("click", () => setMobileDrawer("history"));
mobileKeyBtn.addEventListener("click", () => {
  setMobileDrawer("key");
  if (sidebarEl.dataset.mobileDrawer === "key") {
    adminKeyInput.focus();
  }
});

userIdInput.addEventListener("change", () => {
  if (userIdDebounceTimer !== null) {
    window.clearTimeout(userIdDebounceTimer);
    userIdDebounceTimer = null;
  }
  handleUserIdChanged();
});

userIdInput.addEventListener("input", () => {
  if (userIdDebounceTimer !== null) {
    window.clearTimeout(userIdDebounceTimer);
  }
  userIdDebounceTimer = window.setTimeout(() => {
    userIdDebounceTimer = null;
    handleUserIdChanged();
  }, 300);
});

adminKeyInput.addEventListener("input", () => {
  syncAdminKeyPersistence(adminKeyInput.value.trim());
  syncAdminKeyUi();
});

adminKeyPersistCheckbox.addEventListener("change", () => {
  state.persistAdminKeySession = adminKeyPersistCheckbox.checked;
  syncAdminKeyPersistence(getAdminKey());
});

toggleAdminKeyBtn.addEventListener("click", () => {
  const isShown = adminKeyInput.type === "text";
  adminKeyInput.type = isShown ? "password" : "text";
  toggleAdminKeyBtn.setAttribute("aria-pressed", String(!isShown));
  toggleAdminKeyBtn.setAttribute("aria-label", isShown ? "관리자 키 표시" : "관리자 키 숨기기");
  setIconHref(toggleAdminKeyIcon, isShown ? "ico-eye" : "ico-eye-off");
});

clearAdminKeyBtn.addEventListener("click", () => {
  adminKeyInput.value = "";
  syncAdminKeyPersistence("");
  syncAdminKeyUi();
  adminKeyInput.focus();
});

openMemoryBtn.addEventListener("click", openMemoryDrawer);

function init() {
  if (brandVerEl) {
    brandVerEl.textContent = APP_VERSION;
  }

  installLightDismissFallback(document);

  const restoredKey = readOptInSessionAdminKey();
  if (restoredKey) {
    state.persistAdminKeySession = true;
    state.adminKeyMemory = restoredKey;
    adminKeyPersistCheckbox.checked = true;
    adminKeyInput.value = restoredKey;
  } else {
    state.persistAdminKeySession = false;
    state.adminKeyMemory = "";
    adminKeyPersistCheckbox.checked = false;
  }

  initChatView({
    getUserId: getCurrentUserId,
    switchView,
    onCloseMobileDrawer: closeMobileDrawer,
  });
  initPostsView({
    getAdminKey,
    focusAdminKey: focusAdminKeyInput,
    switchView,
    onSyncRefresh: () => void pollRagSyncStatus(true),
  });
  initPoliciesView({
    getAdminKey,
    focusAdminKey: focusAdminKeyInput,
    switchView,
    onSyncRefresh: () => void pollRagSyncStatus(true),
  });
  initSyncView({
    switchView,
    focusChatInput,
  });
  initMemoryDrawer({
    getUserId: getCurrentUserId,
    setUserId: setUserIdFromDrawer,
  });

  syncAdminKeyUi();
  lastAppliedUserId = getCurrentUserId();
  loadSessionThreads();
  updateCharCounter();
  updateThreadDisplay();

  void pollReady(true);
  void pollRagSyncStatus(true);
  restartPollingLoop();
}

init();
