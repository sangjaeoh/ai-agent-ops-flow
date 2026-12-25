import { buildUserHeaders, extractApiError, fetchPostById } from "../api.js";
import { openConfirmDialog } from "../components/confirm-dialog.js";
import { renderPaginationBar } from "../components/pagination.js";
import {
  DEFAULT_DEPT_CODE,
  MAX_PAYLOAD_BYTES,
  estimateEventEnvelopeBytes,
  formatPayloadBytesLabel,
  formatPostCategoryLabel,
} from "../config.js";
import { formatIsoDate, renderErrorTableRow, showScopedBanner } from "../dom.js";
import { renderMarkdownInto } from "../markdown.js";
import { state } from "../state.js";

const workspaceEl = document.getElementById("posts-workspace");
const listBanner = document.getElementById("posts-list-banner");
const listBannerDot = document.getElementById("posts-list-banner-dot");
const listBannerText = document.getElementById("posts-list-banner-text");
const listBannerActions = document.getElementById("posts-list-banner-actions");

const detailBanner = document.getElementById("posts-banner");
const detailBannerDot = document.getElementById("posts-banner-dot");
const detailBannerText = document.getElementById("posts-banner-text");
const detailBannerActions = document.getElementById("posts-banner-actions");

const postCatButtons = Array.from(document.querySelectorAll(".tab-filter-btn[data-post-cat]"));
const postsSearchInput = document.getElementById("posts-search-input");
const postsLimitSelect = document.getElementById("posts-limit-select");
const postsNewBtn = document.getElementById("posts-new-btn");
const postsTbody = document.getElementById("posts-tbody");
const postsPaginationEl = document.getElementById("posts-pagination");

const mobileBackBtn = document.getElementById("posts-mobile-back-btn");
const detailPill = document.getElementById("post-detail-pill");
const editorSwitch = document.getElementById("post-editor-switch");
const tabWriteBtn = document.getElementById("post-tab-write");
const tabPreviewBtn = document.getElementById("post-tab-preview");
const editorContextEl = document.getElementById("post-editor-context");
const editBtn = document.getElementById("post-edit-btn");
const deleteBtn = document.getElementById("post-delete-btn");
const closeBtn = document.getElementById("post-close-btn");

const previewPane = document.getElementById("post-preview-pane");
const previewEmpty = document.getElementById("post-preview-empty");
const emptyNewBtn = document.getElementById("post-empty-new-btn");
const previewContent = document.getElementById("post-preview-content");
const previewTitle = document.getElementById("post-preview-title");
const previewMeta = document.getElementById("post-preview-meta");
const previewBody = document.getElementById("post-preview-body");

const postForm = document.getElementById("post-form");
const formFieldsWrap = document.getElementById("post-form-fields");
const draftPreviewWrap = document.getElementById("post-draft-preview");
const draftPreviewTitle = document.getElementById("post-draft-preview-title");
const draftPreviewMeta = document.getElementById("post-draft-preview-meta");
const draftPreviewBody = document.getElementById("post-draft-preview-body");

const titleInput = document.getElementById("post-title-input");
const deptSelect = document.getElementById("post-dept-input");
const contentInput = document.getElementById("post-content-input");
const bytesCountEl = document.getElementById("post-bytes-count");
const cancelBtn = document.getElementById("post-cancel-btn");
const submitBtn = document.getElementById("post-submit-btn");

const OPERATOR_TOOLTIP = "운영자(OPERATOR) 계정으로 전환해야 게시글을 작성·수정·삭제할 수 있습니다.";

let getUserIdFn = () => "";
let switchViewFn = () => {};
let onSyncRefreshFn = () => {};
let onCountChangeFn = () => {};
let postsFetchController = null;
let postsFetchSeq = 0;

function isOperator() {
  return state.currentUser?.actor_role === "OPERATOR";
}

function shortPostCode(postId) {
  const clean = String(postId || "").trim();
  return clean.length > 8 ? clean.slice(0, 8) : clean;
}

function getSelectedCategory() {
  const checked = postForm.querySelector('input[name="post_category"]:checked');
  return checked ? checked.value : "NOTICE";
}

function findDepartmentByCode(deptCode) {
  const code = String(deptCode || "").trim().toUpperCase();
  if (!code) {
    return null;
  }
  return state.departments.find((d) => d.dept_code === code) || null;
}

