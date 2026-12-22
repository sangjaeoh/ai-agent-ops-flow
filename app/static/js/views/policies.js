import { extractApiError } from "../api.js";
import { openConfirmDialog } from "../components/confirm-dialog.js";
import { openPolicyDetailDialog } from "../components/detail-dialog.js";
import { MAX_PAYLOAD_BYTES, estimateEventEnvelopeBytes, formatPayloadBytesLabel } from "../config.js";
import { renderErrorTableRow, showScopedBanner } from "../dom.js";
import { state } from "../state.js";

const policiesBanner = document.getElementById("policies-banner");
const policiesBannerDot = document.getElementById("policies-banner-dot");
const policiesBannerText = document.getElementById("policies-banner-text");
const policiesBannerActions = document.getElementById("policies-banner-actions");
const policiesCountBadge = document.getElementById("policies-count-badge");
const policiesRefreshBtn = document.getElementById("policies-refresh-btn");
const policiesJumpCreateBtn = document.getElementById("policies-jump-create-btn");
const policiesTbody = document.getElementById("policies-tbody");

const policyModeDot = document.getElementById("policy-mode-dot");
const policyModeText = document.getElementById("policy-mode-text");
const policyForm = document.getElementById("policy-form");
const policyCodeInput = document.getElementById("policy-code-input");
const policyDateInput = document.getElementById("policy-date-input");
const policyTitleInput = document.getElementById("policy-title-input");
const policyContentInput = document.getElementById("policy-content-input");
const policyBytesCount = document.getElementById("policy-bytes-count");
const policyClearBtn = document.getElementById("policy-clear-btn");
const policySubmitBtn = document.getElementById("policy-submit-btn");

let getAdminKeyFn = () => "";
let focusAdminKeyFn = () => {};
let switchViewFn = () => {};
let onSyncRefreshFn = () => {};

function findActivePolicy(docCode) {
  const key = (docCode || "").trim();
  if (!key) {
    return null;
  }
  return state.policies.find((p) => p.doc_code === key) || null;
}

function highlightSelectedPolicyRow() {
  const activeCode = policyCodeInput.value.trim();
  for (const row of policiesTbody.querySelectorAll("tr[data-doc-code]")) {
    row.dataset.selected = String(row.dataset.docCode === activeCode && activeCode !== "");
  }
}

export function updatePolicyFormMode() {
  const existing = findActivePolicy(policyCodeInput.value);
  const hasKey = Boolean(getAdminKeyFn());
  let baseLabel;

  if (existing) {
    policyModeDot.className = "dot dot-warn";
    policyModeText.textContent = `개정 · v${existing.version} → v${existing.version + 1}`;
    baseLabel = `규정 개정 저장 (v${existing.version + 1})`;
  } else {
    policyModeDot.className = "dot";
    policyModeText.textContent = "신규 · v1";
    baseLabel = "규정 등록 (v1)";
  }

  policySubmitBtn.textContent = hasKey ? baseLabel : `${baseLabel} (키 필요)`;
  policySubmitBtn.classList.toggle("btn-locked", !hasKey);
  policySubmitBtn.setAttribute("aria-disabled", String(!hasKey));
  policySubmitBtn.title = hasKey ? "" : "X-Admin-Key 입력 후 실행할 수 있습니다";
  highlightSelectedPolicyRow();
}

export function syncPoliciesAuthUi() {
  updatePolicyFormMode();
}

export function updatePolicyBytes() {
  const existing = findActivePolicy(policyCodeInput.value);
  const bytes = estimateEventEnvelopeBytes({
    sourceType: "POLICY_DOC",
    title: policyTitleInput.value,
    body: policyContentInput.value,
    docCode: policyCodeInput.value.trim() || "POL-NEW-01",
    effectiveDate: policyDateInput.value.trim() || "2026-01-01",
    sourceKey: policyCodeInput.value.trim() || "POL-NEW-01",
    sourceRecordId: existing ? Number(existing.id) : 999999,
    sourceVersion: existing ? Number(existing.version) + 1 : 1,
  });
  policyBytesCount.textContent = formatPayloadBytesLabel(bytes);
  policyBytesCount.classList.toggle("bytes-over", bytes > MAX_PAYLOAD_BYTES);
}

