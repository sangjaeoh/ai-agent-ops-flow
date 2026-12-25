import { formatActorRoleLabel } from "../config.js";
import { state } from "../state.js";

const triggerBtn = document.getElementById("profile-trigger-btn");
const avatarEl = document.getElementById("profile-avatar");
const nameEl = document.getElementById("profile-name");
const deptEl = document.getElementById("profile-dept");
const roleBadgeEl = document.getElementById("profile-role-badge");
const popoverEl = document.getElementById("profile-popover");
const listEl = document.getElementById("profile-list");
const customDetailsEl = document.getElementById("profile-custom-details");
const customFormEl = document.getElementById("profile-custom-form");
const customInputEl = document.getElementById("profile-custom-input");
const customErrorEl = document.getElementById("profile-custom-error");

let onSelectUserFn = async () => true;
let streamingLocked = false;
let streamingLockReason = "";

export function setProfileSwitcherError(message = "") {
  if (!customErrorEl) {
    return;
  }
  const text = String(message || "").trim();
  customErrorEl.textContent = text;
  customErrorEl.hidden = !text;
}

function initialsForName(name, fallbackKey = "") {
  const clean = String(name || "").trim();
  if (clean) {
    return clean.slice(0, 1);
  }
  const key = String(fallbackKey || "").trim();
  return key ? key.slice(0, 1).toUpperCase() : "사";
}

function hidePopoverSafe() {
  if (popoverEl && typeof popoverEl.hidePopover === "function") {
    try {
      popoverEl.hidePopover();
    } catch {
      // 이미 닫혀 있거나 미지원 환경은 무시
    }
  }
}

function isReadOnlyProductionMode() {
  return !state.switchingEnabled && Boolean(state.currentUser);
}

export function getSelectedUserId() {
  return state.selectedUserId;
}

export function getCurrentUser() {
  return state.currentUser;
}

export function isCurrentUserOperator() {
  return state.currentUser?.actor_role === "OPERATOR";
}

function syncTriggerDisabledState() {
  if (streamingLocked) {
    triggerBtn.disabled = true;
    triggerBtn.title = streamingLockReason || "답변 생성 중에는 계정을 전환할 수 없습니다.";
    hidePopoverSafe();
    return;
  }
  if (isReadOnlyProductionMode()) {
    triggerBtn.disabled = true;
    triggerBtn.title = "현재 환경에서는 사용자 계정을 전환할 수 없습니다.";
    hidePopoverSafe();
    return;
  }
  triggerBtn.disabled = false;
  triggerBtn.title = "사용자 계정 전환";
}

export function setProfileSwitcherDisabled(disabled, reason = "") {
  streamingLocked = Boolean(disabled);
  streamingLockReason = reason || "";
  syncTriggerDisabledState();
}

function formatUserMeta(user) {
  if (user.has_employee_profile && user.department_name) {
    return user.department_name;
  }
  if (!user.has_employee_profile) {
    return "직원 미연결";
  }
  return "부서 미지정";
}

export function syncProfileTriggerUi() {
  const user = state.currentUser;
  const userId = state.selectedUserId;

  if (user) {
    avatarEl.textContent = initialsForName(user.display_name, user.user_key);
    nameEl.textContent = user.display_name || user.user_key;
    const subLabel = user.department_name || (user.has_employee_profile ? "" : "직원 미연결");
    deptEl.textContent = subLabel;
    deptEl.hidden = !subLabel;
    if (roleBadgeEl) {
      roleBadgeEl.textContent = formatActorRoleLabel(user.actor_role);
      roleBadgeEl.dataset.role = String(user.actor_role || "");
      roleBadgeEl.hidden = !user.actor_role;
    }
  } else if (userId) {
    avatarEl.textContent = initialsForName("", userId);
    nameEl.textContent = userId;
    deptEl.textContent = "인증 필요";
    deptEl.hidden = false;
    if (roleBadgeEl) {
      roleBadgeEl.textContent = "";
      delete roleBadgeEl.dataset.role;
      roleBadgeEl.hidden = true;
    }
  } else {
    avatarEl.textContent = "사";
    nameEl.textContent = "계정 선택";
    deptEl.textContent = "";
    deptEl.hidden = true;
    if (roleBadgeEl) {
      roleBadgeEl.textContent = "";
      delete roleBadgeEl.dataset.role;
      roleBadgeEl.hidden = true;
    }
  }

  customDetailsEl.hidden = isReadOnlyProductionMode();
  if (!state.currentUser && state.users.length === 0) {
    customDetailsEl.open = true;
  }
  syncTriggerDisabledState();
  renderProfileOptions();
}