function getDefaultDeptCode() {
  if (findDepartmentByCode(DEFAULT_DEPT_CODE)) {
    return DEFAULT_DEPT_CODE;
  }
  return state.departments[0]?.dept_code || "";
}

function populateDepartmentOptions(preferredCode = "") {
  const previousValue = preferredCode || deptSelect.value;
  deptSelect.replaceChildren();

  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.disabled = true;
  placeholder.textContent = state.departments.length > 0 ? "부서를 선택하세요" : "부서 목록을 불러오는 중…";
  deptSelect.appendChild(placeholder);

  for (const dept of state.departments) {
    const opt = document.createElement("option");
    opt.value = dept.dept_code;
    opt.textContent = `${dept.name} (${dept.dept_code})`;
    deptSelect.appendChild(opt);
  }

  const matched = findDepartmentByCode(previousValue);
  if (matched) {
    deptSelect.value = matched.dept_code;
  } else if (state.postsMode === "create") {
    deptSelect.value = getDefaultDeptCode();
  } else {
    deptSelect.value = "";
  }
}

function syncWriteAccessUi() {
  const allowed = isOperator();
  for (const btn of [postsNewBtn, emptyNewBtn, editBtn, deleteBtn]) {
    btn.disabled = !allowed;
    btn.title = allowed ? "" : OPERATOR_TOOLTIP;
  }

  const isEditing = state.postsMode === "edit" || state.postsMode === "create";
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

export function syncPostsDirectoryAndAccess() {
  populateDepartmentOptions();
  syncWriteAccessUi();
  updatePostBytes();
}

function findSelectedPost() {
  if (!state.selectedPostId) {
    return null;
  }
  const fromPage = state.posts.find((p) => String(p.id) === String(state.selectedPostId));
  if (fromPage) {
    state.selectedPost = fromPage;
    return fromPage;
  }
  if (state.selectedPost && String(state.selectedPost.id) === String(state.selectedPostId)) {
    return state.selectedPost;
  }
  return null;
}

function computeCurrentPostBytes() {
  const deptCode = deptSelect.value || getDefaultDeptCode() || DEFAULT_DEPT_CODE;
  const deptObj = findDepartmentByCode(deptCode);
  return estimateEventEnvelopeBytes({
    sourceType: "BOARD_POST",
    title: titleInput.value,
    body: contentInput.value,
    deptCode,
    departmentName: deptObj?.name || deptCode,
    category: getSelectedCategory(),
    sourceKey: state.selectedPostId ? String(state.selectedPostId) : "00000000-0000-7000-8000-000000000000",
    sourceVersion: state.editingPostVersion !== null ? Number(state.editingPostVersion) + 1 : 1,
  });
}

export function updatePostBytes() {
  const bytes = computeCurrentPostBytes();
  bytesCountEl.textContent = formatPayloadBytesLabel(bytes);
  bytesCountEl.classList.toggle("bytes-over", bytes > MAX_PAYLOAD_BYTES);
  return bytes;
}

function setMobilePane(pane) {
  workspaceEl.dataset.mobilePane = pane;
}

export function hasUnsavedPostsDraft() {
  return (state.postsMode === "edit" || state.postsMode === "create") && state.postsDirty;
}

export async function confirmDiscardPostsDraft() {
  if (!hasUnsavedPostsDraft()) {
    return true;
  }
  const { confirmed } = await openConfirmDialog({
    title: "작성 중인 글이 있습니다",
    message: "저장하지 않고 이동하면 작성한 내용이 사라집니다.",
    confirmLabel: "버리고 이동",
    tone: "danger",
  });
  if (confirmed) {
    state.postsDirty = false;
  }
  return confirmed;
}

function renderDraftPreview() {
  const title = titleInput.value.trim() || "(제목 없음)";
  const catLabel = formatPostCategoryLabel(getSelectedCategory());
  const deptObj = findDepartmentByCode(deptSelect.value);
  const deptLabel = deptObj ? deptObj.name : deptSelect.value || "-";
  draftPreviewTitle.textContent = title;
  draftPreviewMeta.textContent = `${catLabel} · ${deptLabel} · 작성 중 미리보기`;
  renderMarkdownInto(draftPreviewBody, contentInput.value || "(본문 없음)");
}

function syncDraftTabUi() {
  const isPreview = state.postsDraftTab === "preview";
  tabWriteBtn.setAttribute("aria-pressed", String(!isPreview));
  tabPreviewBtn.setAttribute("aria-pressed", String(isPreview));
  formFieldsWrap.hidden = isPreview;
  draftPreviewWrap.hidden = !isPreview;
  if (isPreview) {
    renderDraftPreview();
  }
}

function syncDetailPaneUi() {
  const post = findSelectedPost();
  const isEditing = state.postsMode === "edit" || state.postsMode === "create";
  workspaceEl.dataset.detailOpen = String(isEditing || Boolean(post));

  previewPane.hidden = isEditing;
  postForm.hidden = !isEditing;

  editorSwitch.hidden = !isEditing;
  editorContextEl.hidden = !isEditing;

  if (!isEditing) {
    if (post) {
      detailPill.hidden = false;
      detailPill.textContent = `${formatPostCategoryLabel(post.category)} · ${shortPostCode(post.id)}`;
      detailPill.title = String(post.id);
      editBtn.hidden = false;
      deleteBtn.hidden = false;
      previewEmpty.hidden = true;
      previewContent.hidden = false;
      previewTitle.textContent = post.title || "(제목 없음)";
      previewMeta.textContent = `${formatPostCategoryLabel(post.category)} · ${post.department_name || post.dept_code || "-"} · ${formatIsoDate(post.updated_at)} 수정`;
      renderMarkdownInto(previewBody, post.content || "");
    } else {
      detailPill.hidden = true;
      editBtn.hidden = true;
      deleteBtn.hidden = true;
      previewEmpty.hidden = false;
      previewContent.hidden = true;
    }
    syncWriteAccessUi();
    return;
  }

  detailPill.hidden = true;
  editBtn.hidden = true;
  deleteBtn.hidden = state.postsMode !== "edit";
  editorContextEl.textContent =
    state.postsMode === "edit" && post ? `게시글 수정 · ${shortPostCode(post.id)}` : "새 게시글 작성";
  submitBtn.textContent = state.postsMode === "edit" ? "저장" : "등록";
  syncDraftTabUi();
  syncWriteAccessUi();
}

function highlightSelectedRow() {
  for (const row of postsTbody.querySelectorAll("tr[data-post-id]")) {
    row.dataset.selected = String(
      state.postsMode !== "create" && String(row.dataset.postId) === String(state.selectedPostId)
    );
  }
}

function enterPreviewMode(postOrId = state.selectedPost || state.selectedPostId) {
  if (postOrId && typeof postOrId === "object") {
    state.selectedPost = postOrId;
    state.selectedPostId = String(postOrId.id);
  } else if (postOrId) {
    const idStr = String(postOrId);
    state.selectedPostId = idStr;
    const fromPage = state.posts.find((p) => String(p.id) === idStr);
    if (fromPage) {
      state.selectedPost = fromPage;
    }
  } else {
    state.selectedPostId = null;
    state.selectedPost = null;
  }
  state.postsMode = "preview";
  state.postsDirty = false;
  state.editingPostVersion = null;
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
  state.postsMode = "create";
  state.postsDraftTab = "write";
  state.postsDirty = false;
  state.editingPostVersion = null;
  detailBanner.hidden = true;
  titleInput.value = "";
  populateDepartmentOptions(getDefaultDeptCode());
  contentInput.value = "";
  const noticeRadio = document.getElementById("post-cat-notice");
  if (noticeRadio) {
    noticeRadio.checked = true;
  }
  updatePostBytes();
  highlightSelectedRow();
  syncDetailPaneUi();
  setMobilePane("detail");
  titleInput.focus();
}

function enterEditMode(post) {
  if (!post) {
    return;
  }
  if (!isOperator()) {
    showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "warn", OPERATOR_TOOLTIP);
    return;
  }
  state.selectedPost = post;
  state.selectedPostId = String(post.id);
  state.editingPostVersion = post.version;
  state.postsMode = "edit";
  state.postsDraftTab = "write";
  state.postsDirty = false;
  detailBanner.hidden = true;
  titleInput.value = post.title || "";
  populateDepartmentOptions(post.dept_code || "");
  contentInput.value = post.content || "";
  const escapedCat = CSS.escape(String(post.category || "NOTICE"));
  const catRadio = postForm.querySelector(`input[name="post_category"][value="${escapedCat}"]`);
  if (catRadio) {
    catRadio.checked = true;
  }
  updatePostBytes();
  highlightSelectedRow();
  syncDetailPaneUi();
  setMobilePane("detail");
  titleInput.focus();
}

