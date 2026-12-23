import { ADMIN_KEY_SESSION } from "../config.js";
import { setIconHref } from "../dom.js";
import { state } from "../state.js";

const authTriggerBtn = document.getElementById("admin-auth-trigger");
const authLockIcon = document.getElementById("admin-auth-lock-icon");
const authDot = document.getElementById("admin-auth-dot");
const authLabel = document.getElementById("admin-auth-label");

const authDialog = document.getElementById("admin-auth-dialog");
const authTitle = document.getElementById("admin-auth-title");
const authDesc = document.getElementById("admin-auth-desc");
const authForm = document.getElementById("admin-auth-form");
const authCloseBtn = document.getElementById("admin-dialog-close-btn");
const authCancelBtn = document.getElementById("admin-auth-cancel-btn");
const authSubmitBtn = document.getElementById("admin-auth-submit-btn");
const clearKeyBtn = document.getElementById("clear-admin-key-btn");
const keyInput = document.getElementById("admin-key-input");
const keyPersistCheckbox = document.getElementById("admin-key-persist");
const toggleKeyBtn = document.getElementById("toggle-admin-key-btn");
const toggleKeyIcon = document.getElementById("toggle-admin-key-icon");
const authErrorEl = document.getElementById("admin-auth-error");

let onAuthChangeFn = () => {};
let pendingTransaction = null;
let pendingResolver = null;
let isBusy = false;

export function getAdminKey() {
  return state.adminKeyMemory;
}

function readOptInSessionKey() {
  try {
    return window.sessionStorage.getItem(ADMIN_KEY_SESSION) || "";
  } catch {
    return "";
  }
}

export function setAdminKey(value, persistSession = state.persistAdminKeySession) {
  const clean = String(value || "").trim();
  state.adminKeyMemory = clean;
  state.persistAdminKeySession = Boolean(persistSession);
  try {
    if (state.persistAdminKeySession && clean) {
      window.sessionStorage.setItem(ADMIN_KEY_SESSION, clean);
    } else {
      window.sessionStorage.removeItem(ADMIN_KEY_SESSION);
    }
  } catch {
    // sessionStorage를 쓸 수 없는 환경은 무시
  }
  syncAdminAuthUi();
  onAuthChangeFn();
}

export function clearAdminKey() {
  setAdminKey("", false);
}

export function syncAdminAuthUi() {
  const hasKey = Boolean(state.adminKeyMemory);
  authTriggerBtn.dataset.active = String(hasKey);
  authLockIcon.toggleAttribute("hidden", hasKey);
  authDot.hidden = !hasKey;
  authLabel.textContent = hasKey ? "관리자" : "읽기 전용";
  authTriggerBtn.title = hasKey ? "관리자 권한 관리" : "읽기 전용 · 관리자 인증";
  clearKeyBtn.hidden = !hasKey;
}

function setDialogError(message) {
  if (!message) {
    authErrorEl.textContent = "";
    authErrorEl.hidden = true;
    return;
  }
  authErrorEl.textContent = message;
  authErrorEl.hidden = false;
}

function setBusy(busy, label = "") {
  isBusy = busy;
  authSubmitBtn.disabled = busy;
  authCancelBtn.disabled = busy;
  authCloseBtn.disabled = busy;
  clearKeyBtn.disabled = busy;
  keyInput.disabled = busy;
  if (label) {
    authSubmitBtn.textContent = label;
  }
}

function resetPasswordMask() {
  keyInput.type = "password";
  toggleKeyBtn.setAttribute("aria-pressed", "false");
  toggleKeyBtn.setAttribute("aria-label", "관리자 키 표시");
  setIconHref(toggleKeyIcon, "ico-eye");
}

function finishDialog(outcome) {
  const resolver = pendingResolver;
  pendingResolver = null;
  pendingTransaction = null;
  setBusy(false, "적용");
  setDialogError("");
  resetPasswordMask();
  if (authDialog.open) {
    authDialog.close();
  }
  if (resolver) {
    resolver(outcome);
  }
}

export function openAdminAuthDialog({
  title = "관리자 권한 인증",
  description = "게시글과 사내 규정을 작성하거나 수정·삭제하려면 관리자 키가 필요합니다.",
  submitLabel = "적용",
  initialError = "",
  transaction = null,
} = {}) {
  if (authDialog.open) {
    return Promise.resolve({ cancelled: true });
  }
  return new Promise((resolve) => {
    authTitle.textContent = title;
    authDesc.textContent = description;
    authSubmitBtn.textContent = submitLabel;
    keyInput.value = transaction ? "" : state.adminKeyMemory;
    keyPersistCheckbox.checked = state.persistAdminKeySession;
    clearKeyBtn.hidden = Boolean(transaction) || !state.adminKeyMemory;
    resetPasswordMask();
    setDialogError(initialError);

    pendingTransaction = transaction;
    pendingResolver = resolve;
    authDialog.showModal();
    keyInput.focus();
    if (keyInput.value) {
      keyInput.select();
    }
  });
}

