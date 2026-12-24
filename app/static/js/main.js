import { initAdminAuthDialog } from "./components/admin-auth-dialog.js";
import {
  getSelectedUserId,
  initProfileSwitcher,
  setProfileSwitcherDisabled,
} from "./components/profile-switcher.js";
import { APP_VERSION, VIEW_TITLES } from "./config.js";
import { installLightDismissFallback } from "./dom.js";
import { state } from "./state.js";
import {
  confirmLeavePendingHitl,
  initChatView,
  loadChatThreads,
  resetChatStage,
  updateCharCounter,
  updateThreadDisplay,
} from "./views/chat.js";
import {
  confirmDiscardPoliciesDraft,
  fetchPolicies,
  initPoliciesView,
  selectPolicyByCode,
} from "./views/policies.js";
import {
  confirmDiscardPostsDraft,
  fetchPosts,
  initPostsView,
  selectPostById,
} from "./views/posts.js";
import {
  initSyncView,
  pollRagSyncStatus,
  pollReady,
  refreshAllTelemetry,
  rerenderSyncTableTitles,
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
const activeViewCount = document.getElementById("active-view-count");
const topbarThreadCrumb = document.getElementById("topbar-thread-crumb");
const historySection = document.getElementById("history-section");
const historyCollapseBtn = document.getElementById("history-collapse-btn");
const mobileHistoryBtn = document.getElementById("mobile-history-btn");

function setHistoryCollapsed(collapsed) {
  historySection.dataset.collapsed = String(Boolean(collapsed));
  historyCollapseBtn.setAttribute("aria-expanded", String(!collapsed));
}

function closeMobileDrawer() {
  if (window.matchMedia("(max-width: 960px)").matches) {
    sidebarEl.dataset.mobileDrawer = "";
    mobileHistoryBtn.setAttribute("aria-expanded", "false");
  }
}

function syncTopbarHeader() {
  if (state.activeView === "chat") {
    activeViewHeading.textContent = state.currentThreadTitle || VIEW_TITLES.chat;
    activeViewCount.hidden = true;
    topbarThreadCrumb.hidden = !state.currentThreadId;
  } else if (state.activeView === "posts") {
    activeViewHeading.textContent = VIEW_TITLES.posts;
    activeViewCount.textContent = state.postsLoadedOnce ? String(state.posts.length) : "";
    activeViewCount.hidden = !state.postsLoadedOnce;
    topbarThreadCrumb.hidden = true;
  } else if (state.activeView === "policies") {
    activeViewHeading.textContent = VIEW_TITLES.policies;
    activeViewCount.textContent = state.policiesLoadedOnce ? String(state.policies.length) : "";
    activeViewCount.hidden = !state.policiesLoadedOnce;
    topbarThreadCrumb.hidden = true;
  } else {
    activeViewHeading.textContent = VIEW_TITLES.sync;
    activeViewCount.hidden = true;
    topbarThreadCrumb.hidden = true;
  }
}

async function confirmLeaveCurrentView(targetView) {
  if (targetView === state.activeView) {
    return true;
  }
  if (state.activeView === "posts") {
    return confirmDiscardPostsDraft();
  }
  if (state.activeView === "policies") {
    return confirmDiscardPoliciesDraft();
  }
  return true;
}

async function switchView(viewName, { skipGuard = false } = {}) {
  if (!viewPanels[viewName]) {
    return;
  }
  if (!skipGuard) {
    const ok = await confirmLeaveCurrentView(viewName);
    if (!ok) {
      return;
    }
  }

  state.activeView = viewName;
  closeMobileDrawer();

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
    if (key === viewName) {
      panel.scrollTop = 0;
    }
  }
  window.scrollTo(0, 0);

  if (state.historyCollapsedManually === null) {
    setHistoryCollapsed(viewName !== "chat");
  }

  syncTopbarHeader();
  restartPollingLoop();

  if (viewName === "posts" && !state.postsLoadedOnce) {
    void fetchPosts();
  } else if (viewName === "policies" && !state.policiesLoadedOnce) {
    void fetchPolicies();
  } else if (viewName === "sync") {
    void refreshAllTelemetry(true);
    // 문서 제목 매핑을 위해 미로드된 게시글·규정 목록을 백그라운드로 보강한다.
    const loaders = [];
    if (!state.postsLoadedOnce) {
      loaders.push(fetchPosts({ preserveSelection: true }));
    }
    if (!state.policiesLoadedOnce) {
      loaders.push(fetchPolicies({ preserveSelection: true }));
    }
    if (loaders.length > 0) {
      void Promise.allSettled(loaders).then(() => rerenderSyncTableTitles());
    }
  }
}

