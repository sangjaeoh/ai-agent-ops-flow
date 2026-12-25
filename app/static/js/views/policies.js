import { buildUserHeaders, extractApiError, fetchPolicyByCode } from "../api.js";
import { openConfirmDialog } from "../components/confirm-dialog.js";
import { renderPaginationBar } from "../components/pagination.js";
import { MAX_PAYLOAD_BYTES, estimateEventEnvelopeBytes, formatPayloadBytesLabel } from "../config.js";
import { formatIsoDate, renderErrorTableRow, showScopedBanner } from "../dom.js";
import { renderMarkdownInto } from "../markdown.js";
import { state } from "../state.js";

const workspaceEl = document.getElementById("policies-workspace");
const listBanner = document.getElementById("policies-list-banner");
const listBannerDot = document.getElementById("policies-list-banner-dot");
const listBannerText = document.getElementById("policies-list-banner-text");
const listBannerActions = document.getElementById("policies-list-banner-actions");

const detailBanner = document.getElementById("policies-banner");
const detailBannerDot = document.getElementById("policies-banner-dot");
const detailBannerText = document.getElementById("policies-banner-text");
const detailBannerActions = document.getElementById("policies-banner-actions");

const searchInput = document.getElementById("policies-search-input");
const policiesLimitSelect = document.getElementById("policies-limit-select");
const newBtn = document.getElementById("policies-new-btn");
const policiesTbody = document.getElementById("policies-tbody");
const policiesPaginationEl = document.getElementById("policies-pagination");

const mobileBackBtn = document.getElementById("policies-mobile-back-btn");
const detailPill = document.getElementById("policy-detail-pill");
const editorSwitch = document.getElementById("policy-editor-switch");
const tabWriteBtn = document.getElementById("policy-tab-write");
const tabPreviewBtn = document.getElementById("policy-tab-preview");
const editorContextEl = document.getElementById("policy-editor-context");
const editBtn = document.getElementById("policy-edit-btn");
const deleteBtn = document.getElementById("policy-delete-btn");
const closeBtn = document.getElementById("policy-close-btn");

const previewPane = document.getElementById("policy-preview-pane");
const previewEmpty = document.getElementById("policy-preview-empty");
const emptyNewBtn = document.getElementById("policy-empty-new-btn");
const previewContent = document.getElementById("policy-preview-content");
const previewTitle = document.getElementById("policy-preview-title");
const previewMeta = document.getElementById("policy-preview-meta");
const previewBody = document.getElementById("policy-preview-body");

const policyForm = document.getElementById("policy-form");
const formFieldsWrap = document.getElementById("policy-form-fields");
const draftPreviewWrap = document.getElementById("policy-draft-preview");
const draftPreviewTitle = document.getElementById("policy-draft-preview-title");
const draftPreviewMeta = document.getElementById("policy-draft-preview-meta");
const draftPreviewBody = document.getElementById("policy-draft-preview-body");

const codeInput = document.getElementById("policy-code-input");
const codeLockIcon = document.getElementById("policy-code-lock-icon");
const collisionWarn = document.getElementById("policy-collision-warn");
const collisionText = document.getElementById("policy-collision-text");
const loadExistingBtn = document.getElementById("policy-load-existing-btn");
const dateInput = document.getElementById("policy-date-input");
const titleInput = document.getElementById("policy-title-input");
const contentInput = document.getElementById("policy-content-input");
const bytesCountEl = document.getElementById("policy-bytes-count");
const cancelBtn = document.getElementById("policy-cancel-btn");
const submitBtn = document.getElementById("policy-submit-btn");

const OPERATOR_TOOLTIP = "운영자(OPERATOR) 계정으로 전환해야 사내 규정을 등록·개정·비활성화할 수 있습니다.";

let getUserIdFn = () => "";
let switchViewFn = () => {};
let onSyncRefreshFn = () => {};
let onCountChangeFn = () => {};
let policiesFetchController = null;
let policiesFetchSeq = 0;
let collisionLookupTimer = null;
let collisionLookupController = null;
let collisionLookupSeq = 0;

const DOC_CODE_URL_SAFE_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;

function isOperator() {
  return state.currentUser?.actor_role === "OPERATOR";
}

