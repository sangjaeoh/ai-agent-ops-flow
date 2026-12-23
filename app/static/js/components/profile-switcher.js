import { EMPLOYEES_DATA_URL, MAX_QUICK_PROFILES } from "../config.js";
import { state } from "../state.js";

const triggerBtn = document.getElementById("profile-trigger-btn");
const avatarEl = document.getElementById("profile-avatar");
const nameEl = document.getElementById("profile-name");
const deptEl = document.getElementById("profile-dept");
const popoverEl = document.getElementById("profile-popover");
const listEl = document.getElementById("profile-list");
const customDetailsEl = document.getElementById("profile-custom-details");
const customFormEl = document.getElementById("profile-custom-form");
const customInputEl = document.getElementById("profile-custom-input");

let onSelectUserFn = async () => true;

function initialsForName(name, fallbackCode = "") {
  const clean = String(name || "").trim();
  if (clean) {
    return clean.slice(0, 1);
  }
  const code = String(fallbackCode || "").trim();
  return code ? code.slice(0, 1).toUpperCase() : "기";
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

export function getSelectedUserId() {
  return state.selectedUserId;
}

export function setProfileSwitcherDisabled(disabled, reason = "") {
  triggerBtn.disabled = Boolean(disabled);
  triggerBtn.title = disabled && reason ? reason : "직원 프로필 전환";
  if (disabled) {
    hidePopoverSafe();
  }
}

export function syncProfileTriggerUi() {
  const emp = state.selectedEmployee;
  const userId = state.selectedUserId;

  if (emp) {
    avatarEl.textContent = initialsForName(emp.name, emp.emp_code);
    nameEl.textContent = emp.name;
    deptEl.textContent = emp.department;
    deptEl.hidden = false;
  } else if (userId) {
    avatarEl.textContent = initialsForName("", userId);
    nameEl.textContent = userId;
    deptEl.textContent = "직접 입력";
    deptEl.hidden = false;
  } else {
    avatarEl.textContent = "기";
    nameEl.textContent = "기본 사용자";
    deptEl.textContent = "";
    deptEl.hidden = true;
  }
  renderProfileOptions();
}

async function applyUserSelection(nextUserId, employeeObj = null) {
  const cleanId = String(nextUserId || "").trim();
  if (cleanId === state.selectedUserId) {
    hidePopoverSafe();
    return;
  }
  const allowed = await onSelectUserFn(cleanId, employeeObj);
  if (!allowed) {
    return;
  }
  state.selectedUserId = cleanId;
  state.selectedEmployee = employeeObj;
  syncProfileTriggerUi();
  hidePopoverSafe();
}

function createOptionButton({
  selected,
  avatarText,
  primaryText,
  metaText,
  codeText = "",
  leaveText = "",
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

  if (codeText || leaveText) {
    const right = document.createElement("span");
    right.className = "profile-option-right";
    if (codeText) {
      const codeSpan = document.createElement("span");
      codeSpan.className = "profile-option-code";
      codeSpan.textContent = codeText;
      right.appendChild(codeSpan);
    }
    if (leaveText) {
      const leaveSpan = document.createElement("span");
      leaveSpan.className = "profile-option-leave";
      leaveSpan.textContent = leaveText;
      right.appendChild(leaveSpan);
    }
    btn.appendChild(right);
  }

  btn.addEventListener("click", () => void onClick());
  return btn;
}

function renderProfileOptions() {
  listEl.replaceChildren();

  const defaultEmp = state.employees[0] || null;
  const defaultMeta = defaultEmp
    ? `${defaultEmp.name} · ${defaultEmp.department} (기본)`
    : "서버 기본 계정";

  listEl.appendChild(
    createOptionButton({
      selected: state.selectedUserId === "",
      avatarText: "기",
      primaryText: "기본 사용자",
      metaText: defaultMeta,
      onClick: () => applyUserSelection("", null),
    })
  );

  const quickEmployees = state.employees.slice(0, MAX_QUICK_PROFILES);
  if (quickEmployees.length > 0) {
    const divider = document.createElement("div");
    divider.className = "profile-divider";
    divider.setAttribute("role", "separator");
    listEl.appendChild(divider);

    for (const emp of quickEmployees) {
      const leaveDays =
        typeof emp.remaining_leave_days === "number" ? `연차 ${emp.remaining_leave_days}일` : "";
      listEl.appendChild(
        createOptionButton({
          selected: state.selectedUserId === emp.emp_code,
          avatarText: initialsForName(emp.name, emp.emp_code),
          primaryText: emp.name,
          metaText: `${emp.department} · ${emp.role_title}`,
          codeText: emp.emp_code,
          leaveText: leaveDays,
          onClick: () => applyUserSelection(emp.emp_code, emp),
        })
      );
    }
  }
}

async function loadEmployees() {
  try {
    const response = await fetch(EMPLOYEES_DATA_URL);
    if (!response.ok) {
      return;
    }
    const rows = await response.json();
    if (Array.isArray(rows)) {
      state.employees = rows.filter(
        (item) => item && typeof item === "object" && typeof item.emp_code === "string"
      );
      renderProfileOptions();
    }
  } catch {
    // 정적 직원 목록 로드 실패 시에도 직접 입력 및 기본 사용자 모드는 유지
  }
}

export function initProfileSwitcher({ onSelectUser }) {
  onSelectUserFn = onSelectUser;

  // Popover API 미지원 구형 브라우저 폴백
  if (!Object.hasOwn(HTMLElement.prototype, "popover")) {
    triggerBtn.addEventListener("click", () => {
      popoverEl.hidden = !popoverEl.hidden;
    });
  }

  customFormEl.addEventListener("submit", (event) => {
    event.preventDefault();
    const raw = customInputEl.value.trim();
    if (!raw) {
      void applyUserSelection("", null);
      return;
    }
    const matched = state.employees.find((e) => e.emp_code === raw) || null;
    customDetailsEl.open = false;
    void applyUserSelection(raw, matched);
  });

  syncProfileTriggerUi();
  void loadEmployees();
}