function getFilteredPosts() {
  const query = state.postsSearch.trim().toLowerCase();
  if (!query) {
    return state.posts;
  }
  return state.posts.filter((p) => {
    const title = String(p.title || "").toLowerCase();
    const deptName = String(p.department_name || "").toLowerCase();
    const deptCode = String(p.dept_code || "").toLowerCase();
    const idStr = String(p.id || "").toLowerCase();
    return title.includes(query) || deptName.includes(query) || deptCode.includes(query) || idStr.includes(query);
  });
}

function renderPostsPagination() {
  renderPaginationBar(postsPaginationEl, {
    page: state.postsPage,
    totalItems: state.postsTotalItems,
    totalPages: state.postsTotalPages,
    hasPrev: state.postsHasPrev,
    hasNext: state.postsHasNext,
    onGoPage: (nextPage) => {
      state.postsPage = nextPage;
      void fetchPosts({ preserveSelection: true });
    },
  });
}

function renderPostsTable() {
  onCountChangeFn(state.postsTotalItems);
  const rows = getFilteredPosts();
  postsTbody.replaceChildren();

  if (rows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4;
    td.className = "empty-cell";
    if (state.postsSearch.trim()) {
      const wrap = document.createElement("div");
      wrap.className = "empty-error-wrap";
      const span = document.createElement("span");
      span.textContent = `현재 페이지에서 '${state.postsSearch.trim()}' 검색 결과가 없습니다.`;
      const clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "btn btn-secondary btn-xs";
      clearBtn.textContent = "검색어 지우기";
      clearBtn.addEventListener("click", () => {
        state.postsSearch = "";
        postsSearchInput.value = "";
        renderPostsTable();
      });
      wrap.appendChild(span);
      wrap.appendChild(clearBtn);
      td.appendChild(wrap);
    } else {
      td.textContent = state.postsCategory
        ? `${formatPostCategoryLabel(state.postsCategory)} 게시글이 없습니다.`
        : "등록된 게시글이 없습니다.";
    }
    tr.appendChild(td);
    postsTbody.appendChild(tr);
    renderPostsPagination();
    return;
  }

  for (const post of rows) {
    const postIdStr = String(post.id);
    const tr = document.createElement("tr");
    tr.dataset.postId = postIdStr;
    tr.dataset.selected = String(state.postsMode !== "create" && postIdStr === String(state.selectedPostId));
    tr.dataset.clickable = "true";

    tr.addEventListener("click", async () => {
      if (state.postsMode === "preview" && String(state.selectedPostId) === postIdStr) {
        setMobilePane("detail");
        return;
      }
      const ok = await confirmDiscardPostsDraft();
      if (!ok) {
        return;
      }
      enterPreviewMode(postIdStr);
      setMobilePane("detail");
    });

    const tdTitle = document.createElement("td");
    tdTitle.className = "cell-title";
    tdTitle.textContent = post.title || "(제목 없음)";

    const tdCat = document.createElement("td");
    tdCat.dataset.label = "분류";
    const catTag = document.createElement("span");
    catTag.className = "cell-tag";
    catTag.textContent = formatPostCategoryLabel(post.category);
    tdCat.appendChild(catTag);

    const tdDept = document.createElement("td");
    tdDept.dataset.label = "부서";
    tdDept.className = "cell-nowrap cell-muted";
    tdDept.textContent = post.department_name || post.dept_code || "-";

    const tdDate = document.createElement("td");
    tdDate.dataset.label = "수정일";
    tdDate.className = "num-tabular cell-nowrap cell-faint";
    tdDate.textContent = formatIsoDate(post.updated_at);

    tr.appendChild(tdTitle);
    tr.appendChild(tdCat);
    tr.appendChild(tdDept);
    tr.appendChild(tdDate);
    postsTbody.appendChild(tr);
  }
  renderPostsPagination();
}