export function syncPoliciesWriteAccess() {
  const allowed = isOperator();
  for (const btn of [newBtn, emptyNewBtn, editBtn, deleteBtn]) {
    btn.disabled = !allowed;
    btn.title = allowed ? "" : OPERATOR_TOOLTIP;
  }

  const isEditing = state.policiesMode === "edit" || state.policiesMode === "create";
  if (isEditing && !allowed) {
    detailBanner.dataset.operatorWarn = "true";
    showScopedBanner(
      detailBanner,
      detailBannerDot,
      detailBannerText,
      detailBannerActions,
      "warn",
      "현재 계정은 운영자(OPERATOR) 권한이 없어 저장할 수 없습니다. 우측 상단에서 운영자 계정으로 전환해 주세요."
    );
  } else if (detailBanner.dataset.operatorWarn === "true") {
    delete detailBanner.dataset.operatorWarn;
    detailBanner.hidden = true;
  }
}

function findActivePolicy(docCode) {
  const key = String(docCode || "").trim();
  if (!key) {
    return null;
  }
  const fromPage = state.policies.find((p) => p.doc_code === key);
  if (fromPage) {
    return fromPage;
  }
  if (state.createCollisionPolicy && state.createCollisionPolicy.doc_code === key) {
    return state.createCollisionPolicy;
  }
  if (state.selectedPolicy && state.selectedPolicy.doc_code === key) {
    return state.selectedPolicy;
  }
  return null;
}

function findSelectedPolicy() {
  if (!state.selectedPolicyCode) {
    return null;
  }
  const fromPage = state.policies.find((p) => p.doc_code === state.selectedPolicyCode);
  if (fromPage) {
    state.selectedPolicy = fromPage;
    return fromPage;
  }
  if (state.selectedPolicy && state.selectedPolicy.doc_code === state.selectedPolicyCode) {
    return state.selectedPolicy;
  }
  return null;
}

function computeCurrentPolicyBytes() {
  const existing = findActivePolicy(codeInput.value);
  return estimateEventEnvelopeBytes({
    sourceType: "POLICY_DOC",
    title: titleInput.value,
    body: contentInput.value,
    docCode: codeInput.value.trim() || "POL-NEW-01",
    effectiveDate: dateInput.value.trim() || "2026-01-01",
    sourceKey: codeInput.value.trim() || "POL-NEW-01",
    sourceVersion: existing ? Number(existing.version) + 1 : 1,
  });
}

export function updatePolicyBytes() {
  const bytes = computeCurrentPolicyBytes();
  bytesCountEl.textContent = formatPayloadBytesLabel(bytes);
  bytesCountEl.classList.toggle("bytes-over", bytes > MAX_PAYLOAD_BYTES);
  return bytes;
}

function setMobilePane(pane) {
  workspaceEl.dataset.mobilePane = pane;
}

export function hasUnsavedPoliciesDraft() {
  return (state.policiesMode === "edit" || state.policiesMode === "create") && state.policiesDirty;
}

export async function confirmDiscardPoliciesDraft() {
  if (!hasUnsavedPoliciesDraft()) {
    return true;
  }
  const { confirmed } = await openConfirmDialog({
    title: "작성 중인 규정이 있습니다",
    message: "저장하지 않고 이동하면 작성한 내용이 사라집니다.",
    confirmLabel: "버리고 이동",
    tone: "danger",
  });
  if (confirmed) {
    state.policiesDirty = false;
  }
  return confirmed;
}

function renderDraftPreview() {
  const title = titleInput.value.trim() || "(규정명 없음)";
  const code = codeInput.value.trim() || "신규 코드";
  const effDate = dateInput.value.trim() || "-";
  draftPreviewTitle.textContent = title;
  draftPreviewMeta.textContent = `${code} · 시행일 ${effDate} · 작성 중 미리보기`;
  renderMarkdownInto(draftPreviewBody, contentInput.value || "(본문 없음)");
}

function syncDraftTabUi() {
  const isPreview = state.policiesDraftTab === "preview";
  tabWriteBtn.setAttribute("aria-pressed", String(!isPreview));
  tabPreviewBtn.setAttribute("aria-pressed", String(isPreview));
  formFieldsWrap.hidden = isPreview;
  draftPreviewWrap.hidden = !isPreview;
  if (isPreview) {
    renderDraftPreview();
  }
}

