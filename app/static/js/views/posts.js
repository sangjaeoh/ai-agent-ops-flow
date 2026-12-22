import { extractApiError } from "../api.js";
import { openConfirmDialog } from "../components/confirm-dialog.js";
import { openPostDetailDialog } from "../components/detail-dialog.js";
import {
  DEFAULT_DEPARTMENT,
  MAX_PAYLOAD_BYTES,
  estimateEventEnvelopeBytes,
  formatPayloadBytesLabel,
} from "../config.js";
import { formatShortTime, renderErrorTableRow, showScopedBanner } from "../dom.js";
import { state } from "../state.js";

const postsBanner = document.getElementById("posts-banner");
const postsBannerDot = document.getElementById("posts-banner-dot");
const postsBannerText = document.getElementById("posts-banner-text");
const postsBannerActions = document.getElementById("posts-banner-actions");
const postsCountBadge = document.getElementById("posts-count-badge");
const postCatButtons = Array.from(document.querySelectorAll(".seg-btn[data-post-cat]"));
const postsLimitSelect = document.getElementById("posts-limit-select");
const postsRefreshBtn = document.getElementById("posts-refresh-btn");
const postsJumpCreateBtn = document.getElementById("posts-jump-create-btn");
const postsTbody = document.getElementById("posts-tbody");

const postFormHeading = document.getElementById("post-form-heading");
const postResetBtn = document.getElementById("post-reset-btn");
const postForm = document.getElementById("post-form");
const postEditIdInput = document.getElementById("post-edit-id");
const postEditVersionInput = document.getElementById("post-edit-version");
const postTitleInput = document.getElementById("post-title-input");
const postDeptInput = document.getElementById("post-dept-input");
const postContentInput = document.getElementById("post-content-input");
const postBytesCount = document.getElementById("post-bytes-count");
const postCancelEditBtn = document.getElementById("post-cancel-edit-btn");
const postSubmitBtn = document.getElementById("post-submit-btn");

let getAdminKeyFn = () => "";
let focusAdminKeyFn = () => {};
let switchViewFn = () => {};
let onSyncRefreshFn = () => {};

function getSelectedCategory() {
  const checked = postForm.querySelector('input[name="post_category"]:checked');
  return checked ? checked.value : "NOTICE";
}

function updateSubmitLabel() {
  const hasKey = Boolean(getAdminKeyFn());
  const baseLabel =
    state.editingPostId !== null
      ? `수정 저장 (v${state.editingPostVersion} → v${state.editingPostVersion + 1})`
      : "게시글 등록";
  postSubmitBtn.textContent = hasKey ? baseLabel : `${baseLabel} (키 필요)`;
  postSubmitBtn.classList.toggle("btn-locked", !hasKey);
  postSubmitBtn.setAttribute("aria-disabled", String(!hasKey));
  postSubmitBtn.title = hasKey ? "" : "X-Admin-Key 입력 후 실행할 수 있습니다";
}

export function syncPostsAuthUi() {
  updateSubmitLabel();
}

export function updatePostBytes() {
  const bytes = estimateEventEnvelopeBytes({
    sourceType: "BOARD_POST",
    title: postTitleInput.value,
    body: postContentInput.value,
    department: postDeptInput.value || DEFAULT_DEPARTMENT,
    category: getSelectedCategory(),
    sourceKey: state.editingPostId !== null ? String(state.editingPostId) : "999999",
    sourceRecordId: state.editingPostId !== null ? Number(state.editingPostId) : 999999,
    sourceVersion: state.editingPostVersion !== null ? Number(state.editingPostVersion) + 1 : 1,
  });
  postBytesCount.textContent = formatPayloadBytesLabel(bytes);
  postBytesCount.classList.toggle("bytes-over", bytes > MAX_PAYLOAD_BYTES);
}

function ensureAdminKeyOrWarn() {
  const key = getAdminKeyFn();
  if (!key) {
    showScopedBanner(
      postsBanner,
      postsBannerDot,
      postsBannerText,
      postsBannerActions,
      "warn",
      "쓰기 API를 호출하려면 먼저 X-Admin-Key를 입력해야 합니다.",
      [{ label: "키 입력", className: "btn btn-primary btn-xs", onClick: focusAdminKeyFn }]
    );
    focusAdminKeyFn();
    return null;
  }
  return key;
}