async function applyUserSelection(nextUserId) {
  const cleanId = String(nextUserId || "").trim();
  const activeKey = state.currentUser?.user_key || state.selectedUserId;
  if (cleanId && cleanId === activeKey && state.currentUser) {
    hidePopoverSafe();
    return;
  }
  const allowed = await onSelectUserFn(cleanId);
  if (!allowed) {
    return;
  }
  setProfileSwitcherError("");
  syncProfileTriggerUi();
  hidePopoverSafe();
}

function createOptionButton({
  selected,
  avatarText,
  primaryText,
  metaText,
  codeText = "",
  actorRole = "",
  onClick,
}) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "profile-option";
  btn.setAttribute("aria-pressed", String(Boolean(selected)));

  const av = document.createElement("span");
  av.className = "avatar-circle avatar-circle-lg";
  av.setAttribute("aria-hidden", "true");
  av.textContent = avatarText;

  const textWrap = document.createElement("span");
  textWrap.className = "profile-option-text";

  const nameSpan = document.createElement("span");
  nameSpan.className = "profile-option-name";
  nameSpan.textContent = primaryText;

  const metaSpan = document.createElement("span");
  metaSpan.className = "profile-option-meta";
  metaSpan.textContent = metaText;

  textWrap.appendChild(nameSpan);
  textWrap.appendChild(metaSpan);
  btn.appendChild(av);
  btn.appendChild(textWrap);

  if (codeText || actorRole) {
    const right = document.createElement("span");
    right.className = "profile-option-right";
    if (actorRole) {
      const badge = document.createElement("span");
      badge.className = "role-badge";
      badge.dataset.role = actorRole;
      badge.textContent = formatActorRoleLabel(actorRole);
      right.appendChild(badge);
    }
    if (codeText) {
      const codeSpan = document.createElement("span");
      codeSpan.className = "profile-option-code";
      codeSpan.textContent = codeText;
      right.appendChild(codeSpan);
    }
    btn.appendChild(right);
  }

  btn.addEventListener("click", () => void onClick());
  return btn;
}

function renderProfileOptions() {
  listEl.replaceChildren();

  if (isReadOnlyProductionMode() && state.currentUser) {
    const u = state.currentUser;
    listEl.appendChild(
      createOptionButton({
        selected: true,
        avatarText: initialsForName(u.display_name, u.user_key),
        primaryText: u.display_name,
        metaText: formatUserMeta(u),
        codeText: u.user_key,
        actorRole: u.actor_role,
        onClick: () => hidePopoverSafe(),
      })
    );
    return;
  }

  if (state.users.length === 0) {
    const note = document.createElement("div");
    note.className = "thread-empty-note";
    note.textContent = state.currentUser
      ? "전환 가능한 사용자 목록이 없습니다."
      : "사용자 키를 직접 입력해 로그인 상태를 확인해 주세요.";
    listEl.appendChild(note);
    return;
  }

  const activeKey = state.currentUser?.user_key || state.selectedUserId;
  for (const user of state.users) {
    listEl.appendChild(
      createOptionButton({
        selected: activeKey === user.user_key,
        avatarText: initialsForName(user.display_name, user.user_key),
        primaryText: user.display_name,
        metaText: formatUserMeta(user),
        codeText: user.user_key,
        actorRole: user.actor_role,
        onClick: () => applyUserSelection(user.user_key),
      })
    );
  }
}

export function initProfileSwitcher({ onSelectUser }) {
  onSelectUserFn = onSelectUser;

  // Popover API 미지원 구형 브라우저 폴백
  if (!Object.hasOwn(HTMLElement.prototype, "popover")) {
    triggerBtn.addEventListener("click", () => {
      if (!triggerBtn.disabled) {
        popoverEl.hidden = !popoverEl.hidden;
      }
    });
  }

  customFormEl.addEventListener("submit", async (event) => {
    event.preventDefault();
    const raw = customInputEl.value.trim();
    if (!raw) {
      customInputEl.setAttribute("aria-invalid", "true");
      setProfileSwitcherError("사용자 키를 입력해 주세요.");
      customInputEl.focus();
      return;
    }
    customInputEl.removeAttribute("aria-invalid");
    setProfileSwitcherError("");
    const allowed = await onSelectUserFn(raw);
    if (allowed) {
      customInputEl.value = "";
      customDetailsEl.open = false;
      setProfileSwitcherError("");
      syncProfileTriggerUi();
      hidePopoverSafe();
    } else {
      customInputEl.setAttribute("aria-invalid", "true");
      customInputEl.focus();
    }
  });

  customInputEl.addEventListener("input", () => {
    customInputEl.removeAttribute("aria-invalid");
    setProfileSwitcherError("");
  });

  syncProfileTriggerUi();
}