function scheduleCreateCodeCollisionCheck({ immediate = false } = {}) {
  if (collisionLookupTimer !== null) {
    window.clearTimeout(collisionLookupTimer);
    collisionLookupTimer = null;
  }
  if (collisionLookupController) {
    collisionLookupController.abort();
    collisionLookupController = null;
  }
  if (state.policiesMode !== "create") {
    state.createCollisionPolicy = null;
    collisionWarn.hidden = true;
    return;
  }
  const code = codeInput.value.trim();
  if (!code || code.includes("..") || !DOC_CODE_URL_SAFE_RE.test(code)) {
    state.createCollisionPolicy = null;
    syncCreateCodeCollisionUi();
    return;
  }

  const fromPage = state.policies.find((p) => p.doc_code === code);
  if (fromPage) {
    state.createCollisionPolicy = fromPage;
    syncCreateCodeCollisionUi();
    updatePolicyBytes();
    return;
  }

  const runLookup = async () => {
    const controller = new AbortController();
    collisionLookupController = controller;
    const seq = ++collisionLookupSeq;
    try {
      const existing = await fetchPolicyByCode(code, { signal: controller.signal });
      if (seq !== collisionLookupSeq || state.policiesMode !== "create" || codeInput.value.trim() !== code) {
        return;
      }
      state.createCollisionPolicy = existing;
      syncCreateCodeCollisionUi();
      updatePolicyBytes();
    } catch (err) {
      if (err?.name === "AbortError" || seq !== collisionLookupSeq) {
        return;
      }
      if (state.createCollisionPolicy?.doc_code === code) {
        state.createCollisionPolicy = null;
      }
      syncCreateCodeCollisionUi();
    }
  };

  if (immediate) {
    void runLookup();
  } else {
    collisionLookupTimer = window.setTimeout(() => {
      collisionLookupTimer = null;
      void runLookup();
    }, 300);
  }
}

function syncCreateCodeCollisionUi() {
  if (state.policiesMode !== "create") {
    collisionWarn.hidden = true;
    return;
  }
  const existing = findActivePolicy(codeInput.value);
  if (existing) {
    collisionText.textContent = `이미 사용 중인 코드(${existing.doc_code}, v${existing.version})입니다. 기존 내용을 불러와 개정해 주세요.`;
    collisionWarn.hidden = false;
  } else {
    collisionWarn.hidden = true;
  }
}

function syncDetailPaneUi() {
  const policy = findSelectedPolicy();
  const isEditing = state.policiesMode === "edit" || state.policiesMode === "create";
  workspaceEl.dataset.detailOpen = String(isEditing || Boolean(policy));

  previewPane.hidden = isEditing;
  policyForm.hidden = !isEditing;

  editorSwitch.hidden = !isEditing;
  editorContextEl.hidden = !isEditing;

  if (!isEditing) {
    if (policy) {
      detailPill.hidden = false;
      detailPill.textContent = `${policy.doc_code} · v${policy.version}`;
      detailPill.title = policy.revision_id ? `revision: ${policy.revision_id}` : "";
      editBtn.hidden = false;
      deleteBtn.hidden = false;
      previewEmpty.hidden = true;
      previewContent.hidden = false;
      previewTitle.textContent = policy.title || "(규정명 없음)";
      const revSuffix = policy.revision_id ? ` · 리비전 ${String(policy.revision_id).slice(0, 8)}` : "";
      previewMeta.textContent = `시행일 ${formatIsoDate(policy.effective_date)} · 버전 v${policy.version}${revSuffix}`;
      renderMarkdownInto(previewBody, policy.content_md || "");
    } else {
      detailPill.hidden = true;
      editBtn.hidden = true;
      deleteBtn.hidden = true;
      previewEmpty.hidden = false;
      previewContent.hidden = true;
    }
    syncPoliciesWriteAccess();
    return;
  }

  detailPill.hidden = true;
  editBtn.hidden = true;
  deleteBtn.hidden = state.policiesMode !== "edit";

  const isRevision = state.policiesMode === "edit" && Boolean(policy);
  codeInput.readOnly = isRevision;
  codeLockIcon.toggleAttribute("hidden", !isRevision);

  editorContextEl.textContent = isRevision ? `${policy.doc_code} · v${policy.version} 개정` : "신규 규정 등록";
  submitBtn.textContent = isRevision ? "개정 저장" : "등록";
  syncCreateCodeCollisionUi();
  syncDraftTabUi();
  syncPoliciesWriteAccess();
}