function highlightSelectedPostRow() {
  for (const row of postsTbody.querySelectorAll("tr[data-post-id]")) {
    row.dataset.selected = String(Number(row.dataset.postId) === state.editingPostId);
  }
}

export function resetPostForm() {
  state.editingPostId = null;
  state.editingPostVersion = null;
  postEditIdInput.value = "";
  postEditVersionInput.value = "";
  postFormHeading.textContent = "새 게시글 등록";
  postResetBtn.hidden = true;
  postCancelEditBtn.hidden = true;
  postTitleInput.value = "";
  postDeptInput.value = DEFAULT_DEPARTMENT;
  postContentInput.value = "";
  const noticeRadio = document.getElementById("post-cat-notice");
  if (noticeRadio) {
    noticeRadio.checked = true;
  }
  updateSubmitLabel();
  updatePostBytes();
  highlightSelectedPostRow();
}

function populatePostForm(post) {
  state.editingPostId = post.id;
  state.editingPostVersion = post.version;
  postEditIdInput.value = String(post.id);
  postEditVersionInput.value = String(post.version);
  postFormHeading.textContent = `게시글 수정 #${post.id} (v${post.version})`;
  postResetBtn.hidden = false;
  postCancelEditBtn.hidden = false;
  postTitleInput.value = post.title || "";
  postDeptInput.value = post.department || DEFAULT_DEPARTMENT;
  postContentInput.value = post.content || "";
  const escapedCat = CSS.escape(String(post.category || ""));
  const catRadio = postForm.querySelector(`input[name="post_category"][value="${escapedCat}"]`);
  if (catRadio) {
    catRadio.checked = true;
  }
  updateSubmitLabel();
  updatePostBytes();
  highlightSelectedPostRow();
  postForm.scrollIntoView({ block: "nearest", behavior: "smooth" });
  postTitleInput.focus();
}

function renderPostsTable() {
  postsCountBadge.textContent = `${state.posts.length}건`;
  postsTbody.replaceChildren();

  if (state.posts.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "empty-cell";
    td.textContent = state.postsCategory
      ? `${state.postsCategory} 카테고리에 등록된 게시글이 없습니다.`
      : "등록된 게시글이 없습니다. 우측 폼에서 첫 게시글을 등록해 보세요.";
    tr.appendChild(td);
    postsTbody.appendChild(tr);
    return;
  }

  for (const post of state.posts) {
    const tr = document.createElement("tr");
    tr.dataset.postId = String(post.id);
    tr.dataset.selected = String(post.id === state.editingPostId);
    tr.dataset.clickable = "true";

    tr.addEventListener("click", (event) => {
      if (event.target instanceof Element && event.target.closest(".row-ops, button, a")) {
        return;
      }
      openPostDetailDialog(post, () => populatePostForm(post));
    });

    const tdTitle = document.createElement("td");
    tdTitle.className = "col-title-summary";
    const titleLine = document.createElement("div");
    const idSpan = document.createElement("span");
    idSpan.className = "cell-id";
    idSpan.textContent = `#${post.id}`;
    const titleSpan = document.createElement("span");
    titleSpan.className = "cell-title";
    titleSpan.textContent = post.title;
    titleLine.appendChild(idSpan);
    titleLine.appendChild(titleSpan);
    const excerptDiv = document.createElement("div");
    excerptDiv.className = "cell-excerpt";
    excerptDiv.textContent = post.content;
    tdTitle.appendChild(titleLine);
    tdTitle.appendChild(excerptDiv);

    const tdCat = document.createElement("td");
    tdCat.dataset.label = "분류";
    const catTag = document.createElement("span");
    catTag.className = "mono-tag";
    catTag.textContent = post.category;
    tdCat.appendChild(catTag);

    const tdDept = document.createElement("td");
    tdDept.dataset.label = "부서";
    tdDept.className = "cell-nowrap cell-muted";
    tdDept.textContent = post.department;

    const tdVer = document.createElement("td");
    tdVer.dataset.label = "버전";
    tdVer.className = "mono cell-nowrap cell-muted";
    tdVer.textContent = `v${post.version}`;

    const tdTime = document.createElement("td");
    tdTime.dataset.label = "수정 시각";
    tdTime.className = "mono cell-nowrap cell-faint";
    tdTime.textContent = formatShortTime(post.updated_at);

    const tdOps = document.createElement("td");
    const ops = document.createElement("div");
    ops.className = "row-ops";

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn btn-secondary btn-xs";
    editBtn.textContent = "수정";
    editBtn.addEventListener("click", () => populatePostForm(post));

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-danger-text btn-xs";
    delBtn.textContent = "삭제";
    delBtn.addEventListener("click", () => void handleDeletePost(post));

    ops.appendChild(editBtn);
    ops.appendChild(delBtn);
    tdOps.appendChild(ops);

    tr.appendChild(tdTitle);
    tr.appendChild(tdCat);
    tr.appendChild(tdDept);
    tr.appendChild(tdVer);
    tr.appendChild(tdTime);
    tr.appendChild(tdOps);
    postsTbody.appendChild(tr);
  }
}

