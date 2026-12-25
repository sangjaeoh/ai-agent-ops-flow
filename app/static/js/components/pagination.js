export function buildPaginationNumbers(currentPage, totalPages) {
  const total = Math.max(0, Number(totalPages) || 0);
  if (total <= 0) {
    return [];
  }
  const current = Math.min(Math.max(1, Number(currentPage) || 1), total);
  if (total <= 7) {
    return Array.from({ length: total }, (_, idx) => idx + 1);
  }

  const pages = [1];
  const start = Math.max(2, current - 1);
  const end = Math.min(total - 1, current + 1);

  if (start > 2) {
    pages.push("ellipsis");
  }
  for (let p = start; p <= end; p += 1) {
    pages.push(p);
  }
  if (end < total - 1) {
    pages.push("ellipsis");
  }
  pages.push(total);
  return pages;
}

export function renderPaginationBar(
  container,
  {
    page = 1,
    totalItems = 0,
    totalPages = 0,
    hasPrev = false,
    hasNext = false,
    pausedNotice = "",
    onGoPage = () => {},
    onGoFirst = null,
  } = {}
) {
  if (!container) {
    return;
  }
  container.replaceChildren();

  const safeTotalItems = Math.max(0, Number(totalItems) || 0);
  const safeTotalPages = Math.max(0, Number(totalPages) || 0);
  const safePage = Math.max(1, Number(page) || 1);

  if (safeTotalItems === 0 && !pausedNotice) {
    container.hidden = true;
    return;
  }
  container.hidden = false;

  const metaWrap = document.createElement("div");
  metaWrap.className = "pagination-meta";

  const countSpan = document.createElement("span");
  countSpan.className = "num-tabular";
  countSpan.textContent =
    safeTotalPages > 0 ? `총 ${safeTotalItems}건 · ${safePage} / ${safeTotalPages}페이지` : `총 ${safeTotalItems}건`;
  metaWrap.appendChild(countSpan);

  if (pausedNotice) {
    const noticeSpan = document.createElement("span");
    noticeSpan.className = "pagination-notice";
    noticeSpan.textContent = pausedNotice;
    metaWrap.appendChild(noticeSpan);

    if (typeof onGoFirst === "function") {
      const firstBtn = document.createElement("button");
      firstBtn.type = "button";
      firstBtn.className = "btn btn-secondary btn-xs";
      firstBtn.textContent = "1페이지로";
      firstBtn.addEventListener("click", () => onGoFirst());
      metaWrap.appendChild(firstBtn);
    }
  }
  container.appendChild(metaWrap);

  const controls = document.createElement("div");
  controls.className = "pagination-controls";

  const prevBtn = document.createElement("button");
  prevBtn.type = "button";
  prevBtn.className = "pagination-btn";
  prevBtn.textContent = "이전";
  prevBtn.disabled = !hasPrev;
  prevBtn.addEventListener("click", () => {
    if (hasPrev) {
      onGoPage(Math.max(1, safePage - 1));
    }
  });
  controls.appendChild(prevBtn);

  for (const token of buildPaginationNumbers(safePage, safeTotalPages)) {
    if (token === "ellipsis") {
      const dots = document.createElement("span");
      dots.className = "pagination-ellipsis";
      dots.textContent = "…";
      dots.setAttribute("aria-hidden", "true");
      controls.appendChild(dots);
      continue;
    }
    const pageBtn = document.createElement("button");
    pageBtn.type = "button";
    pageBtn.className = "pagination-btn pagination-num num-tabular";
    pageBtn.textContent = String(token);
    if (token === safePage) {
      pageBtn.setAttribute("aria-current", "page");
      pageBtn.disabled = true;
    } else {
      pageBtn.addEventListener("click", () => onGoPage(token));
    }
    controls.appendChild(pageBtn);
  }

  const nextBtn = document.createElement("button");
  nextBtn.type = "button";
  nextBtn.className = "pagination-btn";
  nextBtn.textContent = "다음";
  nextBtn.disabled = !hasNext;
  nextBtn.addEventListener("click", () => {
    if (hasNext) {
      onGoPage(safePage + 1);
    }
  });
  controls.appendChild(nextBtn);

  container.appendChild(controls);
}