function highlightSelectedRow() {
  for (const row of policiesTbody.querySelectorAll("tr[data-doc-code]")) {
    row.dataset.selected = String(
      state.policiesMode !== "create" && row.dataset.docCode === state.selectedPolicyCode
    );
  }
}

function enterPreviewMode(policyOrCode = state.selectedPolicy || state.selectedPolicyCode) {
  if (policyOrCode && typeof policyOrCode === "object") {
    state.selectedPolicy = policyOrCode;
    state.selectedPolicyCode = policyOrCode.doc_code;
  } else if (policyOrCode) {
    state.selectedPolicyCode = String(policyOrCode);
    const fromPage = state.policies.find((p) => p.doc_code === state.selectedPolicyCode);
    if (fromPage) {
      state.selectedPolicy = fromPage;
    }
  } else {
    state.selectedPolicyCode = null;
    state.selectedPolicy = null;
  }
  state.policiesMode = "preview";
  state.policiesDirty = false;
  state.editingPolicyVersion = null;
  state.createCollisionPolicy = null;
  detailBanner.hidden = true;
  highlightSelectedRow();
  syncDetailPaneUi();
}

function closeDetailPane() {
  enterPreviewMode(null);
  setMobilePane("list");
}

function enterCreateMode() {
  if (!isOperator()) {
    showScopedBanner(listBanner, listBannerDot, listBannerText, listBannerActions, "warn", OPERATOR_TOOLTIP);
    return;
  }
  state.policiesMode = "create";
  state.policiesDraftTab = "write";
  state.policiesDirty = false;
  state.editingPolicyVersion = null;
  state.createCollisionPolicy = null;
  detailBanner.hidden = true;
  codeInput.value = "";
  dateInput.value = "";
  titleInput.value = "";
  contentInput.value = "";
  updatePolicyBytes();
  highlightSelectedRow();
  syncDetailPaneUi();
  setMobilePane("detail");
  codeInput.focus();
}

function enterEditMode(policy) {
  if (!policy) {
    return;
  }
  if (!isOperator()) {
    showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "warn", OPERATOR_TOOLTIP);
    return;
  }
  state.selectedPolicy = policy;
  state.selectedPolicyCode = policy.doc_code;
  state.editingPolicyVersion = Number(policy.version);
  state.createCollisionPolicy = null;
  state.policiesMode = "edit";
  state.policiesDraftTab = "write";
  state.policiesDirty = false;
  detailBanner.hidden = true;
  codeInput.value = policy.doc_code || "";
  dateInput.value = policy.effective_date ? formatIsoDate(policy.effective_date) : "";
  titleInput.value = policy.title || "";
  contentInput.value = policy.content_md || "";
  updatePolicyBytes();
  highlightSelectedRow();
  syncDetailPaneUi();
  setMobilePane("detail");
  titleInput.focus();
}

function getFilteredPolicies() {
  const query = state.policiesSearch.trim().toLowerCase();
  if (!query) {
    return state.policies;
  }
  return state.policies.filter((p) => {
    const code = String(p.doc_code || "").toLowerCase();
    const title = String(p.title || "").toLowerCase();
    return code.includes(query) || title.includes(query);
  });
}

function renderPoliciesPagination() {
  renderPaginationBar(policiesPaginationEl, {
    page: state.policiesPage,
    totalItems: state.policiesTotalItems,
    totalPages: state.policiesTotalPages,
    hasPrev: state.policiesHasPrev,
    hasNext: state.policiesHasNext,
    onGoPage: (nextPage) => {
      state.policiesPage = nextPage;
      void fetchPolicies({ preserveSelection: true });
    },
  });
}

