import { extractApiError } from "../api.js";
import { executeWithAdminAuth, getAdminKey, setAdminKey } from "../components/admin-auth-dialog.js";
import { openConfirmDialog } from "../components/confirm-dialog.js";
import {
  DEFAULT_DEPARTMENT,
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
const deptInput = document.getElementById("post-dept-input");
const contentInput = document.getElementById("post-content-input");
const bytesCountEl = document.getElementById("post-bytes-count");
const cancelBtn = document.getElementById("post-cancel-btn");
const submitBtn = document.getElementById("post-submit-btn");

let switchViewFn = () => {};
let onSyncRefreshFn = () => {};
let onCountChangeFn = () => {};

function getSelectedCategory() {
  const checked = postForm.querySelector('input[name="post_category"]:checked');
  return checked ? checked.value : "NOTICE";
}

function findSelectedPost() {
  if (state.selectedPostId === null) {
    return null;
  }
  return state.posts.find((p) => p.id === state.selectedPostId) || null;
}

function computeCurrentPostBytes() {
  return estimateEventEnvelopeBytes({
    sourceType: "BOARD_POST",
    title: titleInput.value,
    body: contentInput.value,
    department: deptInput.value || DEFAULT_DEPARTMENT,
    category: getSelectedCategory(),
    sourceKey: state.selectedPostId !== null ? String(state.selectedPostId) : "999999",
    sourceRecordId: state.selectedPostId !== null ? Number(state.selectedPostId) : 999999,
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
  const dept = deptInput.value.trim() || DEFAULT_DEPARTMENT;
  draftPreviewTitle.textContent = title;
  draftPreviewMeta.textContent = `${catLabel} · ${dept} · 작성 중 미리보기`;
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
      detailPill.textContent = `게시글 ${post.id}`;
      editBtn.hidden = false;
      deleteBtn.hidden = false;
      previewEmpty.hidden = true;
      previewContent.hidden = false;
      previewTitle.textContent = post.title || "(제목 없음)";
      previewMeta.textContent = `${formatPostCategoryLabel(post.category)} · ${post.department || "-"} · ${formatIsoDate(post.updated_at)} 수정`;
      renderMarkdownInto(previewBody, post.content || "");
    } else {
      detailPill.hidden = true;
      editBtn.hidden = true;
      deleteBtn.hidden = true;
      previewEmpty.hidden = false;
      previewContent.hidden = true;
    }
    return;
  }

  detailPill.hidden = true;
  editBtn.hidden = true;
  deleteBtn.hidden = state.postsMode !== "edit";
  editorContextEl.textContent =
    state.postsMode === "edit" && post ? `게시글 수정 · ${post.id}` : "새 게시글 작성";
  submitBtn.textContent = state.postsMode === "edit" ? "저장" : "등록";
  syncDraftTabUi();
}

function highlightSelectedRow() {
  for (const row of postsTbody.querySelectorAll("tr[data-post-id]")) {
    row.dataset.selected = String(
      state.postsMode !== "create" && Number(row.dataset.postId) === state.selectedPostId
    );
  }
}

function enterPreviewMode(postId = state.selectedPostId) {
  state.selectedPostId = postId;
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
  state.postsMode = "create";
  state.postsDraftTab = "write";
  state.postsDirty = false;
  state.editingPostVersion = null;
  detailBanner.hidden = true;
  titleInput.value = "";
  deptInput.value = DEFAULT_DEPARTMENT;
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
  state.selectedPostId = post.id;
  state.editingPostVersion = post.version;
  state.postsMode = "edit";
  state.postsDraftTab = "write";
  state.postsDirty = false;
  detailBanner.hidden = true;
  titleInput.value = post.title || "";
  deptInput.value = post.department || DEFAULT_DEPARTMENT;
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
    const dept = String(p.department || "").toLowerCase();
    const idStr = String(p.id);
    return title.includes(query) || dept.includes(query) || idStr.includes(query);
  });
}