function resetPolicyForm() {
  policyCodeInput.value = "";
  policyTitleInput.value = "";
  policyDateInput.value = "";
  policyContentInput.value = "";
  updatePolicyFormMode();
  updatePolicyBytes();
}

function populatePolicyForRevision(policy) {
  policyCodeInput.value = policy.doc_code;
  policyTitleInput.value = policy.title;
  policyDateInput.value = policy.effective_date || "";
  policyContentInput.value = policy.content_md || "";
  updatePolicyFormMode();
  updatePolicyBytes();
  policyForm.scrollIntoView({ block: "nearest", behavior: "smooth" });
  policyTitleInput.focus();
}

function ensureAdminKeyOrWarn() {
  const key = getAdminKeyFn();
  if (!key) {
    showScopedBanner(
      policiesBanner,
      policiesBannerDot,
      policiesBannerText,
      policiesBannerActions,
      "warn",
      "쓰기 API를 호출하려면 먼저 X-Admin-Key를 입력해야 합니다.",
      [{ label: "키 입력", className: "btn btn-primary btn-xs", onClick: focusAdminKeyFn }]
    );
    focusAdminKeyFn();
    return null;
  }
  return key;
}

function renderPoliciesTable() {
  policiesCountBadge.textContent = `${state.policies.length}건`;
  policiesTbody.replaceChildren();

  if (state.policies.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty-cell";
    td.textContent = "활성 상태인 사내 규정이 없습니다. 우측 폼에서 신규 규정을 등록해 보세요.";
    tr.appendChild(td);
    policiesTbody.appendChild(tr);
    return;
  }

  const currentCode = policyCodeInput.value.trim();
  for (const policy of state.policies) {
    const tr = document.createElement("tr");
    tr.dataset.docCode = policy.doc_code;
    tr.dataset.selected = String(policy.doc_code === currentCode && currentCode !== "");
    tr.dataset.clickable = "true";

    tr.addEventListener("click", (event) => {
      if (event.target instanceof Element && event.target.closest(".row-ops, button, a")) {
        return;
      }
      openPolicyDetailDialog(policy, () => populatePolicyForRevision(policy));
    });

    const tdCode = document.createElement("td");
    tdCode.className = "mono cell-nowrap cell-code-strong";
    tdCode.textContent = policy.doc_code;

    const tdTitle = document.createElement("td");
    tdTitle.className = "col-title-summary";
    const titleDiv = document.createElement("div");
    titleDiv.className = "cell-title";
    titleDiv.textContent = policy.title;
    const excerptDiv = document.createElement("div");
    excerptDiv.className = "cell-excerpt";
    excerptDiv.textContent = policy.content_md;
    tdTitle.appendChild(titleDiv);
    tdTitle.appendChild(excerptDiv);

    const tdVer = document.createElement("td");
    tdVer.dataset.label = "버전";
    tdVer.className = "mono cell-nowrap cell-muted";
    tdVer.textContent = `v${policy.version}`;

    const tdDate = document.createElement("td");
    tdDate.dataset.label = "시행일";
    tdDate.className = "mono cell-nowrap cell-faint";
    tdDate.textContent = policy.effective_date || "-";

    const tdOps = document.createElement("td");
    const ops = document.createElement("div");
    ops.className = "row-ops";

    const revBtn = document.createElement("button");
    revBtn.type = "button";
    revBtn.className = "btn btn-secondary btn-xs";
    revBtn.textContent = "개정";
    revBtn.addEventListener("click", () => populatePolicyForRevision(policy));

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-danger-text btn-xs";
    delBtn.textContent = "비활성화";
    delBtn.addEventListener("click", () => void handleDeactivatePolicy(policy));

    ops.appendChild(revBtn);
    ops.appendChild(delBtn);
    tdOps.appendChild(ops);

    tr.appendChild(tdCode);
    tr.appendChild(tdTitle);
    tr.appendChild(tdVer);
    tr.appendChild(tdDate);
    tr.appendChild(tdOps);
    policiesTbody.appendChild(tr);
  }
}