function renderPoliciesTable() {
  onCountChangeFn(state.policiesTotalItems);
  const rows = getFilteredPolicies();
  policiesTbody.replaceChildren();

  if (rows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4;
    td.className = "empty-cell";
    if (state.policiesSearch.trim()) {
      const wrap = document.createElement("div");
      wrap.className = "empty-error-wrap";
      const span = document.createElement("span");
      span.textContent = `현재 페이지에서 '${state.policiesSearch.trim()}' 검색 결과가 없습니다.`;
      const clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "btn btn-secondary btn-xs";
      clearBtn.textContent = "검색어 지우기";
      clearBtn.addEventListener("click", () => {
        state.policiesSearch = "";
        searchInput.value = "";
        renderPoliciesTable();
      });
      wrap.appendChild(span);
      wrap.appendChild(clearBtn);
      td.appendChild(wrap);
    } else {
      td.textContent = "등록된 사내 규정이 없습니다.";
    }
    tr.appendChild(td);
    policiesTbody.appendChild(tr);
    renderPoliciesPagination();
    return;
  }

  for (const policy of rows) {
    const tr = document.createElement("tr");
    tr.dataset.docCode = policy.doc_code;
    tr.dataset.selected = String(
      state.policiesMode !== "create" && policy.doc_code === state.selectedPolicyCode
    );
    tr.dataset.clickable = "true";

    tr.addEventListener("click", async () => {
      if (state.policiesMode === "preview" && state.selectedPolicyCode === policy.doc_code) {
        setMobilePane("detail");
        return;
      }
      const ok = await confirmDiscardPoliciesDraft();
      if (!ok) {
        return;
      }
      enterPreviewMode(policy.doc_code);
      setMobilePane("detail");
    });

    const tdCode = document.createElement("td");
    tdCode.className = "cell-code";
    tdCode.textContent = policy.doc_code;

    const tdTitle = document.createElement("td");
    tdTitle.className = "cell-title";
    tdTitle.textContent = policy.title || "(규정명 없음)";

    const tdVer = document.createElement("td");
    tdVer.dataset.label = "버전";
    tdVer.className = "num-tabular cell-nowrap cell-muted";
    tdVer.textContent = `v${policy.version}`;

    const tdDate = document.createElement("td");
    tdDate.dataset.label = "시행일";
    tdDate.className = "num-tabular cell-nowrap cell-faint";
    tdDate.textContent = formatIsoDate(policy.effective_date);

    tr.appendChild(tdCode);
    tr.appendChild(tdTitle);
    tr.appendChild(tdVer);
    tr.appendChild(tdDate);
    policiesTbody.appendChild(tr);
  }
  renderPoliciesPagination();
}

export async function fetchPolicies({ preserveSelection = true } = {}) {
  if (policiesFetchController) {
    policiesFetchController.abort();
  }
  const controller = new AbortController();
  policiesFetchController = controller;
  const seq = ++policiesFetchSeq;

  const params = new URLSearchParams({
    page: String(state.policiesPage),
    size: String(state.policiesSize),
  });

  try {
    const response = await fetch(`/api/v1/policies?${params.toString()}`, { signal: controller.signal });
    if (!response.ok) {
      throw await extractApiError(response);
    }
    const payload = await response.json();
    if (seq !== policiesFetchSeq) {
      return;
    }

    const items = Array.isArray(payload?.items) ? payload.items : [];
    const totalPages = Number(payload?.total_pages ?? 0);
    if (state.policiesPage > 1 && totalPages > 0 && state.policiesPage > totalPages) {
      state.policiesPage = totalPages;
      await fetchPolicies({ preserveSelection });
      return;
    }

    state.policies = items;
    state.policiesPage = totalPages === 0 ? 1 : Number(payload?.page ?? state.policiesPage);
    state.policiesSize = Number(payload?.size ?? state.policiesSize);
    state.policiesTotalItems = Number(payload?.total_items ?? items.length);
    state.policiesTotalPages = totalPages;
    state.policiesHasNext = Boolean(payload?.has_next);
    state.policiesHasPrev = Boolean(payload?.has_prev);
    state.policiesLoadedOnce = true;
    listBanner.hidden = true;

    if (preserveSelection && state.selectedPolicyCode) {
      const refreshed = state.policies.find((p) => p.doc_code === state.selectedPolicyCode);
      if (refreshed) {
        state.selectedPolicy = refreshed;
      }
    }

    renderPoliciesTable();
    if (state.policiesMode === "preview") {
      syncDetailPaneUi();
    } else {
      syncCreateCodeCollisionUi();
    }
  } catch (err) {
    if (err?.name === "AbortError" || seq !== policiesFetchSeq) {
      return;
    }
    const errText = err instanceof Error ? err.message : String(err);
    renderErrorTableRow(policiesTbody, 4, "목록을 불러오지 못했습니다.", () => void fetchPolicies());
    showScopedBanner(
      listBanner,
      listBannerDot,
      listBannerText,
      listBannerActions,
      "error",
      `사내 규정 목록을 불러오지 못했습니다: ${errText}`,
      [{ label: "다시 시도", className: "btn btn-secondary btn-xs", onClick: () => void fetchPolicies() }]
    );
  }
}

