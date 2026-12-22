import { formatShortTime } from "../dom.js";
import { renderMarkdownInto } from "../markdown.js";

const detailDialog = document.getElementById("detail-dialog");
const detailTitleEl = document.getElementById("detail-dialog-title");
const detailMetaEl = document.getElementById("detail-dialog-meta");
const detailBodyEl = document.getElementById("detail-dialog-body");
const detailCloseBtn = document.getElementById("detail-close-btn");
const detailOkBtn = document.getElementById("detail-ok-btn");
const detailEditBtn = document.getElementById("detail-edit-btn");

let currentEditAction = null;

detailCloseBtn.addEventListener("click", () => detailDialog.close());
detailOkBtn.addEventListener("click", () => detailDialog.close());
detailEditBtn.addEventListener("click", () => {
  const fn = currentEditAction;
  detailDialog.close();
  if (typeof fn === "function") {
    fn();
  }
});

detailDialog.addEventListener("close", () => {
  currentEditAction = null;
});

function appendMetaTag(text, strong = false) {
  const span = document.createElement("span");
  span.className = strong ? "mono-tag cell-code-strong" : "mono-tag";
  span.textContent = text;
  detailMetaEl.appendChild(span);
}

function appendMetaText(text) {
  const span = document.createElement("span");
  span.textContent = text;
  detailMetaEl.appendChild(span);
}

export function openPostDetailDialog(post, onEdit) {
  detailTitleEl.textContent = `#${post.id} ${post.title || ""}`;
  detailMetaEl.replaceChildren();
  appendMetaTag(post.category || "NOTICE", true);
  appendMetaText(`부서: ${post.department || "-"}`);
  appendMetaText(`버전: v${post.version ?? 1}`);
  appendMetaText(`수정: ${formatShortTime(post.updated_at)}`);

  renderMarkdownInto(detailBodyEl, post.content || "");
  detailEditBtn.textContent = "수정 폼으로 불러오기";
  detailEditBtn.hidden = typeof onEdit !== "function";
  currentEditAction = onEdit || null;

  if (!detailDialog.open) {
    detailDialog.showModal();
  }
}

export function openPolicyDetailDialog(policy, onRevise) {
  detailTitleEl.textContent = `${policy.doc_code} · ${policy.title || ""}`;
  detailMetaEl.replaceChildren();
  appendMetaTag(policy.doc_code || "", true);
  appendMetaText(`버전: v${policy.version ?? 1}`);
  appendMetaText(`시행일: ${policy.effective_date || "-"}`);

  renderMarkdownInto(detailBodyEl, policy.content_md || "");
  detailEditBtn.textContent = "개정 폼으로 불러오기";
  detailEditBtn.hidden = typeof onRevise !== "function";
  currentEditAction = onRevise || null;

  if (!detailDialog.open) {
    detailDialog.showModal();
  }
}