/**
 * 쓰기 트랜잭션을 관리자 키와 함께 실행한다.
 * - 키가 이미 있으면 바로 실행하고, 401이면 기존 키를 폐기한 뒤 모달을 열어 재시도한다.
 * - 키가 없으면 모달을 열고, 제출 시 모달을 닫지 않은 채 로딩 상태로 실행한다.
 * - 401이면 키를 저장하지 않고 모달 안에 인라인 오류를 유지한다.
 * - 409/413/기타 오류는 인증을 통과한 것이므로 키를 저장하고 모달을 닫는다(초안 보존).
 */
export async function executeWithAdminAuth({
  actionLabel = "작업 실행",
  run,
}) {
  const existingKey = getAdminKey();
  if (existingKey) {
    const first = await run(existingKey);
    if (!first || first.status !== 401) {
      return first;
    }
    clearAdminKey();
    return openAdminAuthDialog({
      title: "관리자 키 다시 입력",
      description: `${actionLabel} 작업을 이어가려면 관리자 키를 다시 입력하세요.`,
      submitLabel: "인증 후 실행",
      initialError: "관리자 키가 올바르지 않습니다.",
      transaction: run,
    });
  }

  return openAdminAuthDialog({
    title: "관리자 인증 필요",
    description: `${actionLabel} 작업에는 관리자 키가 필요합니다.`,
    submitLabel: "인증 후 실행",
    transaction: run,
  });
}

export function initAdminAuthDialog({ onAuthChange } = {}) {
  onAuthChangeFn = typeof onAuthChange === "function" ? onAuthChange : () => {};

  const restored = readOptInSessionKey();
  if (restored) {
    state.adminKeyMemory = restored;
    state.persistAdminKeySession = true;
  }
  syncAdminAuthUi();

  authTriggerBtn.addEventListener("click", () => {
    void openAdminAuthDialog({
      title: state.adminKeyMemory ? "관리자 권한 관리" : "관리자 권한 인증",
      description: state.adminKeyMemory
        ? "관리자 키를 바꾸거나 권한을 해제할 수 있습니다."
        : "게시글과 사내 규정을 작성하거나 수정·삭제하려면 관리자 키가 필요합니다.",
      submitLabel: "적용",
    });
  });

  authCloseBtn.addEventListener("click", () => {
    if (!isBusy) {
      finishDialog({ cancelled: true });
    }
  });

  authCancelBtn.addEventListener("click", () => {
    if (!isBusy) {
      finishDialog({ cancelled: true });
    }
  });

  authDialog.addEventListener("cancel", (event) => {
    if (isBusy) {
      event.preventDefault();
      return;
    }
    finishDialog({ cancelled: true });
  });

  authDialog.addEventListener("close", () => {
    if (pendingResolver) {
      const resolver = pendingResolver;
      pendingResolver = null;
      pendingTransaction = null;
      setBusy(false, "적용");
      setDialogError("");
      resetPasswordMask();
      resolver({ cancelled: true });
    }
  });

  toggleKeyBtn.addEventListener("click", () => {
    const shown = keyInput.type === "text";
    keyInput.type = shown ? "password" : "text";
    toggleKeyBtn.setAttribute("aria-pressed", String(!shown));
    toggleKeyBtn.setAttribute("aria-label", shown ? "관리자 키 표시" : "관리자 키 숨기기");
    setIconHref(toggleKeyIcon, shown ? "ico-eye" : "ico-eye-off");
  });

  clearKeyBtn.addEventListener("click", () => {
    if (isBusy) {
      return;
    }
    clearAdminKey();
    finishDialog({ cleared: true });
  });

  authForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (isBusy) {
      return;
    }
    setDialogError("");

    const candidateKey = keyInput.value.trim();
    const persist = Boolean(keyPersistCheckbox.checked);

    if (!candidateKey) {
      if (!pendingTransaction) {
        clearAdminKey();
        finishDialog({ cleared: true });
        return;
      }
      setDialogError("관리자 키를 입력해 주세요.");
      keyInput.focus();
      return;
    }

    if (!pendingTransaction) {
      setAdminKey(candidateKey, persist);
      finishDialog({ ok: true });
      return;
    }

    const prevLabel = authSubmitBtn.textContent;
    setBusy(true, "인증 확인 중…");
    try {
      const outcome = await pendingTransaction(candidateKey);
      if (outcome && outcome.status === 401) {
        setBusy(false, prevLabel);
        setDialogError("관리자 키가 올바르지 않습니다.");
        keyInput.select();
        keyInput.focus();
        return;
      }
      // 401 외 응답(2xx, 409, 413 등)은 관리자 인증을 통과했으므로 키를 반영한다.
      setAdminKey(candidateKey, persist);
      finishDialog(outcome);
    } catch (err) {
      setBusy(false, prevLabel);
      setDialogError(`요청 실패: ${err instanceof Error ? err.message : String(err)}`);
    }
  });
}