export async function fetchPolicies() {
  policiesRefreshBtn.disabled = true;
  try {
    const response = await fetch("/api/v1/policies");
    if (!response.ok) {
      throw await extractApiError(response);
    }
    const rows = await response.json();
    state.policies = Array.isArray(rows) ? rows : [];
    state.policiesLoadedOnce = true;
    renderPoliciesTable();
    updatePolicyFormMode();
  } catch (err) {
    const errText = err instanceof Error ? err.message : String(err);
    renderErrorTableRow(policiesTbody, 5, `조회 실패: ${errText}`, () => void fetchPolicies());
    showScopedBanner(
      policiesBanner,
      policiesBannerDot,
      policiesBannerText,
      policiesBannerActions,
      "error",
      `사내 규정 목록 조회 실패: ${errText}`,
      [{ label: "다시 시도", className: "btn btn-secondary btn-xs", onClick: () => void fetchPolicies() }]
    );
  } finally {
    policiesRefreshBtn.disabled = false;
  }
}

async function handleDeactivatePolicy(policy) {
  const adminKey = ensureAdminKeyOrWarn();
  if (!adminKey) {
    return;
  }
  const ok = await openConfirmDialog({
    title: "사내 규정 비활성화 확인",
    message: `${policy.doc_code} "${policy.title}" (v${policy.version}) 규정을 비활성화할까요?`,
    sub: "활성 목록에서 제외되며 RAG 색인 제거를 위한 DELETE 이벤트가 Outbox에 적재됩니다.",
    confirmLabel: "비활성화",
  });
  if (!ok) {
    return;
  }

  try {
    const response = await fetch(`/api/v1/policies/${encodeURIComponent(policy.doc_code)}`, {
      method: "DELETE",
      headers: { "X-Admin-Key": adminKey },
    });
    if (!response.ok) {
      const err = await extractApiError(response);
      if (err.status === 401) {
        showScopedBanner(
          policiesBanner,
          policiesBannerDot,
          policiesBannerText,
          policiesBannerActions,
          "error",
          "인증 실패 (401): X-Admin-Key가 올바르지 않습니다.",
          [{ label: "키 다시 입력", className: "btn btn-primary btn-xs", onClick: focusAdminKeyFn }]
        );
        return;
      }
      throw err;
    }

    if (policyCodeInput.value.trim() === policy.doc_code) {
      resetPolicyForm();
    }
    await fetchPolicies();
    onSyncRefreshFn();
    showScopedBanner(
      policiesBanner,
      policiesBannerDot,
      policiesBannerText,
      policiesBannerActions,
      "ok",
      `사내 규정 ${policy.doc_code}이(가) 비활성화되어 RAG DELETE 이벤트가 적재되었습니다.`,
      [{ label: "동기화 상태 확인", className: "btn btn-primary btn-xs", onClick: () => switchViewFn("sync") }]
    );
  } catch (err) {
    showScopedBanner(
      policiesBanner,
      policiesBannerDot,
      policiesBannerText,
      policiesBannerActions,
      "error",
      `사내 규정 비활성화 실패: ${err instanceof Error ? err.message : String(err)}`
    );
  }
}