function resolveDocumentTitle(sourceType, sourceKey) {
  if (sourceType === "POLICY_DOC") {
    const found = state.policies.find((p) => p.doc_code === sourceKey);
    return found ? found.title : "";
  }
  if (sourceType === "BOARD_POST") {
    const idNum = Number(sourceKey);
    const found = state.posts.find((p) => p.id === idNum);
    return found ? found.title : "";
  }
  return "";
}

async function openDocumentReference(sourceType, key, fallbackTitle = "") {
  if (sourceType === "POLICY_DOC") {
    await switchView("policies");
    if (state.activeView === "policies") {
      await selectPolicyByCode(String(key || ""), fallbackTitle);
    }
  } else if (sourceType === "BOARD_POST") {
    await switchView("posts");
    if (state.activeView === "posts") {
      await selectPostById(Number(key), fallbackTitle);
    }
  }
}

for (const btn of navButtons) {
  btn.addEventListener("click", () => void switchView(btn.dataset.view));
}

historyCollapseBtn.addEventListener("click", () => {
  const nextCollapsed = historySection.dataset.collapsed !== "true";
  state.historyCollapsedManually = nextCollapsed;
  setHistoryCollapsed(nextCollapsed);
});

mobileHistoryBtn.addEventListener("click", () => {
  const next = sidebarEl.dataset.mobileDrawer === "history" ? "" : "history";
  sidebarEl.dataset.mobileDrawer = next;
  mobileHistoryBtn.setAttribute("aria-expanded", String(next === "history"));
});

function init() {
  if (brandVerEl) {
    brandVerEl.textContent = APP_VERSION;
  }

  installLightDismissFallback(document);
  initAdminAuthDialog();

  initProfileSwitcher({
    onSelectUser: async (nextUserId, emp) => {
      if (state.isStreaming) {
        return false;
      }
      const ok = await confirmLeavePendingHitl("프로필을 바꿀까요?");
      if (!ok) {
        return false;
      }
      state.selectedUserId = nextUserId;
      state.selectedEmployee = emp;
      resetChatStage({
        focusComposer: false,
        statusText: emp
          ? `${emp.name}(${emp.department}) 프로필로 전환했습니다`
          : nextUserId
            ? `${nextUserId} 프로필로 전환했습니다`
            : "기본 사용자로 전환했습니다",
      });
      void loadChatThreads();
      return true;
    },
  });

  initChatView({
    getUserId: getSelectedUserId,
    switchView: (view) => void switchView(view),
    onOpenCitation: (target) => {
      if (target) {
        void openDocumentReference(target.type, target.key, target.title);
      }
    },
    onStreamingChange: (streaming) => {
      setProfileSwitcherDisabled(streaming, "답변을 생성하는 중에는 프로필을 바꿀 수 없습니다.");
    },
    onCloseMobileDrawer: closeMobileDrawer,
    onHeaderUpdate: syncTopbarHeader,
  });

  initPostsView({
    switchView: (view) => void switchView(view),
    onSyncRefresh: () => void pollRagSyncStatus(true),
    onCountChange: () => {
      if (state.activeView === "posts") {
        syncTopbarHeader();
      }
    },
  });

  initPoliciesView({
    switchView: (view) => void switchView(view),
    onSyncRefresh: () => void pollRagSyncStatus(true),
    onCountChange: () => {
      if (state.activeView === "policies") {
        syncTopbarHeader();
      }
    },
  });

  initSyncView({
    resolveDocumentTitle,
    openDocument: (sourceType, sourceKey, title) => void openDocumentReference(sourceType, sourceKey, title),
  });

  updateCharCounter();
  updateThreadDisplay();
  syncTopbarHeader();
  void loadChatThreads();

  void pollReady(true);
  void pollRagSyncStatus(true);
  restartPollingLoop();
}

init();