export async function fetchPosts() {
  postsRefreshBtn.disabled = true;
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
    renderPostsTable();
  } catch (err) {
    const errText = err instanceof Error ? err.message : String(err);
    renderErrorTableRow(postsTbody, 6, `조회 실패: ${errText}`, () => void fetchPosts());
    showScopedBanner(
      postsBanner,
      postsBannerDot,
      postsBannerText,
      postsBannerActions,
      "error",
      `게시글 목록 조회 실패: ${errText}`,
      [{ label: "다시 시도", className: "btn btn-secondary btn-xs", onClick: () => void fetchPosts() }]
    );
  } finally {
    postsRefreshBtn.disabled = false;
  }
}

async function handleDeletePost(post) {
  const adminKey = ensureAdminKeyOrWarn();
  if (!adminKey) {
    return;
  }
  const ok = await openConfirmDialog({
    title: "게시글 삭제 확인",
    message: `#${post.id} "${post.title}" 게시글을 삭제할까요?`,
    sub: "소프트 삭제 처리되며 RAG 색인 제거를 위한 DELETE 이벤트가 Outbox에 적재됩니다.",
    confirmLabel: "삭제",
  });
  if (!ok) {
    return;
  }

  try {
    const response = await fetch(`/api/v1/posts/${post.id}`, {
      method: "DELETE",
      headers: { "X-Admin-Key": adminKey },
    });
    if (!response.ok) {
      const err = await extractApiError(response);
      if (err.status === 401) {
        showScopedBanner(
          postsBanner,
          postsBannerDot,
          postsBannerText,
          postsBannerActions,
          "error",
          "인증 실패 (401): X-Admin-Key가 올바르지 않습니다.",
          [{ label: "키 다시 입력", className: "btn btn-primary btn-xs", onClick: focusAdminKeyFn }]
        );
        return;
      }
      throw err;
    }

    if (state.editingPostId === post.id) {
      resetPostForm();
    }
    await fetchPosts();
    onSyncRefreshFn();
    showScopedBanner(
      postsBanner,
      postsBannerDot,
      postsBannerText,
      postsBannerActions,
      "ok",
      `게시글 #${post.id}이(가) 삭제되어 RAG DELETE 이벤트가 적재되었습니다.`,
      [{ label: "동기화 상태 확인", className: "btn btn-primary btn-xs", onClick: () => switchViewFn("sync") }]
    );
  } catch (err) {
    showScopedBanner(
      postsBanner,
      postsBannerDot,
      postsBannerText,
      postsBannerActions,
      "error",
      `게시글 삭제 실패: ${err instanceof Error ? err.message : String(err)}`
    );
  }
}