export function initPoliciesView({ getAdminKey, focusAdminKey, switchView, onSyncRefresh }) {
  getAdminKeyFn = getAdminKey;
  focusAdminKeyFn = focusAdminKey;
  switchViewFn = switchView;
  onSyncRefreshFn = onSyncRefresh;

  updatePolicyFormMode();
  updatePolicyBytes();

  policyCodeInput.addEventListener("input", () => {
    policyCodeInput.removeAttribute("aria-invalid");
    updatePolicyFormMode();
    updatePolicyBytes();
  });
  policyDateInput.addEventListener("input", updatePolicyBytes);
  policyTitleInput.addEventListener("input", () => {
    policyTitleInput.removeAttribute("aria-invalid");
    updatePolicyBytes();
  });
  policyContentInput.addEventListener("input", () => {
    policyContentInput.removeAttribute("aria-invalid");
    updatePolicyBytes();
  });
  policyClearBtn.addEventListener("click", resetPolicyForm);

  if (policiesJumpCreateBtn) {
    policiesJumpCreateBtn.addEventListener("click", () => {
      resetPolicyForm();
      policyForm.scrollIntoView({ block: "start", behavior: "smooth" });
      policyCodeInput.focus();
    });
  }

  policiesRefreshBtn.addEventListener("click", () => void fetchPolicies());

  policyForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const adminKey = ensureAdminKeyOrWarn();
    if (!adminKey) {
      return;
    }

    const docCode = policyCodeInput.value.trim();
    const title = policyTitleInput.value.trim();
    const contentMd = policyContentInput.value.trim();
    const effectiveDate = policyDateInput.value.trim() || null;

    if (!docCode) {
      policyCodeInput.setAttribute("aria-invalid", "true");
      policyCodeInput.focus();
      showScopedBanner(
        policiesBanner,
        policiesBannerDot,
        policiesBannerText,
        policiesBannerActions,
        "error",
        "문서 코드(doc_code)를 입력해 주세요."
      );
      return;
    }
    if (!title) {
      policyTitleInput.setAttribute("aria-invalid", "true");
      policyTitleInput.focus();
      showScopedBanner(
        policiesBanner,
        policiesBannerDot,
        policiesBannerText,
        policiesBannerActions,
        "error",
        "규정 제목을 입력해 주세요."
      );
      return;
    }
    if (!contentMd) {
      policyContentInput.setAttribute("aria-invalid", "true");
      policyContentInput.focus();
      showScopedBanner(
        policiesBanner,
        policiesBannerDot,
        policiesBannerText,
        policiesBannerActions,
        "error",
        "규정 본문을 입력해 주세요."
      );
      return;
    }

    policySubmitBtn.disabled = true;
    try {
      const response = await fetch("/api/v1/policies", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Admin-Key": adminKey,
        },
        body: JSON.stringify({
          doc_code: docCode,
          title,
          content_md: contentMd,
          effective_date: effectiveDate,
        }),
      });

      if (!response.ok) {
        const err = await extractApiError(response);
        if (err.status === 401) {
          showScopedBanner(
            policiesBanner,
            policiesBannerDot,
            policiesBannerText,
            policiesBannerActions,
            "error",
            "인증 실패 (401): X-Admin-Key가 올바르지 않습니다.",
            [{ label: "키 다시 입력", className: "btn btn-primary btn-xs", onClick: focusAdminKeyFn }]
          );
          return;
        }
        if (err.status === 409) {
          showScopedBanner(
            policiesBanner,
            policiesBannerDot,
            policiesBannerText,
            policiesBannerActions,
            "warn",
            "동시 개정 충돌 (409): 규정 목록을 새로고침한 뒤 다시 시도해 주세요.",
            [{ label: "목록 새로고침", className: "btn btn-primary btn-xs", onClick: () => void fetchPolicies() }]
          );
          return;
        }
        throw err;
      }

      const saved = await response.json();
      await fetchPolicies();
      onSyncRefreshFn();

      showScopedBanner(
        policiesBanner,
        policiesBannerDot,
        policiesBannerText,
        policiesBannerActions,
        "ok",
        `사내 규정 ${saved.doc_code} (v${saved.version})이(가) 반영되어 RAG Outbox에 적재되었습니다.`,
        [
          { label: "동기화 상태 확인", className: "btn btn-primary btn-xs", onClick: () => switchViewFn("sync") },
          { label: "채팅에서 질문", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("chat") },
        ]
      );
    } catch (err) {
      showScopedBanner(
        policiesBanner,
        policiesBannerDot,
        policiesBannerText,
        policiesBannerActions,
        "error",
        `사내 규정 저장 실패: ${err instanceof Error ? err.message : String(err)}`
      );
    } finally {
      policySubmitBtn.disabled = false;
    }
  });
}