export async function selectPolicyByCode(docCode, fallbackTitle = "") {
  const targetCode = String(docCode || "").trim();
  if (!state.policiesLoadedOnce) {
    await fetchPolicies({ preserveSelection: false });
  }
  let target = findActivePolicy(targetCode);
  if (!target && targetCode) {
    try {
      target = await fetchPolicyByCode(targetCode);
    } catch {
      target = null;
    }
  }
  if (!target && fallbackTitle) {
    target = state.policies.find((p) => p.title === fallbackTitle) || null;
  }
  if (target) {
    enterPreviewMode(target);
    setMobilePane("detail");
  } else {
    showScopedBanner(
      listBanner,
      listBannerDot,
      listBannerText,
      listBannerActions,
      "warn",
      `'${targetCode}' 규정을 찾을 수 없습니다. 이미 비활성화되었을 수 있습니다.`
    );
  }
}

function formatWriteErrorMessage(err) {
  if (err?.status === 403 && err?.code === "operator_required") {
    return "운영자(OPERATOR) 권한이 필요합니다. 우측 상단에서 운영자 계정으로 전환해 주세요.";
  }
  if (err?.status === 403 && err?.code === "user_inactive") {
    return "비활성화된 계정으로는 작업할 수 없습니다.";
  }
  if (err?.status === 401) {
    return "인증된 사용자 계정이 필요합니다. 우측 상단에서 계정을 확인해 주세요.";
  }
  return err instanceof Error ? err.message : "요청 오류";
}

async function handleDeactivatePolicy(policy) {
  if (!policy) {
    return;
  }
  if (!isOperator()) {
    showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "warn", OPERATOR_TOOLTIP);
    return;
  }

  const actor = state.currentUser;
  const actorLabel = actor ? `${actor.display_name} (${actor.user_key})` : getUserIdFn() || "현재 계정";

  const { confirmed, result } = await openConfirmDialog({
    title: "사내 규정 비활성화",
    message: `${policy.doc_code} "${policy.title}" (v${policy.version}) 규정을 비활성화할까요?`,
    sub: `실행 계정: ${actorLabel} · 비활성화하면 AI 검색에서도 제외됩니다.`,
    confirmLabel: "비활성화",
    tone: "danger",
    onConfirm: async () => {
      const response = await fetch(`/api/v1/policies/${encodeURIComponent(policy.doc_code)}`, {
        method: "DELETE",
        headers: buildUserHeaders(getUserIdFn()),
      });
      if (!response.ok) {
        const err = await extractApiError(response);
        return { ok: false, status: err.status, error: err };
      }
      return { ok: true, status: response.status };
    },
  });

  if (!confirmed || !result) {
    return;
  }

  if (!result.ok) {
    showScopedBanner(
      detailBanner,
      detailBannerDot,
      detailBannerText,
      detailBannerActions,
      "error",
      `사내 규정 비활성화 실패: ${formatWriteErrorMessage(result.error)}`
    );
    return;
  }

  state.selectedPolicyCode = null;
  state.selectedPolicy = null;
  state.editingPolicyVersion = null;
  state.policiesMode = "preview";
  state.policiesDirty = false;
  await fetchPolicies({ preserveSelection: false });
  onSyncRefreshFn();
  setMobilePane("list");

  showScopedBanner(
    listBanner,
    listBannerDot,
    listBannerText,
    listBannerActions,
    "ok",
    `${policy.doc_code} 규정을 비활성화했습니다. AI 검색에서도 제외됩니다.`,
    [{ label: "동기화 상태 보기", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("sync") }]
  );
}

