import { buildUserHeaders, extractApiError } from "../api.js";
import { formatShortTime } from "../dom.js";

const memoryDrawer = document.getElementById("memory-drawer");
const memoryCloseBtn = document.getElementById("memory-close-btn");
const memoryUserBadge = document.getElementById("memory-user-badge");
const memoryRefreshBtn = document.getElementById("memory-refresh-btn");
const memoryDeleteTrigger = document.getElementById("memory-delete-trigger");
const memorySwitchForm = document.getElementById("memory-switch-form");
const memoryUserSwitchInput = document.getElementById("memory-user-switch-input");
const memoryDeleteConfirm = document.getElementById("memory-delete-confirm");
const memoryDeleteCancel = document.getElementById("memory-delete-cancel");
const memoryDeleteConfirmBtn = document.getElementById("memory-delete-confirm-btn");
const memoryBanner = document.getElementById("memory-banner");
const memoryBannerText = document.getElementById("memory-banner-text");
const memoryListContainer = document.getElementById("memory-list-container");

let getUserIdFn = () => "";
let setUserIdFn = () => {};

function showMemoryBanner(tone, text) {
  memoryBanner.className = `strip-banner tone-${tone}`;
  memoryBannerText.textContent = text;
  memoryBanner.hidden = false;
}

function clearMemoryBanner() {
  memoryBanner.hidden = true;
  memoryBannerText.textContent = "";
}

function resolveMemoryEndpoint(userId) {
  return userId ? `/api/v1/memory/${encodeURIComponent(userId)}` : "/api/v1/memory";
}

export function isMemoryDrawerOpen() {
  return memoryDrawer.open;
}

export async function loadUserMemory() {
  clearMemoryBanner();
  memoryDeleteConfirm.hidden = true;
  const userId = getUserIdFn();
  memoryUserSwitchInput.value = userId;
  memoryUserBadge.textContent = userId || "기본 사용자 조회 중";
  memoryRefreshBtn.disabled = true;
  memoryDeleteTrigger.disabled = true;

  const loadingP = document.createElement("p");
  loadingP.className = "empty-cell";
  loadingP.textContent = "장기 메모리를 불러오는 중...";
  memoryListContainer.replaceChildren(loadingP);

  try {
    const response = await fetch(resolveMemoryEndpoint(userId), {
      headers: buildUserHeaders(userId),
    });
    if (!response.ok) {
      throw await extractApiError(response);
    }
    const data = await response.json();
    const resolvedUserId = String(data.user_id || userId || "-");
    memoryUserBadge.textContent = resolvedUserId;

    const items = Array.isArray(data.items) ? data.items : [];
    if (items.length === 0) {
      const emptyP = document.createElement("p");
      emptyP.className = "empty-cell";
      emptyP.textContent = "저장된 장기 메모리가 없습니다. 대화 중 부서나 업무 선호를 알려주면 자동 저장됩니다.";
      memoryListContainer.replaceChildren(emptyP);
      memoryDeleteTrigger.disabled = true;
      return;
    }

    const ul = document.createElement("ul");
    ul.className = "memory-list";
    for (const item of items) {
      const li = document.createElement("li");
      li.className = "memory-row";

      const head = document.createElement("div");
      head.className = "memory-row-head";
      const keySpan = document.createElement("span");
      keySpan.className = "memory-key";
      keySpan.textContent = String(item.key ?? "");
      const timeSpan = document.createElement("span");
      timeSpan.className = "memory-time";
      timeSpan.textContent = formatShortTime(item.updated_at);
      head.appendChild(keySpan);
      head.appendChild(timeSpan);

      const p = document.createElement("p");
      p.className = "memory-text";
      p.textContent = String(item.text ?? "");

      li.appendChild(head);
      li.appendChild(p);
      ul.appendChild(li);
    }
    memoryListContainer.replaceChildren(ul);
    memoryDeleteTrigger.disabled = false;
  } catch (err) {
    if (!userId) {
      memoryUserBadge.textContent = "-";
    }
    showMemoryBanner("error", `메모리 조회 실패: ${err instanceof Error ? err.message : String(err)}`);
    const failP = document.createElement("p");
    failP.className = "empty-cell";
    failP.textContent = "장기 메모리를 표시할 수 없습니다.";
    memoryListContainer.replaceChildren(failP);
  } finally {
    memoryRefreshBtn.disabled = false;
  }
}

export function openMemoryDrawer() {
  memoryDrawer.showModal();
  void loadUserMemory();
}

export function initMemoryDrawer({ getUserId, setUserId }) {
  getUserIdFn = getUserId;
  setUserIdFn = setUserId;

  memoryCloseBtn.addEventListener("click", () => memoryDrawer.close());
  memoryRefreshBtn.addEventListener("click", () => void loadUserMemory());

  memorySwitchForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const nextUserId = memoryUserSwitchInput.value.trim();
    setUserIdFn(nextUserId);
    void loadUserMemory();
  });

  memoryDeleteTrigger.addEventListener("click", () => {
    memoryDeleteConfirm.hidden = false;
    memoryDeleteCancel.focus();
  });

  memoryDeleteCancel.addEventListener("click", () => {
    memoryDeleteConfirm.hidden = true;
  });

  memoryDeleteConfirmBtn.addEventListener("click", async () => {
    const userId = getUserIdFn();
    memoryDeleteConfirmBtn.disabled = true;
    clearMemoryBanner();
    try {
      const response = await fetch(resolveMemoryEndpoint(userId), {
        method: "DELETE",
        headers: buildUserHeaders(userId),
      });
      if (!response.ok) {
        throw await extractApiError(response);
      }
      memoryDeleteConfirm.hidden = true;
      const targetLabel = memoryUserBadge.textContent && memoryUserBadge.textContent !== "-" ? memoryUserBadge.textContent : "현재 사용자";
      showMemoryBanner("ok", `${targetLabel}의 장기 메모리를 모두 삭제했습니다.`);
      await loadUserMemory();
    } catch (err) {
      showMemoryBanner("error", `메모리 삭제 실패: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      memoryDeleteConfirmBtn.disabled = false;
    }
  });
}