export function initPostsView({ getAdminKey, focusAdminKey, switchView, onSyncRefresh }) {
  getAdminKeyFn = getAdminKey;
  focusAdminKeyFn = focusAdminKey;
  switchViewFn = switchView;
  onSyncRefreshFn = onSyncRefresh;

  postDeptInput.value = DEFAULT_DEPARTMENT;
  updateSubmitLabel();
  updatePostBytes();

  [postTitleInput, postDeptInput, postContentInput].forEach((el) => {
    el.addEventListener("input", () => {
      el.removeAttribute("aria-invalid");
      updatePostBytes();
    });
  });

  postForm.querySelectorAll('input[name="post_category"]').forEach((radio) => {
    radio.addEventListener("change", updatePostBytes);
  });

  postResetBtn.addEventListener("click", resetPostForm);
  postCancelEditBtn.addEventListener("click", resetPostForm);

  if (postsJumpCreateBtn) {
    postsJumpCreateBtn.addEventListener("click", () => {
      resetPostForm();
      postForm.scrollIntoView({ block: "start", behavior: "smooth" });
      postTitleInput.focus();
    });
  }

  for (const btn of postCatButtons) {
    btn.addEventListener("click", () => {
      state.postsCategory = btn.dataset.postCat || "";
      for (const other of postCatButtons) {
        other.setAttribute("aria-pressed", String(other === btn));
      }
      void fetchPosts();
    });
  }

  postsLimitSelect.addEventListener("change", () => {
    state.postsLimit = Number(postsLimitSelect.value) || 20;
    void fetchPosts();
  });

  postsRefreshBtn.addEventListener("click", () => void fetchPosts());

  postForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const adminKey = ensureAdminKeyOrWarn();
    if (!adminKey) {
      return;
    }

    const title = postTitleInput.value.trim();
    const department = postDeptInput.value.trim();
    const content = postContentInput.value.trim();
    const category = getSelectedCategory();

    if (!title) {
      postTitleInput.setAttribute("aria-invalid", "true");
      postTitleInput.focus();
      showScopedBanner(postsBanner, postsBannerDot, postsBannerText, postsBannerActions, "error", "게시글 제목을 입력해 주세요.");
      return;
    }
    if (!department) {
      postDeptInput.setAttribute("aria-invalid", "true");
      postDeptInput.focus();
      showScopedBanner(postsBanner, postsBannerDot, postsBannerText, postsBannerActions, "error", "작성 부서를 입력해 주세요.");
      return;
    }
    if (!content) {
      postContentInput.setAttribute("aria-invalid", "true");
      postContentInput.focus();
      showScopedBanner(postsBanner, postsBannerDot, postsBannerText, postsBannerActions, "error", "게시글 본문을 입력해 주세요.");
      return;
    }

    postSubmitBtn.disabled = true;
    const isEdit = state.editingPostId !== null;
    const url = isEdit ? `/api/v1/posts/${state.editingPostId}` : "/api/v1/posts";
    const method = isEdit ? "PUT" : "POST";
    const payload = isEdit
      ? { title, content, category, department, version: Number(state.editingPostVersion) }
      : { title, content, category, department };

    try {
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
        if (err.status === 401) {
          showScopedBanner(
            postsBanner,
            postsBannerDot,
            postsBannerText,
            postsBannerActions,
            "error",
            "인증 실패 (401): X-Admin-Key가 올바르지 않습니다.",
            [{ label: "키 다시 입력", className: "btn btn-primary btn-xs", onClick: focusAdminKeyFn }]
          );
          return;
        }
        if (err.status === 409) {
          showScopedBanner(
            postsBanner,
            postsBannerDot,
            postsBannerText,
            postsBannerActions,
            "warn",
            "버전 충돌 (409): 다른 곳에서 먼저 수정되었습니다. 목록을 새로고침한 뒤 다시 저장해 주세요.",
            [{ label: "목록 새로고침", className: "btn btn-primary btn-xs", onClick: () => void fetchPosts() }]
          );
          return;
        }
        throw err;
      }

      const saved = await response.json();
      resetPostForm();
      await fetchPosts();
      onSyncRefreshFn();

      showScopedBanner(
        postsBanner,
        postsBannerDot,
        postsBannerText,
        postsBannerActions,
        "ok",
        isEdit
          ? `게시글 #${saved.id}이(가) v${saved.version}(으)로 수정되어 RAG Outbox에 적재되었습니다.`
          : `게시글 #${saved.id}이(가) 등록되어 RAG Outbox에 적재되었습니다.`,
        [
          { label: "동기화 상태 확인", className: "btn btn-primary btn-xs", onClick: () => switchViewFn("sync") },
          { label: "채팅에서 질문", className: "btn btn-secondary btn-xs", onClick: () => switchViewFn("chat") },
        ]
      );
    } catch (err) {
      showScopedBanner(
        postsBanner,
        postsBannerDot,
        postsBannerText,
        postsBannerActions,
        "error",
        `게시글 저장 실패: ${err instanceof Error ? err.message : String(err)}`
      );
    } finally {
      postSubmitBtn.disabled = false;
    }
  });
}