export function initPoliciesView({ getUserId, switchView, onSyncRefresh, onCountChange }) {
  getUserIdFn = getUserId;
  switchViewFn = switchView;
  onSyncRefreshFn = onSyncRefresh;
  onCountChangeFn = onCountChange;

  updatePolicyBytes();
  syncPoliciesWriteAccess();

  codeInput.addEventListener("input", () => {
    codeInput.removeAttribute("aria-invalid");
    state.policiesDirty = true;
    scheduleCreateCodeCollisionCheck({ immediate: false });
    updatePolicyBytes();
  });

  codeInput.addEventListener("blur", () => {
    scheduleCreateCodeCollisionCheck({ immediate: true });
  });

  [dateInput, titleInput, contentInput].forEach((el) => {
    el.addEventListener("input", () => {
      el.removeAttribute("aria-invalid");
      state.policiesDirty = true;
      updatePolicyBytes();
    });
  });

  loadExistingBtn.addEventListener("click", async () => {
    const code = codeInput.value.trim();
    let existing = findActivePolicy(code);
    if (!existing && code) {
      try {
        existing = await fetchPolicyByCode(code);
      } catch {
        existing = null;
      }
    }
    if (existing) {
      enterEditMode(existing);
    }
  });

  tabWriteBtn.addEventListener("click", () => {
    state.policiesDraftTab = "write";
    syncDraftTabUi();
  });

  tabPreviewBtn.addEventListener("click", () => {
    state.policiesDraftTab = "preview";
    syncDraftTabUi();
  });

  mobileBackBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPoliciesDraft();
    if (!ok) {
      return;
    }
    closeDetailPane();
  });

  closeBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPoliciesDraft();
    if (!ok) {
      return;
    }
    closeDetailPane();
  });

  document.addEventListener("keydown", (event) => {
    if (
      event.key !== "Escape" ||
      state.activeView !== "policies" ||
      state.policiesMode !== "preview" ||
      !state.selectedPolicyCode
    ) {
      return;
    }
    if (document.querySelector("dialog[open]") || document.querySelector(":popover-open")) {
      return;
    }
    const active = document.activeElement;
    if (active && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName)) {
      return;
    }
    closeDetailPane();
  });

  newBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPoliciesDraft();
    if (!ok) {
      return;
    }
    enterCreateMode();
  });

  emptyNewBtn.addEventListener("click", () => enterCreateMode());

  editBtn.addEventListener("click", () => {
    const policy = findSelectedPolicy();
    if (policy) {
      enterEditMode(policy);
    }
  });

  deleteBtn.addEventListener("click", () => {
    const policy = findSelectedPolicy();
    if (policy) {
      void handleDeactivatePolicy(policy);
    }
  });

  cancelBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPoliciesDraft();
    if (!ok) {
      return;
    }
    enterPreviewMode(state.selectedPolicyCode);
  });

  searchInput.addEventListener("input", () => {
    state.policiesSearch = searchInput.value;
    renderPoliciesTable();
  });

  policiesLimitSelect.addEventListener("change", () => {
    state.policiesSize = Number(policiesLimitSelect.value) || 20;
    state.policiesPage = 1;
    void fetchPolicies();
  });

  policyForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    delete detailBanner.dataset.operatorWarn;
    detailBanner.hidden = true;

    if (!isOperator()) {
      showScopedBanner(
        detailBanner,
        detailBannerDot,
        detailBannerText,
        detailBannerActions,
        "error",
        "현재 계정은 운영자(OPERATOR) 권한이 없어 저장할 수 없습니다. 우측 상단에서 운영자 계정으로 전환해 주세요."
      );
      return;
    }

    const docCode = codeInput.value.trim();
    const title = titleInput.value.trim();
    const contentMd = contentInput.value.trim();
    const effectiveDate = dateInput.value.trim() || null;

    if (!docCode) {
      state.policiesDraftTab = "write";
      syncDraftTabUi();
      codeInput.setAttribute("aria-invalid", "true");
      codeInput.focus();
      showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "error", "문서 코드를 입력해 주세요.");
      return;
    }
    if (!title) {
      state.policiesDraftTab = "write";
      syncDraftTabUi();
      titleInput.setAttribute("aria-invalid", "true");
      titleInput.focus();
      showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "error", "규정명을 입력해 주세요.");
      return;
    }
    if (!contentMd) {
      state.policiesDraftTab = "write";
      syncDraftTabUi();
      contentInput.setAttribute("aria-invalid", "true");
      contentInput.focus();
      showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "error", "규정 본문을 입력해 주세요.");
      return;
    }

    const bytes = updatePolicyBytes();
    if (bytes > MAX_PAYLOAD_BYTES) {
      showScopedBanner(
        detailBanner,
        detailBannerDot,
        detailBannerText,
        detailBannerActions,
        "error",
        "최대 용량(200 KiB)을 초과했습니다. 본문을 줄인 뒤 다시 저장해 주세요."
      );
      return;
    }

    const isEdit = state.policiesMode === "edit" && state.editingPolicyVersion !== null;
    const expectedVersion = isEdit ? Number(state.editingPolicyVersion) : 0;

    submitBtn.disabled = true;
    try {
      const response = await fetch("/api/v1/policies", {
        method: "POST",
        headers: buildUserHeaders(getUserIdFn(), { "Content-Type": "application/json" }),
        body: JSON.stringify({
          doc_code: docCode,
          title,
          content_md: contentMd,
          effective_date: effectiveDate,
          expected_version: expectedVersion,
        }),
      });

      if (!response.ok) {
        const err = await extractApiError(response);
        if (err.status === 409) {
          showScopedBanner(
            detailBanner,
            detailBannerDot,
            detailBannerText,
            detailBannerActions,
            "warn",
            isEdit
              ? "다른 사용자가 먼저 개정해 저장하지 못했습니다(version_conflict). 최신 버전을 불러온 뒤 다시 저장해 주세요."
              : "이미 같은 코드의 활성 규정이 존재합니다(version_conflict). 기존 내용을 불러와 개정해 주세요.",
            [
              {
                label: "최신 내용 불러오기",
                className: "btn btn-secondary btn-xs",
                onClick: async () => {
                  try {
                    const latest = await fetchPolicyByCode(docCode);
                    await fetchPolicies({ preserveSelection: true });
                    enterEditMode(latest);
                  } catch {
                    await fetchPolicies({ preserveSelection: false });
                    enterPreviewMode(null);
                  }
                },
              },
            ]
          );
          return;
        }
        if (err.status === 404) {
          await fetchPolicies({ preserveSelection: false });
          showScopedBanner(
            detailBanner,
            detailBannerDot,
            detailBannerText,
            detailBannerActions,
            "warn",
            "이 규정은 이미 비활성화되었습니다. 작성 중인 내용은 유지되어 신규 등록으로 재활성화할 수 있습니다.",
            [
              {
                label: "신규 등록으로 전환",
                className: "btn btn-secondary btn-xs",
                onClick: () => {
                  state.policiesMode = "create";
                  state.editingPolicyVersion = null;
                  syncDetailPaneUi();
                  detailBanner.hidden = true;
                },
              },
            ]
          );
          return;
        }
        showScopedBanner(
          detailBanner,
          detailBannerDot,
          detailBannerText,
          detailBannerActions,
          "error",
          `사내 규정 저장 실패: ${formatWriteErrorMessage(err)}`
        );
        return;
      }

      const saved = await response.json();
      state.selectedPolicy = saved;
      state.selectedPolicyCode = saved.doc_code;
      state.editingPolicyVersion = null;
      state.createCollisionPolicy = null;
      state.policiesMode = "preview";
      state.policiesDirty = false;
      await fetchPolicies({ preserveSelection: true });
      syncDetailPaneUi();
      onSyncRefreshFn();

      const revShort = saved.revision_id ? ` · 리비전 ${String(saved.revision_id).slice(0, 8)}` : "";
      showScopedBanner(
        detailBanner,
        detailBannerDot,
        detailBannerText,
        detailBannerActions,
        "ok",
        `${saved.doc_code} 규정(v${saved.version}${revShort})을 저장했습니다. 잠시 후 AI 검색에 반영됩니다.`,
        [{ label: "동기화 상태 보기", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("sync") }]
      );
    } catch (err) {
      showScopedBanner(
        detailBanner,
        detailBannerDot,
        detailBannerText,
        detailBannerActions,
        "error",
        `사내 규정 저장 실패: ${formatWriteErrorMessage(err)}`
      );
    } finally {
      submitBtn.disabled = false;
    }
  });
}