export async function fetchPosts({ preserveSelection = true } = {}) {
  if (postsFetchController) {
    postsFetchController.abort();
  }
  const controller = new AbortController();
  postsFetchController = controller;
  const seq = ++postsFetchSeq;

  const params = new URLSearchParams();
  if (state.postsCategory) {
    params.set("category", state.postsCategory);
  }
  params.set("page", String(state.postsPage));
  params.set("size", String(state.postsSize));

  try {
    const response = await fetch(`/api/v1/posts?${params.toString()}`, { signal: controller.signal });
    if (!response.ok) {
      throw await extractApiError(response);
    }
    const payload = await response.json();
    if (seq !== postsFetchSeq) {
      return;
    }

    const items = Array.isArray(payload?.items) ? payload.items : [];
    const totalPages = Number(payload?.total_pages ?? 0);
    if (state.postsPage > 1 && totalPages > 0 && state.postsPage > totalPages) {
      state.postsPage = totalPages;
      await fetchPosts({ preserveSelection });
      return;
    }

    state.posts = items;
    state.postsPage = totalPages === 0 ? 1 : Number(payload?.page ?? state.postsPage);
    state.postsSize = Number(payload?.size ?? state.postsSize);
    state.postsTotalItems = Number(payload?.total_items ?? items.length);
    state.postsTotalPages = totalPages;
    state.postsHasNext = Boolean(payload?.has_next);
    state.postsHasPrev = Boolean(payload?.has_prev);
    state.postsLoadedOnce = true;
    listBanner.hidden = true;

    if (preserveSelection && state.selectedPostId !== null) {
      const refreshed = state.posts.find((p) => String(p.id) === String(state.selectedPostId));
      if (refreshed) {
        state.selectedPost = refreshed;
      }
    }

    renderPostsTable();
    if (state.postsMode === "preview") {
      syncDetailPaneUi();
    }
  } catch (err) {
    if (err?.name === "AbortError" || seq !== postsFetchSeq) {
      return;
    }
    const errText = err instanceof Error ? err.message : String(err);
    renderErrorTableRow(postsTbody, 4, "목록을 불러오지 못했습니다.", () => void fetchPosts());
    showScopedBanner(
      listBanner,
      listBannerDot,
      listBannerText,
      listBannerActions,
      "error",
      `게시글 목록을 불러오지 못했습니다: ${errText}`,
      [{ label: "다시 시도", className: "btn btn-secondary btn-xs", onClick: () => void fetchPosts() }]
    );
  }
}