function renderPostsTable() {
  onCountChangeFn(state.posts.length);
  const rows = getFilteredPosts();
  postsTbody.replaceChildren();

  if (rows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty-cell";
    if (state.postsSearch.trim()) {
      const wrap = document.createElement("div");
      wrap.className = "empty-error-wrap";
      const span = document.createElement("span");
      span.textContent = `'${state.postsSearch.trim()}' 검색 결과가 없습니다.`;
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
    return;
  }

  for (const post of rows) {
    const tr = document.createElement("tr");
    tr.dataset.postId = String(post.id);
    tr.dataset.selected = String(state.postsMode !== "create" && post.id === state.selectedPostId);
    tr.dataset.clickable = "true";

    tr.addEventListener("click", async () => {
      if (state.postsMode === "preview" && state.selectedPostId === post.id) {
        setMobilePane("detail");
        return;
      }
      const ok = await confirmDiscardPostsDraft();
      if (!ok) {
        return;
      }
      enterPreviewMode(post.id);
      setMobilePane("detail");
    });

    const tdId = document.createElement("td");
    tdId.className = "cell-id";
    tdId.textContent = String(post.id);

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
    tdDept.textContent = post.department || "-";

    const tdDate = document.createElement("td");
    tdDate.dataset.label = "수정일";
    tdDate.className = "num-tabular cell-nowrap cell-faint";
    tdDate.textContent = formatIsoDate(post.updated_at);

    tr.appendChild(tdId);
    tr.appendChild(tdTitle);
    tr.appendChild(tdCat);
    tr.appendChild(tdDept);
    tr.appendChild(tdDate);
    postsTbody.appendChild(tr);
  }
}

export async function fetchPosts({ preserveSelection = true } = {}) {
  const params = new URLSearchParams();
  if (state.postsCategory) {
    params.set("category", state.postsCategory);
  }
  params.set("limit", String(state.postsLimit));

  try {
    const response = await fetch(`/api/v1/posts?${params.toString()}`);
    if (!response.ok) {
      throw await extractApiError(response);
    }
    const rows = await response.json();
    state.posts = Array.isArray(rows) ? rows : [];
    state.postsLoadedOnce = true;
    listBanner.hidden = true;

    if (preserveSelection && state.selectedPostId !== null) {
      const stillExists = state.posts.some((p) => p.id === state.selectedPostId);
      if (!stillExists && state.postsMode === "preview") {
        state.selectedPostId = null;
      }
    }

    renderPostsTable();
    if (state.postsMode === "preview") {
      syncDetailPaneUi();
    }
  } catch (err) {
    const errText = err instanceof Error ? err.message : String(err);
    renderErrorTableRow(postsTbody, 5, "목록을 불러오지 못했습니다.", () => void fetchPosts());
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
  if (!state.postsLoadedOnce) {
    await fetchPosts({ preserveSelection: false });
  }
  let target = state.posts.find((p) => p.id === Number(postId));
  if (!target && fallbackTitle) {
    target = state.posts.find((p) => p.title === fallbackTitle);
  }
  if (!target && state.postsCategory) {
    state.postsCategory = "";
    for (const btn of postCatButtons) {
      btn.setAttribute("aria-pressed", String((btn.dataset.postCat || "") === ""));
    }
    await fetchPosts({ preserveSelection: false });
    target = state.posts.find((p) => p.id === Number(postId));
  }
  if (target) {
    enterPreviewMode(target.id);
    setMobilePane("detail");
  } else {
    showScopedBanner(
      listBanner,
      listBannerDot,
      listBannerText,
      listBannerActions,
      "warn",
      `현재 목록에서 ${postId}번 게시글을 찾을 수 없습니다. 삭제되었거나 조회 건수 제한 밖의 글일 수 있습니다.`
    );
  }
}

async function handleDeletePost(post) {
  if (!post) {
    return;
  }
  const hasExistingKey = Boolean(getAdminKey());

  const { confirmed, result } = await openConfirmDialog({
    title: "게시글 삭제",
    message: `${post.id}번 "${post.title}" 게시글을 삭제할까요?`,
    sub: "삭제하면 AI 검색에서도 제외됩니다.",
    confirmLabel: "삭제",
    tone: "danger",
    requireInlineAdminKey: !hasExistingKey,
    onConfirm: async ({ adminKey, persistSession }) => {
      const keyToUse = adminKey || getAdminKey();
      const response = await fetch(`/api/v1/posts/${post.id}`, {
        method: "DELETE",
        headers: { "X-Admin-Key": keyToUse },
      });
      if (!response.ok) {
        const err = await extractApiError(response);
        if (err.status === 401) {
          if (hasExistingKey && !adminKey) {
            return { status: 401, retryOutside: true };
          }
          return {
            retryInDialog: true,
            errorMessage: "관리자 키가 올바르지 않습니다.",
          };
        }
        return { status: err.status, error: err };
      }
      if (adminKey) {
        setAdminKey(adminKey, persistSession);
      }
      return { ok: true, status: response.status };
    },
  });

  if (!confirmed || !result) {
    return;
  }

  if (result.retryOutside) {
    const authRes = await executeWithAdminAuth({
      actionLabel: `${post.id}번 게시글 삭제`,
      run: async (freshKey) => {
        const resp = await fetch(`/api/v1/posts/${post.id}`, {
          method: "DELETE",
          headers: { "X-Admin-Key": freshKey },
        });
        if (!resp.ok) {
          const err = await extractApiError(resp);
          return { ok: false, status: err.status, error: err };
        }
        return { ok: true, status: resp.status };
      },
    });
    if (!authRes || authRes.cancelled) {
      return;
    }
    if (!authRes.ok) {
      showScopedBanner(
        detailBanner,
        detailBannerDot,
        detailBannerText,
        detailBannerActions,
        "error",
        `게시글 삭제 실패: ${authRes.error instanceof Error ? authRes.error.message : "요청 오류"}`
      );
      return;
    }
  } else if (!result.ok) {
    showScopedBanner(
      detailBanner,
      detailBannerDot,
      detailBannerText,
      detailBannerActions,
      "error",
      `게시글 삭제 실패: ${result.error instanceof Error ? result.error.message : "요청 오류"}`
    );
    return;
  }

  state.selectedPostId = null;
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
    `${post.id}번 게시글을 삭제했습니다. AI 검색에서도 제외됩니다.`,
    [{ label: "동기화 상태 보기", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("sync") }]
  );
}

export function initPostsView({ switchView, onSyncRefresh, onCountChange }) {
  switchViewFn = switchView;
  onSyncRefreshFn = onSyncRefresh;
  onCountChangeFn = onCountChange;

  deptInput.value = DEFAULT_DEPARTMENT;
  updatePostBytes();

  [titleInput, deptInput, contentInput].forEach((el) => {
    el.addEventListener("input", () => {
      el.removeAttribute("aria-invalid");
      state.postsDirty = true;
      updatePostBytes();
    });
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
    btn.addEventListener("click", async () => {
      const ok = await confirmDiscardPostsDraft();
      if (!ok) {
        return;
      }
      state.postsCategory = btn.dataset.postCat || "";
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
    state.postsLimit = Number(postsLimitSelect.value) || 100;
    void fetchPosts();
  });

  postForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    detailBanner.hidden = true;

    const title = titleInput.value.trim();
    const department = deptInput.value.trim();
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
    if (!department) {
      state.postsDraftTab = "write";
      syncDraftTabUi();
      deptInput.setAttribute("aria-invalid", "true");
      deptInput.focus();
      showScopedBanner(detailBanner, detailBannerDot, detailBannerText, detailBannerActions, "error", "작성 부서를 입력해 주세요.");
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
    const url = isEdit ? `/api/v1/posts/${state.selectedPostId}` : "/api/v1/posts";
    const method = isEdit ? "PUT" : "POST";
    const payload = isEdit
      ? { title, content, category, department, version: Number(state.editingPostVersion) }
      : { title, content, category, department };

    submitBtn.disabled = true;
    try {
      const outcome = await executeWithAdminAuth({
        actionLabel: isEdit ? `${state.selectedPostId}번 게시글 저장` : "새 게시글 등록",
        run: async (adminKey) => {
          const response = await fetch(url, {
            method,
            headers: {
              "Content-Type": "application/json",
              "X-Admin-Key": adminKey,
            },
            body: JSON.stringify(payload),
          });
          if (!response.ok) {
            const err = await extractApiError(response);
            return { ok: false, status: err.status, error: err };
          }
          const saved = await response.json();
          return { ok: true, status: response.status, data: saved };
        },
      });

      if (!outcome || outcome.cancelled) {
        return;
      }

      if (!outcome.ok) {
        if (outcome.status === 409) {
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
                  await fetchPosts({ preserveSelection: true });
                  const latest = findSelectedPost();
                  if (latest) {
                    enterEditMode(latest);
                  } else {
                    enterPreviewMode(null);
                  }
                },
              },
            ]
          );
          return;
        }
        if (outcome.status === 404) {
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
        showScopedBanner(
          detailBanner,
          detailBannerDot,
          detailBannerText,
          detailBannerActions,
          "error",
          `게시글 저장 실패: ${outcome.error instanceof Error ? outcome.error.message : "요청 오류"}`
        );
        return;
      }

      const saved = outcome.data;
      state.selectedPostId = saved.id;
      state.postsMode = "preview";
      state.postsDirty = false;
      state.editingPostVersion = null;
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
          ? `${saved.id}번 게시글을 저장했습니다. 잠시 후 AI 검색에 반영됩니다.`
          : `${saved.id}번 게시글을 등록했습니다. 잠시 후 AI 검색에 반영됩니다.`,
        [{ label: "동기화 상태 보기", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("sync") }]
      );
    } finally {
      submitBtn.disabled = false;
    }
  });
}