export async function selectPostById(postId, fallbackTitle = "") {
  const targetId = String(postId || "").trim();
  if (!state.postsLoadedOnce) {
    await fetchPosts({ preserveSelection: false });
  }
  let target = state.posts.find((p) => String(p.id) === targetId) || null;
  if (!target && targetId) {
    try {
      target = await fetchPostById(targetId);
    } catch {
      target = null;
    }
  }
  if (!target && fallbackTitle) {
    target = state.posts.find((p) => p.title === fallbackTitle) || null;
  }
  if (target) {
    enterPreviewMode(target);
    setMobilePane("detail");
  } else {
    const label = fallbackTitle || shortPostCode(targetId);
    showScopedBanner(
      listBanner,
      listBannerDot,
      listBannerText,
      listBannerActions,
      "warn",
      `"${label}" 게시글을 찾을 수 없습니다. 이미 삭제된 글일 수 있습니다.`
    );
  }
}

function formatWriteErrorMessage(err) {
  if (err?.status === 422 && err?.code === "invalid_department") {
    return "유효하지 않거나 비활성화된 부서입니다. 활성 부서를 다시 선택해 주세요.";
  }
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

async function handleDeletePost(post) {
  if (!post) {
    return;
  }
  if (!isOperator()) {
    showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "warn", OPERATOR_TOOLTIP);
    return;
  }

  const actor = state.currentUser;
  const actorLabel = actor ? `${actor.display_name} (${actor.user_key})` : getUserIdFn() || "현재 계정";

  const { confirmed, result } = await openConfirmDialog({
    title: "게시글 삭제",
    message: `"${post.title}" 게시글을 삭제할까요?`,
    sub: `실행 계정: ${actorLabel} · 삭제하면 AI 검색에서도 제외됩니다.`,
    confirmLabel: "삭제",
    tone: "danger",
    onConfirm: async () => {
      const response = await fetch(`/api/v1/posts/${encodeURIComponent(String(post.id))}`, {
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
      `게시글 삭제 실패: ${formatWriteErrorMessage(result.error)}`
    );
    return;
  }

  state.selectedPostId = null;
  state.selectedPost = null;
  state.postsMode = "preview";
  state.postsDirty = false;
  await fetchPosts({ preserveSelection: false });
  onSyncRefreshFn();
  setMobilePane("list");

  showScopedBanner(
    listBanner,
    listBannerDot,
    listBannerText,
    listBannerActions,
    "ok",
    `"${post.title}" 게시글을 삭제했습니다. AI 검색에서도 제외됩니다.`,
    [{ label: "동기화 상태 보기", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("sync") }]
  );
}

export function initPostsView({ getUserId, switchView, onSyncRefresh, onCountChange }) {
  getUserIdFn = getUserId;
  switchViewFn = switchView;
  onSyncRefreshFn = onSyncRefresh;
  onCountChangeFn = onCountChange;

  populateDepartmentOptions();
  updatePostBytes();
  syncWriteAccessUi();

  [titleInput, contentInput].forEach((el) => {
    el.addEventListener("input", () => {
      el.removeAttribute("aria-invalid");
      state.postsDirty = true;
      updatePostBytes();
    });
  });

  deptSelect.addEventListener("change", () => {
    deptSelect.removeAttribute("aria-invalid");
    state.postsDirty = true;
    updatePostBytes();
  });

  postForm.querySelectorAll('input[name="post_category"]').forEach((radio) => {
    radio.addEventListener("change", () => {
      state.postsDirty = true;
      updatePostBytes();
    });
  });

  tabWriteBtn.addEventListener("click", () => {
    state.postsDraftTab = "write";
    syncDraftTabUi();
  });

  tabPreviewBtn.addEventListener("click", () => {
    state.postsDraftTab = "preview";
    syncDraftTabUi();
  });

  mobileBackBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPostsDraft();
    if (!ok) {
      return;
    }
    closeDetailPane();
  });

  closeBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPostsDraft();
    if (!ok) {
      return;
    }
    closeDetailPane();
  });

  document.addEventListener("keydown", (event) => {
    if (
      event.key !== "Escape" ||
      state.activeView !== "posts" ||
      state.postsMode !== "preview" ||
      state.selectedPostId === null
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

  postsNewBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPostsDraft();
    if (!ok) {
      return;
    }
    enterCreateMode();
  });

  emptyNewBtn.addEventListener("click", () => enterCreateMode());

  editBtn.addEventListener("click", () => {
    const post = findSelectedPost();
    if (post) {
      enterEditMode(post);
    }
  });

  deleteBtn.addEventListener("click", () => {
    const post = findSelectedPost();
    if (post) {
      void handleDeletePost(post);
    }
  });

  cancelBtn.addEventListener("click", async () => {
    const ok = await confirmDiscardPostsDraft();
    if (!ok) {
      return;
    }
    enterPreviewMode(state.selectedPostId);
  });

  for (const btn of postCatButtons) {
    btn.addEventListener("click", () => {
      state.postsCategory = btn.dataset.postCat || "";
      state.postsPage = 1;
      for (const other of postCatButtons) {
        other.setAttribute("aria-pressed", String(other === btn));
      }
      void fetchPosts();
    });
  }

  postsSearchInput.addEventListener("input", () => {
    state.postsSearch = postsSearchInput.value;
    renderPostsTable();
  });

  postsLimitSelect.addEventListener("change", () => {
    state.postsSize = Number(postsLimitSelect.value) || 20;
    state.postsPage = 1;
    void fetchPosts();
  });

  postForm.addEventListener("submit", async (event) => {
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

    const title = titleInput.value.trim();
    const deptCode = deptSelect.value.trim().toUpperCase();
    const content = contentInput.value.trim();
    const category = getSelectedCategory();

    if (!title) {
      state.postsDraftTab = "write";
      syncDraftTabUi();
      titleInput.setAttribute("aria-invalid", "true");
      titleInput.focus();
      showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "error", "게시글 제목을 입력해 주세요.");
      return;
    }
    if (!deptCode) {
      state.postsDraftTab = "write";
      syncDraftTabUi();
      deptSelect.setAttribute("aria-invalid", "true");
      deptSelect.focus();
      showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "error", "작성 부서를 선택해 주세요.");
      return;
    }
    if (!content) {
      state.postsDraftTab = "write";
      syncDraftTabUi();
      contentInput.setAttribute("aria-invalid", "true");
      contentInput.focus();
      showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "error", "게시글 본문을 입력해 주세요.");
      return;
    }

    const bytes = updatePostBytes();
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

    const isEdit = state.postsMode === "edit" && state.selectedPostId !== null;
    const url = isEdit ? `/api/v1/posts/${encodeURIComponent(String(state.selectedPostId))}` : "/api/v1/posts";
    const method = isEdit ? "PUT" : "POST";
    const payload = isEdit
      ? { title, content, category, dept_code: deptCode, version: Number(state.editingPostVersion) }
      : { title, content, category, dept_code: deptCode };

    submitBtn.disabled = true;
    try {
      const response = await fetch(url, {
        method,
        headers: buildUserHeaders(getUserIdFn(), { "Content-Type": "application/json" }),
        body: JSON.stringify(payload),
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
            "다른 사용자가 먼저 수정해 저장하지 못했습니다. 작성 중인 내용은 그대로 남아 있습니다.",
            [
              {
                label: "최신 내용 불러오기",
                className: "btn btn-secondary btn-xs",
                onClick: async () => {
                  try {
                    const latest = await fetchPostById(state.selectedPostId);
                    await fetchPosts({ preserveSelection: true });
                    enterEditMode(latest);
                  } catch {
                    await fetchPosts({ preserveSelection: false });
                    enterPreviewMode(null);
                  }
                },
              },
            ]
          );
          return;
        }
        if (err.status === 404) {
          await fetchPosts({ preserveSelection: false });
          showScopedBanner(
            detailBanner,
            detailBannerDot,
            detailBannerText,
            detailBannerActions,
            "warn",
            "이 게시글은 이미 삭제되었습니다. 작성 중인 내용은 그대로 남아 있어 새 글로 등록할 수 있습니다.",
            [
              {
                label: "새 글로 전환",
                className: "btn btn-secondary btn-xs",
                onClick: () => {
                  state.postsMode = "create";
                  state.editingPostVersion = null;
                  syncDetailPaneUi();
                  detailBanner.hidden = true;
                },
              },
            ]
          );
          return;
        }
        if (err.status === 422 && err.code === "invalid_department") {
          state.postsDraftTab = "write";
          syncDraftTabUi();
          deptSelect.setAttribute("aria-invalid", "true");
          deptSelect.focus();
        }
        showScopedBanner(
          detailBanner,
          detailBannerDot,
          detailBannerText,
          detailBannerActions,
          "error",
          `게시글 저장 실패: ${formatWriteErrorMessage(err)}`
        );
        return;
      }

      const saved = await response.json();
      state.selectedPost = saved;
      state.selectedPostId = String(saved.id);
      state.postsMode = "preview";
      state.postsDirty = false;
      state.editingPostVersion = null;
      if (!isEdit) {
        state.postsPage = 1;
      }
      await fetchPosts({ preserveSelection: true });
      syncDetailPaneUi();
      onSyncRefreshFn();

      showScopedBanner(
        detailBanner,
        detailBannerDot,
        detailBannerText,
        detailBannerActions,
        "ok",
        isEdit
          ? `"${saved.title}" 게시글을 저장했습니다. 잠시 후 AI 검색에 반영됩니다.`
          : `"${saved.title}" 게시글을 등록했습니다. 잠시 후 AI 검색에 반영됩니다.`,
        [{ label: "동기화 상태 보기", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("sync") }]
      );
    } catch (err) {
      showScopedBanner(
        detailBanner,
        detailBannerDot,
        detailBannerText,
        detailBannerActions,
        "error",
        `게시글 저장 실패: ${formatWriteErrorMessage(err)}`
      );
    } finally {
      submitBtn.disabled = false;
    }
  });
}
